"""Reconstruct causal, explicitly partial GitHub activity signals from D09 archives.

The mapping collector did not collect complete commit/issue/PR histories.
Use checked retained GH Archive event bodies with original publication times,
plus a separately receipt-checked, lagged repository-name monthly census.
These signals are NOT complete CORE activity counts or cessation labels.
"""

import argparse
import hashlib
import json
import re
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

import polars as pl
from scripts import run_d09_drive as drive
from scripts.collect_d09_batch import ACTIVITY_TYPES, sql_list, sql_time
from scripts.collect_d09_pilot import provider_time
from scripts.prepare_release_inactivity_broad import collector_roots, json_lines, load_json
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    repo_id,
)

SCHEMA = "d09-archive-observed-activity-v1"
RAW_FEATURES = (
    "archive_observed_events_12m", "archive_observed_hours_12m",
    "archive_observed_push_events_3m", "archive_observed_push_events_6m", "archive_observed_push_events_12m",
    "archive_observed_commit_shas_12m", "archive_observed_push_actors_12m",
    "archive_observed_issue_opened_12m", "archive_observed_issue_closed_12m",
    "archive_observed_pr_opened_12m", "archive_observed_pr_merged_12m",
)
MONTHLY_FEATURES = (
    "archive_lagged_name_events_3m", "archive_lagged_name_events_6m",
    "archive_lagged_name_events_12m", "archive_lagged_name_active_months_12m",
)
FEATURE_NAMES = RAW_FEATURES + MONTHLY_FEATURES
REPO_QUERY = re.compile(
    r"WHERE event_type IN \(([^)]*)\) AND repo_name IN \(([^)]*)\)\s+"
    r"AND created_at >= toDateTime64\('([^']+)', 3, 'UTC'\) "
    r"AND created_at <= toDateTime64\('([^']+)', 3, 'UTC'\)"
)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def read_checked(path, digest, hashes):
    body = path.read_bytes()
    if sha(body) != digest:
        raise ValueError(f"source checksum differs: {path}")
    key = str(path.resolve())
    if hashes.setdefault(key, digest) != digest:
        raise ValueError(f"source changed: {path}")
    return body


def batch_manifest(input_manifest):
    result = defaultdict(dict)
    for path, digest in input_manifest.items():
        parts = PureWindowsPath(path).parts
        if "batches" in parts:
            i = parts.index("batches")
            result[parts[i + 1]][Path(*parts[i + 2:])] = digest
    return result


def locate_batch(batch, expected, roots):
    # The original collector is an independent retained source. Match the
    # frozen cohort and evidence body to the audit before reading from it.
    markers = (Path("cohort.json"), Path("verification/mapping_evidence.jsonl"))
    for root in roots:
        directory = root / "batches" / batch
        try:
            if all(drive.file_digest(directory / marker) == expected[marker] for marker in markers):
                return directory
        except (OSError, KeyError):
            continue
    raise ValueError(f"no collector matches the audited batch {batch}")


def audited_mappings(review, roots, hashes):
    summary = load_json(review / "summary.json", hashes)
    if summary["status"] != "ready_for_review":
        raise ValueError("review is not ready")
    result, batch_rows = {}, []
    for plan in summary["plans"]:
        audit = review / "plans" / plan["name"] / "audit"
        ready = load_json(audit.parent / "audit-ready.json", hashes)
        meta = json.loads(read_checked(audit / "summary.json", ready["summary_sha256"], hashes))
        manifest = batch_manifest(load_json(audit / "input-manifest.json", hashes)["sha256_by_path"])
        for batch in meta["audited_batches"]:
            expected = manifest[batch]
            root = locate_batch(batch, expected, roots[plan["name"]])
            body_path = Path("verification/mapping_evidence.jsonl")
            body = read_checked(root / body_path, expected[body_path], hashes)
            rows = list(json_lines(body))
            batch_rows.append((root, expected, rows))
            for row in rows:
                if row["status"] != "mapping_sources_matched":
                    continue
                key = row["package_id"], checked_timestamp(row["cutoff_at"])
                if checked_timestamp(row["evidence_available_at"]) > key[1]:
                    raise ValueError("mapping evidence is later than cutoff")
                if key in result and result[key]["repo_group_id"] != row["repo_group_id"]:
                    raise ValueError("conflicting verified repository")
                result[key] = row
    if len(result) != summary["totals"]["verified_package_cutoff_mappings"]:
        raise ValueError("mapping population differs from review")
    return result, batch_rows


