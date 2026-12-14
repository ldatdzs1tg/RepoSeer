"""Explain frozen release-inactivity models with validation perturbations and ablations."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import rankdata
from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.prepare_release_inactivity import LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION
from scripts.train_release_inactivity import calibration_role, repository_weights
from sklearn.linear_model import LogisticRegression
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import format_utc_timestamp
from reposeer.features.release_inactivity import FEATURE_NAMES
from reposeer.modeling.identity_groups import (
    IDENTITY_GROUP_COLUMN,
    IDENTITY_GROUPS_FILE,
    IdentityGroups,
    assert_identity_disjoint,
)
from reposeer.modeling.release_inactivity import ReleaseInactivityModel, raw_matrix, sigmoid

DEPENDENTS = {
    "release_count_3m": {"recent_release_share_3m"},
    "release_count_12m": {"recent_release_share_3m", "release_growth_log_ratio"},
    "release_count_previous_12m": {"release_growth_log_ratio"},
    "days_since_latest_release": {"recency_to_median_gap_ratio"},
    "median_release_gap_days_24m": {"recency_to_median_gap_ratio"},
}
FAMILIES = {
    "release_counts_and_trend": ["releases_total", "release_count_3m", "release_count_6m", "release_count_12m", "release_count_previous_12m", "active_release_months_12m", "recent_release_share_3m", "release_growth_log_ratio"],
    "recency_and_cadence": ["days_since_latest_release", "median_release_gap_days_24m", "release_gap_cv_24m", "recency_to_median_gap_ratio"],
    "package_age": ["package_age_days"],
    "prerelease_fraction": ["prerelease_fraction_12m"],
}
PRETTY = {
    "package_age_days": "Package age", "releases_total": "Lifetime versions",
    "days_since_latest_release": "Days since latest release", "release_count_3m": "Releases: last 3 months",
    "release_count_6m": "Releases: last 6 months", "release_count_12m": "Releases: last 12 months",
    "release_count_previous_12m": "Releases: previous year", "active_release_months_12m": "Months with releases",
    "recent_release_share_3m": "Recent release share", "release_growth_log_ratio": "Release growth ratio",
    "median_release_gap_days_24m": "Median release gap", "release_gap_cv_24m": "Release-gap irregularity",
    "recency_to_median_gap_ratio": "Recency / typical gap", "prerelease_fraction_12m": "Prerelease fraction",
}


def losses(y, probabilities):
    p = np.clip(np.asarray(probabilities, dtype=float), np.finfo(float).eps, 1 - np.finfo(float).eps)
    y = np.asarray(y)
    return -(y * np.log(p) + (1 - y) * np.log1p(-p))


def delta_summary(case_deltas, bootstrap_indices):
    values = np.asarray(case_deltas)
    means = values[bootstrap_indices].mean(axis=1)
    return {"mean_log_loss_increase": float(values.mean()),
        "conditional_bootstrap_95_interval": [float(np.quantile(means, q)) for q in (0.025, 0.975)]}


def permutation_effect(model, x, y, columns, permutations, bootstrap_indices):
    baseline = losses(y, model.predict_matrix(x))
    batches = []
    for order in permutations:
        changed = x.copy()
        changed[:, columns] = x[order][:, columns]
        batches.append(changed)
    probabilities = model.predict_matrix(np.vstack(batches)).reshape(len(permutations), len(x))
    deltas = losses(y[None, :], probabilities) - baseline[None, :]
    result = delta_summary(deltas.mean(axis=0), bootstrap_indices)
    result["shuffle_std"] = float(deltas.mean(axis=1).std())
    result["shuffle_95_range"] = [float(np.quantile(deltas.mean(axis=1), q)) for q in (0.025, 0.975)]
    return result


def removal_closure(names):
    removed = set(names)
    while additions := set().union(*(DEPENDENTS.get(n, set()) for n in removed)) - removed:
        removed.update(additions)
    return removed


def design_columns(preprocessing, removed, *, remove_all_indicators=False):
    raw = {FEATURE_NAMES.index(name) for name in removed}
    keep = [i for i in range(len(FEATURE_NAMES)) if i not in raw]
    keep += [len(FEATURE_NAMES) + j for j, original in enumerate(preprocessing["missing_indicator_columns"])
        if not remove_all_indicators and original not in raw]
    if not keep:
        raise ValueError("ablation removed every model input")
    return keep


def fit_ablation(train_x, train_y, weights, validation_x, validation_y, tune, preprocessing, removed, *, remove_all_indicators=False):
    columns = design_columns(preprocessing, removed, remove_all_indicators=remove_all_indicators)
    estimator = LogisticRegression(C=1.0, max_iter=3000, random_state=42)
    estimator.fit(train_x[:, columns], train_y, sample_weight=weights)
    margin = estimator.decision_function(validation_x[:, columns])
    calibrator = LogisticRegression(C=1.0, max_iter=1000)
    calibrator.fit(margin[~tune].reshape(-1, 1), validation_y[~tune])
    probabilities = sigmoid(calibrator.coef_[0, 0] * margin + calibrator.intercept_[0])
    return probabilities[tune], {"removed_features": sorted(removed), "retained_design_columns": len(columns),
        "all_missingness_indicators_removed": remove_all_indicators}


def run(args):
    data, models, output = args.data_dir.resolve(), args.model_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh analysis directory")
    dataset_summary = base.json_file(data / "summary.json")
    for name in ("train.parquet", "validation.parquet", "protocol.json"):
        if drive.file_digest(data / name) != dataset_summary["artifact_sha256"][name]:
            raise ValueError("prepared dataset changed")
    protected = {str(p): drive.file_digest(p) for p in models.rglob("*") if p.is_file()}
    protocol = base.json_file(data / "protocol.json")
    seed = protocol["seed"]
    train_rows = pl.read_parquet(data / "train.parquet").to_dicts()
    validation_rows = pl.read_parquet(data / "validation.parquet").to_dicts()
    if protocol["version"] == PROTOCOL_VERSION:
        if drive.file_digest(data / IDENTITY_GROUPS_FILE) != dataset_summary["artifact_sha256"][IDENTITY_GROUPS_FILE]:
            raise ValueError("prepared identity graph changed")
        graph = IdentityGroups.from_manifest(base.json_file(data / IDENTITY_GROUPS_FILE))
        if protocol["identity_grouping"] != graph.summary():
            raise ValueError("split protocol differs from the identity graph")
        assert_identity_disjoint({"train": train_rows, "validation": validation_rows}, graph)
        group_key, group_unit = IDENTITY_GROUP_COLUMN, "identity group"
    elif protocol["version"] == LEGACY_PROTOCOL_VERSION:
        # Reproduce the original, explicitly legacy experiment without loading
        # or re-evaluating its already exposed final test set.
        group_key, group_unit = "repo_group_id", "repository"
    else:
        raise ValueError("unsupported release-inactivity split protocol")
    if len({r[group_key] for r in validation_rows}) != len(validation_rows):
        raise ValueError(f"validation bootstrap requires one case per {group_unit}")
    train_raw, validation_raw = raw_matrix(train_rows), raw_matrix(validation_rows)
    train_y = np.array([r["label"] for r in train_rows])
    validation_y = np.array([r["label"] for r in validation_rows])
    tune = np.array([calibration_role(r[group_key], seed) == 0 for r in validation_rows])
    x, y = validation_raw[tune], validation_y[tune]
    model = ReleaseInactivityModel.load(models / "selected-model.json")
    if model.artifact["model_name"] != "logistic_regression":
        raise ValueError("this analysis expects the selected full-feature logistic model")
    fitted = {"logistic_regression": model}
    if (models / "xgboost.json").is_file():
        fitted["xgboost"] = ReleaseInactivityModel.load(models / "xgboost.json")
    p = model.artifact["preprocessing"]
    train_design = (model.transformed(train_raw) - np.asarray(p["mean"])) / np.asarray(p["scale"])
    validation_design = (model.transformed(validation_raw) - np.asarray(p["mean"])) / np.asarray(p["scale"])
    weights = repository_weights(train_rows, group_key=group_key)
    full_refit, _ = fit_ablation(train_design, train_y, weights, validation_design, validation_y, tune, p, set())
    original = model.predict_matrix(x)
    refit_error = float(np.max(np.abs(full_refit - original)))
    if refit_error > 1e-8:
        raise ValueError("full-feature refit does not reproduce frozen model")
    baseline_cases = losses(y, original)
    rng = np.random.default_rng(args.seed)
    permutations = [rng.permutation(len(x)) for _ in range(args.permutations)]
    bootstrap = rng.integers(0, len(x), (args.bootstrap, len(x)))
    rows = []
    coefficients = np.asarray(model.artifact["estimator"]["weights"]) * model.artifact["calibration"]["slope"]
    design_values = validation_design[tune]
    for index, name in enumerate(FEATURE_NAMES):
        print(f"Analyzing {index + 1}/{len(FEATURE_NAMES)}: {name}", flush=True)
        row = {"feature": name, "calibrated_standardized_coefficient": float(coefficients[index]),
            "odds_ratio_per_standard_deviation": float(np.exp(coefficients[index])),
            "mean_absolute_logit_contribution_validation": float(np.abs(coefficients[index] * design_values[:, index]).mean()),
            "train_missing_percent": float(100 * np.isnan(train_raw[:, index]).mean()),
            "validation_missing_percent": float(100 * np.isnan(x[:, index]).mean()),
            "train_distinct_observed_values": int(len(np.unique(train_raw[~np.isnan(train_raw[:, index]), index]))),
            "permutation": {key: permutation_effect(value, x, y, [index], permutations, bootstrap) for key, value in fitted.items()}}
        refit, details = fit_ablation(train_design, train_y, weights, validation_design, validation_y, tune, p, {name})
        row["drop_column_refit"] = delta_summary(losses(y, refit) - baseline_cases, bootstrap) | details
        removed = removal_closure({name})
        if removed == {name}:
            row["drop_with_dependents_refit"] = row["drop_column_refit"]
        else:
            refit, details = fit_ablation(train_design, train_y, weights, validation_design, validation_y, tune, p, removed)
            row["drop_with_dependents_refit"] = delta_summary(losses(y, refit) - baseline_cases, bootstrap) | details
        rows.append(row)
    families = []
    for name, names in FAMILIES.items():
        row = {"family": name, "features": names,
            "permutation": {key: permutation_effect(value, x, y, [FEATURE_NAMES.index(n) for n in names], permutations, bootstrap) for key, value in fitted.items()}}
        refit, details = fit_ablation(train_design, train_y, weights, validation_design, validation_y, tune, p, set(names))
        row["drop_family_refit"] = delta_summary(losses(y, refit) - baseline_cases, bootstrap) | details
        families.append(row)
    refit, details = fit_ablation(train_design, train_y, weights, validation_design, validation_y, tune, p, set(), remove_all_indicators=True)
    missingness = delta_summary(losses(y, refit) - baseline_cases, bootstrap) | details
    rank_matrix = np.column_stack([rankdata(model.transformed(train_raw)[:, i]) for i in range(len(FEATURE_NAMES))])
    corr = np.corrcoef(rank_matrix, rowvar=False)
    correlations = [{"first": a, "second": b, "spearman": float(corr[i, j])}
        for i, a in enumerate(FEATURE_NAMES) for j, b in enumerate(FEATURE_NAMES) if j > i and np.isfinite(corr[i, j]) and abs(corr[i, j]) >= 0.75]
    observed = ~np.isnan(train_raw[:, FEATURE_NAMES.index("release_count_previous_12m")])
    observed &= ~np.isnan(train_raw[:, FEATURE_NAMES.index("release_growth_log_ratio")])
    residual = train_raw[observed, FEATURE_NAMES.index("release_growth_log_ratio")] - (
        np.log1p(train_raw[observed, FEATURE_NAMES.index("release_count_12m")]) - np.log1p(train_raw[observed, FEATURE_NAMES.index("release_count_previous_12m")]))
    result = {"purpose": "exploratory_post_training_feature_analysis", "target": model.artifact["target"],
        "selected_model": model.artifact["model_name"], "generated_at": format_utc_timestamp(datetime.now(UTC)),
        "train_rows": len(train_rows), "training_repo_groups": len({r["repo_group_id"] for r in train_rows}),
        "training_groups": len({r[group_key] for r in train_rows}), "group_unit": group_unit,
        "evaluation_validation_repositories": int(tune.sum()), "calibration_validation_repositories": int((~tune).sum()),
        "baseline_validation_log_loss": float(baseline_cases.mean()), "permutation_repeats": args.permutations,
        "conditional_bootstrap_repeats": args.bootstrap, "full_refit_max_prediction_error": refit_error,
        "test_data_loaded_or_evaluated": False, "models_changed": False,
        "features": rows, "families": families, "missingness_indicators_ablation": missingness,
        "strong_training_correlations": sorted(correlations, key=lambda r: -abs(r["spearman"])),
        "growth_identity": {"verified_rows": int(observed.sum()), "max_absolute_error": float(np.max(np.abs(residual)))},
        "interval_interpretation": f"Conditional {group_unit} bootstrap on {int(tune.sum())} validation tuning cases; excludes model-training uncertainty and is exploratory because these cases also selected the original model.",
        "importance_values_are_percentages": False}
    for path, sha in protected.items():
        if drive.file_digest(Path(path)) != sha:
            raise ValueError("original model artifact changed during analysis")
    output.mkdir(parents=True)
    atomic_bytes(output / "analysis.json", drive.canonical_json(result))
    manifest = {str(data / name): drive.file_digest(data / name) for name in ("train.parquet", "validation.parquet", "protocol.json", "summary.json")}
    if group_key == IDENTITY_GROUP_COLUMN:
        manifest[str(data / IDENTITY_GROUPS_FILE)] = drive.file_digest(data / IDENTITY_GROUPS_FILE)
    manifest.update(protected)
    manifest[str(Path(__file__).resolve())] = drive.file_digest(Path(__file__))
    atomic_bytes(output / "input-manifest.json", drive.canonical_json(manifest))
    write_report(result, output)
    if args.plots:
        make_plots(result, corr, output)
    return result


def write_report(result, output):
    group_unit = result.get("group_unit", "repository")
    lines = ["# Feature importance after training", "", f"The frozen logistic model predicts no new PyPI version in the next 12 months. This analysis uses {result['evaluation_validation_repositories']} validation tuning {group_unit} cases; the original final test and model selection are unchanged.", "",
        "Positive loss increase means performance worsened when information was disturbed or removed. These numbers are not percentages and cannot be summed as independent shares.", "",
        "| Feature | Fitted coefficient | Frozen LR shuffle loss increase | Drop and refit | Remove dependents and refit | XGBoost shuffle |", "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in sorted(result["features"], key=lambda r: -r["permutation"]["logistic_regression"]["mean_log_loss_increase"]):
        xgb = row["permutation"].get("xgboost", {}).get("mean_log_loss_increase", 0)
        lines.append(f"| `{row['feature']}` | {row['calibrated_standardized_coefficient']:+.3f} | {row['permutation']['logistic_regression']['mean_log_loss_increase']:+.4f} | {row['drop_column_refit']['mean_log_loss_increase']:+.4f} | {row['drop_with_dependents_refit']['mean_log_loss_increase']:+.4f} | {xgb:+.4f} |")
    lines += ["", "## Methods and limits", "",
        "Coefficients describe the fitted standardized transformed inputs, including probability calibration. Signs are conditional associations and do not establish causal effects.",
        "Frozen-model shuffling measures current reliance. Drop-and-refit measures incremental information after the model can redistribute weights to substitutes; missingness indicators for a removed input are removed too. Dependency-aware removal additionally removes ratios derived from the removed input.",
        f"Every ablation fits only on the original training rows with the original {group_unit} weights, then calibrates on the original {result['calibration_validation_repositories']} separate validation calibration groups. It does not fit on the {result['evaluation_validation_repositories']} validation evaluation cases.",
        "Growth is algebraically redundant with the two annual log counts. Correlated features and deterministic derivatives can produce unrealistic combinations when shuffled individually. Consult family results and dependency-aware ablations before recommending removal.",
        f"Bootstrap intervals in analysis.json resample validation {group_unit} cases and condition on fitted models. They exclude training-set uncertainty and are exploratory because validation tuning cases originally selected the model. Shuffle spread is a separate quantity, not a population confidence interval.",
        "A negative removal effect means this refit improved this validation sample; it is not proof that deleting the feature will improve future test performance. No production feature was removed and no original model was retrained or replaced.", "",
        "Method references: [permutation importance](https://scikit-learn.org/stable/modules/permutation_importance.html), [correlated-feature limitations](https://scikit-learn.org/stable/auto_examples/inspection/plot_permutation_importance_multicollinear.html).", ""]
    atomic_bytes(output / "REPORT.md", "\n".join(lines).encode())


def make_plots(result, correlation, output):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = sorted(result["features"], key=lambda r: -r["permutation"]["logistic_regression"]["mean_log_loss_increase"])
    fig, axes = plt.subplots(1, 2, figsize=(15, 9), sharey=True)
    for ax, method, label in ((axes[0], "permutation", "Frozen model: shuffled input"), (axes[1], "drop_with_dependents_refit", "Removed input + derived ratios; retrained")):
        items = [r[method]["logistic_regression"] if method == "permutation" else r[method] for r in rows]
        means = np.array([r["mean_log_loss_increase"] for r in items])
        low = np.array([r["conditional_bootstrap_95_interval"][0] for r in items])
        high = np.array([r["conditional_bootstrap_95_interval"][1] for r in items])
        ax.barh(range(len(rows)), means, color=["#207b9e" if value > 0 else "#9aabaf" for value in means], alpha=0.9)
        ax.errorbar(means, range(len(rows)), xerr=np.vstack((np.maximum(0, means - low), np.maximum(0, high - means))), fmt="none", ecolor="#293c48", capsize=3, linewidth=1)
        ax.axvline(0, color="#536471", linewidth=0.8)
        ax.set_title(label, fontsize=11, pad=14)
        ax.set_xlabel("Increase in validation log loss (higher = more useful)", fontsize=9)
        ax.grid(axis="x", alpha=0.15)
        ax.spines[["top", "right"]].set_visible(False)
    axes[0].set_yticks(range(len(rows)), [PRETTY[r["feature"]] for r in rows], fontsize=10)
    axes[0].invert_yaxis()
    fig.suptitle("Feature reliance and incremental information", fontsize=18, fontweight="bold", y=0.98)
    fig.text(0.5, 0.935, f"Frozen logistic model · {result['evaluation_validation_repositories']} validation repositories · conditional 95% bootstrap intervals", ha="center", fontsize=10)
    fig.text(0.5, 0.015, "Exploratory analysis; correlated features share information. Original test results and deployed feature set are unchanged.", ha="center", fontsize=9)
    fig.tight_layout(rect=(0.01, 0.04, 0.995, 0.90))
    fig.savefig(output / "feature-importance.png", dpi=160)
    fig.savefig(output / "feature-importance.svg")
    plt.close(fig)
    fig, ax = plt.subplots(figsize=(13, 11))
    image = ax.imshow(correlation, cmap="RdBu_r", vmin=-1, vmax=1)
    labels = [PRETTY[n] for n in FEATURE_NAMES]
    ax.set_xticks(range(len(labels)), labels, rotation=60, ha="right", fontsize=9)
    ax.set_yticks(range(len(labels)), labels, fontsize=9)
    fig.colorbar(image, ax=ax, shrink=0.75, label="Spearman correlation")
    ax.set_title("Training feature overlap\nTraining-imputed transformed inputs; pairwise correlation does not capture every algebraic dependency", fontsize=13, pad=18)
    fig.tight_layout()
    fig.savefig(output / "feature-correlation.png", dpi=160)
    fig.savefig(output / "feature-correlation.svg")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--permutations", type=int, default=200)
    parser.add_argument("--bootstrap", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20261115)
    parser.add_argument("--plots", action="store_true")
    args = parser.parse_args()
    if args.permutations < 2 or args.bootstrap < 2:
        parser.error("at least two permutation and bootstrap repeats are required")
    result = run(args)
    print(json.dumps({"output_dir": str(args.output_dir.resolve()), "baseline_validation_log_loss": result["baseline_validation_log_loss"],
        "features": len(result["features"]), "models_changed": result["models_changed"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
