"""Freeze a separately screened historical cohort outside existing D09 assignments."""

import argparse
import csv
import io
import json
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts import d09_team as team
from scripts import run_d09_drive as drive
from scripts.collect_d09_batch import SEED, cohort_query, parse_rows, query_rows, roster_rows
from scripts.collect_d09_pilot import stored_source_matches
from tools.coordination._common import atomic_bytes, screening_candidate

from reposeer.collection.http.client import HTTPClient
from reposeer.exceptions import HTTPClientError, RateLimitExceededError
from reposeer.storage.screening_mapping import MAPPING_FIELDS, read_mapping_csv

SELECTION_SEED = "reposeer-d09-outside-team-v1"


def draw_query(count, seed):
    # Filter after grouping so first_upload_at remains the actual first release.
    source = "(?i)^[ ]*(source|repository|code)[ ]*,[ ]*https://github[.]com/"
    having = f"HAVING countIf(arrayExists(u -> match(u, '{source}'), project_urls)) > 0"
    return cohort_query(count).replace(SEED, seed).replace("\nORDER BY", f"\n{having}\nORDER BY", 1)


def exclusions(roots):
    packages, repositories, sources = set(), set(), []
    for root in roots:
        frozen = team.json_file(root / "drive-targets.json")
        if drive.digest(drive.canonical_json(frozen["targets"])) != frozen["targets_sha256"]:
            raise ValueError("excluded team targets changed")
        packages.update(row["package_id"] for row in frozen["targets"])
        repositories.update(
            row["repo_full_name"].casefold() for row in frozen["targets"] if row["repo_full_name"]
        )
        sources.append(frozen["targets_sha256"])
    return {
        "package_ids": sorted(packages),
        "known_repository_names": sorted(repositories),
        "source_targets_sha256": sorted(set(sources)),
    }


def eligible(record, blocked_packages, blocked_repositories, used_repositories):
    return (
        record["package_id"] not in blocked_packages
        and record["screening_status"] == "candidate"
        and record["repo_full_name"].casefold() not in blocked_repositories
        and record["repo_full_name"].casefold() not in used_repositories
    )


def scan_package(root, subject, http):
    checkpoint = root / "screening-cache" / f"{drive.digest(subject.encode())}.json"
    if checkpoint.exists():
        saved = team.json_file(checkpoint)
        record = saved["record"]
        if (
            record["package_id"] != subject
            or drive.digest(drive.canonical_json(record)) != saved["sha256"]
        ):
            raise ValueError("screening checkpoint checksum differs")
        return record
    url = f"https://pypi.org/pypi/{subject[5:]}/json"
    record = {
        "package_id": subject,
        "source_url": url,
        "retrieved_at_utc": team.now(),
        "info": None,
        "repo_full_name": "",
        "screening_status": "failed",
        "reason_code": "pypi_request_failed",
    }
    try:
        response = http.get(url, use_cache=False, public_request=True, max_response_bytes=32 << 20)
        if response.status_code != 200:
            raise HTTPClientError("PyPI screening request failed", status_code=response.status_code)
        info = response.json()["info"]
        record["info"] = {field: info.get(field) for field in ("name", "project_urls")}
        repo, status, reason = screening_candidate(record)
        record.update(repo_full_name=repo, screening_status=status, reason_code=reason)
    except RateLimitExceededError:
        raise
    except HTTPClientError as error:
        if error.status_code in {403, 429}:
            raise
    except (ValueError, TypeError, KeyError):
        record["reason_code"] = "pypi_response_invalid"
    atomic_bytes(
        checkpoint,
        drive.canonical_json(
            {"record": record, "sha256": drive.digest(drive.canonical_json(record))}
        ),
    )
    return record


