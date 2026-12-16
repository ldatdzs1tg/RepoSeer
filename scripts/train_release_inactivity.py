"""Fit and evaluate explicit release-inactivity baselines on frozen grouped time splits."""

import argparse
import copy
import hashlib
import json
import zipfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.prepare_release_inactivity import PROTOCOL_VERSION, group_split
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    log_loss,
    precision_recall_fscore_support,
    roc_auc_score,
)
from sklearn.preprocessing import StandardScaler
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, checked_timestamp, format_utc_timestamp
from reposeer.features import release_inactivity as features
from reposeer.modeling.identity_groups import (
    IDENTITY_GROUP_COLUMN,
    IDENTITY_GROUPS_FILE,
    IdentityGroups,
    assert_identity_disjoint,
)
from reposeer.modeling.release_inactivity import (
    FORMAT,
    TARGET,
    ReleaseInactivityModel,
    log_transform,
    raw_matrix,
)


def scores(y, probabilities, *, threshold=0.5, weights=None):
    y, p = np.asarray(y), np.asarray(probabilities)
    precision, recall, f1, _ = precision_recall_fscore_support(y, p >= threshold, average="binary", zero_division=0, sample_weight=weights)
    return {"rows": len(y), "labels": {str(v): int(sum(y == v)) for v in (0, 1)},
        "average_precision": float(average_precision_score(y, p, sample_weight=weights)),
        "roc_auc": float(roc_auc_score(y, p, sample_weight=weights)),
        "brier_score": float(brier_score_loss(y, p, sample_weight=weights)),
        "log_loss": float(log_loss(y, p, labels=[0, 1], sample_weight=weights)),
        "accuracy": float(np.average((p >= threshold) == y, weights=weights)),
        "precision": float(precision), "recall": float(recall), "f1": float(f1), "threshold": float(threshold)}


def repository_weights(rows, *, group_key="repo_group_id"):
    """The legacy default is retained for replaying frozen v1 analyses."""
    sizes = Counter(r[group_key] for r in rows)
    weights = np.array([1 / sizes[r[group_key]] for r in rows])
    return weights * len(weights) / weights.sum()


def calibration_role(group, seed):
    return int(hashlib.sha256(f"release-inactivity-calibration:{seed}:{group}".encode()).hexdigest()[:16], 16) % 2


def verify_source_manifest(manifest, archive_path=None):
    if archive_path is None:
        for path, sha in manifest.items():
            if drive.file_digest(Path(path)) != sha:
                raise ValueError("prepared dataset source changed")
        return
    with zipfile.ZipFile(archive_path) as archive:
        for sha in set(manifest.values()):
            try:
                body = archive.read("sha256/" + sha)
            except KeyError as error:
                raise ValueError("source archive is missing a checked revision") from error
            if hashlib.sha256(body).hexdigest() != sha:
                raise ValueError("source archive checksum differs")


