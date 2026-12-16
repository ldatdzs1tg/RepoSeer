"""Compare frozen Model A auxiliary features on development groups only."""

import argparse
import json
from io import BytesIO
from pathlib import Path

import numpy as np
import polars as pl
from scripts.build_model_a_auxiliary import ACTIVITY_FEATURES, model_a_pilot_predictions
from scripts.prepare_d09_activity_signals import read_checked
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from tools.coordination._common import atomic_bytes

from reposeer.features.builder import FEATURE_COLUMNS
from reposeer.modeling.identity_groups import IdentityGroups

KEY = ["package_id", "cutoff_at", "repo_group_id"]
PROXY = "release_inactivity_proxy_score"
COVERAGE = [f"has_{name}" for name in ACTIVITY_FEATURES]
VARIANTS = {
    "core": [],
    "core_plus_proxy": [PROXY],
    "core_plus_activity": list(ACTIVITY_FEATURES),
    "core_plus_proxy_and_activity": [PROXY, *ACTIVITY_FEATURES],
    "core_plus_activity_availability": COVERAGE,
}
METRICS = {"roc_auc": roc_auc_score, "average_precision": average_precision_score,
           "log_loss": log_loss, "brier": brier_score_loss}


def load_development(sample, auxiliary, hashes):
    summary = json.loads((auxiliary / "summary.json").read_bytes())
    artifacts = summary["artifact_sha256"]
    manifest = json.loads(read_checked(auxiliary / "source-manifest.json", artifacts["source-manifest.json"], hashes))

    def sample_body(name):
        path = sample / name
        return read_checked(path, manifest[str(path.resolve())], hashes)

    sample_body("summary.json")
    graph = IdentityGroups.from_manifest(json.loads(sample_body("identity-groups.json")))
    strict = pl.read_parquet(BytesIO(sample_body("reviewed/strict_e0_rows.parquet")))
    name = "model-a-auxiliary-features.parquet"
    side = pl.read_parquet(BytesIO(read_checked(auxiliary / name, artifacts[name], hashes)))
    development = side.filter(pl.col("split").is_in(["train", "validation"])).join(
        strict.select(*KEY, "label", *FEATURE_COLUMNS), on=KEY, how="left", validate="1:1",
    ).sort("split", *KEY)
    development = development.with_columns(
        pl.col(feature).is_not_null().cast(pl.Int8).alias(flag)
        for feature, flag in zip(ACTIVITY_FEATURES, COVERAGE, strict=True)
    )
    sets = {split: development.filter(pl.col("split") == split).to_dicts() for split in ("train", "validation")}
    groups = set()
    for split, rows in sets.items():
        if len(rows) != summary["by_split"][split]["rows"] or {r["label"] for r in rows} != {0, 1}:
            raise ValueError(f"missing checked rows or classes in {split}")
        for row in rows:
            group = graph.group_for(row["package_id"], row["repo_group_id"])
            if group in groups:
                raise ValueError("ablation requires one development row per checked identity group")
            groups.add(group)
            row["identity_group_id"] = group
    return sets["train"], sets["validation"]


def compare(labels, predictions, seed, resamples):
    points = {name: {metric: float(score(labels, values)) for metric, score in METRICS.items()}
              for name, values in predictions.items()}
    pairs = [(name, "core") for name in VARIANTS if name != "core"]
    pairs.extend([("core_plus_proxy_and_activity", "core_plus_activity"),
                  ("core_plus_activity", "core_plus_activity_availability")])
    rng = np.random.default_rng(seed)
    strata = [np.flatnonzero(labels == label) for label in (0, 1)]
    draws = {pair: {metric: [] for metric in METRICS} for pair in pairs}
    for _ in range(resamples):
        index = np.concatenate([rng.choice(rows, size=len(rows), replace=True) for rows in strata])
        scores = {name: {metric: score(labels[index], values[index]) for metric, score in METRICS.items()}
                  for name, values in predictions.items()}
        for (candidate, reference), series in draws.items():
            for metric, values in series.items():
                values.append(scores[candidate][metric] - scores[reference][metric])
    differences = [{"candidate": a, "reference": b, "metrics": {
        metric: {"delta": points[a][metric] - points[b][metric],
                 "paired_bootstrap_95": np.quantile(values, [0.025, 0.975]).tolist()}
        for metric, values in series.items()
    }} for (a, b), series in draws.items()]
    return points, differences


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-a-dir", type=Path, required=True)
    parser.add_argument("--auxiliary-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--resamples", type=int, default=2000)
    args = parser.parse_args()
    if args.resamples < 1 or args.output_dir.exists():
        parser.error("choose a fresh output directory and a positive resample count")
    hashes = {}
    train, validation = load_development(args.model_a_dir, args.auxiliary_dir, hashes)
    predictions = {
        name: model_a_pilot_predictions(train, validation, [*FEATURE_COLUMNS, *extra], args.seed)
        for name, extra in VARIANTS.items()
    }
    labels = np.array([r["label"] for r in validation])
    points, differences = compare(labels, predictions, args.seed, args.resamples)
    report = {
        "purpose": "retrospective_development_ablation",
        "test_outcome_metrics_computed": False,
        "train_rows": len(train), "train_positive": sum(r["label"] for r in train),
        "validation_rows": len(validation), "validation_positive": int(labels.sum()),
        "validation_activity_available": sum(any(r[flag] for flag in COVERAGE) for r in validation),
        "validation_proxy_available": sum(r[PROXY] is not None for r in validation),
        "validation_metrics": points, "paired_differences": differences,
        "bootstrap": {"unit": "identity_group", "class_stratified": True, "fixed_fits": True,
                      "resamples": args.resamples, "seed": args.seed},
        "feature_variants": {name: [*FEATURE_COLUMNS, *extra] for name, extra in VARIANTS.items()},
        "checked_input_sha256": hashes,
    }
    args.output_dir.mkdir(parents=True)
    atomic_bytes(args.output_dir / "summary.json", json.dumps(report, indent=2).encode(), immutable=True)
    print(json.dumps(points, indent=2))


if __name__ == "__main__":
    main()
