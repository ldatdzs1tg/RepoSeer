"""Compare broad and conservative label selection for 12-month PyPI publishing silence."""

import argparse
import json
from pathlib import Path

import numpy as np
import polars as pl
from scripts.build_d09_weak_outcomes import POLICY
from scripts.prepare_d09_activity_signals import read_checked
from scripts.run_d09_drive import file_digest
from scripts.train_release_inactivity import fit_models, scores
from scripts.train_release_inactivity_broad import mixed_weights
from sklearn.metrics import average_precision_score, roc_auc_score

from reposeer.collection.persistence import write_json_atomic
from reposeer.features.release_inactivity import SCHEMA_VERSION
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.release_inactivity import ReleaseInactivityModel

KEY = ["package_id", "cutoff_at"]
MODELS = ("logistic_regression", "xgboost")


def load_cohorts(dataset, conservative, hashes):
    summary_path = dataset / "summary.json"
    summary = json.loads(read_checked(summary_path, file_digest(summary_path), hashes))
    if summary["target"] != broad.TARGET or summary["feature_schema"] != SCHEMA_VERSION:
        raise ValueError("unexpected publishing target or feature schema")

    def dataset_artifact(name):
        path = dataset / name
        read_checked(path, summary["artifact_sha256"][name], hashes)
        return path

    protocol = json.loads(dataset_artifact("protocol.json").read_bytes())
    graph = broad.BroadIdentityGroups.from_manifest(
        json.loads(dataset_artifact("identity-groups.json").read_bytes())
    )
    allocation = json.loads(dataset_artifact("group-allocation.json").read_bytes())
    dataset_artifact("source-manifest.json")
    frames = {
        split: pl.read_parquet(dataset_artifact(f"{split}.parquet")) for split in broad.SPLITS
    }
    sets = {split: frame.to_dicts() for split, frame in frames.items()}
    broad.validate_splits(sets, protocol, graph, allocation)
    if any(broad.split_counts(rows) != summary["splits"][split] for split, rows in sets.items()):
        raise ValueError("prepared split statistics changed")

    path = conservative / "summary.json"
    weak = json.loads(read_checked(path, file_digest(path), hashes))
    if weak["policy"] != POLICY or weak["source_training_snapshots"] != frames["train"].height:
        raise ValueError("unexpected conservative label selection")
    path = conservative / "weak-labels.parquet"
    read_checked(path, weak["sha256"][path.name], hashes)
    labels = pl.read_parquet(path, columns=[*KEY, "weak_label"])
    matched = frames["train"].join(labels, on=KEY, how="inner", validate="1:1")
    if (
        matched.height != labels.height
        or labels.height != weak["counts"]["snapshots"]
        or matched.filter(~pl.col("weak_label").eq_missing(pl.col("label"))).height
    ):
        raise ValueError("conservative labels differ from the frozen broad training rows")
    return sets, matched.drop("weak_label").to_dicts(), protocol


def fit_regimes(root, sets, conservative, seed, dataset_digest):
    validation = [row for row in sets["validation"] if row["label_evidence"] == broad.VERIFIED]
    frozen = {}
    for name, training in (("conservative", conservative), ("broad", sets["train"])):
        print(
            f"Fitting {name}: {len(training):,} train, {len(validation):,} shared validation",
            flush=True,
        )
        directory = root / name
        directory.mkdir()
        models, winner, _, metrics, tune, calibrate, _, xgb = fit_models(
            {"train": training, "validation": validation},
            directory,
            seed=seed,
            with_xgboost=True,
            train_weights=mixed_weights(training, observed_weight=0.5),
        )
        for model_name in MODELS:
            model = models[model_name]
            model.artifact.update(
                purpose="retrospective_publishing_silence_policy_comparison",
                evidence_regime=name,
                maintenance_cessation_inferred=False,
                dataset_summary_sha256=dataset_digest,
            )
            write_json_atomic(directory / f"{model_name}.json", model.artifact)
        frozen[name] = {
            "training": broad.split_counts(training),
            "validation_tuning_rows": int(tune.sum()),
            "validation_calibration_rows": int(calibrate.sum()),
            "validation_metrics": metrics,
            "validation_winner": winner,
            "xgboost": xgb,
        }
    write_json_atomic(root / "frozen-validation.json", frozen)
    return frozen