def normalize_event(row, published, hour):
    """Project raw archive events to observed, never inferred, activity."""
    at = rounded_up_time(provider_time(row["created_at"]))
    if at > published:
        # A malformed publication receipt must not certify availability.
        return None
    repository = repo_id(str(row["repo"]["id"]))
    payload = row.get("payload") or {}
    kind = row["type"]
    actor = row.get("actor") or {}
    actor_id = str(actor["id"]) if actor.get("id") is not None else None
    result = {"id": str(row["id"]), "repo_group_id": repository, "event_at": at, "available_at": published,
              "hour": hour, "kind": kind, "actor_id": actor_id, "action": payload.get("action"),
              "merged": bool((payload.get("pull_request") or {}).get("merged") is True), "commit_shas": []}
    if kind == "PushEvent":
        result["commit_shas"] = sorted({c["sha"] for c in (payload.get("commits") or [])
                                         if isinstance(c, dict) and re.fullmatch(r"[0-9a-f]{40}", str(c.get("sha", "")))})
    return result


def archive_events(batch_rows, wanted, hashes):
    events = defaultdict(dict)
    checked = set()
    counts = Counter()
    for index, (root, expected, rows) in enumerate(batch_rows, 1):
        for row in rows:
            source = row.get("archive_source")
            if not source:
                continue
            relative = Path("verification") / source["path"]
            digest = source["content_sha256"]
            if relative not in expected or expected[relative] != digest:
                # Not all failed mapping attempts have audited archive material.
                counts["unanchored_receipt_references"] += 1
                continue
            revision = source["revision"]
            published = rounded_up_time(provider_time(revision["timeCreated"]))
            hour = revision["name"]
            key = digest, revision["generation"], hour
            if key in checked:
                continue
            checked.add(key)
            body = read_checked(root / relative, digest, hashes)
            counts["checked_archive_bodies"] += 1
            names = {name.casefold() for name in source["names"]}
            # Older audited receipts did not record the filter's event types.
            # They still prove individual retained events, never event absence.
            kinds = set(source.get("identity_event_types", ()))
            if not kinds:
                counts["legacy_receipts_without_event_type_filter"] += 1
            for item in json_lines(body):
                if item["repo"]["name"].casefold() not in names or (kinds and item["type"] not in kinds):
                    raise ValueError("retained event outside archive filter")
                event = normalize_event(item, published, hour)
                if event is None:
                    counts["events_after_publication_excluded"] += 1
                    continue
                repository = event["repo_group_id"]
                if repository not in wanted:
                    continue
                previous = events[repository].get(event["id"])
                if previous is None:
                    events[repository][event["id"]] = event
                else:
                    # The same immutable event may be retained by many queries.
                    fields = ("event_at", "kind", "actor_id", "action", "merged", "commit_shas")
                    if any(previous[f] != event[f] for f in fields):
                        raise ValueError("conflicting retained event revisions")
                    if event["available_at"] < previous["available_at"]:
                        events[repository][event["id"]] = event
                counts["raw_events_read"] += 1
        if index % 20 == 0:
            print(f"Checked raw event sources for {index}/{len(batch_rows)} batches", flush=True)
    return {r: sorted(v.values(), key=lambda x: x["event_at"]) for r, v in events.items()}, counts


def month_number(value):
    year, month = divmod(int(value), 100)
    if not 1 <= month <= 12:
        raise ValueError("invalid archive month")
    return year * 12 + month - 1


def month_at(timestamp):
    return month_number(timestamp[:7].replace("-", ""))


def query_tokens(text):
    tokens = text.split(", ")
    if any(not re.fullmatch(r"'[A-Za-z0-9_.\-/]+'", token) for token in tokens):
        raise ValueError("unrecognized archived repository query")
    return {token[1:-1] for token in tokens}


