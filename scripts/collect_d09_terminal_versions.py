"""Fetch missing exact-version PyPI source records identified by a terminal-release shadow run."""

import argparse
import json
import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import httpx
from scripts.collect_d09_cessation_sources import download, read_capture, run_parallel, seal
from scripts.collect_d09_pilot import run_lock
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import json_lines, publisher_index
from scripts.run_d09_drive import digest, file_digest, jsonl
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.modeling.release_inactivity_broad import checked_subject

DIRECT = re.compile(
    r"\bthis (?:standalone )?(?:project|package|library|app) (?:is|has been) "
    r"(?:no longer (?:being |actively )?maintained|unmaintained|archived|discontinued|no longer supported)\b",
    re.I,
)


def capture(client, output, subject, version=None):
    base = f"https://pypi.org/pypi/{subject[5:]}/"
    if version is None:
        url = f"{base}json"
        folder = output / "projects" / digest(subject.encode())
        fields = {}
    else:
        url = f"{base}{quote(version, safe='')}/json"
        folder = output / "versions" / digest(url.encode())
        fields = {"package_id": subject, "version": version}
    cached = read_capture(folder, {**fields, "url": url})
    if cached is None:
        seal(folder, url, download(client, "GET", url), fields)
    receipt, body = cached or read_capture(folder, fields)
    payload = json.loads(body)
    if version is not None and payload["info"]["version"] != version:
        raise ValueError("publisher returned a different version")
    return {
        **receipt,
        "path": str(folder / receipt["path"]),
        "receipt_path": str(folder / "receipt.json"),
    }, payload


def paired_captures(args):
    source = args.expansion
    expansion = json.loads((source / "summary.json").read_bytes())
    path = source / "archive-leads.jsonl"
    plan = defaultdict(list)
    for row in json_lines(read_checked(path, expansion["artifact_sha256"][path.name], {})):
        if DIRECT.search(row["excerpt"]):
            plan[checked_subject(row["package_id"])].append(row)
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with run_lock(output), httpx.Client(proxy=os.environ.get("HTTPS_PROXY"), timeout=30) as client:

        def check(item):
            subject, leads = item
            record = {"package_id": subject, "archive_leads": leads}
            try:
                record["project"], payload = capture(client, output, subject)
                index = publisher_index(subject, payload)
                ordered = sorted(index, key=lambda version: index[version][0])
                version = ordered[-1]
                record.update(
                    distinct_versions=len(ordered),
                    last_version=version,
                    last_upload_at=index[version][0],
                )
                if not any(lead["version"] == version for lead in leads):
                    return {**record, "status": "archive_notice_not_latest"}
                record["current_release"], _ = capture(client, output, subject, version)
                if len(ordered) < 2:
                    return {**record, "status": "no_predecessor"}
                record["previous_release"], _ = capture(client, output, subject, ordered[-2])
                return {**record, "status": "paired"}
            except (httpx.HTTPError, ValueError, KeyError, IndexError) as error:
                return {**record, "status": type(error).__name__}

        with ThreadPoolExecutor(max_workers=12) as workers:
            rows = list(workers.map(check, sorted(plan.items())))
        manifest = {}
        for row in rows:
            for field in ("project", "current_release", "previous_release"):
                if item := row.get(field):
                    manifest[item["path"]] = item["content_sha256"]
                    manifest[item["receipt_path"]] = file_digest(Path(item["receipt_path"]))
        write_json_atomic(output / "source-manifest.json", manifest)
        atomic_bytes(output / "followup-queue.jsonl", jsonl(rows), immutable=False)
        report = {
            "planned": len(plan),
            "artifact_sha256": {
                name: file_digest(output / name)
                for name in ("source-manifest.json", "followup-queue.jsonl")
            },
        }
        write_json_atomic(output / "summary.json", report)
    return report


def version_cache(args):
    summary = json.loads((args.shadow / "summary.json").read_bytes())
    path = args.shadow / "event-candidates.jsonl"
    rows = list(json_lines(read_checked(path, summary["artifact_sha256"][path.name], {})))
    targets = sorted(
        {
            (checked_subject(row["package_id"]), row["previous_version"])
            for row in rows
            if "previous_release_description_unavailable" in row["reasons"]
            and not row["protected_identity"]
        }
    )
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with run_lock(output), httpx.Client(proxy=os.environ.get("HTTPS_PROXY"), timeout=30) as client:

        def collect(target):
            subject, version = target
            url = f"https://pypi.org/pypi/{subject[5:]}/{quote(version, safe='')}/json"
            folder = output / "versions" / digest(url.encode())
            fields = {"package_id": subject, "version": version}
            if read_capture(folder, {**fields, "url": url}):
                return "cached"
            body = download(client, "GET", url)
            if json.loads(body)["info"]["version"] != version:
                raise ValueError("publisher returned a different version")
            seal(folder, url, body, fields)
            return "captured"

        statuses = run_parallel(targets, collect, 8)
        manifest, receipts = {}, []
        for path in sorted(output.glob("versions/*/receipt.json")):
            value, _ = read_capture(path.parent, {})
            source = str(path.parent / value["path"])
            receipts.append({**value, "path": source})
            manifest[source] = value["content_sha256"]
            manifest[str(path)] = file_digest(path)
        index = output / "version-receipts.jsonl"
        atomic_bytes(index, jsonl(receipts), immutable=False)
        manifest[str(index)] = file_digest(index)
        manifest_path = output / "source-manifest.json"
        write_json_atomic(manifest_path, manifest)
        report = {
            "targets": len(targets),
            "statuses": statuses,
            "new_labels": 0,
            "artifact_sha256": {manifest_path.name: file_digest(manifest_path)},
        }
        write_json_atomic(output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--shadow", type=Path)
    source.add_argument("--expansion", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(paired_captures(args) if args.expansion else version_cache(args), indent=2))


if __name__ == "__main__":
    main()
