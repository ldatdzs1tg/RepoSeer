"""Build a source-checked feature dataset for release-inactivity training."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import polars as pl
from scripts import label_d09_release_inactivity as labels
from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.build_identity_groups import merge_hashes
from scripts.collect_d09_pilot import provider_time
from scripts.prepare_d09_model_a import checked_release_census
from scripts.train_model_a import DEFAULT_WINDOWS
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    package_id,
    parse_repo_id,
)
from reposeer.features import release_inactivity as features
from reposeer.modeling.identity_groups import (
    IDENTITY_GROUP_COLUMN,
    IDENTITY_GROUPS_FILE,
    IdentityGroups,
)

PROTOCOL_VERSION = "release-inactivity-identity-group-time-v2"
LEGACY_PROTOCOL_VERSION = "release-inactivity-group-time-v1"


def group_split(identity_group, seed=42):
    bucket = int(hashlib.sha256(f"release-inactivity-fold-v2:{seed}:{identity_group}".encode()).hexdigest()[:16], 16) % 10000
    return "train" if bucket < 7000 else "validation" if bucket < 8500 else "test"


def temporal_eligibility(row, split):
    c, h = row["cutoff_at"], row["horizon_end_at"]
    if split == "train":
        return c < DEFAULT_WINDOWS["validation_start_at"] and h < DEFAULT_WINDOWS["validation_start_at"]
    if split == "validation":
        return DEFAULT_WINDOWS["validation_start_at"] <= c < DEFAULT_WINDOWS["test_start_at"] and h < DEFAULT_WINDOWS["test_start_at"]
    return DEFAULT_WINDOWS["test_start_at"] <= c < DEFAULT_WINDOWS["test_end_at"]


def select_cohort(rows, seed=42, *, identity_groups=None, excluded_test_groups=()):
    """Group assignment and evaluation-cutoff selection do not inspect target values."""
    rows = list(rows)
    graph = IdentityGroups.from_rows(rows)
    if identity_groups is not None:
        graph = graph.union(identity_groups)
    excluded_test_groups = set(excluded_test_groups)
    if not excluded_test_groups <= graph.group_ids:
        raise ValueError("excluded test identity groups are absent from the checked graph")
    audit, candidates, latest = {}, [], {}
    for row in rows:
        key = row["package_id"], row["cutoff_at"]
        if key in audit:
            raise ValueError("duplicate package-cutoff")
        group = graph.group_for(row["package_id"], row["repo_group_id"])
        split = group_split(group, seed)
        reason = "candidate"
        if row["recently_active_at_cutoff"] is not True:
            reason = "not_verified_recently_active"
        elif not temporal_eligibility(row, split):
            reason = "outside_assigned_fold_or_overlapping_horizon"
        elif split == "test" and group in excluded_test_groups:
            reason = "prior_experiment_identity_excluded_from_test"
        else:
            candidates.append(row)
            if split != "train":
                rank = row["cutoff_at"], hashlib.sha256(row["package_id"].encode()).hexdigest()
                if group not in latest or rank > latest[group][0]:
                    latest[group] = rank, key
        audit[key] = {"package_id": key[0], "cutoff_at": key[1], "repo_group_id": row["repo_group_id"],
            IDENTITY_GROUP_COLUMN: group, "split": split, "disposition": reason}
    selected = []
    for row in candidates:
        key = row["package_id"], row["cutoff_at"]
        group = audit[key][IDENTITY_GROUP_COLUMN]
        split = audit[key]["split"]
        if split != "train" and latest[group][1] != key:
            audit[key]["disposition"] = "older_or_duplicate_evaluation_case"
        else:
            selected.append(row)
    return selected, audit


def prior_experiment_identities(directories):
    """Read only identities from checked earlier splits, never their features/labels.

    Prior model development or evaluation exposes the whole connected identity.
    Include its historical edges in the graph and keep it out of the new test.
    """
    graphs, exposed, hashes = [], set(), {}
    for directory in directories:
        root = directory.resolve()
        summary_path = root / "summary.json"
        summary = base.json_file(summary_path)
        if summary["target"] != labels.TARGET:
            raise ValueError("prior dataset has a different target")
        current_hashes = {str(summary_path): drive.file_digest(summary_path)}
        prior_rows = []
        for split in ("train", "validation", "test"):
            name = f"{split}.parquet"
            path = root / name
            sha = drive.file_digest(path)
            if sha != summary["artifact_sha256"].get(name):
                raise ValueError("prior split artifact changed or is unchecked")
            current_hashes[str(path)] = sha
            prior_rows.extend(pl.read_parquet(path, columns=["package_id", "repo_group_id"]).to_dicts())
        prior = IdentityGroups.from_rows(prior_rows)
        exposed.update(prior.edges)
        if IDENTITY_GROUPS_FILE in summary["artifact_sha256"]:
            path = root / IDENTITY_GROUPS_FILE
            sha = drive.file_digest(path)
            if sha != summary["artifact_sha256"][IDENTITY_GROUPS_FILE]:
                raise ValueError("prior identity graph changed")
            frozen = IdentityGroups.from_manifest(base.json_file(path))
            if not frozen.contains(prior):
                raise ValueError("prior identity graph omits a fitted/evaluated mapping")
            prior = frozen
            current_hashes[str(path)] = sha
        graphs.append(prior)
        merge_hashes(hashes, current_hashes)
    return IdentityGroups().union(*graphs), exposed, hashes


def agreed_window(history, payload, start, end):
    """Version sets and first-upload milliseconds must agree, not only their counts."""
    old = {r["version"]: r for r in history}
    new = {}
    for version, files in payload["releases"].items():
        if files:
            first = min(provider_time(r["upload_time_iso_8601"]) for r in files)
            new[version] = first
    old_window, new_window = set(), set()
    for version, row in old.items():
        at = row["uploaded_at"]
        if version in new and format_utc_timestamp(new[version]) == at:
            at = rounded_up_time(new[version])
        if start < at <= end:
            old_window.add(version)
    for version, at in new.items():
        if start < rounded_up_time(at) <= end:
            new_window.add(version)
    if old_window != new_window:
        return None
    if any(version not in old or format_utc_timestamp(new[version]) != old[version]["uploaded_at"] for version in new_window):
        return None
    return [{**old[v], "available_at": rounded_up_time(new[v])} for v in new_window]


def feature_record(row, history, payload, registry_first_upload):
    cutoff = row["cutoff_at"]
    before, complete = checked_release_census(row["package_id"], history, payload, cutoff)
    lifetime = complete and bool(before) and before[0]["uploaded_at"] == registry_first_upload
    if lifetime:
        releases, coverage = before, "lifetime"
    else:
        releases = agreed_window(history, payload, add_calendar_months(cutoff, -24), cutoff)
        coverage = "24m"
        if releases is None:
            releases = agreed_window(history, payload, add_calendar_months(cutoff, -12), cutoff)
            coverage = "12m"
        if releases is None:
            return None
    if not any(add_calendar_months(cutoff, -12) < r["available_at"] <= cutoff for r in releases):
        return None
    values = features.compute_features(releases, cutoff, lifetime_complete=lifetime, window_24m_complete=coverage != "12m")
    return {k: row[k] for k in ("package_id", "repo_group_id", "cutoff_at", "horizon_end_at", "label", "label_available_at")} | {
        "target": labels.TARGET, "feature_schema": features.SCHEMA_VERSION,
        "release_feature_coverage": coverage, **values,
    }


def run(args):
    root, source, output = args.review_dir.resolve(), args.labels_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh output directory")
    now = format_utc_timestamp(datetime.now(UTC))
    summary = base.json_file(source / "summary.json")
    if summary["target"] != labels.TARGET:
        raise ValueError("expected the separate release-inactivity target")
    label_path = source / "release-inactivity-labels.jsonl"
    if drive.file_digest(label_path) != summary["labels_sha256"]:
        raise ValueError("label file differs from summary")
    rows = list(base.rows(label_path))
    for row in rows:
        if row["target"] != labels.TARGET or row["package_id"] != package_id(row["package_id"].removeprefix("pypi:")):
            raise ValueError("unexpected target or package identity")
        parse_repo_id(row["repo_group_id"])
        checked_timestamp(row["cutoff_at"])
        if row["horizon_end_at"] != add_calendar_months(row["cutoff_at"], 12):
            raise ValueError("incorrect outcome horizon")
        if row["label"] is not None and (type(row["label"]) is not int or row["label"] not in (0, 1)):
            raise ValueError("invalid binary target")
    mappings, files, hashes = base.checked_inputs(root)
    input_manifest = base.json_file(source / "input-manifest.json")
    if {str(path): sha for sha, path in files.items()} != input_manifest["historical_response_sha256_by_path"]:
        raise ValueError("feature and target histories differ")
    registry_path = root / "combined-model-registry.json"
    registry = base.json_file(registry_path)
    if drive.digest(drive.canonical_json(registry["packages"])) != registry["packages_sha256"]:
        raise ValueError("frozen registry checksum differs")
    # Validate every mapping, including inactive, unknown and discarded rows,
    # before it is allowed to influence connectivity or split assignment.
    for row in rows:
        key = row["package_id"], row["cutoff_at"]
        if key not in mappings or mappings[key]["repo_group_id"] != row["repo_group_id"]:
            raise ValueError("outcome does not match the checked repository mapping")
    prior_graph, exposed, prior_hashes = prior_experiment_identities(
        getattr(args, "prior_dataset", None) or ()
    )
    merge_hashes(hashes, prior_hashes)
    graph = IdentityGroups.from_rows(mappings.values()).union(prior_graph)
    excluded_test_groups = {graph.group_for(*edge) for edge in exposed}
    chosen, audit = select_cohort(
        rows, args.seed, identity_groups=graph, excluded_test_groups=excluded_test_groups,
    )
    grouped = defaultdict(list)
    for row in chosen:
        key = row["package_id"], row["cutoff_at"]
        if row["label"] is None:
            audit[key]["disposition"] = "target_unknown"
        elif checked_timestamp(row["label_available_at"]) > now or row["horizon_end_at"] > now:
            audit[key]["disposition"] = "outcome_not_yet_available"
        else:
            grouped[row["package_id"]].append(row)
    histories, conflicts = labels.histories(files, set(grouped))
    prepared = []
    for number, (subject, values) in enumerate(sorted(grouped.items()), 1):
        path = Path(values[0]["publisher_source_path"])
        expected = input_manifest["sha256_by_path"].get(str(path))
        if drive.file_digest(path) != expected or any(r["publisher_sha256"] != expected for r in values):
            raise ValueError("publisher source changed since labeling")
        hashes[str(path)] = expected
        payload = base.json_file(path)
        if package_id(payload["info"]["name"]) != subject:
            raise ValueError("publisher identity differs")
        first = registry["packages"][subject]["first_upload_at"]
        for row in values:
            key = subject, row["cutoff_at"]
            if subject in conflicts:
                audit[key]["disposition"] = "conflicting_historical_first_upload"
                continue
            record = feature_record(row, histories.get(subject, []), payload, first)
            if record is None:
                audit[key]["disposition"] = "precutoff_release_window_unverified"
            else:
                record["split"] = audit[key]["split"]
                record[IDENTITY_GROUP_COLUMN] = audit[key][IDENTITY_GROUP_COLUMN]
                prepared.append(record)
                audit[key]["disposition"] = "included"
        if number % 200 == 0:
            print(f"Prepared {number}/{len(grouped)} packages", flush=True)
    if not prepared:
        raise ValueError("no feature rows qualified")
    output.mkdir(parents=True)
    df = pl.DataFrame(prepared).with_columns([pl.col(name).cast(pl.Float64) for name in features.FEATURE_NAMES])
    df = df.sort("split", IDENTITY_GROUP_COLUMN, "repo_group_id", "cutoff_at", "package_id")
    df.write_parquet(output / "features.parquet")
    counts = {}
    for split in ("train", "validation", "test"):
        subset = df.filter(pl.col("split") == split)
        subset.write_parquet(output / f"{split}.parquet")
        classes = Counter(subset["label"].to_list())
        counts[split] = {"rows": subset.height, "repo_groups": subset["repo_group_id"].n_unique(),
            "identity_groups": subset[IDENTITY_GROUP_COLUMN].n_unique(),
            "labels": {str(label): classes[label] for label in (0, 1)}}
    protocol = {"version": PROTOCOL_VERSION, "target": labels.TARGET, "seed": args.seed,
        "identity_grouping": graph.summary(),
        "excluded_test_identity_groups": sorted(excluded_test_groups),
        "prior_experiment_filter_applied": bool(getattr(args, "prior_dataset", None)),
        "evaluation_as_of": now,
        "group_allocation": "SHA256 of connected package/repository identity group and seed; 70% train / 15% validation / 15% test",
        "temporal_windows": DEFAULT_WINDOWS, "horizon_purge": "train horizon < validation start; validation horizon < test start",
        "training_rows": "all qualifying cutoffs in assigned training identity groups; inverse identity-group-size fit weights",
        "evaluation_rows": "latest eligible cutoff per identity group, package tie broken by name hash; selected before viewing target values or feature availability",
        "population": "verified recently active packages in available collected checkpoints",
        "purpose": "retrospective_analysis", "prospective_accuracy_claim_supported": False}
    atomic_bytes(output / "protocol.json", drive.canonical_json(protocol))
    atomic_bytes(output / IDENTITY_GROUPS_FILE, graph.manifest_bytes())
    atomic_bytes(output / "feature-spec.json", drive.canonical_json({"schema": features.SCHEMA_VERSION,
        "features": [{"name": n, "transform": t, "definition": d, "unit": u, "hypothesis": h} for n, t, d, u, h in features.FEATURE_SPECS]}))
    atomic_bytes(output / "eligibility.jsonl", drive.jsonl(audit.values()))
    import reposeer.modeling.identity_groups as grouping

    for path in (label_path, source / "summary.json", source / "input-manifest.json", registry_path, Path(__file__), Path(features.__file__), Path(grouping.__file__)):
        hashes[str(path.resolve())] = drive.file_digest(path)
    hashes.update({str(path): sha for sha, path in files.items()})
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result = {"target": labels.TARGET, "feature_schema": features.SCHEMA_VERSION, "generated_at": now,
        "input_rows": len(rows), "selected_before_quality_checks": len(chosen), "prepared_rows": len(prepared),
        "splits": counts, "dispositions": dict(Counter(r["disposition"] for r in audit.values())),
        "feature_coverage": dict(Counter(r["release_feature_coverage"] for r in prepared)),
        "features": list(features.FEATURE_NAMES), "github_activity_features_used": False,
        "identity_grouping": graph.summary(),
        "prior_experiment_identity_groups_excluded_from_test": len(excluded_test_groups),
        "purpose": "retrospective_analysis", "prospective_accuracy_claim_supported": False,
        "artifact_sha256": {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()}}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--labels-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--prior-dataset", type=Path, action="append", default=[],
        help="Earlier fitted/evaluated dataset; keep its connected identities out of the new test.")
    print(json.dumps(run(parser.parse_args()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
