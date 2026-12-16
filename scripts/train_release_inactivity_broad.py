"""Compare verified-only and mixed-evidence release-inactivity training.

Select model and evidence regime only on the same verified validation groups;
evaluate once on the later, identity-disjoint test. The observed-only test is
a secondary archive benchmark, not a verified ground-truth assessment.
"""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scripts import run_d09_drive as drive
from scripts.train_release_inactivity import (
    fit_models,
    repository_weights,
    scores,
    verify_source_manifest,
)
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import format_utc_timestamp
from reposeer.features import release_inactivity as features
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.identity_groups import IDENTITY_GROUP_COLUMN


def mixed_weights(rows, observed_weight):
    if not 0 < observed_weight <= 1:
        raise ValueError("observed evidence weight must be in (0, 1]")
    weights = repository_weights(rows, group_key=IDENTITY_GROUP_COLUMN)
    weights *= np.array([1.0 if r["label_evidence"] == broad.VERIFIED else observed_weight for r in rows])
    return weights * len(weights) / weights.sum()


def metric_subset(model, rows):
    if not rows or len({r["label"] for r in rows}) < 2:
        return {"status": "insufficient_class_presence", "rows": len(rows)}
    return scores([r["label"] for r in rows], model.predict_rows(rows), threshold=model.artifact["threshold"])


def require_classes(rows, split, minimum=20):
    if min(sum(r["label"] == v for r in rows) for v in (0, 1)) < minimum:
        raise ValueError(f"{split} requires at least {minimum} of each class")


