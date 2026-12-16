"""Plan/resume broader repo-ID GitHub public-event queries for historical cutoffs.

These are lagged event-census proxies (push sizes/actors, issue and PR events);
they do not certify complete unique commits, human contributors, or CORE coverage.
"""

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

import polars as pl
from scripts import run_d09_drive as drive
from scripts.collect_d09_batch import parse_rows, query_rows, sql_list, sql_time
from scripts.collect_d09_pilot import stored_source_matches
from tools.coordination._common import atomic_bytes

from reposeer.collection.http.client import HTTPClient
from reposeer.contracts.identity import (
    add_calendar_months,
    format_utc_timestamp,
    parse_repo_id,
    repo_id,
)
from reposeer.features.release_inactivity import dt

COLUMNS = {"repo_id", "event_type", "created_at", "file_time", "actor_login", "action", "merged", "push_distinct_size"}
FIELDS = ("push_events_3m", "push_events_6m", "push_events_12m", "reported_push_distinct_commits_12m",
          "distinct_push_actors_12m", "issue_opened_events_12m", "issue_closed_events_12m",
          "pr_opened_events_12m", "pr_merged_events_12m")


def activity_query(cutoff, repo_ids):
    start = add_calendar_months(cutoff, -12)
    guard = format_utc_timestamp(dt(cutoff) - timedelta(days=2))
    return f"""SELECT repo_id,
  countIf(event_type = 'PushEvent' AND created_at > {sql_time(add_calendar_months(cutoff, -3))}) AS push_events_3m,
  countIf(event_type = 'PushEvent' AND created_at > {sql_time(add_calendar_months(cutoff, -6))}) AS push_events_6m,
  countIf(event_type = 'PushEvent') AS push_events_12m,
  sumIf(push_distinct_size, event_type = 'PushEvent') AS reported_push_distinct_commits_12m,
  uniqExactIf(actor_login, event_type = 'PushEvent' AND actor_login != '') AS distinct_push_actors_12m,
  countIf(event_type = 'IssuesEvent' AND toString(action) = 'opened') AS issue_opened_events_12m,
  countIf(event_type = 'IssuesEvent' AND toString(action) = 'closed') AS issue_closed_events_12m,
  countIf(event_type = 'PullRequestEvent' AND toString(action) = 'opened') AS pr_opened_events_12m,
  countIf(event_type = 'PullRequestEvent' AND toString(action) = 'closed' AND merged = 1) AS pr_merged_events_12m
FROM github.github_events
WHERE repo_id IN ({sql_list(map(parse_repo_id, repo_ids))})
  AND event_type IN ('PushEvent', 'IssuesEvent', 'PullRequestEvent')
  AND created_at > {sql_time(start)} AND created_at <= {sql_time(cutoff)}
  AND file_time <= {sql_time(guard)}
GROUP BY repo_id ORDER BY repo_id
FORMAT JSONEachRow"""


def plan_jobs(frame, batch_size):
    subjects = defaultdict(set)
    for row in frame.iter_rows(named=True):
        subjects[row["cutoff_at"]].add(row["activity_repo_group_id"])
    jobs = []
    for cutoff, repos in sorted(subjects.items()):
        values = sorted(repos)
        for i in range(0, len(values), batch_size):
            selected = values[i:i + batch_size]
            sql = activity_query(cutoff, selected)
            identifier = hashlib.sha256(sql.encode()).hexdigest()
            jobs.append({"job_id": identifier, "cutoff_at": cutoff, "repo_ids": selected, "sql": sql})
    return jobs


def checked_rows(job, rows):
    seen, result = set(), []
    for row in rows:
        subject = repo_id(str(row["repo_id"]))
        if subject not in job["repo_ids"] or subject in seen:
            raise ValueError("duplicate or unexpected repository in aggregate response")
        seen.add(subject)
        values = {name: int(row[name]) for name in FIELDS}
        if any(v < 0 for v in values.values()):
            raise ValueError("invalid aggregate count")
        result.append({"repo_group_id": subject, "cutoff_at": job["cutoff_at"], "coverage": "lagged_public_event_query", **values})
    for subject in set(job["repo_ids"]) - seen:
        result.append({"repo_group_id": subject, "cutoff_at": job["cutoff_at"], "coverage": "no_returned_repository_row",
                       **dict.fromkeys(FIELDS)})
    return result


def run(args):
    if not 1 <= args.batch_size <= 100 or not 1 <= args.max_queries <= 200:
        raise ValueError("queries require a bounded batch size and live budget")
    source = args.activity_dir.resolve()
    summary = json.loads((source / "summary.json").read_bytes())
    path = source / "mapped-activity.parquet"
    if drive.file_digest(path) != summary["artifact_sha256"][path.name]:
        raise ValueError("mapped activity artifact changed")
    frame = pl.read_parquet(path, columns=["cutoff_at", "activity_repo_group_id"]).drop_nulls().unique()
    jobs = plan_jobs(frame, args.batch_size)
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    plan = drive.jsonl(jobs)
    plan_path = output / "query-plan.jsonl"
    if plan_path.exists() and plan_path.read_bytes() != plan:
        raise ValueError("existing activity query plan differs; use a fresh directory")
    if not plan_path.exists():
        atomic_bytes(plan_path, plan)
    executed, errors, material = 0, [], []
    if args.execute:
        try:
            with HTTPClient(timeout=60, max_retries=1) as http:
                (output / "preflight").mkdir(exist_ok=True)
                schema = query_rows(http, output / "preflight", "schema", "DESCRIBE TABLE github.github_events FORMAT JSONEachRow")
                if not COLUMNS <= {r["name"] for r in schema}:
                    raise ValueError("archive table does not expose required aggregate columns")
                for job in jobs:
                    directory = output / "queries" / job["job_id"]
                    checkpoint = directory / "checked-rows.json"
                    receipt_path = directory / "sources/activity.json"
                    if checkpoint.is_file() and receipt_path.is_file():
                        # Reuse only a locally verified checkpoint; corrupted
                        # receipts cannot trigger unbudgeted provider requests.
                        receipt = json.loads(receipt_path.read_bytes())
                        if receipt["query_sha256"] == job["job_id"] and stored_source_matches(directory, receipt):
                            rows = parse_rows((directory / receipt["path"]).read_bytes())
                            verified = checked_rows(job, rows)
                            if json.loads(checkpoint.read_bytes()) != verified:
                                raise ValueError("activity checkpoint differs from its checked response")
                            material.extend(verified)
                            continue
                    if executed >= args.max_queries:
                        break
                    directory.mkdir(parents=True, exist_ok=True)
                    rows = query_rows(http, directory, "activity", job["sql"])
                    checked = checked_rows(job, rows)
                    atomic_bytes(checkpoint, drive.canonical_json(checked))
                    material.extend(checked)
                    executed += 1
        except Exception as error:
            errors.append(type(error).__name__)
    if material:
        pl.DataFrame(material, schema_overrides=dict.fromkeys(FIELDS, pl.Int64)).write_parquet(output / "activity-aggregates.parquet")
    report = {"planned_queries": len(jobs), "planned_repository_cutoffs": frame.height,
              "new_queries_executed": executed, "aggregate_rows": len(material), "errors": errors,
              "plan_sha256": drive.file_digest(plan_path), "full_core_activity_coverage_certified": False,
              "scope": "public event aggregates, two-day archive file-time lag; sums of push-reported distinct sizes are not unique commit counts"}
    atomic_bytes(output / "summary.json", drive.canonical_json(report))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activity-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--max-queries", type=int, default=10)
    parser.add_argument("--execute", action="store_true")
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
