"""Test whether pre-cutoff GitHub activity improves Model A development rankings."""

import argparse
import json
from collections import Counter
from io import BytesIO
from pathlib import Path
from statistics import median

import numpy as np
import polars as pl
from scripts.audit_model_a_splits import materialize_splits
from scripts.build_model_a_auxiliary import model_a_pilot_predictions
from scripts.prepare_d09_activity_signals import RAW_FEATURES, SCHEMA, read_checked
from scripts.run_d09_drive import file_digest
from sklearn.metrics import average_precision_score, roc_auc_score

from reposeer.collection.persistence import write_json_atomic
from reposeer.modeling.identity_groups import IdentityGroups, assert_identity_disjoint

KEY = ["package_id", "cutoff_at", "repo_group_id"]
RECENCY = "days_since_latest_release"
PRESENCE = "archive_activity_observed"
HOURS = "archive_observed_hours_12m"
COUNTS = [name for name in RAW_FEATURES if name.endswith("_12m") and name != HOURS]
ACTIVITY = [HOURS, *COUNTS]
VARIANTS = {
    "recency_plus_coverage": [RECENCY, PRESENCE],
    "recency_plus_coverage_and_observed_hours": [RECENCY, PRESENCE, HOURS],
    "recency_plus_activity": [RECENCY, PRESENCE, *ACTIVITY],
}
METRICS = {"average_precision": average_precision_score, "roc_auc": roc_auc_score}
REVIEW_BUDGET = 10


def load_rows(sample, model, activity, hashes):
    summary_path = sample / "summary.json"
    summary_hash = file_digest(summary_path)
    summary = json.loads(read_checked(summary_path, summary_hash, hashes))
    artifact = model / "model-a.json"
    metrics = json.loads((model / "metrics.json").read_bytes())
    frozen = json.loads(read_checked(artifact, metrics["model_sha256"], hashes))
    if summary_hash != frozen["prepared_summary_sha256"]:
        raise ValueError("the Model A artifact was not trained on this sample")

    def sample_body(name):
        path = sample / name
        return read_checked(path, summary["artifact_hashes"][str(path.resolve())], hashes)

    universe = json.loads(sample_body("reviewed/eligibility.json"))
    strict = pl.read_parquet(BytesIO(sample_body("reviewed/strict_e0_rows.parquet")))
    graph = IdentityGroups.from_manifest(json.loads(sample_body("identity-groups.json")))
    audit = json.loads(
        read_checked(model / "split-audit.json", frozen["split_audit_sha256"], hashes)
    )
    sets, rebuilt = materialize_splits(
        universe,
        strict.to_dicts(),
        identity_groups=graph,
        purpose=audit["purpose"],
        **audit["decision_times_utc"],
    )
    if rebuilt != audit:
        raise ValueError("rebuilt splits differ from the frozen audit")
    assert_identity_disjoint(sets, graph)

    activity_summary_path = activity / "summary.json"
    activity_summary = json.loads(
        read_checked(activity_summary_path, file_digest(activity_summary_path), hashes)
    )
    if activity_summary["schema"] != SCHEMA:
        raise ValueError("unsupported archive activity schema")
    artifacts = activity_summary["artifact_sha256"]
    read_checked(activity / "source-manifest.json", artifacts["source-manifest.json"], hashes)
    body = read_checked(
        activity / "mapped-activity.parquet", artifacts["mapped-activity.parquet"], hashes
    )
    archive = (
        pl.read_parquet(BytesIO(body))
        .rename({"activity_repo_group_id": "repo_group_id"})
        .select(*KEY, "activity_mapping_available_at", *ACTIVITY)
    )
    development = {}
    for split in ("train", "validation"):
        rows = (
            pl.DataFrame(sets[split])
            .join(archive, on=KEY, how="left", validate="1:1")
            .sort(KEY)
            .to_dicts()
        )
        for row in rows:
            seen_at = row["activity_mapping_available_at"]
            if row[RECENCY] is None:
                raise ValueError("release recency is missing")
            if seen_at is None or seen_at > row["cutoff_at"]:
                row.update(dict.fromkeys(ACTIVITY))
            observed = [row[name] is not None for name in ACTIVITY]
            if any(observed) and not all(observed):
                raise ValueError(
                    "12-month observed activity and hour counts have different coverage"
                )
            row[PRESENCE] = int(all(observed))
        development[split] = rows
    return development


