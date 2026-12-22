"""Apply evidence-based cessation and maintenance rules to every frozen package."""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import polars as pl
from scripts.audit_model_a_splits import materialize_splits
from scripts.build_d09_weak_outcomes import BLOCKING_REASONS, protected_identities
from scripts.discover_d09_outcomes import discovery_query
from scripts.expand_release_publisher_verification import cached_histories
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import (
    evidence_at,
    json_lines,
    load_json,
    publisher_index,
)
from scripts.run_d09_drive import digest, file_digest, jsonl
from scripts.verify_d09_terminal_releases import (
    INACTIVE,
    manifest_for,
    project_sources,
    publisher_documents,
)
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import package_id
from reposeer.features.release_inactivity import FEATURE_NAMES
from reposeer.maintenance.outcomes import OutcomeReview
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.identity_groups import IdentityGroups

POLICY = "d09-package-maintenance-evidence-v1"
TARGET = "documented_package_maintenance_cessation_12m"
CORE = FEATURE_NAMES[:6]
KEY = ["package_id", "cutoff_at"]
TERMINAL_HINT = re.compile(
    r"no longer (?:being |actively )?(?:maintained|supported)|"
    r"unmaintained|no further (?:updates|releases)|discontinu(?:ed|e support)|"
    r"(?:this|the) (?:project|package|repository) (?:is|has been|was) (?:archived|abandoned|deprecated)|"
    r"stopped maintaining|maintenance (?:ended|has ended|ceased)|end.of.life|"
    r"sunset|final (?:version|release)|handover|new maintainer",
    re.I,
)


def reviewed_reference(root, hashes):
    summary = load_json(root / "summary.json", hashes)
    index = summary["artifact_hashes"]

    def checked(name):
        path = root / name
        return read_checked(path, index[str(path.resolve())], hashes)

    identity = IdentityGroups.from_manifest(json.loads(checked("identity-groups.json")))
    universe = json.loads(checked("reviewed/eligibility.json"))
    strict = pl.read_parquet(checked("reviewed/strict_e0_rows.parquet")).to_dicts()
    audit = load_json(root / "split-audit.json", hashes)
    split, rebuilt = materialize_splits(
        universe,
        strict,
        identity_groups=identity,
        purpose=audit["purpose"],
        **audit["decision_times_utc"],
    )
    if audit != rebuilt:
        raise ValueError("reviewed cohort differs from the frozen split audit")
    reviewed = {
        (row["package_id"], row["cutoff_at"]): (row, name)
        for name, rows in split.items()
        for row in rows
    }
    return reviewed


def read_artifact(root, name, summary, hashes):
    return read_checked(root / name, summary["artifact_sha256"][name], hashes)


def archive_search(root, summary, hashes):
    """Recheck archive response bodies and cohort receipts to establish searched package scope."""
    path = root / "archive-leads.jsonl"
    expected = list(json_lines(read_artifact(root, path.name, summary, hashes)))
    by_digest = defaultdict(list)
    for lead in expected:
        by_digest[lead["archive_response_sha256"]].append(lead)
    covered, notices, found = set(), set(), set()
    for path in sorted((root / "archive").glob("*/receipt.json")):
        receipt = load_json(path, hashes)
        names = set(receipt["names"])
        query_sha = digest(discovery_query(names, headlines=True, by_year=True).encode())
        if (
            Path(receipt["path"]).name != receipt["path"]
            or query_sha != receipt["query_sha256"]
            or query_sha != path.parent.name
        ):
            raise ValueError("invalid archive-search receipt")
        checksum = receipt["content_sha256"]
        body = read_checked(path.parent / receipt["path"], checksum, hashes)
        covered.update(package_id(name) for name in names)
        rows = list(json_lines(body))
        observed = {
            (package_id(row["name"]), row["notice"][0], row["notice"][2], row["notice"][4])
            for row in rows
            if row["name"] in names
        }
        leads = by_digest[checksum]
        if observed != {
            (r["package_id"], r["version"], r["distribution_sha256"], r["excerpt"]) for r in leads
        } or any(row["name"] not in names for row in rows):
            raise ValueError("historical notice catalog differs from its retained search response")
        found.add(checksum)
        notices.update(r["package_id"] for r in leads if TERMINAL_HINT.search(r["excerpt"]))
    if not set(by_digest) <= found or len(covered) != summary["historical_search_packages"]:
        raise ValueError("archive search has missing queries or incomplete cohort accounting")
    return covered, notices


