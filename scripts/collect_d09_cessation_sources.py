"""Collect resumable publisher and historical discovery evidence for unseen D09 packages."""

import argparse
import json
import os
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path

import httpx
import polars as pl
from scripts.build_d09_weak_outcomes import protected_identities
from scripts.collect_d09_batch import MAX_RESPONSE_BYTES, archive_timestamp
from scripts.collect_d09_pilot import ACTIVITY_URL, run_lock
from scripts.discover_d09_outcomes import discovery_query
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import json_lines
from scripts.run_d09_drive import canonical_json, digest, file_digest, jsonl
from scripts.verify_d09_terminal_releases import NOTICE, manifest_for, project_sources
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import format_utc_timestamp, package_id
from reposeer.modeling import release_inactivity_broad as broad


def download(client, method, url, **kwargs):
    data = bytearray()
    with client.stream(method, url, **kwargs) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("response exceeds the D09 byte limit")
    return bytes(data)


def seal(folder, url, body, fields):
    checksum = digest(body)
    extension = "jsonl" if "query_sha256" in fields else "json"
    name = f"response-{checksum}.{extension}"
    atomic_bytes(folder / name, body, immutable=True)
    write_json_atomic(
        folder / "receipt.json",
        {
            **fields,
            "url": url,
            "path": name,
            "content_sha256": checksum,
            "retrieved_at": format_utc_timestamp(datetime.now(UTC)),
        },
    )


def read_capture(folder, fields):
    path = folder / "receipt.json"
    if not path.is_file():
        return None
    receipt = json.loads(path.read_bytes())
    if any(receipt.get(key) != value for key, value in fields.items()):
        raise ValueError("cached capture differs from its request")
    name = receipt["path"]
    if Path(name).name != name:
        raise ValueError("invalid retained response path")
    body = read_checked(folder / name, receipt["content_sha256"], {})
    return receipt, body


def run_parallel(queue, worker, workers):
    """Bound in-flight work and stop a wave on provider throttling or prolonged failure."""
    iterator = iter(queue)
    errors = Counter()
    done_count = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        for _ in range(workers):
            if (value := next(iterator, None)) is not None:
                pending.add(pool.submit(worker, value))
        stop = False
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                done_count += 1
                try:
                    result = future.result()
                except httpx.HTTPStatusError as error:
                    code = error.response.status_code
                    result = f"http_{code}"
                    stop |= code in {401, 403, 429}
                except (httpx.RequestError, ValueError, KeyError, TypeError) as error:
                    result = type(error).__name__
                errors[result] += 1
                stop |= done_count >= workers and errors["captured"] + errors["cached"] == 0
                if done_count % 100 == 0:
                    print(f"Processed {done_count:,}/{len(queue):,}: {dict(errors)}", flush=True)
            if not stop:
                for _ in done:
                    if (value := next(iterator, None)) is not None:
                        pending.add(pool.submit(worker, value))
    return dict(errors)


def checked_inputs(args):
    hashes = {}
    summary, manifest = manifest_for(args.broad, "artifact_sha256", hashes)
    files = summary["artifact_sha256"]
    identity = args.broad / "identity-groups.json"
    graph = broad.BroadIdentityGroups.from_manifest(
        json.loads(read_checked(identity, files[identity.name], hashes))
    )
    subjects = set(graph.packages)
    graph, excluded, _ = protected_identities(args, graph, hashes)
    for split in ("validation", "test"):
        path = args.broad / f"{split}.parquet"
        read_checked(path, files[path.name], hashes)
        excluded.update(
            graph.group_for(package)
            for package in pl.read_parquet(path, columns=["package_id"])["package_id"]
        )
    eligible = {subject for subject in subjects if graph.group_for(subject) not in excluded}
    for source_dir in args.publisher_sources:
        _, sources = manifest_for(source_dir, "artifact_sha256", hashes)
        manifest.update(sources)
    cached, _ = project_sources(manifest, hashes)
    registry = json.loads(args.registry.read_bytes())
    if digest(canonical_json(registry["packages"])) != registry["packages_sha256"]:
        raise ValueError("frozen archive package registry differs")
    names = {
        name: subject
        for subject in eligible
        for name in registry["packages"].get(subject, {"source_names": [subject[5:]]})[
            "source_names"
        ]
    }
    if any(package_id(name) != subject for name, subject in names.items()):
        raise ValueError("archive aliases differ from their canonical PyPI package ID")
    return eligible, names, set(cached)


def current_archive(client, root, names, maximum):
    names = sorted(names)
    groups = [names[i : i + 1000] for i in range(0, len(names), 1000)]

    def collect(group):
        query = discovery_query(group, headlines=True, by_year=True)
        fields = {"query_sha256": digest(query.encode()), "names": group}
        folder = root / fields["query_sha256"]
        if read_capture(folder, fields):
            return "cached"
        body = download(
            client, "POST", ACTIVITY_URL, params={"user": "demo"}, content=query.encode()
        )
        if any(row["name"] not in group or len(row["notice"]) != 5 for row in json_lines(body)):
            raise ValueError("archive response differs from the frozen query")
        seal(folder, ACTIVITY_URL, body, fields)
        return "captured"

    results = run_parallel(groups[: maximum or len(groups)], collect, 3)
    leads, searched = [], set()
    for group in groups:
        query_hash = digest(discovery_query(group, headlines=True, by_year=True).encode())
        capture = read_capture(root / query_hash, {"query_sha256": query_hash, "names": group})
        if capture is None:
            continue
        receipt, body = capture
        searched.update(group)
        for row in json_lines(body):
            version, timestamp, checksum, _, excerpt = row["notice"]
            leads.append(
                {
                    "package_id": package_id(row["name"]),
                    "version": version,
                    "uploaded_at": archive_timestamp(timestamp),
                    "distribution_sha256": checksum,
                    "excerpt": excerpt,
                    "archive_response_sha256": receipt["content_sha256"],
                }
            )
    return results, leads, len({package_id(name) for name in searched}), len(groups)


