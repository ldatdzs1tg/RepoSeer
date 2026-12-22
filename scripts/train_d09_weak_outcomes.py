"""Train retrospective weak publishing models and check transfer to reviewed cessation."""

import argparse
import hashlib
import json
from io import BytesIO
from pathlib import Path

import numpy as np
import polars as pl
import sklearn
import xgboost
from scripts.audit_model_a_splits import materialize_splits
from scripts.build_d09_weak_outcomes import POLICY, TARGET
from scripts.build_identity_groups import prepared_identity_groups
from scripts.prepare_d09_activity_signals import RAW_FEATURES, SCHEMA, read_checked
from scripts.run_d09_drive import file_digest
from scripts.train_release_inactivity import repository_weights, scores
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier

from reposeer.collection.persistence import write_json_atomic
from reposeer.features.release_inactivity import FEATURE_NAMES
from reposeer.modeling.release_inactivity_broad import BroadIdentityGroups

KEY = ["package_id", "cutoff_at", "repo_group_id"]
PAIR = KEY[:2]
COVERAGE = "archive_observed_hours_12m"
ACTIVITY = tuple(name for name in RAW_FEATURES if name.endswith("_12m") and name != COVERAGE)
CORE_RELEASE = FEATURE_NAMES[:6]
PROXY_TEST_START = "2023-01-01T00:00:00.000Z"
VARIANTS = {
    "model_a_release": (CORE_RELEASE, False),
    "release_cadence": (FEATURE_NAMES, False),
    "matched_release": (CORE_RELEASE, True),
    "matched_release_coverage": ((*CORE_RELEASE, COVERAGE), True),
    "model_b_github_prototype": ((*CORE_RELEASE, COVERAGE, *ACTIVITY), True),
}
ALGORITHMS = ("logistic", "xgboost")


def checked_summary(path, hashes):
    return json.loads(read_checked(path, file_digest(path), hashes))


def load_weak(root, hashes):
    summary = checked_summary(root / "summary.json", hashes)
    if summary["policy"] != POLICY or summary["predictor_columns"] != list(FEATURE_NAMES):
        raise ValueError("unexpected weak-label policy or predictor schema")
    artifacts = summary["sha256"]
    frame = pl.read_parquet(
        BytesIO(
            read_checked(root / "weak-labels.parquet", artifacts["weak-labels.parquet"], hashes)
        )
    )
    evidence = pl.read_parquet(
        BytesIO(
            read_checked(
                root / "outcome-evidence.parquet", artifacts["outcome-evidence.parquet"], hashes
            )
        )
    )
    graph = BroadIdentityGroups.from_manifest(
        json.loads(
            read_checked(root / "identity-groups.json", artifacts["identity-groups.json"], hashes)
        )
    )
    rows = frame.join(
        evidence.select(*PAIR, "label_available_at"), on=PAIR, how="inner", validate="1:1"
    )
    if (
        rows.height != frame.height
        or frame.height != evidence.height
        or rows.height != summary["counts"]["snapshots"]
    ):
        raise ValueError("weak labels and source evidence differ")
    if rows.filter(
        (pl.col("target") != TARGET)
        | pl.col("strict_training_eligible")
        | ~pl.col("weak_label").is_in([0, 1])
        | pl.col("label_available_at").is_null()
        | (pl.col("label_available_at") < pl.col("horizon_end_at"))
    ).height:
        raise ValueError("invalid proxy target, label or availability")
    if any(
        graph.group_for(package) != group
        for package, group in rows.select("package_id", "identity_group_id").unique().iter_rows()
    ):
        raise ValueError("weak-label identity groups differ from the frozen graph")
    return rows, graph


def load_gold(root, hashes):
    summary = checked_summary(root / "summary.json", hashes)
    read_checked(root / "source-manifest.json", summary["source_manifest_sha256"], hashes)
    read_checked(root / "reviews.jsonl", summary["reviews_sha256"], hashes)
    artifacts = summary["artifact_hashes"]

    def checked_artifact(path):
        return read_checked(path, artifacts[str(path.resolve())], hashes)

    # Evaluation uses the frozen reviewed exports, which are portable without
    # reopening each original capture listed in their upstream source manifest.
    universe = json.loads(checked_artifact(root / "reviewed" / "eligibility.json"))
    strict = checked_artifact(root / "reviewed" / "strict_e0_rows.parquet")
    rows = pl.read_parquet(BytesIO(strict)).to_dicts()
    graph_path = root / "identity-groups.json"
    checked_artifact(graph_path)
    graph = prepared_identity_groups(root, summary, universe, hashes)
    audit = checked_summary(root / "split-audit.json", hashes)
    sets, rebuilt = materialize_splits(
        universe,
        rows,
        purpose=audit["purpose"],
        identity_groups=graph,
        **audit["decision_times_utc"],
    )
    if audit != rebuilt:
        raise ValueError("verified outcomes differ from the frozen split audit")
    return pl.DataFrame(sets["test"]), audit["decision_times_utc"]


