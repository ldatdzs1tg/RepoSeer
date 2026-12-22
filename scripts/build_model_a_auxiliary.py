"""Produce cutoff-causal release-proxy scores for the reviewed Model A sample.

The release proxy is an auxiliary feature, not an abandonment probability or
a source of gold outcomes. Every fit excludes ALL known Model A identity
components and every proxy outcome whose horizon overlaps the scored cutoff.
"""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scripts import run_d09_drive as drive
from scripts.audit_model_a_splits import materialize_splits
from scripts.build_identity_groups import prepared_identity_groups
from scripts.expand_release_publisher_verification import CONFLICT, PRESENCE, cached_histories
from scripts.prepare_d09_activity_signals import FEATURE_NAMES as ACTIVITY_FEATURES
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import load_json
from scripts.train_model_a import DEFAULT_WINDOWS, load_prepared, metrics, minimum_sample_deficits
from scripts.train_release_inactivity import repository_weights
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id
from reposeer.features import release_inactivity as features
from reposeer.features.builder import FEATURE_COLUMNS
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.release_inactivity import log_transform, raw_matrix

SCHEMA = "model-a-auxiliary-release-proxy-temporal-v1"
EARLY_CUTOFFS = tuple(f"{y}-{day}T23:59:59.999Z" for y in range(2015, 2019)
                      for day in ("03-31", "06-30", "09-30", "12-31"))


def release_inputs(review, cutoff):
    """Rebuild precisely the cutoff-only release inputs, never horizon releases."""
    snapshot = review["snapshot"]
    if not any(c["data_group"] == "releases" and c["status"] == "complete" for c in snapshot["coverage"]):
        return None
    releases = []
    for row in snapshot["releases"]:
        if row["package_id"] != snapshot["package_id"] or not row["provenance"]["available_at"]:
            return None
        at = row["provenance"]["available_at"]
        if max(at, row["uploaded_at"], row["provenance"]["valid_at"]) > cutoff:
            raise ValueError("postcutoff release in Model A snapshot")
        releases.append({"version": row["version"], "available_at": at})
    if not broad.active_at(releases, cutoff):
        return None
    return features.compute_features(releases, cutoff)


def early_landmarks(histories, graph, excluded, allocation):
    """Recover pre-2019 landmarks from complete checked lifetime histories."""
    result = []
    for subject, history in histories.items():
        group = graph.group_for(subject)
        if group in excluded or allocation.get(subject) != "train":
            continue
        for cutoff in EARLY_CUTOFFS:
            if not broad.active_at(history, cutoff) or broad.boundary_uncertain(history, cutoff):
                continue
            result.append({"package_id": subject, "identity_group_id": group, "cutoff_at": cutoff,
                           "horizon_end_at": add_calendar_months(cutoff, 12),
                           "label": broad.observed_label(history, cutoff), "label_evidence": broad.OBSERVED,
                           **features.compute_features(history, cutoff)})
    return result


def proxy_training_rows(rows, cutoff, excluded):
    return [r for r in rows if r["horizon_end_at"] < cutoff and r["identity_group_id"] not in excluded]


def fit_proxy(training, seed):
    matrix = log_transform(raw_matrix(training))
    y = np.asarray([r["label"] for r in training], dtype=int)
    weights = repository_weights(training, group_key="identity_group_id")
    weights *= np.asarray([1.0 if r["label_evidence"] in (broad.VERIFIED, PRESENCE) else 0.5 for r in training])
    weights *= len(weights) / weights.sum()
    imputer = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
    values = imputer.fit_transform(matrix)
    scaler = StandardScaler().fit(values)
    estimator = LogisticRegression(C=1.0, max_iter=1000, random_state=seed).fit(scaler.transform(values), y, sample_weight=weights)
    return imputer, scaler, estimator


def inference(model, row):
    imputer, scaler, estimator = model
    return float(estimator.predict_proba(scaler.transform(imputer.transform(log_transform(raw_matrix([row])))))[0, 1])