def freeze(root, selected, observations, blocked, intent, inventory):
    blocked_packages = set(blocked["package_ids"])
    blocked_repositories = set(blocked["known_repository_names"])
    used, mapping, packages, receipts, draws = set(), [], {}, {}, {}
    for package, record, draw_name in selected:
        if not eligible(record, blocked_packages, blocked_repositories, used):
            raise ValueError("new cohort overlaps a team package or a known repository group")
        used.add(record["repo_full_name"].casefold())
        subject = record["package_id"]
        if draw_name not in draws:
            source = team.json_file(root / "sources" / f"{draw_name}.json")
            if not stored_source_matches(root, source):
                raise ValueError("historical draw source checksum differs")
            draws[draw_name] = (
                source,
                {
                    row["package_id"]: row
                    for row in roster_rows(parse_rows((root / source["path"]).read_bytes()))
                },
            )
        source, historical = draws[draw_name]
        if historical.get(subject) != package:
            raise ValueError("selected package differs from its historical source")
        packages[subject] = package
        evidence = {
            key: record[key] for key in ("package_id", "source_url", "retrieved_at_utc", "info")
        }
        mapping.append(
            {
                "sampling_run_id": intent["sampling_run_id"],
                "package_id": subject,
                "package_name": subject[5:],
                "repo_full_name": record["repo_full_name"],
                "screening_status": "candidate",
                "reason_code": "",
                "source_url": record["source_url"],
                "retrieved_at_utc": record["retrieved_at_utc"],
                "evidence_sha256": drive.digest(drive.canonical_json(evidence)),
            }
        )
        # Each batch keeps the original query receipt covering its name prefix.
        name = f"registry-{subject[5]}-{draw_name}"
        if name not in receipts:
            atomic_bytes(root / "sources" / f"{name}.json", drive.canonical_json(source))
        receipts[name] = source["content_sha256"]
    if not packages:
        raise ValueError("no new independent mapped packages were found")
    table = io.StringIO(newline="")
    writer = csv.DictWriter(table, fieldnames=MAPPING_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(sorted(mapping, key=lambda row: row["package_id"]))
    body = table.getvalue().encode()
    screening = root / "screening"
    atomic_bytes(screening / "mapping.csv", body)
    metadata = {
        "schema_version": 1,
        "mapping_sha256": drive.digest(body),
        "row_count": len(mapping),
        "updated_at_utc": intent["created_at"],
        "last_merged_run_id": intent["sampling_run_id"],
    }
    atomic_bytes(screening / "mapping.meta.json", drive.canonical_json(metadata))
    read_mapping_csv((screening / "mapping.csv").absolute(), metadata)
    frozen = drive.freeze_targets(
        screening.absolute(),
        root,
        {
            "version": 1,
            "screening_dir": str(screening.absolute()),
            "limit": None,
            "batch_size": 250,
        },
    )
    atomic_bytes(
        root / "historical-registry.json",
        drive.canonical_json(
            {
                "targets_sha256": frozen["targets_sha256"],
                "packages_sha256": drive.digest(drive.canonical_json(packages)),
                "packages": packages,
                "registry_receipts": receipts,
            }
        ),
    )
    atomic_bytes(
        root / "archive-inventory.json",
        drive.canonical_json(
            {"path": str(inventory / "inventory.json"), "sha256": intent["inventory_sha256"]}
        ),
    )
    atomic_bytes(root / "sources/screening-observations.jsonl", drive.jsonl(observations))
    report = {
        "selection": "Historical GitHub source hint, separate hash draw, current URL screening, one package per known repository",
        "outcome_labels_assigned": 0,
        "packages": len(packages),
        "repositories": len(used),
        "package_overlap": len(set(packages) & blocked_packages),
        "known_repository_overlap": len(used & blocked_repositories),
        "excluded_packages": len(blocked_packages),
        "excluded_known_repositories": len(blocked_repositories),
        "exclusion_sources": blocked["source_targets_sha256"],
        "historical_source": "Verified ClickHouse pypi.projects query receipts",
        "current_urls_are_historical_proof": False,
        "screening_statuses": dict(Counter(row["screening_status"] for row in observations)),
    }
    _, batches = team.frozen_inputs(root)
    report["batches"] = len(batches)
    atomic_bytes(root / "expansion-ready.json", drive.canonical_json(report))
    return report


def build(args):
    root = args.output_dir
    blocked = exclusions(args.exclude_run)
    config = {
        "version": 1,
        "max_packages": args.max_packages,
        "draw_count": args.draw_count,
        "seed": SELECTION_SEED,
        "historical_source_hint": "explicit_github_source_url",
        "exclusion_sha256": drive.digest(drive.canonical_json(blocked)),
        "inventory_sha256": drive.file_digest(args.inventory_dir / "inventory.json"),
    }
    root.mkdir(parents=True, exist_ok=True)
    with team.run_lock(root):
        config_path = root / "expansion-config.json"
        intent = (
            team.json_file(config_path)
            if config_path.exists()
            else {**config, "sampling_run_id": str(uuid.uuid4()), "created_at": team.now()}
        )
        if {
            key: value
            for key, value in intent.items()
            if key not in {"sampling_run_id", "created_at"}
        } != config:
            raise ValueError("expansion settings changed; choose a new output directory")
        atomic_bytes(config_path, drive.canonical_json(intent))
        atomic_bytes(root / "sources/excluded-team-scope.json", drive.canonical_json(blocked))
        if (root / "expansion-ready.json").exists():
            team.frozen_inputs(root)
            return team.json_file(root / "expansion-ready.json")
        blocked_packages, blocked_repositories = (
            set(blocked["package_ids"]),
            set(blocked["known_repository_names"]),
        )
        selected, observations, seen, used = [], [], set(), set()
        clients, local = [], threading.local()

        def scan(package):
            if not hasattr(local, "http"):
                local.http = HTTPClient(timeout=25, max_retries=2, max_backoff_seconds=3)
                clients.append(local.http)
            return scan_package(root, package["package_id"], local.http)

        try:
            with (
                HTTPClient(timeout=60, max_retries=2) as http,
                ThreadPoolExecutor(max_workers=args.workers) as pool,
            ):
                for page in range(3):
                    draw_name = "registry-outside-team-draw" + (f"-{page + 1}" if page else "")
                    seed = SELECTION_SEED + (f":{page + 1}" if page else "")
                    query = draw_query(args.draw_count, seed)
                    candidates = [
                        row
                        for row in roster_rows(query_rows(http, root, draw_name, query))
                        if row["package_id"] not in blocked_packages
                        and row["package_id"] not in seen
                    ]
                    for offset in range(0, len(candidates), args.workers * 4):
                        chunk = candidates[offset : offset + args.workers * 4]
                        for package, record in zip(chunk, pool.map(scan, chunk), strict=True):
                            seen.add(package["package_id"])
                            observations.append(record)
                            if len(selected) < args.max_packages and eligible(
                                record, blocked_packages, blocked_repositories, used
                            ):
                                selected.append((package, record, draw_name))
                                used.add(record["repo_full_name"].casefold())
                        print(
                            json.dumps(
                                {
                                    "screened": len(seen),
                                    "accepted": len(selected),
                                    "goal": args.max_packages,
                                }
                            ),
                            flush=True,
                        )
                        if len(selected) >= args.max_packages:
                            break
                    if len(selected) >= args.max_packages:
                        break
        finally:
            for client in clients:
                client.close()
        report = freeze(root, selected, observations, blocked, intent, args.inventory_dir)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exclude-run", action="append", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--inventory-dir", type=Path, required=True)
    parser.add_argument("--max-packages", type=int, default=2500)
    parser.add_argument("--draw-count", type=int, default=10000)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    if (
        not 1 <= args.max_packages <= 10000
        or not 1 <= args.draw_count <= 10000
        or not 1 <= args.workers <= 16
    ):
        parser.error("expected 1–10000 packages/draw count and 1–16 screening workers")
    print(json.dumps(build(args), indent=2))


if __name__ == "__main__":
    main()