def ranking_metrics(labels, scores, indices):
    # Rows are sorted by the canonical snapshot key. Stable sorting also fixes ties.
    ranked = indices[np.argsort(-scores[indices], kind="stable")]
    taken = ranked[:REVIEW_BUDGET]
    result = {
        name: float(metric(labels[indices], scores[indices])) for name, metric in METRICS.items()
    }
    return {**result, "cessations_in_top_10": int(labels[taken].sum())}


def bootstrap(labels, predictions, references, resamples, seed):
    rng = np.random.default_rng(seed)
    strata = [np.flatnonzero(labels == label) for label in (0, 1)]
    variants = list(predictions)
    draws = np.empty((resamples, len(variants)))
    for i in range(resamples):
        indices = np.concatenate([rng.choice(group, len(group), replace=True) for group in strata])
        for j, name in enumerate(variants):
            draws[i, j] = average_precision_score(labels[indices], predictions[name][indices])
    candidate = variants.index("recency_plus_activity")
    return {
        name: np.quantile(
            draws[:, candidate] - draws[:, variants.index(name)], [0.025, 0.975]
        ).tolist()
        for name in references
    }


def evaluate(development, resamples, seed):
    train, validation = development["train"], development["validation"]
    coverage = {}
    for name, rows in development.items():
        counts = Counter((row["label"], row[PRESENCE]) for row in rows)
        coverage[name] = {
            str(label): {"observed": counts[label, 1], "missing": counts[label, 0]}
            for label in (0, 1)
        }
        if len({row["identity_group_id"] for row in rows}) != len(rows):
            raise ValueError("the bootstrap requires one snapshot per identity group")
    if not all(coverage["train"][str(label)]["observed"] for label in (0, 1)):
        raise ValueError("observed training activity must include both classes")

    # Use the same explicit presence flag in all fitted models. Missing numeric
    # values get a training-only median so their values carry no coverage signal.
    medians = {name: median(row[name] for row in train if row[PRESENCE]) for name in ACTIVITY}

    def fill(rows):
        return [{**row, **medians} if not row[PRESENCE] else row for row in rows]

    labels = np.array([row["label"] for row in validation])
    predictions = {"release_recency": np.array([row[RECENCY] for row in validation])}
    train, validation = fill(train), fill(validation)
    predictions.update(
        {
            name: model_a_pilot_predictions(train, validation, columns, seed)
            for name, columns in VARIANTS.items()
        }
    )
    observed = np.flatnonzero([row[PRESENCE] for row in validation])
    metrics = {
        "all_validation": {
            name: ranking_metrics(labels, scores, np.arange(len(labels)))
            for name, scores in predictions.items()
        },
        "observed_activity_validation": {
            name: ranking_metrics(labels, scores, observed) for name, scores in predictions.items()
        }
        if len(set(labels[observed])) == 2 and len(observed) >= REVIEW_BUDGET
        else None,
    }
    return {
        "coverage_by_label": coverage,
        "training_activity_imputation": medians,
        "train_rows": len(train),
        "validation_rows": len(validation),
        "metrics": metrics,
        "activity_ap_delta_paired_95_ci": bootstrap(
            labels,
            predictions,
            (
                "release_recency",
                "recency_plus_coverage",
                "recency_plus_coverage_and_observed_hours",
            ),
            resamples,
            seed,
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", required=True, type=Path)
    parser.add_argument("--model-run", required=True, type=Path)
    parser.add_argument("--activity", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--resamples", default=2000, type=int)
    parser.add_argument("--seed", default=42, type=int)
    args = parser.parse_args()
    if args.resamples < 1 or args.output.exists():
        parser.error("use a new report path and a positive resample count")
    hashes = {}
    development = load_rows(args.sample, args.model_run, args.activity, hashes)
    report = {
        "purpose": "retrospective_development_ablation",
        "test_outcome_metrics_computed": False,
        "activity_scope": "partial observed public archive events available by cutoff",
        "review_budget": REVIEW_BUDGET,
        "feature_variants": {"release_recency": [RECENCY], **VARIANTS},
        "bootstrap": {
            "unit": "identity_group",
            "class_stratified": True,
            "fixed_fits": True,
            "resamples": args.resamples,
            "seed": args.seed,
        },
        "checked_input_sha256": hashes,
        **evaluate(development, args.resamples, args.seed),
    }
    write_json_atomic(args.output, report)
    print(
        json.dumps(
            {
                "output": str(args.output),
                "metrics": report["metrics"],
                "activity_ap_delta_paired_95_ci": report["activity_ap_delta_paired_95_ci"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
