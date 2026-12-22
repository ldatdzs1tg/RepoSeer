"""Build explicitly weak publishing-based outcome labels for research training."""

import argparse
import json
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import polars as pl
from scripts.collect_d09_batch import archive_timestamp
from scripts.prepare_d09_activity_signals import read_checked
from scripts.run_d09_drive import file_digest
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import package_id
from reposeer.features.release_inactivity import FEATURE_NAMES
from reposeer.maintenance.outcomes import OutcomeReview, verify_outcome_material
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.identity_groups import IdentityGroups

POLICY = "d09-weak-publishing-outcome-v1"
TARGET = "weak_maintenance_cessation_from_publishing"
BLOCKING_REASONS = {
    "cessation_maintenance_conflict",
    "preexisting_status_needs_review",
    "unresolved_scope_authority_or_schedule",
}


def checked_json(path, expected, hashes):
    return json.loads(read_checked(path, expected, hashes))


def checked_distribution_dates(manifest, packages):
    versions = {}
    for path, checksum in manifest.items():
        path = Path(path)
        if path.suffix != ".jsonl" or not path.name.startswith("distributions"):
            continue
        body = path.read_bytes()
        if sha256(body).hexdigest() != checksum:
            raise ValueError(f"retained release response changed: {path}")
        for row in map(json.loads, body.splitlines()):
            subject = package_id(row["name"])
            if subject not in packages:
                continue
            available = broad.conservative_availability(archive_timestamp(row["uploaded_at"]))
            package = versions.setdefault(subject, {})
            package[row["version"]] = min(available, package.get(row["version"], available))
    return {subject: sorted(releases.values()) for subject, releases in versions.items()}


def protected_identities(args, broad_graph, hashes):
    reference = args.reference
    summary_path = reference / "summary.json"
    summary = checked_json(summary_path, file_digest(summary_path), hashes)
    graph_path = reference / "identity-groups.json"
    graph = IdentityGroups.from_manifest(
        checked_json(graph_path, summary["artifact_hashes"][str(graph_path.resolve())], hashes)
    )
    reviews_path = reference / "reviews.jsonl"
    reviews = list(
        map(json.loads, read_checked(reviews_path, summary["reviews_sha256"], hashes).splitlines())
    )
    edges = set(graph.edges) | set(broad_graph.verified.edges)
    urls = set(broad_graph.urls)
    protected = set()
    for item in reviews:
        snapshot = item["snapshot"]
        subject = snapshot["package_id"]
        protected.add(subject)
        if url := broad.source_url(snapshot["repository"]["repo_url"]):
            urls.add((subject, url))

    manifest_path = args.holdout / "manifest.json"
    manifest = checked_json(manifest_path, file_digest(manifest_path), hashes)
    queue = read_checked(args.holdout / "review-queue.jsonl", manifest["queue_sha256"], hashes)
    holdout_rows = list(map(json.loads, queue.splitlines()))
    holdout_subjects = {broad.checked_subject(row["package_id"]) for row in holdout_rows}
    if len(holdout_subjects) != len(holdout_rows) or len(holdout_rows) != manifest["sample_size"]:
        raise ValueError("frozen holdout package count differs from its manifest")
    protected.update(holdout_subjects)
    repo_index = args.holdout / "repository-review-index.json"
    if repo_index.is_file():
        index = checked_json(repo_index, file_digest(repo_index), hashes)
        if index["queue_sha256"] != manifest["queue_sha256"]:
            raise ValueError("repository observations are for another holdout")
        for case in index["cases"]:
            if case["package_id"] not in holdout_subjects:
                raise ValueError("repository observation lies outside the frozen holdout")
            # Observed IDs are exclusion guards here, never feature mappings.
            edges.update((case["package_id"], repo) for repo in case["observed_repository_ids"])
            for observed in case["repository_observations"]:
                if url := broad.source_url(observed["final_url"]):
                    urls.add((case["package_id"], url))

    for path in args.exclude_approvals:
        body = read_checked(path, file_digest(path), hashes)
        for line in body.splitlines():
            review = OutcomeReview.model_validate_json(line)
            verify_outcome_material(review, base_dir=path.parent)
            protected.add(review.package_id)
            edges.add((review.package_id, review.repo_id))
    combined = broad.BroadIdentityGroups(set(broad_graph.packages) | protected, edges, urls)
    excluded = {combined.group_for(subject) for subject in protected}
    return combined, excluded, manifest["cutoff_at"]


