"""Development-only ablation of release and observed GitHub activity features.

The previous future holdout has already been evaluated. It is intentionally
not scored again or used for model selection in this exploratory experiment.
"""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np
import polars as pl
from scripts import run_d09_drive as drive
from scripts.expand_release_publisher_verification import CONFLICT, PRESENCE
from scripts.prepare_d09_activity_signals import FEATURE_NAMES as ACTIVITY_FEATURES
from scripts.prepare_d09_activity_signals import read_checked
from scripts.train_release_inactivity import calibration_role, repository_weights, scores
from sklearn.linear_model import LogisticRegression
from tools.coordination._common import atomic_bytes
from xgboost import XGBClassifier

from reposeer.features import release_inactivity as features
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.release_inactivity import log_transform, raw_matrix


def feature_matrix(rows, use_activity):
    base = log_transform(raw_matrix(rows))
    if not use_activity:
        return base
    values = np.asarray([[np.nan if r[name] is None else np.log1p(r[name]) for name in ACTIVITY_FEATURES] for r in rows])
    return np.column_stack((base, values))


def fit_pair(training, validation, output, seed):
    tune = np.array([calibration_role(r["identity_group_id"], seed) == 0 for r in validation])
    y, vy = np.array([r["label"] for r in training]), np.array([r["label"] for r in validation])
    if min(sum(vy[tune] == k) for k in (0, 1)) < 10 or min(sum(vy[~tune] == k) for k in (0, 1)) < 10:
        return {"status": "insufficient_verified_validation_classes", "train_rows": len(training), "validation_rows": len(validation)}
    weights = repository_weights(training, group_key="identity_group_id")
    weights *= np.array([1.0 if r["label_evidence"] in (broad.VERIFIED, PRESENCE) else 0.5 for r in training])
    weights *= len(weights) / weights.sum()
    result = {}
    for name, with_activity in (("release_only", False), ("release_plus_activity", True)):
        x, vx = feature_matrix(training, with_activity), feature_matrix(validation, with_activity)
        model = XGBClassifier(n_estimators=500, max_depth=3, learning_rate=0.05,
                              min_child_weight=5, subsample=0.8, colsample_bytree=0.9,
                              reg_lambda=5, tree_method="hist", objective="binary:logistic",
                              eval_metric="logloss", early_stopping_rounds=30, n_jobs=8, random_state=seed)
        model.fit(x, y, sample_weight=weights, eval_set=[(vx[tune], vy[tune])], verbose=False)
        margin = model.predict(vx, output_margin=True).reshape(-1, 1)
        calibrator = LogisticRegression(C=1.0, max_iter=1000).fit(margin[~tune], vy[~tune])
        probabilities = calibrator.predict_proba(margin[tune])[:, 1]
        path = output / f"{name}-booster.json"
        model.get_booster()[:model.best_iteration + 1].save_model(path)
        result[name] = {"validation_tuning": scores(vy[tune], probabilities),
                        "best_iteration": int(model.best_iteration),
                        "calibration_slope": float(calibrator.coef_[0, 0]),
                        "calibration_intercept": float(calibrator.intercept_[0]),
                        "features": list(features.FEATURE_NAMES) + (list(ACTIVITY_FEATURES) if with_activity else []),
                        "booster_sha256": drive.file_digest(path)}
    return {"status": "development_ablation_only", "train_rows": len(training), "validation_rows": len(validation),
            "validation_tuning_rows": int(tune.sum()), "validation_calibration_rows": int((~tune).sum()),
            "train_labels": dict(Counter(y.tolist())), "models": result}


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    activity = args.activity_dir.resolve()
    summary = json.loads((activity / "summary.json").read_bytes())
    read_checked(activity / "broad-with-activity.parquet", summary["artifact_sha256"]["broad-with-activity.parquet"], hashes)
    # Never read holdout outcomes into fitting/evaluation rows.
    frame = pl.scan_parquet(activity / "broad-with-activity.parquet").filter(pl.col("split") != "test").collect()
    if args.publisher_review:
        root = args.publisher_review.resolve()
        report = json.loads((root / "summary.json").read_bytes())
        path = root / "publisher-review.parquet"
        read_checked(path, report["artifact_sha256"][path.name], hashes)
        extra = pl.scan_parquet(path).filter(pl.col("split") == "train").select("package_id", "cutoff_at", "additional_evidence").collect()
        frame = frame.join(extra, on=["package_id", "cutoff_at"], how="left", validate="1:1").with_columns(
            pl.coalesce("additional_evidence", "label_evidence").alias("label_evidence")).filter(pl.col("label_evidence") != CONFLICT)
    train = frame.filter(pl.col("split") == "train").to_dicts()
    validation = frame.filter((pl.col("split") == "validation") & (pl.col("label_evidence") == broad.VERIFIED)).to_dicts()
    if {r["identity_group_id"] for r in train} & {r["identity_group_id"] for r in validation}:
        raise ValueError("overlapping development identities")
    output.mkdir(parents=True)
    result = {}
    for name, tr, va in (
        ("all", train, validation),
        ("mapped_observed", [r for r in train if r["activity_repo_group_id"] is not None],
         [r for r in validation if r["activity_repo_group_id"] is not None]),
    ):
        directory = output / name
        directory.mkdir()
        print(f"Fitting {name}: {len(tr)} train, {len(va)} verified validation", flush=True)
        result[name] = fit_pair(tr, va, directory, args.seed)
    report = {"target": broad.TARGET, "results": result, "test_outcome_metrics_computed": False,
              "deployed": False, "prospective_accuracy_claim_supported": False,
              "full_core_activity_coverage_certified": False}
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    report["artifact_sha256"] = {p.relative_to(output).as_posix(): drive.file_digest(p) for p in output.rglob("*") if p.is_file()}
    atomic_bytes(output / "summary.json", drive.canonical_json(report))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activity-dir", type=Path, required=True)
    parser.add_argument("--publisher-review", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    result = run(parser.parse_args())
    print(json.dumps(result["results"], indent=2))


if __name__ == "__main__":
    main()