def model_a_pilot_predictions(train, validation, columns, seed):
    """Fit the fixed regularized pilot and return development probabilities."""
    def matrix(rows):
        return np.asarray([[np.nan if r.get(c) is None else (float(r[c]) if c == "release_inactivity_proxy_score" else np.log1p(float(r[c])))
                            for c in columns] for r in rows])

    imputer = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
    x = imputer.fit_transform(matrix(train))
    scaler = StandardScaler().fit(x)
    model = LogisticRegression(C=0.1, max_iter=1000, random_state=seed)
    model.fit(scaler.transform(x), [r["label"] for r in train],
              sample_weight=repository_weights(train, group_key="identity_group_id"))
    return model.predict_proba(scaler.transform(imputer.transform(matrix(validation))))[:, 1]


def fit_model_a_pilot(train, validation, columns, seed):
    """Fixed small-sample ablation on development validation only."""
    if min(sum(r["label"] == y for r in train) for y in (0, 1)) < 3 or len({r["label"] for r in validation}) < 2:
        return {"status": "insufficient_classes"}
    probabilities = model_a_pilot_predictions(train, validation, columns, seed)
    return {"status": "exploratory_validation_only", "features": list(columns),
            "validation": metrics([r["label"] for r in validation], probabilities)}


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh auxiliary output directory")
    hashes = {}
    data = args.broad_dataset.resolve()
    base = load_json(data / "summary.json", hashes)
    manifest = json.loads(read_checked(data / "source-manifest.json", base["artifact_sha256"]["source-manifest.json"], hashes))
    frozen = broad.BroadIdentityGroups.from_manifest(json.loads(read_checked(
        data / "identity-groups.json", base["artifact_sha256"]["identity-groups.json"], hashes)))
    allocation_rows = json.loads(read_checked(data / "group-allocation.json", base["artifact_sha256"]["group-allocation.json"], hashes))
    assignments = {r["identity_group_id"]: r["split"] for r in allocation_rows}
    allocation = {p: assignments[frozen.group_for(p)] for p in frozen.packages}
    read_checked(data / "train.parquet", base["artifact_sha256"]["train.parquet"], hashes)
    broad_train = pl.read_parquet(data / "train.parquet")
    if args.publisher_review:
        root = args.publisher_review.resolve()
        summary = load_json(root / "summary.json", hashes)
        path = root / "publisher-review.parquet"
        read_checked(path, summary["artifact_sha256"][path.name], hashes)
        additions = pl.read_parquet(path).select("package_id", "cutoff_at", "additional_evidence")
        broad_train = broad_train.join(additions, on=["package_id", "cutoff_at"], how="left", validate="1:1").with_columns(
            pl.coalesce("additional_evidence", "label_evidence").alias("label_evidence")).filter(pl.col("label_evidence") != CONFLICT)
    model_a_dir = args.model_a_dir.resolve()
    sample, universe, strict, checked = load_prepared(model_a_dir)
    hashes.update(checked)
    reviews = {(r["snapshot"]["package_id"], r["snapshot"]["cutoff_at"]): r
               for r in map(json.loads, (model_a_dir / "reviews.jsonl").read_bytes().splitlines())}
    subjects = {r["package_id"] for r in universe}
    holdout_subjects = set()
    if holdout_dir := getattr(args, "holdout_dir", None):
        holdout = load_json(holdout_dir / "manifest.json", hashes)
        queue = read_checked(holdout_dir / "review-queue.jsonl", holdout["queue_sha256"], hashes)
        for row in map(json.loads, queue.splitlines()):
            subject = row["package_id"]
            if package_id(subject.removeprefix("pypi:")) != subject or subject in holdout_subjects:
                raise ValueError("invalid or duplicate frozen holdout package")
            holdout_subjects.add(subject)
        if len(holdout_subjects) != holdout["sample_size"]:
            raise ValueError("holdout queue count differs from the frozen manifest")
    prepared_graph = prepared_identity_groups(model_a_dir, sample, universe, checked)
    edges = set(frozen.verified.edges) | set(prepared_graph.edges)
    urls = set(frozen.urls)
    for review in reviews.values():
        snapshot = review["snapshot"]
        url = broad.source_url(snapshot["repository"]["repo_url"])
        if url:
            urls.add((snapshot["package_id"], url))
    graph = broad.BroadIdentityGroups(set(frozen.packages) | subjects | holdout_subjects, edges, urls)
    sample_groups = {graph.group_for(p) for p in subjects}
    holdout_groups = {graph.group_for(p) for p in holdout_subjects}
    excluded = sample_groups | holdout_groups
    train = []
    for row in broad_train.iter_rows(named=True):
        group = graph.group_for(row["package_id"])
        if group not in excluded:
            train.append({**row, "identity_group_id": group})
    all_early_subjects = {p for p in frozen.packages if allocation[p] == "train" and graph.group_for(p) not in excluded}
    print(f"Excluded {len(excluded)} development and holdout components from proxy fitting; reconstructing earlier historical landmarks", flush=True)
    histories = cached_histories(manifest, all_early_subjects, hashes)
    registry_path = Path(base["source_review"]) / "combined-model-registry.json"
    registry = json.loads(read_checked(registry_path, manifest[str(registry_path.resolve())], hashes))["packages"]
    histories = {p: h for p, h in histories.items() if h and p in registry
                 and min(r["uploaded_at"] for r in h) == registry[p]["first_upload_at"]}
    early = early_landmarks(histories, graph, excluded, allocation)
    del histories
    train.extend(early)
    print(f"Auxiliary pool: {len(train)} rows, including {len(early)} pre-2019 landmarks", flush=True)

    now = format_utc_timestamp(datetime.now(UTC))
    sets, audit = materialize_splits(universe, strict, identity_groups=graph.verified,
                                    purpose="retrospective_analysis", fold_fit_at=now,
                                    selection_freeze_at=now, evaluation_as_of=now, **DEFAULT_WINDOWS)
    # Apply the more conservative source URL guards as well as verified IDs.
    reserved = set()
    reserved_from_universe = {s: set() for s in broad.SPLITS}
    for row in universe:
        cutoff = row["cutoff_at"]
        if cutoff < DEFAULT_WINDOWS["validation_start_at"]:
            split = "train"
        elif cutoff < DEFAULT_WINDOWS["test_start_at"]:
            split = "validation"
        elif cutoff < DEFAULT_WINDOWS["test_end_at"]:
            split = "test"
        else:
            continue
        reserved_from_universe[split].add(graph.group_for(row["package_id"]))
    url_purge = {}
    for split in reversed(broad.SPLITS):
        previous_count = len(sets[split])
        sets[split] = [r for r in sets[split] if graph.group_for(r["package_id"]) not in reserved]
        url_purge[split] = previous_count - len(sets[split])
        reserved.update(reserved_from_universe[split])
    scores, fits = [], {}
    activity = {}
    if args.activity_dir:
        root = args.activity_dir.resolve()
        report = load_json(root / "summary.json", hashes)
        path = root / "mapped-activity.parquet"
        read_checked(path, report["artifact_sha256"][path.name], hashes)
        activity = {(r["package_id"], r["cutoff_at"]): r for r in pl.read_parquet(path).iter_rows(named=True)}
    enriched = {s: [] for s in broad.SPLITS}
    for split in broad.SPLITS:
        for row in sets[split]:
            subject, cutoff = row["package_id"], row["cutoff_at"]
            inputs = release_inputs(reviews[(subject, cutoff)], cutoff)
            proxy, reason = None, "outside_recently_active_release_cohort"
            if inputs is not None:
                if cutoff not in fits:
                    eligible = proxy_training_rows(train, cutoff, excluded)
                    classes = Counter(r["label"] for r in eligible)
                    if min(classes.get(v, 0) for v in (0, 1)) < 20:
                        fits[cutoff] = (None, {"rows": len(eligible), "status": "insufficient_proxy_classes"})
                    else:
                        model = fit_proxy(eligible, args.seed)
                        fit = {"rows": len(eligible), "labels": dict(classes), "status": "fitted",
                               "max_horizon_end_at": max(r["horizon_end_at"] for r in eligible),
                               "identity_groups": len({r["identity_group_id"] for r in eligible}),
                               "training_identity_sha256": broad.stable_rank(sorted({r["identity_group_id"] for r in eligible})),
                               "excluded_model_a_components": len(sample_groups),
                               "excluded_components": len(excluded)}
                        fits[cutoff] = model, fit
                        print(f"Proxy fitted before {cutoff}: {len(eligible)} rows", flush=True)
                model, fit = fits[cutoff]
                if model is not None:
                    proxy, reason = inference(model, inputs), "historical_proxy_score"
                else:
                    reason = fit["status"]
            signals = dict.fromkeys(ACTIVITY_FEATURES)
            match = activity.get((subject, cutoff))
            if match and match["activity_repo_group_id"] == row["repo_group_id"]:
                signals.update({name: match[name] for name in ACTIVITY_FEATURES})
            side = {"package_id": subject, "cutoff_at": cutoff, "split": split,
                    "repo_group_id": row["repo_group_id"], "release_inactivity_proxy_score": proxy, "proxy_reason": reason, **signals}
            scores.append(side)
            enriched[split].append({**row, **side})
    output.mkdir(parents=True)
    pl.DataFrame(scores, schema_overrides={"release_inactivity_proxy_score": pl.Float64} |
                 dict.fromkeys(ACTIVITY_FEATURES, pl.Int64)).write_parquet(output / "model-a-auxiliary-features.parquet")
    if early:
        pl.DataFrame(early, schema_overrides=dict.fromkeys(features.FEATURE_NAMES, pl.Float64)).write_parquet(output / "early-proxy-landmarks.parquet")
    fit_reports = {}
    for cutoff, (model, fit) in fits.items():
        fit_reports[cutoff] = fit
        if model is not None:
            imputer, scaler, estimator = model
            fit_reports[cutoff] = {**fit, "impute": imputer.statistics_.tolist(),
                                   "missing_indicator_columns": imputer.indicator_.features_.tolist(),
                                   "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
                                   "weights": estimator.coef_[0].tolist(), "intercept": float(estimator.intercept_[0])}
    atomic_bytes(output / "proxy-fits.json", drive.canonical_json(fit_reports))
    core = list(FEATURE_COLUMNS)
    pilot = {
        "core": fit_model_a_pilot(enriched["train"], enriched["validation"], core, args.seed),
        "core_plus_release_proxy": fit_model_a_pilot(enriched["train"], enriched["validation"], core + ["release_inactivity_proxy_score"], args.seed),
        "core_plus_proxy_and_observed_activity": fit_model_a_pilot(enriched["train"], enriched["validation"],
            core + ["release_inactivity_proxy_score", *ACTIVITY_FEATURES], args.seed),
    }
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    # Report the stricter post-URL-group readiness, without pretending the
    # exploratory auxiliary model can ever pass the deployment gate here.
    deficits = minimum_sample_deficits(audit)
    for split, rows in sets.items():
        count = Counter(r["label"] for r in rows)
        deficits[split]["negative"] = max(0, 20 - count[0])
        deficits[split]["positive"] = max(0, 20 - count[1])
        deficits[split]["repo_groups"] = max(0, 20 - len({r["repo_group_id"] for r in rows}))
        deficits[split]["identity_groups"] = max(0, 20 - len({graph.group_for(r["package_id"]) for r in rows}))
    result = {"schema": SCHEMA, "target_proxy": broad.TARGET, "model_a_target_unchanged": True,
              "model_a_release_eligible": False, "model_a_minimum_deficits": deficits, "extra_source_url_group_purge": url_purge,
              "excluded_model_a_components": len(sample_groups),
              "excluded_holdout_packages": len(holdout_subjects),
              "excluded_holdout_components": len(holdout_groups),
              "excluded_components": len(excluded),
              "proxy_pool_rows": len(train), "early_landmarks": len(early),
              "proxy_fits": len([1 for model, _ in fits.values() if model is not None]),
              "by_split": {s: {"rows": len(rows), "proxy_available": sum(r["release_inactivity_proxy_score"] is not None for r in rows),
                                "observed_activity_available": sum(any(r[v] is not None for v in ACTIVITY_FEATURES) for r in rows)}
                           for s, rows in enriched.items()},
              "exploratory_ablation": pilot, "test_outcome_metrics_computed": False,
              "retrospective_only": True, "proxy_calibrated": False,
              "artifact_sha256": {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()}}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broad-dataset", required=True, type=Path)
    parser.add_argument("--model-a-dir", required=True, type=Path)
    parser.add_argument("--publisher-review", type=Path)
    parser.add_argument("--activity-dir", type=Path)
    parser.add_argument("--holdout-dir", type=Path, help="Exclude identities from this frozen holdout queue.")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=42)
    report = run(parser.parse_args())
    print(json.dumps({k: v for k, v in report.items() if k not in ("artifact_sha256", "exploratory_ablation")}, indent=2))


if __name__ == "__main__":
    main()