def validate_splits(sets, protocol, graph: IdentityGroups):
    if protocol.get("version") != PROTOCOL_VERSION:
        raise ValueError("rebuild the dataset with the connected-identity split protocol before training")
    if protocol.get("target") != TARGET:
        raise ValueError("split protocol has a different target")
    if protocol.get("identity_grouping") != graph.summary():
        raise ValueError("split protocol does not match the frozen identity graph")
    if set(sets) != {"train", "validation", "test"}:
        raise ValueError("expected train, validation and test splits")
    groups = assert_identity_disjoint(sets, graph)
    windows = protocol["temporal_windows"]
    if not checked_timestamp(windows["validation_start_at"]) < checked_timestamp(windows["test_start_at"]) < checked_timestamp(windows["test_end_at"]):
        raise ValueError("split windows are out of order")
    evaluation_as_of = checked_timestamp(protocol["evaluation_as_of"])
    if windows["test_end_at"] > evaluation_as_of:
        raise ValueError("test window has not completed")
    if type(protocol["seed"]) is not int:
        raise ValueError("invalid group allocation seed")
    excluded = protocol.get("excluded_test_identity_groups", [])
    if (not isinstance(excluded, list) or any(not isinstance(group, str) for group in excluded)
            or excluded != sorted(set(excluded)) or not set(excluded) <= graph.group_ids):
        raise ValueError("invalid previously exposed identity groups")
    if groups["test"] & set(excluded):
        raise ValueError("previously exposed identity appears in the new test")
    seen = set()
    for split, rows in sets.items():
        for row in rows:
            if type(row["label"]) is not int or row["label"] not in (0, 1):
                raise ValueError("invalid release-inactivity label")
        classes = Counter(r["label"] for r in rows)
        if min(classes.get(0, 0), classes.get(1, 0)) < 20:
            raise ValueError(f"{split} needs at least 20 rows per class")
        if len(groups[split]) < 20:
            raise ValueError(f"{split} needs at least 20 independent identity groups")
        if split != "train" and len(groups[split]) != len(rows):
            raise ValueError("evaluation must contain one row per connected identity group")
        for row in rows:
            c, h = checked_timestamp(row["cutoff_at"]), checked_timestamp(row["horizon_end_at"])
            key = row["package_id"], c
            if key in seen:
                raise ValueError("duplicate package-cutoff in prepared splits")
            seen.add(key)
            if row["target"] != TARGET or row["split"] != split:
                raise ValueError("unexpected target or split")
            if group_split(row[IDENTITY_GROUP_COLUMN], protocol["seed"]) != split:
                raise ValueError("row is outside its frozen identity-group allocation")
            if split == "train" and not (c < windows["validation_start_at"] and h < windows["validation_start_at"]):
                raise ValueError("training horizon overlaps validation")
            if split == "validation" and not (windows["validation_start_at"] <= c < windows["test_start_at"] and h < windows["test_start_at"]):
                raise ValueError("validation horizon overlaps test")
            if split == "test" and not windows["test_start_at"] <= c < windows["test_end_at"]:
                raise ValueError("test cutoff lies outside its window")
            if h != add_calendar_months(c, 12) or h > evaluation_as_of or checked_timestamp(row["label_available_at"]) > evaluation_as_of:
                raise ValueError("outcome horizon or label is not valid at the evaluation decision")