def read_publisher_evidence(manifest, subjects, hashes):
    sources, counts = project_sources(manifest, hashes)
    proof = {}
    for subject, project, provenance in publisher_documents(sources, subjects, hashes, counts):
        try:
            info = project["info"]
            index = publisher_index(subject, project)
            if not index:
                continue
            blocker = INACTIVE in (info.get("classifiers") or []) or bool(
                TERMINAL_HINT.search(info.get("description") or "")
            )
            proof[subject] = (index, provenance, blocker)
        except (ValueError, TypeError, KeyError):
            counts["unusable_project_release_census"] += 1
    return proof, counts


def verified_late_releases(history, publisher, cutoff, horizon):
    if evidence_at(history, publisher, cutoff)[0] != broad.VERIFIED:
        return None, "release_censuses_disagree"
    realized = sorted(
        (upload, version)
        for version, (_, upload, _) in publisher.items()
        if cutoff < upload <= horizon
    )
    late_start = datetime.fromisoformat(horizon) - timedelta(days=90)
    if len({upload[:7] for upload, _ in realized}) < 2 or (
        datetime.fromisoformat(realized[-1][0]) < late_start
    ):
        return None, "insufficient_recent_maintenance_evidence"
    upload, version = realized[-1]
    return {
        "late_release_at": upload,
        "late_release_version": version,
        "months_with_new_versions": len({value[:7] for value, _ in realized}),
    }, None


def classify_snapshot(row, positives, publisher, histories, searched, notice_packages, drafts):
    subject, cutoff, horizon = row["package_id"], row["cutoff_at"], row["horizon_end_at"]
    key = subject, cutoff
    draft = drafts.get(key)
    if event := positives.get(key):
        if draft and draft["suggestion_reason"] in BLOCKING_REASONS:
            return None, "cessation_or_transition_evidence_requires_resolution", {}
        return 1, "publisher_confirmed_cessation", event
    if (
        subject in notice_packages
        or draft
        and (
            draft["suggestion_reason"] in BLOCKING_REASONS
            or draft.get("suggested_label") == 1
            or "archival_or_migration_context_present" in draft["flags"]
        )
    ):
        return None, "cessation_or_transition_evidence_requires_resolution", {}
    if row["label"] == 1:
        return None, "publishing_silence_is_unverified", {}
    if subject not in searched:
        return None, "historical_publisher_notice_search_unavailable", {}
    if subject not in publisher or subject not in histories:
        return None, "complete_cross_source_followup_unavailable", {}
    index, source, blocker = publisher[subject]
    if blocker:
        return None, "publisher_notice_or_inactive_classifier_requires_review", {}
    if source["retrieved_at"] < horizon:
        return None, "publisher_followup_incomplete_at_capture", {}
    proof, reason = verified_late_releases(histories[subject], index, cutoff, horizon)
    if reason is not None:
        return None, reason, {}
    return (
        0,
        "cross_checked_continued_maintenance",
        {
            **proof,
            "publisher_source_sha256": source["sha256"],
            "publisher_available_at": source["retrieved_at"],
        },
    )


def label_record(row, group, label, rule, split, training, evidence):
    return {
        "package_id": row["package_id"],
        "cutoff_at": row["cutoff_at"],
        "horizon_end_at": row["horizon_end_at"],
        "identity_group_id": group,
        "repo_group_id": row["repo_group_id"],
        "split": split,
        "label": label,
        "rule": rule,
        "eligible_for_balanced_research": training and label is not None,
        "strict_model_a_eligible": rule == "existing_independently_reviewed",
        "evidence_json": json.dumps(evidence, sort_keys=True),
        **{name: row[name] for name in CORE},
    }


def balance(rows, seed):
    """Keep one example per identity and match the classes by historical cutoff."""
    grouped = defaultdict(list)
    for row in rows:
        if row["eligible_for_balanced_research"]:
            grouped[row["identity_group_id"]].append(row)
    positive, negative = [], {}

    def month(row):
        year, month_number = map(int, row["cutoff_at"][:7].split("-"))
        return year * 12 + month_number

    def priority(row):
        return (
            not row["strict_model_a_eligible"],
            broad.stable_rank("d09-balanced-cutoff", seed, row["package_id"], row["cutoff_at"]),
        )

    for group, members in sorted(grouped.items()):
        if candidates := [row for row in members if row["label"] == 1]:
            positive.append(min(candidates, key=priority))
        else:
            negative[group] = members
    balanced = []
    for candidate in sorted(positive, key=priority):
        if not negative:
            break
        peer = min(
            (row for members in negative.values() for row in members),
            key=lambda row: (
                row["strict_model_a_eligible"] != candidate["strict_model_a_eligible"],
                abs(month(row) - month(candidate)),
                *priority(row),
            ),
        )
        del negative[peer["identity_group_id"]]
        balanced.extend((candidate, peer))
    return balanced