def paired_ap_interval(labels, conservative, broad_scores, seed, draws=1000):
    rng = np.random.default_rng(seed)
    strata = [np.flatnonzero(labels == label) for label in (0, 1)]
    differences = []
    for _ in range(draws):
        sampled = np.concatenate([rng.choice(group, len(group), replace=True) for group in strata])
        y = labels[sampled]
        differences.append(
            average_precision_score(y, broad_scores[sampled])
            - average_precision_score(y, conservative[sampled])
        )
    return np.quantile(differences, [0.025, 0.975]).tolist()


def evaluate(root, rows, seed):
    predictions = pl.DataFrame(rows).select(*KEY, "identity_group_id", "label", "label_evidence")
    recency = np.array([row["days_since_latest_release"] for row in rows])
    labels = predictions["label"].to_numpy()
    verified = predictions["label_evidence"].to_numpy() == broad.VERIFIED
    prior_publishing = np.array(
        [row["active_release_months_12m"] >= 2 and row["release_count_6m"] >= 1 for row in rows]
    )
    fitted = {
        f"{regime}_{name}": ReleaseInactivityModel.load(root / regime / f"{name}.json")
        for regime in ("broad", "conservative")
        for name in MODELS
    }
    probabilities = {name: model.predict_rows(rows) for name, model in fitted.items()}
    predictions.with_columns(
        pl.Series("release_recency_days", recency),
        pl.Series("meets_conservative_prior_publishing", prior_publishing),
        *[pl.Series(name, value) for name, value in probabilities.items()],
    ).write_parquet(root / "test-predictions.parquet")

    results = {}
    for cohort, mask in (
        ("all", np.ones(len(rows), dtype=bool)),
        ("cross_source_verified", verified),
        ("archive_observed", ~verified),
        ("meets_conservative_prior_publishing", prior_publishing),
        ("outside_conservative_prior_publishing", ~prior_publishing),
    ):
        y = labels[mask]
        result = {"rows": len(y), "positives": int(y.sum())}
        results[cohort] = result
        if len(set(y)) < 2:
            continue
        result["release_recency"] = {
            "average_precision": float(average_precision_score(y, recency[mask])),
            "roc_auc": float(roc_auc_score(y, recency[mask])),
        }
        result.update(
            {
                name: scores(y, value[mask], threshold=fitted[name].artifact["threshold"])
                for name, value in probabilities.items()
            }
        )
        if cohort in ("all", "cross_source_verified"):
            result["xgboost_ap_broad_minus_conservative_ci95"] = paired_ap_interval(
                y,
                probabilities["conservative_xgboost"][mask],
                probabilities["broad_xgboost"][mask],
                seed,
            )
    return results


def run(args):
    if args.output.exists():
        raise ValueError("choose a fresh experiment output directory")
    hashes = {}
    sets, conservative, protocol = load_cohorts(args.broad, args.conservative, hashes)
    dataset_digest = hashes[str((args.broad / "summary.json").resolve())]
    args.output.mkdir(parents=True)
    frozen = fit_regimes(args.output, sets, conservative, protocol["seed"], dataset_digest)
    print("Scoring the shared, previously evaluated retrospective holdout", flush=True)
    test = evaluate(args.output, sets["test"], protocol["seed"])
    report = {
        "target": broad.TARGET,
        "purpose": "retrospective_label_selection_comparison",
        "population": protocol["population"],
        "holdout_previously_evaluated": True,
        "test_cutoff": protocol["test_cutoff"],
        "test": test,
        "seed": protocol["seed"],
        "validation": frozen,
        "archive_observed_weight": 0.5,
        "input_sha256": hashes,
        "artifact_sha256": {
            path.relative_to(args.output).as_posix(): file_digest(path)
            for path in args.output.rglob("*")
            if path.is_file()
        },
    }
    write_json_atomic(args.output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("broad", "conservative", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    report = run(parser.parse_args())
    for cohort in ("all", "cross_source_verified"):
        results = report["test"][cohort]
        print(f"{cohort}: {results['rows']} cases")
        for name in ("release_recency", "conservative_xgboost", "broad_xgboost"):
            print(f"  {name}: AP {results[name]['average_precision']:.4f}")


if __name__ == "__main__":
    main()