def label_rows(train, dates, graph, excluded, cutoff, notices):
    output, decisions = [], Counter()
    for row in train:
        group = graph.group_for(row["package_id"])
        if group in excluded or row["horizon_end_at"] >= cutoff:
            decisions["excluded_identity_or_time"] += 1
            continue
        if row["active_release_months_12m"] < 2 or row["release_count_6m"] < 1:
            decisions["abstained_insufficient_prior_publishing"] += 1
            continue
        date_list = dates.get(row["package_id"], [])
        end = row["horizon_end_at"]
        i = bisect_right(date_list, end)
        latest = date_list[i - 1] if i else None
        new_release = latest is not None and latest > row["cutoff_at"]
        if latest is None or int(not new_release) != row["label"]:
            decisions["abstained_release_history_disagreement"] += 1
            continue
        notice = notices.get((row["package_id"], row["cutoff_at"]))
        if notice and (
            notice["suggestion_reason"] in BLOCKING_REASONS
            or "archival_or_migration_context_present" in notice["flags"]
            or (new_release and notice["suggested_label"] == 1)
        ):
            decisions["abstained_ambiguous_maintenance_evidence"] += 1
            continue
        late = datetime.fromisoformat(end) - timedelta(days=90)
        if new_release and datetime.fromisoformat(latest) < late:
            decisions["abstained_no_late_release"] += 1
            continue
        weak_label = int(not new_release)
        reason = "publishing_stopped_for_12_months" if weak_label else "release_in_final_90_days"
        verified_repo = notice["repo_group_id"] if notice else None
        if verified_repo != row["repo_group_id"]:
            verified_repo = None
        decisions[reason] += 1
        output.append(
            {
                "package_id": row["package_id"],
                "repo_group_id": verified_repo,
                "identity_group_id": group,
                "cutoff_at": row["cutoff_at"],
                "horizon_end_at": end,
                "label_available_at": row["label_available_at"],
                "target": TARGET,
                "weak_label": weak_label,
                "weak_label_reason": reason,
                "release_evidence_tier": row["label_evidence"],
                "latest_release_through_horizon_at": latest,
                "strict_training_eligible": False,
                **{name: row[name] for name in FEATURE_NAMES},
            }
        )
    return output, decisions


def counts(rows):
    return {
        "snapshots": len(rows),
        "packages": len({row["package_id"] for row in rows}),
        "identity_groups": len({row["identity_group_id"] for row in rows}),
        "snapshots_with_repository_mapping": sum(row["repo_group_id"] is not None for row in rows),
        "packages_with_repository_mapping": len(
            {row["package_id"] for row in rows if row["repo_group_id"] is not None}
        ),
        "release_evidence": dict(Counter(row["release_evidence_tier"] for row in rows)),
    }


def run(args):
    if args.output.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    base = args.broad / "summary.json"
    summary = checked_json(base, file_digest(base), hashes)
    if summary["target"] != broad.TARGET:
        raise ValueError("expected a checked release-inactivity dataset")
    artifacts = summary["artifact_sha256"]
    manifest = checked_json(
        args.broad / "source-manifest.json", artifacts["source-manifest.json"], hashes
    )
    permanent = broad.BroadIdentityGroups.from_manifest(
        checked_json(args.broad / "identity-groups.json", artifacts["identity-groups.json"], hashes)
    )
    graph, excluded, cutoff = protected_identities(args, permanent, hashes)
    path = args.broad / "train.parquet"
    read_checked(path, artifacts["train.parquet"], hashes)
    train = pl.read_parquet(path).to_dicts()
    if any(row["split"] != "train" for row in train):
        raise ValueError("input contains rows outside the frozen broad training split")

    notice_summary = args.proposals / "summary.json"
    hints = checked_json(notice_summary, file_digest(notice_summary), hashes)
    draft_body = read_checked(args.proposals / "draft-labels.jsonl", hints["drafts_sha256"], hashes)
    notices = {
        (row["package_id"], row["cutoff_at"]): row
        for row in map(json.loads, draft_body.splitlines())
    }

    dates = checked_distribution_dates(manifest, {row["package_id"] for row in train})
    output, decisions = label_rows(train, dates, graph, excluded, cutoff, notices)
    if len(output) + sum(
        value for key, value in decisions.items() if key.startswith(("abstained", "excluded"))
    ) != len(train):
        raise ValueError("weak-label dispositions do not reconcile with input rows")
    if not output:
        raise ValueError("no snapshots met the weak-label rules")

    args.output.mkdir(parents=True)
    weak_file = args.output / "weak-labels.parquet"
    evidence_file = args.output / "outcome-evidence.parquet"
    frame = pl.DataFrame(output)
    evidence_columns = ["label_available_at", "latest_release_through_horizon_at"]
    frame.drop(evidence_columns).write_parquet(weak_file)
    frame.select("package_id", "cutoff_at", *evidence_columns).write_parquet(evidence_file)
    atomic_bytes(
        args.output / "identity-groups.json", broad.canonical(graph.manifest()), immutable=True
    )
    report = {
        "policy": POLICY,
        "target": TARGET,
        "verified_cessation_labels_added": 0,
        "source_training_snapshots": len(train),
        "holdout_cutoff_at": cutoff,
        "protected_identity_groups": len(excluded),
        "predictor_columns": list(FEATURE_NAMES),
        "counts": counts(output),
        "by_weak_label": {
            str(label): counts([row for row in output if row["weak_label"] == label])
            for label in (0, 1)
        },
        "decisions": dict(decisions),
        "checked_inputs_sha256": hashes,
        "sha256": {
            p.name: file_digest(p)
            for p in (weak_file, evidence_file, args.output / "identity-groups.json")
        },
    }
    write_json_atomic(args.output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("broad", "reference", "holdout", "proposals", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--exclude-approvals", action="append", default=[], type=Path)
    result = run(parser.parse_args())
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "checked_inputs_sha256"},
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