def load_confirmed(root, hashes):
    summary = load_json(root / "summary.json", hashes)
    events = {
        row["event_id"]: row
        for row in json_lines(
            read_artifact(root, "publisher-retirement-events.jsonl", summary, hashes)
        )
        if row["status"] == "verified_publisher_event"
    }
    cutoffs = {}
    for row in json_lines(
        read_artifact(root, "publisher-retirement-snapshots.jsonl", summary, hashes)
    ):
        event = events[row["event_id"]]
        if (
            event["package_id"] != row["package_id"]
            or not row["cutoff_at"] < event["effective_at"] <= row["horizon_end_at"]
        ):
            raise ValueError("verified publisher event did not match its outcome window")
        cutoffs[(row["package_id"], row["cutoff_at"])] = {
            "event_id": row["event_id"],
            "event_effective_at": event["effective_at"],
        }
    return events, cutoffs


def package_inventory(subjects, records, events):
    by_package = defaultdict(list)
    for record in records:
        by_package[record["package_id"]].append(record)
    event_dates = {}
    for event in events:
        subject, when = event["package_id"], event["effective_at"]
        event_dates[subject] = max(when, event_dates.get(subject, when))
    for subject in sorted(subjects):
        rows = by_package[subject]
        event_at = event_dates.get(subject)
        known = [row for row in rows if row["label"] is not None]
        latest = max(known, key=lambda r: r["cutoff_at"]) if known else None
        if event_at and (latest is None or latest["horizon_end_at"] < event_at):
            yield {
                "package_id": subject,
                "label": 1,
                "reason": "verified_publisher_event",
                "effective_or_cutoff_at": event_at,
                "labeled_snapshots": len(known),
            }
        elif latest:
            evidence = json.loads(latest["evidence_json"])
            when = (
                evidence.get("event_effective_at") or latest["horizon_end_at"]
                if latest["label"] == 1
                else latest["horizon_end_at"]
            )
            yield {
                "package_id": subject,
                "label": latest["label"],
                "reason": latest["rule"],
                "effective_or_cutoff_at": when,
                "labeled_snapshots": len(known),
            }
        else:
            yield {
                "package_id": subject,
                "label": None,
                "reason": "no_supported_outcome" if rows else "no_eligible_snapshot",
                "effective_or_cutoff_at": None,
                "labeled_snapshots": 0,
            }


def balanced_packages(packages, graph, seed):
    sample = balance(
        (
            {
                **row,
                "cutoff_at": row["effective_or_cutoff_at"],
                "identity_group_id": graph.group_for(row["package_id"]),
                "eligible_for_balanced_research": True,
                "strict_model_a_eligible": row["reason"] == "existing_independently_reviewed",
            }
            for row in packages
            if row["label"] is not None
        ),
        seed,
    )
    return [
        {
            key: row[key]
            for key in (
                "package_id",
                "identity_group_id",
                "label",
                "reason",
                "effective_or_cutoff_at",
            )
        }
        for row in sample
    ]