def load_activity(root, hashes):
    summary = checked_summary(root / "summary.json", hashes)
    if summary["schema"] != SCHEMA:
        raise ValueError("unsupported archive activity source")
    checksums = summary["artifact_sha256"]
    read_checked(root / "source-manifest.json", checksums["source-manifest.json"], hashes)
    path = root / "mapped-activity.parquet"
    return (
        pl.read_parquet(BytesIO(read_checked(path, checksums[path.name], hashes)))
        .rename({"activity_repo_group_id": "repo_group_id"})
        .filter(
            (pl.col("activity_mapping_available_at") <= pl.col("cutoff_at"))
            & (pl.col(COVERAGE) > 0)
            & pl.all_horizontal(pl.col(*ACTIVITY).is_not_null())
        )
        .select(*KEY, COVERAGE, *ACTIVITY)
    )


def assert_disjoint(train, test):
    if set(train["identity_group_id"]) & set(test["identity_group_id"]):
        raise ValueError("fitting and evaluation identities overlap")
    if train["horizon_end_at"].max() >= test["cutoff_at"].min():
        raise ValueError("fitting and evaluation outcome windows overlap")


def fit(frame, columns, algorithm, seed):
    x = frame.select(columns).to_numpy().astype(float)
    y = frame["weak_label"].to_numpy()
    if set(y) != {0, 1}:
        raise ValueError("training requires both weak-label classes")
    weights = repository_weights(
        frame.select("identity_group_id").to_dicts(), group_key="identity_group_id"
    )
    if algorithm == "xgboost":
        estimator = XGBClassifier(
            n_estimators=240,
            max_depth=3,
            learning_rate=0.05,
            min_child_weight=5,
            subsample=0.8,
            colsample_bytree=0.9,
            reg_lambda=5,
            tree_method="hist",
            eval_metric="logloss",
            n_jobs=4,
            random_state=seed,
        ).fit(x, y, sample_weight=weights)
        return estimator, {"kind": algorithm}
    imputer = SimpleImputer(strategy="median", keep_empty_features=True).fit(x)
    filled = imputer.transform(x)
    scaler = StandardScaler().fit(filled, sample_weight=weights)
    estimator = LogisticRegression(max_iter=1000, random_state=seed).fit(
        scaler.transform(filled),
        y,
        sample_weight=weights,
    )
    return estimator, {
        "kind": algorithm,
        "impute": imputer.statistics_.tolist(),
        "mean": scaler.mean_.tolist(),
        "scale": scaler.scale_.tolist(),
        "coefficient": estimator.coef_[0].tolist(),
        "intercept": float(estimator.intercept_[0]),
    }


def predict(model, frame, columns):
    estimator, meta = model
    x = frame.select(columns).to_numpy().astype(float)
    if meta["kind"] == "logistic":
        x = (np.where(np.isnan(x), meta["impute"], x) - meta["mean"]) / meta["scale"]
    return estimator.predict_proba(x)[:, 1]


def train_variants(train, matched, seed):
    models = {}
    for name, (columns, requires_activity) in VARIANTS.items():
        data = matched if requires_activity else train
        for algorithm in ALGORITHMS:
            models[f"{name}_{algorithm}"] = (fit(data, columns, algorithm, seed), columns, data)
    return models


def evaluate(root, name, train, test, activity, label, seed):
    assert_disjoint(train, test)
    mapped_train = train.join(activity, on=KEY, how="inner", validate="1:1")
    mapped_test = test.join(activity, on=KEY, how="inner", validate="1:1")
    trained = train_variants(train, mapped_train, seed)
    reports, predictions = {}, []
    for cohort, data in (("all", test), ("matched_activity", mapped_test)):
        y = data[label].to_numpy()
        reports[cohort] = {"labels": {str(k): int(sum(y == k)) for k in (0, 1)}}
        if set(y) != {0, 1}:
            continue
        recency = data["days_since_latest_release"].to_numpy()
        reports[cohort]["release_recency_rank"] = {
            "average_precision": float(average_precision_score(y, recency))
        }
        for model_name, (model, columns, _) in trained.items():
            if cohort == "all" and model_name.startswith(("matched_", "model_b_")):
                continue
            if not set(columns).issubset(data.columns):
                continue
            p = predict(model, data, columns)
            reports[cohort][model_name] = scores(y, p)
            predictions.append(
                data.select(*KEY, "identity_group_id", pl.col(label).alias("label")).with_columns(
                    pl.lit(cohort).alias("cohort"),
                    pl.lit(model_name).alias("model"),
                    pl.Series("proxy_score", p, dtype=pl.Float64),
                )
            )
    prediction_file = root / f"{name}-predictions.parquet"
    pl.concat(predictions).write_parquet(prediction_file)
    return {
        "fit_rows": train.height,
        "fit_rows_with_activity": mapped_train.height,
        "max_fit_outcome_end_at": train["horizon_end_at"].max(),
        "results": reports,
        "predictions": prediction_file.name,
        "predictions_sha256": file_digest(prediction_file),
    }