def run(args):
    source, output = args.data_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh model output directory")
    summary = json.loads((source / "summary.json").read_bytes())
    if summary["target"] != broad.TARGET or summary["feature_schema"] != features.SCHEMA_VERSION:
        raise ValueError("dataset has a different target or feature schema")
    required = {"protocol.json", "identity-groups.json", "group-allocation.json", "source-manifest.json",
                "train.parquet", "validation.parquet", "test.parquet"}
    if not required <= summary["artifact_sha256"].keys():
        raise ValueError("dataset lacks required frozen artifacts")
    for name, expected in summary["artifact_sha256"].items():
        if Path(name).name != name or drive.file_digest(source / name) != expected:
            raise ValueError(f"dataset artifact changed: {name}")
    protocol = json.loads((source / "protocol.json").read_bytes())
    if protocol["seed"] != args.seed:
        raise ValueError("fitting seed differs from frozen allocation")
    graph = broad.BroadIdentityGroups.from_manifest(json.loads((source / "identity-groups.json").read_bytes()))
    allocation = json.loads((source / "group-allocation.json").read_bytes())
    print("Rechecking source manifest before training", flush=True)
    verify_source_manifest(json.loads((source / "source-manifest.json").read_bytes()), args.source_archive)
    sets = {s: pl.read_parquet(source / f"{s}.parquet").to_dicts() for s in broad.SPLITS}
    broad.validate_splits(sets, protocol, graph, allocation)
    if any(broad.split_counts(rows) != summary["splits"][s] for s, rows in sets.items()):
        raise ValueError("split statistics differ from frozen dataset")
    for rows in sets.values():
        if any(r["feature_schema"] != features.SCHEMA_VERSION or r["release_count_12m"] < 1 for r in rows):
            raise ValueError("unexpected feature schema or non-active landmark")
    verified = {s: [r for r in rows if r["label_evidence"] == broad.VERIFIED] for s, rows in sets.items()}
    for name, rows in (("verified train", verified["train"]), ("mixed train", sets["train"]),
                       ("verified validation", verified["validation"]), ("verified test", verified["test"])):
        require_classes(rows, name)

    output.mkdir(parents=True)
    dataset_sha = drive.file_digest(source / "summary.json")
    plan = {
        "target": broad.TARGET, "purpose": "retrospective_pypi_proxy", "deployed": False,
        "maintenance_cessation_inferred": False, "dataset_summary_sha256": dataset_sha,
        "dataset_protocol": protocol["version"], "protocol_sha256": drive.file_digest(source / "protocol.json"),
        "seed": args.seed, "features": list(features.FEATURE_NAMES),
        "regimes": {"verified_only": len(verified["train"]), "mixed": len(sets["train"])},
        "observed_evidence_weight": args.observed_weight,
        "weights": "inverse identity group size; archive-observed relative evidence multiplier in mixed; mean normalized to 1",
        "selection": "minimum calibration-adjusted log loss on the same held-out verified validation tuning groups",
        "calibration": "separate verified validation groups",
        "test_usage": "future test evaluated only after both models, evidence regime and thresholds are frozen",
        "with_xgboost": args.with_xgboost,
        "implementation_sha256": drive.file_digest(Path(__file__)),
        "shared_trainer_sha256": drive.file_digest(Path("scripts/train_release_inactivity.py")),
    }
    atomic_bytes(output / "experiment-plan.json", drive.canonical_json(plan))
    fitted, validation_results = {}, {}
    for name, training in (("verified_only", verified["train"]), ("mixed", sets["train"])):
        print(f"Fitting {name}: {len(training)} train rows on {len(verified['validation'])} verified validation rows", flush=True)
        directory = output / name
        directory.mkdir()
        weights = mixed_weights(training, args.observed_weight) if name == "mixed" else None
        models, winner, _, validation_scores, tune, calibrate, coefficients, xgb_info = fit_models(
            {"train": training, "validation": verified["validation"]}, directory,
            seed=args.seed, with_xgboost=args.with_xgboost, train_weights=weights)
        for model_name, model in models.items():
            model.artifact.update(
                purpose="retrospective_pypi_proxy", deployed=False, model_name=model_name,
                evidence_regime=name, dataset_summary_sha256=dataset_sha, dataset_protocol=protocol["version"],
                maintenance_cessation_inferred=False, fitted_at=format_utc_timestamp(datetime.now(UTC)))
            atomic_bytes(directory / f"{model_name}.json", drive.canonical_json(model.artifact))
        chosen = models[winner]
        atomic_bytes(directory / "selected-model.json", drive.canonical_json(chosen.artifact))
        atomic_bytes(directory / "logistic-coefficients.json", drive.canonical_json(coefficients))
        fitted[name] = chosen
        validation_results[name] = {"winner": winner, "validation_scores": validation_scores,
                                    "tuning_rows": int(sum(tune)), "calibration_rows": int(sum(calibrate)),
                                    "threshold": chosen.artifact["threshold"], "xgboost": xgb_info}
    selected = min(fitted, key=lambda name: (validation_results[name]["validation_scores"][validation_results[name]["winner"]]["log_loss"], name))
    decision = {"regime": selected, "model": validation_results[selected]["winner"],
                "artifact": f"{selected}/selected-model.json",
                "selection_basis": "verified_validation_only", "validation": validation_results}
    atomic_bytes(output / "frozen-selection.json", drive.canonical_json(decision))
    print(f"Frozen validation selection: {selected}/{decision['model']}; evaluating future test", flush=True)
    observed_test = [r for r in sets["test"] if r["label_evidence"] == broad.OBSERVED]
    result = {"target": broad.TARGET, "dataset_summary_sha256": dataset_sha,
              "selected_regime": selected, "selected_model": decision["model"], "validation": validation_results,
              "test": {name: {"verified": metric_subset(model, verified["test"]),
                              "observed_only": metric_subset(model, observed_test),
                              "all_observed_target": metric_subset(model, sets["test"])}
                       for name, model in fitted.items()},
              "train_rows": plan["regimes"], "validation_verified_rows": len(verified["validation"]),
              "test_verified_rows": len(verified["test"]), "test_observed_only_rows": len(observed_test),
              "maintenance_cessation_training_eligible": False, "prospective_accuracy_claim_supported": False,
              "artifact_sha256": {p.relative_to(output).as_posix(): drive.file_digest(p) for p in output.rglob("*") if p.is_file()}}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--observed-weight", type=float, default=0.5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--with-xgboost", action="store_true")
    parser.add_argument("--source-archive", type=Path)
    result = run(parser.parse_args())
    print(json.dumps({k: result[k] for k in ("selected_regime", "selected_model", "train_rows", "validation_verified_rows",
                                               "test_verified_rows", "test_observed_only_rows", "test")}, indent=2))


if __name__ == "__main__":
    main()