def imported_leads(paths, eligible):
    rank = defaultdict(int)
    for path in paths:
        for item in json_lines(path.read_bytes()):
            row = item.get("record", item)
            subject = row["package_id"]
            if subject in eligible:
                rank[subject] = max(
                    rank[subject], 2 if NOTICE.search(row.get("excerpt", "")) else 1
                )
    return rank


def publisher_plan(root, eligible, cached, archive_leads, catalogs, limit):
    rank = imported_leads(catalogs, eligible)
    for row in archive_leads:
        subject = row["package_id"]
        rank[subject] = max(rank[subject], 2 if NOTICE.search(row["excerpt"]) else 1)
    pending = [
        subject
        for subject in eligible - cached
        if not (root / digest(subject.encode()) / "receipt.json").is_file()
    ]
    priority = sorted(pending, key=lambda p: (-rank[p], broad.stable_rank("cessation-coverage", p)))
    return priority[: limit or len(priority)], rank


def fetch_projects(client, root, queue, workers):
    def collect(subject):
        folder = root / digest(subject.encode())
        url = f"https://pypi.org/pypi/{subject[5:]}/json"
        body = download(client, "GET", url)
        data = json.loads(body)
        if package_id(data["info"]["name"]) != subject or not isinstance(data["releases"], dict):
            raise ValueError("publisher project identity or census differs")
        seal(folder, url, body, {})
        return "captured"

    return run_parallel(queue, collect, workers)


def run(args):
    output = args.output_dir.resolve()
    eligible, names, cached = checked_inputs(args)
    output.mkdir(parents=True, exist_ok=True)
    projects = output / "projects"
    if not (1 <= args.workers <= 32 and args.max_projects >= 0 and args.max_archive_queries >= 0):
        raise ValueError("invalid worker or batch limits")
    with run_lock(output), httpx.Client(proxy=os.environ.get("HTTPS_PROXY"), timeout=45) as client:
        # Start project retrieval on already-retained leads while the archive scans the full cohort.
        pending, prior_rank = publisher_plan(
            projects, eligible, cached, [], args.catalog, args.max_projects
        )
        initial = [p for p in pending if prior_rank[p] > 0][:300]
        with ThreadPoolExecutor(max_workers=1) as pool:
            pilot = pool.submit(fetch_projects, client, projects, initial, args.workers)
            archive_counts, leads, searched, queries = current_archive(
                client, output / "archive", names, args.max_archive_queries
            )
            first_counts = pilot.result()
        remainder = max(0, args.max_projects - len(initial)) if args.max_projects else 0
        plan, rank = publisher_plan(
            projects, eligible - set(initial), cached, leads, args.catalog, remainder
        )
        if args.max_projects and not remainder:
            plan = []
        print(
            f"Historical search covered {searched:,} packages; fetching {len(plan):,} further PyPI projects",
            flush=True,
        )
        second_counts = fetch_projects(client, projects, plan, args.workers)
        manifest = {}
        for receipt_path in sorted(projects.glob("*/receipt.json")):
            receipt, _ = read_capture(receipt_path.parent, {})
            path = receipt_path.parent / receipt["path"]
            manifest[str(path)] = receipt["content_sha256"]
            manifest[str(receipt_path)] = file_digest(receipt_path)
        atomic_bytes(output / "archive-leads.jsonl", jsonl(leads), immutable=False)
        atomic_bytes(
            output / "collection-plan.jsonl",
            jsonl(
                {"package_id": subject, "search_priority": rank[subject]}
                for subject in (*initial, *plan)
            ),
            immutable=False,
        )
        write_json_atomic(output / "source-manifest.json", manifest)
        result = {
            "unseen_packages": len(eligible),
            "historical_search_packages": searched,
            "historical_queries_total": queries,
            "historical_requests": archive_counts,
            "archive_leads": len(leads),
            "archive_lead_packages": len({row["package_id"] for row in leads}),
            "already_had_project_sources": len(cached & eligible),
            "new_cached_project_responses": len(manifest) // 2,
            "publisher_requests": [first_counts, second_counts],
            "artifact_sha256": {
                name: file_digest(output / name)
                for name in ("source-manifest.json", "archive-leads.jsonl", "collection-plan.jsonl")
            },
        }
        write_json_atomic(output / "summary.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("broad", "reference", "holdout", "registry", "output-dir"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    for name in ("catalog", "publisher-sources", "exclude-approvals"):
        parser.add_argument(f"--{name}", action="append", type=Path, default=[])
    parser.add_argument(
        "--max-projects", type=int, default=0, help="New requests per wave, or 0 for all"
    )
    parser.add_argument(
        "--max-archive-queries", type=int, default=0, help="Queries to scan, or 0 for all"
    )
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    print(json.dumps(run(args), indent=2))


if __name__ == "__main__":
    main()