def checked_monthly_queries(batch_rows, hashes):
    """Read name-level event counts; receipt-checked but not an audited full-ID census."""
    values, coverage, duplicates, counts = {}, defaultdict(list), set(), Counter()
    for index, (root, _, _) in enumerate(batch_rows, 1):
        for meta in sorted(root.glob("shard-*/sources/repo-names-*.json")):
            body = meta.read_bytes()
            receipt = json.loads(body)
            query = receipt["query"]
            match = REPO_QUERY.search(query)
            if sha(query.encode()) != receipt["query_sha256"] or not match:
                raise ValueError("repository monthly query receipt differs")
            types = query_tokens(match[1])
            if types != set(ACTIVITY_TYPES):
                counts["other_event_type_queries_skipped"] += 1
                continue
            names = query_tokens(match[2])
            start, end = month_at(match[3]), month_at(match[4])
            first = checked_timestamp(match[3].replace(" ", "T") + "Z")
            last = checked_timestamp(match[4].replace(" ", "T") + "Z")
            if (not match[3].endswith("-01 00:00:00.000") or not match[4].endswith("23:59:59.999")
                    or int(last[8:10]) != monthrange(int(last[:4]), int(last[5:7]))[1]
                    or checked_timestamp(receipt["retrieved_at"]) <= last):
                raise ValueError("monthly query does not cover whole calendar months")
            expected_query = f"""SELECT repo_name, repo_id, toYYYYMM(created_at, 'UTC') AS month, count() AS events
FROM github.events
WHERE event_type IN ({sql_list(types)}) AND repo_name IN ({sql_list(names)})
  AND created_at >= {sql_time(first)} AND created_at <= {sql_time(last)}
GROUP BY repo_name, repo_id, month
ORDER BY repo_name, repo_id, month
FORMAT JSONEachRow"""
            if query != expected_query:
                raise ValueError("monthly query contains an unexpected projection or filter")
            raw_path = meta.parent.parent / receipt["path"]
            if raw_path.parent != meta.parent:
                raise ValueError("monthly query body outside source directory")
            raw = read_checked(raw_path, receipt["content_sha256"], hashes)
            hashes[str(meta.resolve())] = sha(body)
            counts["checked_monthly_queries"] += 1
            for name in names:
                coverage[name.casefold()].append((start, end))
            for row in json_lines(raw):
                if row["repo_name"] not in names:
                    raise ValueError("monthly response outside requested repository names")
                month = month_number(row["month"])
                count = int(row["events"])
                if not start <= month <= end or count <= 0:
                    raise ValueError("monthly response outside requested coverage")
                key = repo_id(str(row["repo_id"])), row["repo_name"], month
                if values.setdefault(key, count) != count:
                    duplicates.add(key)
        if index % 40 == 0:
            print(f"Checked monthly query receipts for {index}/{len(batch_rows)} batches", flush=True)
    by_repo = defaultdict(dict)
    for (repository, name, month), count in values.items():
        key = name.casefold(), month
        if (repository, name, month) in duplicates or by_repo[repository].get(key) is None and key in by_repo[repository]:
            by_repo[repository][key] = None
        else:
            by_repo[repository][key] = by_repo[repository].get(key, 0) + count
    counts["conflicting_monthly_cells"] = len(duplicates)
    return by_repo, coverage, counts


def activity_at(events, monthly, coverage, repository, name, cutoff):
    output = dict.fromkeys(FEATURE_NAMES)
    # Event publication, not merely event date, governs cutoff eligibility.
    recent = [e for e in events.get(repository, ()) if add_calendar_months(cutoff, -12) < e["event_at"] <= cutoff
              and e["available_at"] <= cutoff]
    if recent:
        push = [e for e in recent if e["kind"] == "PushEvent"]
        output.update(
            archive_observed_events_12m=len(recent),
            archive_observed_hours_12m=len({e["hour"] for e in recent}),
            archive_observed_commit_shas_12m=len({sha for e in push for sha in e["commit_shas"]}),
            archive_observed_push_actors_12m=len({e["actor_id"] for e in push if e["actor_id"] is not None}),
            archive_observed_issue_opened_12m=sum(e["kind"] == "IssuesEvent" and e["action"] == "opened" for e in recent),
            archive_observed_issue_closed_12m=sum(e["kind"] == "IssuesEvent" and e["action"] == "closed" for e in recent),
            archive_observed_pr_opened_12m=sum(e["kind"] == "PullRequestEvent" and e["action"] == "opened" for e in recent),
            archive_observed_pr_merged_12m=sum(e["kind"] == "PullRequestEvent" and e["action"] == "closed" and e["merged"] for e in recent),
        )
        for n in (3, 6, 12):
            window = [e for e in recent if e["event_at"] > add_calendar_months(cutoff, -n)]
            if window:
                output[f"archive_observed_push_events_{n}m"] = sum(e["kind"] == "PushEvent" for e in window)
    # Only whole months ending before the cutoff month. This is a
    # conservative retrospective proxy, not event-level availability proof.
    name = name.casefold()
    end = month_at(cutoff) - 1
    for n in (3, 6, 12):
        start = end - n + 1
        if not any(a <= start and end <= b for a, b in coverage.get(name, ())):
            continue
        cells = [monthly.get(repository, {}).get((name, month), 0) for month in range(start, end + 1)]
        if any(value is None for value in cells):
            continue
        output[f"archive_lagged_name_events_{n}m"] = sum(cells)
        if n == 12:
            output["archive_lagged_name_active_months_12m"] = sum(v > 0 for v in cells)
    return output