def fit_models(sets, output, *, seed=42, with_xgboost=False, train_weights=None):
    matrices = {s: raw_matrix(rows) for s, rows in sets.items()}
    train_y = np.array([r["label"] for r in sets["train"]])
    weights = (repository_weights(sets["train"], group_key=IDENTITY_GROUP_COLUMN)
               if train_weights is None else np.asarray(train_weights, dtype=float))
    if weights.shape != train_y.shape or not np.isfinite(weights).all() or np.any(weights <= 0):
        raise ValueError("invalid training sample weights")
    imputer = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
    imputed = imputer.fit_transform(log_transform(matrices["train"]))
    scaler = StandardScaler().fit(imputed)
    p = {"impute": imputer.statistics_.tolist(), "missing_indicator_columns": imputer.indicator_.features_.tolist(),
        "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist()}
    template = {"format": FORMAT, "target": TARGET, "feature_schema": features.SCHEMA_VERSION,
        "features": list(features.FEATURE_NAMES), "preprocessing": p,
        "calibration": {"status": "not_fitted", "slope": 1.0, "intercept": 0.0}, "threshold": 0.5,
        "purpose": "retrospective_analysis", "deployed": False}
    models = {}

    def register(name, estimator):
        artifact = copy.deepcopy(template)
        artifact["estimator"] = estimator
        models[name] = ReleaseInactivityModel(artifact, output)

    register("train_prevalence", {"kind": "constant", "probability": float(np.average(train_y, weights=weights))})
    register("recency_90d_rule", {"kind": "recency_rule", "threshold_days": 90})
    scaled = scaler.transform(imputed)
    recency_index = features.FEATURE_NAMES.index("days_since_latest_release")
    for name, columns in (("recency_only_logistic", [recency_index]), ("logistic_regression", list(range(scaled.shape[1])))):
        estimator = LogisticRegression(C=1.0, max_iter=3000, random_state=seed)
        estimator.fit(scaled[:, columns], train_y, sample_weight=weights)
        register(name, {"kind": "logistic", "columns": columns, "weights": estimator.coef_[0].tolist(),
            "intercept": float(estimator.intercept_[0]), "C": 1.0, "penalty": "l2"})
    tune = np.array([calibration_role(r[IDENTITY_GROUP_COLUMN], seed) == 0 for r in sets["validation"]])
    calibrate = ~tune
    validation_y = np.array([r["label"] for r in sets["validation"]])
    for name, mask in (("tuning", tune), ("calibration", calibrate)):
        if min(Counter(validation_y[mask]).get(v, 0) for v in (0, 1)) < 10:
            raise ValueError(f"validation {name} subset needs at least 10 rows per class")
    xgb_details = None
    if with_xgboost:
        import xgboost as xgb

        validation_values = imputer.transform(log_transform(matrices["validation"]))
        estimator = xgb.XGBClassifier(n_estimators=500, max_depth=3, learning_rate=0.05,
            min_child_weight=5, subsample=0.8, colsample_bytree=0.9, reg_lambda=5,
            tree_method="hist", objective="binary:logistic", eval_metric="logloss",
            early_stopping_rounds=30, n_jobs=8, random_state=seed)
        estimator.fit(imputed, train_y, sample_weight=weights,
            eval_set=[(validation_values[tune], validation_y[tune])], verbose=False)
        # Persist only the best iteration, so native frozen inference matches
        # the estimator's early-stopping prediction behavior.
        booster = estimator.get_booster()[:estimator.best_iteration + 1]
        path = output / "xgboost-booster.json"
        booster.save_model(path)
        register("xgboost", {"kind": "xgboost", "model_file": path.name, "model_sha256": drive.file_digest(path)})
        xgb_details = {"version": xgb.__version__, "best_iteration": int(estimator.best_iteration),
            "max_depth": 3, "learning_rate": 0.05, "maximum_trees": 500,
            "early_stopping_subset": "validation_tuning_only"}
        if not np.allclose(models["xgboost"].predict_matrix(matrices["validation"]), estimator.predict_proba(validation_values)[:, 1], atol=1e-6):
            raise ValueError("frozen XGBoost differs from fitted estimator")
    transformed_names = imputer.get_feature_names_out(features.FEATURE_NAMES).tolist()
    coefficients = [{"feature": name, "standardized_log_odds_coefficient": float(value),
        "odds_ratio_per_standard_deviation": float(np.exp(value)),
        "direction": "higher predicted inactivity" if value > 0 else "lower predicted inactivity"}
        for name, value in zip(transformed_names, models["logistic_regression"].artifact["estimator"]["weights"], strict=True)]
    validation_scores = {}
    for name, model in models.items():
        if model.artifact["estimator"]["kind"] in {"logistic", "xgboost"}:
            margin = model.margin(matrices["validation"])[calibrate].reshape(-1, 1)
            calibrator = LogisticRegression(C=1.0, max_iter=1000)
            calibrator.fit(margin, validation_y[calibrate])
            model.artifact["calibration"] = {"status": "fitted_on_validation_calibration_groups",
                "slope": float(calibrator.coef_[0, 0]), "intercept": float(calibrator.intercept_[0])}
        validation_scores[name] = scores(validation_y[tune], model.predict_matrix(matrices["validation"])[tune])
    slope = models["logistic_regression"].artifact["calibration"]["slope"]
    for row in coefficients:
        coefficient = row["standardized_log_odds_coefficient"] * slope
        row["calibrated_standardized_log_odds_coefficient"] = coefficient
        row["calibrated_odds_ratio_per_standard_deviation"] = float(np.exp(coefficient))
    winner = min(models, key=lambda name: (validation_scores[name]["log_loss"], name))
    chosen = models[winner]
    probabilities = chosen.predict_matrix(matrices["validation"])[tune]
    thresholds = np.linspace(0.05, 0.95, 91)
    threshold = max(thresholds, key=lambda t: (scores(validation_y[tune], probabilities, threshold=t)["f1"], -abs(t - 0.5)))
    chosen.artifact["threshold"] = float(threshold)
    return models, winner, matrices, validation_scores, tune, calibrate, coefficients, xgb_details


def run(args):
    source, output = args.data_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh model output directory")
    summary = base.json_file(source / "summary.json")
    if summary["target"] != TARGET or summary["feature_schema"] != features.SCHEMA_VERSION:
        raise ValueError("dataset target or feature schema differs")
    protocol = base.json_file(source / "protocol.json")
    if protocol.get("version") != PROTOCOL_VERSION:
        raise ValueError("rebuild the dataset with the connected-identity split protocol before training")
    required = {"train.parquet", "validation.parquet", "test.parquet", "protocol.json",
        IDENTITY_GROUPS_FILE, "source-manifest.json"}
    if not required <= summary["artifact_sha256"].keys():
        raise ValueError("prepared dataset is missing checked split or identity artifacts")
    for name, sha in summary["artifact_sha256"].items():
        if drive.file_digest(source / name) != sha:
            raise ValueError("prepared dataset artifact changed")
    archive_path = getattr(args, "source_archive", None)
    if archive_path is None and (source / "source-evidence.zip").is_file():
        archive_path = source / "source-evidence.zip"
    verify_source_manifest(base.json_file(source / "source-manifest.json"), archive_path)
    sets = {s: pl.read_parquet(source / f"{s}.parquet").to_dicts() for s in ("train", "validation", "test")}
    graph = IdentityGroups.from_manifest(base.json_file(source / IDENTITY_GROUPS_FILE))
    if summary.get("identity_grouping") != graph.summary():
        raise ValueError("prepared summary differs from the frozen identity graph")
    validate_splits(sets, protocol, graph)
    if args.seed != protocol["seed"]:
        raise ValueError("training seed differs from the frozen split protocol")
    for split, rows in sets.items():
        counts = {"rows": len(rows), "repo_groups": len({r["repo_group_id"] for r in rows}),
            "identity_groups": len({r[IDENTITY_GROUP_COLUMN] for r in rows}),
            "labels": {str(label): sum(r["label"] == label for r in rows) for label in (0, 1)}}
        if counts != summary["splits"][split]:
            raise ValueError("split counts differ from the prepared dataset summary")
    output.mkdir(parents=True)
    # The model list, feature list, split plan and selection criterion are
    # recorded before any fitting or test evaluation.
    plan = {"target": TARGET, "features": list(features.FEATURE_NAMES), "seed": args.seed,
        "models": ["train_prevalence", "recency_90d_rule", "recency_only_logistic", "logistic_regression"] + (["xgboost"] if args.with_xgboost else []),
        "selection": "minimum calibrated log loss on validation tuning groups",
        "calibration": "separate validation identity groups", "test_usage": "single final evaluation after selection freezes",
        "dataset_summary_sha256": drive.file_digest(source / "summary.json"), "protocol": protocol,
        "implementation_sha256": drive.file_digest(Path(__file__))}
    atomic_bytes(output / "experiment-plan.json", drive.canonical_json(plan))
    models, winner, matrices, validation_scores, tune, calibrate, coefficients, xgb_details = fit_models(
        sets, output, seed=args.seed, with_xgboost=args.with_xgboost)
    now = format_utc_timestamp(datetime.now(UTC))
    for name, model in models.items():
        model.artifact.update(model_name=name, fitted_at=now, selection_metric="validation_tuning_log_loss",
            dataset_summary_sha256=plan["dataset_summary_sha256"], protocol_sha256=drive.file_digest(source / "protocol.json"))
        atomic_bytes(output / f"{name}.json", drive.canonical_json(model.artifact))
    chosen = models[winner]
    atomic_bytes(output / "selected-model.json", drive.canonical_json(chosen.artifact))
    atomic_bytes(output / "selection-freeze.json", drive.canonical_json({"selected": winner, "frozen_at": now,
        "validation_tuning": validation_scores, "threshold": chosen.artifact["threshold"]}))
    # Interpretation uses validation tuning groups, never final-test data.
    validation_y = np.array([r["label"] for r in sets["validation"]])[tune]
    x = matrices["validation"][tune]
    base_loss = scores(validation_y, chosen.predict_matrix(x))["log_loss"]
    rng = np.random.default_rng(args.seed)
    importance = []
    for index, name in enumerate(features.FEATURE_NAMES):
        changes = []
        for _ in range(10):
            shuffled = x.copy()
            shuffled[:, index] = shuffled[rng.permutation(len(x)), index]
            changes.append(scores(validation_y, chosen.predict_matrix(shuffled))["log_loss"] - base_loss)
        importance.append({"feature": name, "validation_log_loss_increase": float(np.mean(changes)), "std": float(np.std(changes))})
    atomic_bytes(output / "feature-contributions.json", drive.canonical_json({
        "logistic_coefficients": coefficients, "selected_model": winner,
        "validation_permutation_importance": sorted(importance, key=lambda r: -r["validation_log_loss_increase"]),
        "interpretation": "Associations, not causal effects. Correlated features share predictive information."}))
    reports, predictions = {}, []
    for name, model in models.items():
        reports[name] = {}
        for split, rows in sets.items():
            values = model.predict_matrix(matrices[split])
            frozen = ReleaseInactivityModel.load(output / f"{name}.json").predict_matrix(matrices[split])
            if not np.allclose(values, frozen, atol=1e-9):
                raise ValueError("serialized model predictions differ")
            weights = repository_weights(rows, group_key=IDENTITY_GROUP_COLUMN) if split == "train" else None
            reports[name][split] = scores([r["label"] for r in rows], values, weights=weights)
            if split == "test":
                predictions.extend({"model": name, "package_id": r["package_id"], "repo_group_id": r["repo_group_id"],
                    IDENTITY_GROUP_COLUMN: r[IDENTITY_GROUP_COLUMN],
                    "cutoff_at": r["cutoff_at"], "label": r["label"], "probability": float(p)} for r, p in zip(rows, values, strict=True))
    test_y = np.array([r["label"] for r in sets["test"]])
    test_p = chosen.predict_matrix(matrices["test"])
    selected_threshold_metrics = scores(test_y, test_p, threshold=chosen.artifact["threshold"])
    bootstrap = []
    for _ in range(300):
        indices = rng.integers(0, len(test_y), len(test_y))
        if len(np.unique(test_y[indices])) == 2:
            bootstrap.append(scores(test_y[indices], test_p[indices]))
    intervals = {name: [float(np.quantile([r[name] for r in bootstrap], q)) for q in (0.025, 0.975)]
        for name in ("average_precision", "roc_auc", "brier_score")}
    sample = {name: sets["test"][0][name] for name in features.FEATURE_NAMES}
    atomic_bytes(output / "sample-features.json", drive.canonical_json(sample))
    atomic_bytes(output / "sample-prediction.json", drive.canonical_json(chosen.predict(sample)))
    atomic_bytes(output / "test-predictions.jsonl", drive.jsonl(predictions))
    result = {"status": "trained", "target": TARGET, "selected_model": winner,
        "identity_grouping": graph.summary(),
        "dataset_splits": summary["splits"], "validation_tuning_rows": int(tune.sum()), "validation_calibration_rows": int(calibrate.sum()),
        "validation_selection_metrics": validation_scores, "metrics_at_threshold_0_5": reports,
        "selected_threshold_test_metrics": selected_threshold_metrics, "selected_test_bootstrap_95_intervals": intervals,
        "xgboost": xgb_details, "purpose": "retrospective_analysis", "prospective_accuracy_claim_supported": False,
        "deployed": False, "fitted_at": now}
    atomic_bytes(output / "metrics.json", drive.canonical_json(result))
    lines = ["# Release-inactivity model results", "", f"Selected using validation: **{winner}**.", "",
        "Target: no new PyPI version in the following 12 months, among packages with a release in the preceding year.",
        "Connected-identity-disjoint chronological evaluation; training and validation outcome horizons are purged before the next period. Evaluation uses one latest eligible case per identity group.", "",
        "| Model | Test AP | Test ROC AUC | Test Brier | Test log loss |", "| --- | ---: | ---: | ---: | ---: |"]
    for name, values in reports.items():
        s = values["test"]
        lines.append(f"| {name} | {s['average_precision']:.3f} | {s['roc_auc']:.3f} | {s['brier_score']:.3f} | {s['log_loss']:.3f} |")
    lines += ["", "All model choices, early stopping, calibration and threshold choices use training or validation data. Test results did not select the winner.",
        "This is retrospective performance on the source-checked subset of collected packages. It is not measured cessation accuracy or a claim of population-wide calibrated risk.",
        "See metrics.json for counts, uncertainty intervals and thresholds; feature-contributions.json for fitted associations and validation permutation importance. The feature guide explains definitions and limitations.", ""]
    atomic_bytes(output / "REPORT.md", "\n".join(lines).encode())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--with-xgboost", action="store_true")
    parser.add_argument("--source-archive", type=Path, help="Verify portable retained sources instead of coordinator-local source paths")
    args = parser.parse_args()
    result = run(args)
    print(json.dumps({"status": result["status"], "selected_model": result["selected_model"], "output_dir": str(args.output_dir.resolve()),
        "test": result["metrics_at_threshold_0_5"][result["selected_model"]]["test"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
