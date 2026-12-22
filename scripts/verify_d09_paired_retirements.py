"""Verify package retirement publications against paired PyPI and historical sources."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

import polars as pl
from scripts.collect_d09_pilot import provider_time
from scripts.expand_release_publisher_verification import cached_histories
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import evidence_at, json_lines, publisher_index
from scripts.run_d09_drive import file_digest, jsonl
from scripts.verify_d09_evidence import rounded_up_time
from scripts.verify_d09_terminal_releases import (
    INACTIVE,
    check_candidate,
    cite,
    manifest_for,
    version_identity,
)
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import checked_timestamp, format_utc_timestamp, package_id
from reposeer.modeling import release_inactivity_broad as broad

POLICY = "d09-paired-publisher-retirement-v1"
ENDED = re.compile(r"(?im)^[ \t>*#-]*(This package is no longer being maintained\.)")
RENAME = re.compile(r"(?i)The `(?P<old>[a-z0-9._-]+)` was renamed \[`(?P<new>[a-z0-9._-]+)`\]")
SUPPORT_ENDED = re.compile(
    r"(?i)This package is no longer supported, please \*\*migrate to `(?P<new>[a-z0-9._-]+)`"
)


def notice(description, subject, version, day, classifiers):
    if INACTIVE not in classifiers:
        return "ambiguous_terminal_language", []
    if start := ENDED.search(description[:600]):
        heading = re.search(
            rf"(?m)^#+\s+{re.escape(version)} \({re.escape(day)}\)\s*$", description
        )
        if heading and (repeat := ENDED.search(description, heading.end(), heading.end() + 500)):
            return "dated_terminal_package_changelog", [cite(start), cite(heading), cite(repeat)]
    rename = RENAME.search(description[:700])
    support = SUPPORT_ENDED.search(description[:900])
    if (
        rename
        and support
        and package_id(rename["old"]) == subject
        and package_id(rename["new"]) == package_id(support["new"]) != subject
    ):
        return "explicit_old_package_retirement", [cite(rename), cite(support)]
    return "ambiguous_terminal_language", []


def valid_release(source, subject, manifest, hashes):
    version = version_identity(source["url"], subject)
    if (
        not version
        or version != source["version"]
        or manifest.get(source["path"]) != source["content_sha256"]
    ):
        raise ValueError("unanchored or out-of-scope exact publisher version")
    payload = json.loads(read_checked(Path(source["path"]), source["content_sha256"], hashes))
    if package_id(payload["info"]["name"]) != subject or payload["info"]["version"] != version:
        raise ValueError("publisher response package/version mismatch")
    return payload


def verify_pair(row, manifest, archive_leads, history, hashes):
    subject = row["package_id"]
    if row["status"] != "paired":
        return {"package_id": subject, "status": "abstained", "reasons": [row["status"]]}
    sources = {key: row[key] for key in ("project", "current_release", "previous_release")}
    project_source = sources["project"]
    if manifest.get(project_source["path"]) != project_source["content_sha256"]:
        raise ValueError("unanchored PyPI project response")
    project = json.loads(
        read_checked(Path(project_source["path"]), project_source["content_sha256"], hashes)
    )
    current_source, previous = sources["current_release"], sources["previous_release"]
    current = valid_release(current_source, subject, manifest, hashes)
    valid_release(previous, subject, manifest, hashes)
    version, prior = current_source["version"], previous["version"]
    if version != project["info"]["version"]:
        return {
            "package_id": subject,
            "status": "abstained",
            "reasons": ["terminal_version_not_project_current"],
        }
    proof = {
        "url": project_source["url"],
        "path": project_source["path"],
        "sha256": project_source["content_sha256"],
        "retrieved_at": project_source["retrieved_at"],
    }
    refs = {
        (subject, prior): {
            (
                checked_timestamp(previous["retrieved_at"]),
                previous["path"],
                previous["content_sha256"],
                previous["url"],
            )
        }
    }
    result = check_candidate(subject, project, proof, history, refs, hashes, classifier=notice)
    if result is None or result["status"] != "passes_shadow_checks":
        return {
            "package_id": subject,
            "status": "abstained",
            "reasons": result["reasons"] if result else ["no_direct_retirement_statement"],
        }
    try:
        pinned = publisher_index(subject, {**current, "releases": {version: current["urls"]}})[
            version
        ]
        release = result["archive_terminal_release"]
        uploads = {
            (
                format_utc_timestamp(provider_time(file["upload_time_iso_8601"])),
                file["digests"]["sha256"],
            ): rounded_up_time(provider_time(file["upload_time_iso_8601"]))
            for file in current["urls"]
        }
        lead = next(
            lead
            for lead in archive_leads.get(subject, [])
            if lead["version"] == version
            and (lead["uploaded_at"], lead["distribution_sha256"]) in uploads
            and any(
                re.sub(r"\s+", " ", c["quote"]).strip() in re.sub(r"\s+", " ", lead["excerpt"])
                for c in result["citations"]
                if len(c["quote"].strip()) > 30
            )
        )
        when = uploads[lead["uploaded_at"], lead["distribution_sha256"]]
        if (
            pinned[0] != release["uploaded_at"]
            or release["sha256"] not in pinned[2]
            or when[:10] != result["candidate_effective_at"][:10]
            or checked_timestamp(current_source["retrieved_at"]) < when
            or current["info"]["description"] != project["info"]["description"]
        ):
            raise ValueError("official version evidence disagrees")
    except (KeyError, StopIteration, ValueError):
        return {
            "package_id": subject,
            "status": "abstained",
            "reasons": ["historical_publication_not_corroborated"],
        }
    return {
        **result,
        "version_first_upload_at": pinned[0],
        "policy": POLICY,
        "event_type": "publisher_package_retirement",
        "status": "verified_publisher_event",
        "effective_at": when,
        "sources": sources,
        "historical_notice": lead,
        "label": None,
        "strict_training_eligible": False,
    }


def run(args):
    if args.output_dir.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    summary, broad_manifest = manifest_for(args.broad, "artifact_sha256", hashes)
    followup, followup_manifest = manifest_for(args.followup, "artifact_sha256", hashes)
    path = args.followup / "followup-queue.jsonl"
    rows = list(json_lines(read_checked(path, followup["artifact_sha256"][path.name], hashes)))
    expansion = json.loads((args.expansion / "summary.json").read_bytes())
    path = args.expansion / "archive-leads.jsonl"
    archive_leads = {}
    for row in json_lines(read_checked(path, expansion["artifact_sha256"][path.name], hashes)):
        archive_leads.setdefault(row["package_id"], []).append(row)
    histories = cached_histories(broad_manifest, {row["package_id"] for row in rows}, hashes)
    reviewed = [
        verify_pair(
            row, followup_manifest, archive_leads, histories.get(row["package_id"], []), hashes
        )
        for row in rows
    ]
    events = {
        row["package_id"]: row for row in reviewed if row["status"] == "verified_publisher_event"
    }
    protocol_path = args.broad / "protocol.json"
    protocol = json.loads(
        read_checked(protocol_path, summary["artifact_sha256"][protocol_path.name], hashes)
    )
    path = args.broad / "train.parquet"
    read_checked(path, summary["artifact_sha256"][path.name], hashes)
    train = pl.read_parquet(
        path, columns=["package_id", "cutoff_at", "horizon_end_at", "repo_group_id"]
    )
    publisher = {
        subject: publisher_index(
            subject, json.loads(Path(event["publisher_evidence"]["path"]).read_bytes())
        )
        for subject, event in events.items()
    }
    candidates = []
    for row in train.filter(pl.col("package_id").is_in(list(events))).iter_rows(named=True):
        subject, cutoff = row["package_id"], row["cutoff_at"]
        event = events[subject]
        horizon = row["horizon_end_at"]
        if (
            cutoff < event["effective_at"] <= horizon < protocol["archive_window_end_exclusive"]
            and horizon <= event["publisher_evidence"]["retrieved_at"]
            and evidence_at(histories[subject], publisher[subject], cutoff)[0] == broad.VERIFIED
        ):
            candidates.append(
                {
                    **row,
                    "event_id": event["event_id"],
                    "suggested_label": 1,
                    "label": None,
                    "strict_training_eligible": False,
                }
            )
    output = args.output_dir
    output.mkdir(parents=True)
    atomic_bytes(output / "publisher-retirement-events.jsonl", jsonl(reviewed))
    atomic_bytes(output / "publisher-retirement-snapshots.jsonl", jsonl(candidates))
    write_json_atomic(output / "source-manifest.json", hashes)
    report = {
        "policy": POLICY,
        "reviewed_packages": len(rows),
        "verified_publisher_events": len(events),
        "candidate_training_snapshots": len(candidates),
        "candidate_snapshots_with_dataset_repo_id": sum(
            r["repo_group_id"] is not None for r in candidates
        ),
        "strict_outcome_approvals": 0,
        "abstentions": dict(
            Counter(
                reason
                for row in reviewed
                if row["status"] == "abstained"
                for reason in row["reasons"]
            )
        ),
        "artifact_sha256": {p.name: file_digest(p) for p in output.iterdir() if p.is_file()},
    }
    write_json_atomic(output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("broad", "followup", "expansion", "output-dir"):
        parser.add_argument(f"--{key}", required=True, type=Path)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