def mapping_for(mappings, subject, cutoff):
    mapping = mappings.get((subject, cutoff))
    # The broad test is one millisecond inside the exclusive calendar end.
    if mapping is None and cutoff.endswith("23:59:59.998Z"):
        mapping = mappings.get((subject, cutoff[:-4] + "999Z"))
    if mapping and mapping["evidence_available_at"] <= cutoff:
        return mapping
    return None


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    mappings, batch_rows = audited_mappings(args.review_dir.resolve(), collector_roots(args.collector), hashes)
    print(f"Checked {len(mappings)} mapping landmarks; indexing activity", flush=True)
    events, raw_counts = archive_events(batch_rows, {r["repo_group_id"] for r in mappings.values()}, hashes)
    monthly, coverage, monthly_counts = checked_monthly_queries(batch_rows, hashes)
    output.mkdir(parents=True)
    records = []
    cache = {}

    def get(subject, cutoff):
        mapping = mapping_for(mappings, subject, cutoff)
        if not mapping:
            return {"package_id": subject, "cutoff_at": cutoff, "activity_repo_group_id": None,
                    "activity_mapping_available_at": None, **dict.fromkeys(FEATURE_NAMES)}
        key = mapping["repo_group_id"], mapping["repo_url"][19:].casefold(), cutoff
        if key not in cache:
            cache[key] = activity_at(events, monthly, coverage, *key)
        return {"package_id": subject, "cutoff_at": cutoff, "activity_repo_group_id": key[0],
                "activity_mapping_available_at": mapping["evidence_available_at"], **cache[key]}

    for subject, cutoff in sorted(mappings):
        records.append(get(subject, cutoff))
    override = dict.fromkeys(FEATURE_NAMES, pl.Int64) | {"activity_repo_group_id": pl.String, "activity_mapping_available_at": pl.String}
    frame = pl.DataFrame(records, schema_overrides=override)
    frame.write_parquet(output / "mapped-activity.parquet")
    result = {"schema": SCHEMA, "mapped_landmarks": frame.height,
              "mapped_packages": frame["package_id"].n_unique(),
              "events_unique": sum(len(v) for v in events.values()), "repositories_with_raw_events": len(events),
              "raw_source_audit": dict(raw_counts), "monthly_source_audit": dict(monthly_counts),
              "nonnull_mapped_features": {name: frame.height - frame[name].null_count() for name in FEATURE_NAMES},
              "full_core_activity_coverage_certified": False, "scope": "partial public archive observations; lagged name counts; no exact CORE totals"}
    if args.broad_dataset:
        data = args.broad_dataset.resolve()
        summary = load_json(data / "summary.json", hashes)
        path = data / "features.parquet"
        read_checked(path, summary["artifact_sha256"][path.name], hashes)
        original = pl.read_parquet(path)
        additions = pl.DataFrame([get(r["package_id"], r["cutoff_at"])
                                  for r in original.select("package_id", "cutoff_at").iter_rows(named=True)], schema_overrides=override)
        combined = original.join(additions, on=["package_id", "cutoff_at"], how="left", validate="1:1")
        combined.write_parquet(output / "broad-with-activity.parquet")
        result["broad_rows"] = combined.height
        result["broad_nonnull_features"] = {name: combined.height - combined[name].null_count() for name in FEATURE_NAMES}
        result["broad_split_activity"] = {
            split: {
                "rows": part.height, "mapped": part["activity_repo_group_id"].is_not_null().sum(),
                "with_raw_activity": part[RAW_FEATURES[0]].is_not_null().sum(),
                "with_monthly_activity": part[MONTHLY_FEATURES[2]].is_not_null().sum(),
            } for split in ("train", "validation", "test") for part in [combined.filter(pl.col("split") == split)]
        }
    result["generated_at"] = format_utc_timestamp(datetime.now(UTC))
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result["artifact_sha256"] = {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--collector", action="append", required=True)
    parser.add_argument("--broad-dataset", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