def run(args):
    if args.output_dir.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    summary, manifest = manifest_for(args.broad, "artifact_sha256", hashes)
    graph = broad.BroadIdentityGroups.from_manifest(
        json.loads(read_artifact(args.broad, "identity-groups.json", summary, hashes))
    )
    subjects = set(graph.packages)
    graph, protected, _ = protected_identities(args, graph, hashes)
    reviewed = reviewed_reference(args.reference, hashes)
    events, positives = load_confirmed(args.paired, hashes)
    additional_events = []
    for path in args.exclude_approvals:
        body = read_checked(path, hashes[str(path.resolve())], hashes)
        for line in body.splitlines():
            review = OutcomeReview.model_validate_json(line)
            additional_events.extend(
                {"package_id": review.package_id, "effective_at": event.effective_at}
                for event in review.official_events
                if event.cessation_confirmed and event.revoked_at is None
            )
    expansion, catalog = manifest_for(args.expansion, "artifact_sha256", hashes)
    searched, notice_packages = archive_search(args.expansion, expansion, hashes)
    notice_packages.update(event["package_id"] for event in events.values())
    notice_packages.update(event["package_id"] for event in additional_events)
    for directory in (*args.publisher_sources, args.expansion):
        sources = (
            catalog
            if directory == args.expansion
            else manifest_for(directory, "artifact_sha256", hashes)[1]
        )
        for path, checksum in sources.items():
            if manifest.setdefault(path, checksum) != checksum:
                raise ValueError(f"conflicting source revisions: {path}")
    features = pl.read_parquet(read_artifact(args.broad, "features.parquet", summary, hashes))
    pool = set(features.filter(pl.col("label") == 0)["package_id"]) & searched - notice_packages
    publisher, source_counts = read_publisher_evidence(manifest, pool, hashes)
    print(f"Checked {len(publisher):,} publisher censuses for continued maintenance", flush=True)
    histories = cached_histories(manifest, set(publisher), hashes)
    proposals = load_json(args.proposals / "summary.json", hashes)
    drafts = {
        (row["package_id"], row["cutoff_at"]): row
        for row in json_lines(
            read_checked(args.proposals / "draft-labels.jsonl", proposals["drafts_sha256"], hashes)
        )
    }

    holdout = load_json(args.holdout / "manifest.json", hashes)
    queue = read_checked(args.holdout / "review-queue.jsonl", holdout["queue_sha256"], hashes)
    blocked = {graph.group_for(row["package_id"]) for row in json_lines(queue)}
    blocked.update(
        graph.group_for(p) for p in features.filter(pl.col("split") != "train")["package_id"]
    )
    blocked.update(
        graph.group_for(p) for (p, _), (_, split) in reviewed.items() if split != "train"
    )
    rows = []
    for row in features.iter_rows(named=True):
        key = row["package_id"], row["cutoff_at"]
        if key in reviewed:
            continue
        group = graph.group_for(row["package_id"])
        label, rule, evidence = classify_snapshot(
            row, positives, publisher, histories, searched, notice_packages, drafts
        )
        training = row["split"] == "train" and group not in protected and group not in blocked
        rows.append(label_record(row, group, label, rule, row["split"], training, evidence))
    for row, split in reviewed.values():
        group = graph.group_for(row["package_id"])
        rows.append(
            label_record(
                row,
                group,
                row["label"],
                "existing_independently_reviewed",
                split,
                split == "train" and group not in blocked,
                {
                    "label_available_at": row["label_available_at"],
                    "event_effective_at": row["event_effective_at"],
                },
            )
        )
    if len(rows) != len({(row["package_id"], row["cutoff_at"]) for row in rows}):
        raise ValueError("duplicate package cutoffs in label output")
    packages = list(package_inventory(subjects, rows, [*events.values(), *additional_events]))
    balanced = balance(rows, args.seed)
    package_sample = balanced_packages(packages, graph, args.seed)
    output = args.output_dir
    output.mkdir(parents=True)
    snapshots = pl.DataFrame(rows, schema_overrides={"label": pl.Int8})
    snapshots.write_parquet(output / "snapshot-labels.parquet")
    atomic_bytes(output / "package-status.jsonl", jsonl(packages))
    atomic_bytes(output / "balanced-package-review.jsonl", jsonl(package_sample))
    columns = [
        *KEY,
        "horizon_end_at",
        "identity_group_id",
        "repo_group_id",
        "label",
        "rule",
        "strict_model_a_eligible",
        *CORE,
    ]
    balanced_frame = (
        pl.DataFrame(balanced, schema_overrides={"label": pl.Int8})
        if balanced
        else snapshots.head(0)
    )
    balanced_frame.select(columns).write_parquet(output / "balanced-training.parquet")
    write_json_atomic(output / "source-manifest.json", hashes)
    report = {
        "policy": POLICY,
        "target": TARGET,
        "seed": args.seed,
        "cohort_packages": len(subjects),
        "searched_historical_packages": len(searched),
        "publisher_censuses_checked": len(publisher),
        "publisher_source_counts": dict(source_counts),
        "publisher_events": len(events),
        "package_status_counts": dict(Counter(str(row["label"]) for row in packages)),
        "snapshot_counts": dict(Counter(str(row["label"]) for row in rows)),
        "snapshot_rules": dict(Counter(row["rule"] for row in rows)),
        "balanced_split_counts": dict(Counter(str(row["label"]) for row in balanced)),
        "balanced_package_review_counts": dict(
            Counter(str(row["label"]) for row in package_sample)
        ),
        "balanced_package_review_training_eligible": False,
        "balanced_rules": dict(Counter(row["rule"] for row in balanced)),
        "balanced_identity_groups": len({row["identity_group_id"] for row in balanced}),
        "minimum_train_cutoff": min((row["cutoff_at"] for row in balanced), default=None),
        "maximum_train_cutoff": max((row["cutoff_at"] for row in balanced), default=None),
        "predictor_columns": list(CORE),
        "new_strict_outcome_approvals": 0,
        "artifact_sha256": {p.name: file_digest(p) for p in output.iterdir() if p.is_file()},
    }
    write_json_atomic(output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("broad", "reference", "holdout", "paired", "expansion", "proposals", "output-dir"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("publisher-sources", "exclude-approvals"):
        parser.add_argument(f"--{name}", type=Path, action="append", default=[])
    parser.add_argument("--seed", type=int, default=42)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