def save_final(root, rows, activity, seed):
    mapped = rows.join(activity, on=KEY, how="inner", validate="1:1")
    artifacts = {}
    for name, (model, columns, data) in train_variants(rows, mapped, seed).items():
        estimator, meta = model
        if meta["kind"] == "xgboost":
            path = root / f"{name}.ubj"
            estimator.save_model(path)
            reloaded = XGBClassifier()
            reloaded.load_model(path)
            sample = data.head(32)
            np.testing.assert_allclose(
                predict(model, sample, columns), predict((reloaded, meta), sample, columns)
            )
            meta.update(model_file=path.name, model_sha256=file_digest(path))
        path = root / f"{name}.json"
        write_json_atomic(
            path,
            {
                "format": "reposeer.weak-publishing-model.v1",
                "target": TARGET,
                "release_eligible": False,
                "predictor_columns": list(columns),
                **meta,
            },
        )
        artifacts[name] = {
            "manifest": path.name,
            "sha256": file_digest(path),
            "fit_rows": data.height,
            "packages": data["package_id"].n_unique(),
        }
    return artifacts


def run(args):
    if args.output.exists():
        raise ValueError("choose a fresh experiment output directory")
    hashes = {}
    print("Checking frozen weak labels, observed activity and reviewed evaluation rows", flush=True)
    rows, graph = load_weak(args.weak, hashes)
    activity = load_activity(args.activity, hashes)
    gold, times = load_gold(args.reference, hashes)
    reference_groups = {graph.group_for(package) for package in gold["package_id"]}
    graph_gold = gold.with_columns(
        pl.Series(
            "identity_group_id",
            [graph.group_for(package) for package in gold["package_id"]],
        )
    )
    if None in reference_groups or set(rows["identity_group_id"]) & reference_groups:
        raise ValueError("weak labels share an identity with the reviewed evaluation set")
    eligible = rows.filter(pl.col("label_available_at") <= times["fold_fit_at"])
    groups = sorted(set(eligible["identity_group_id"]))
    reserved = [
        group
        for group in groups
        if hashlib.sha256(f"weak-evaluation:{args.seed}:{group}".encode()).digest()[0] < 51
    ]
    held = pl.col("identity_group_id").is_in(reserved)
    proxy_train = eligible.filter(~held & (pl.col("horizon_end_at") < PROXY_TEST_START))
    proxy_test = eligible.filter(held & (pl.col("cutoff_at") >= PROXY_TEST_START))
    gold_train = eligible.filter(pl.col("horizon_end_at") < times["test_start_at"])

    args.output.mkdir(parents=True)
    print(
        f"Fitting retrospective evaluations: {proxy_train.height:,} and {gold_train.height:,} weak labels",
        flush=True,
    )
    evaluations = {
        "chronological_weak_holdout": evaluate(
            args.output, "weak-holdout", proxy_train, proxy_test, activity, "weak_label", args.seed
        ),
        "reviewed_cessation_transfer": evaluate(
            args.output, "reviewed-transfer", gold_train, graph_gold, activity, "label", args.seed
        ),
    }
    print(
        f"Refitting research artifacts with {eligible.height:,} available weak labels", flush=True
    )
    artifacts = save_final(args.output, eligible, activity, args.seed)
    report = {
        "target": TARGET,
        "seed": args.seed,
        "retrospective": True,
        "fit_at": times["fold_fit_at"],
        "weak_test_start_at": PROXY_TEST_START,
        "reviewed_test_start_at": times["test_start_at"],
        "reviewed_labels_used_to_fit": 0,
        "evaluations": evaluations,
        "full_refit_artifacts": artifacts,
        "full_model_b_status": "historical_external_and_specialist_feature_matrix_unavailable",
        "release_eligible": False,
        "prospective_accuracy_claim_supported": False,
        "versions": {"sklearn": sklearn.__version__, "xgboost": xgboost.__version__},
        "input_sha256": hashes,
    }
    write_json_atomic(args.output / "summary.json", report)
    return evaluations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("weak", "activity", "reference", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    results = run(parser.parse_args())
    print(
        json.dumps(
            {
                name: {
                    "fit_rows": item["fit_rows"],
                    "cohorts": {cohort: data["labels"] for cohort, data in item["results"].items()},
                }
                for name, item in results.items()
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
