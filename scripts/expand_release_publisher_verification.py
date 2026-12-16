"""Extend the frozen release-proxy evidence with checked official PyPI material.

Full project responses may prove an absence window. A version-specific
official response can only attest presence of a new release, not absence.
Original labels/splits are never overwritten or promoted to Model A labels.
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit

import polars as pl
from scripts import run_d09_drive as drive
from scripts.collect_d09_batch import archive_timestamp
from scripts.collect_d09_pilot import provider_time
from scripts.prepare_d09_activity_signals import audited_mappings, read_checked
from scripts.prepare_d09_model_a import fetch_project
from scripts.prepare_release_inactivity_broad import (
    collector_roots,
    evidence_at,
    json_lines,
    load_json,
    publisher_index,
)
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    package_id,
)
from reposeer.modeling import release_inactivity_broad as broad

PRESENCE = "publisher_presence_verified"
FULL = broad.VERIFIED
OBSERVED = broad.OBSERVED
CONFLICT = "withheld_publisher_conflict"


def official_project_url(url, subject):
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    return (parsed.scheme == "https" and parsed.netloc == "pypi.org" and not parsed.query and not parsed.fragment
            and len(parts) == 3 and parts[0] == "pypi" and parts[2] == "json"
            and package_id(unquote(parts[1])) == subject)


def available_projects(subjects, roots, hashes):
    """Choose the newest available checked official response without reading labels."""
    candidates = {}
    errors = Counter()
    identities = {hashlib.sha256(s.encode()).hexdigest(): s for s in subjects}
    for root in roots:
        project_root = root / "projects"
        if not project_root.is_dir():
            continue
        for directory in sorted(project_root.iterdir()):
            subject = identities.get(directory.name)
            if subject is None:
                continue
            path = directory / "receipt.json"
            if not path.is_file():
                continue
            try:
                receipt = json.loads(path.read_bytes())
                if receipt.get("status") == "not_found":
                    errors["not_found"] += 1
                    continue
                if not official_project_url(receipt["url"], subject):
                    raise ValueError("nonofficial project source")
                retrieved = checked_timestamp(receipt["retrieved_at"])
                filename = receipt["path"]
                if Path(filename).name != filename:
                    raise ValueError("unsafe project response path")
                candidate = (retrieved, str(directory / filename), receipt["content_sha256"])
                if subject not in candidates or candidate > candidates[subject]:
                    candidates[subject] = candidate
                    hashes[str(path.resolve())] = drive.file_digest(path)
            except (OSError, KeyError, ValueError, TypeError):
                errors["invalid_project_receipt"] += 1
    return candidates, errors


def cached_histories(manifest, subjects, hashes):
    """Replay the original broad build's checked distribution response bodies."""
    histories, conflicts = defaultdict(dict), set()
    seen = set()
    for path, digest in manifest.items():
        source = Path(path)
        if not re.fullmatch(r"distributions(?:-page-\d{3})?-[0-9a-f]{64}\.jsonl", source.name) or digest in seen:
            continue
        seen.add(digest)
        body = read_checked(source, digest, hashes)
        for row in json_lines(body):
            subject = package_id(row["name"])
            if subject not in subjects:
                continue
            timestamp = archive_timestamp(row["uploaded_at"])
            version = row["version"]
            old = histories[subject].get(version)
            if old is None or timestamp < old["uploaded_at"]:
                histories[subject][version] = {"version": version, "sha256": row["sha256"],
                                               "uploaded_at": timestamp, "available_at": broad.conservative_availability(timestamp)}
            elif timestamp == old["uploaded_at"] and row["sha256"] != old["sha256"]:
                conflicts.add(subject)
    return {p: list(v.values()) for p, v in histories.items() if p not in conflicts}


def version_attestations(batch_rows, subjects, hashes):
    """Only accept official version endpoint bodies anchored in audited mapping sources."""
    attestations, checked = defaultdict(dict), set()
    errors = Counter()
    for i, (root, expected, rows) in enumerate(batch_rows, 1):
        for row in rows:
            subject = row["package_id"]
            source = row.get("pypi_source")
            if subject not in subjects or not source:
                continue
            relative = Path("verification") / source["path"]
            digest = source["content_sha256"]
            if expected.get(relative) != digest or digest in checked:
                continue
            checked.add(digest)
            try:
                url = urlsplit(source["url"])
                parts = url.path.strip("/").split("/")
                if (url.scheme != "https" or url.netloc != "pypi.org" or len(parts) != 4
                        or parts[0] != "pypi" or parts[3] != "json"
                        or package_id(unquote(parts[1])) != subject):
                    raise ValueError("not an official package version source")
                payload = json.loads(read_checked(root / relative, digest, hashes))
                if package_id(payload["info"]["name"]) != subject:
                    raise ValueError("official package identity differs")
                version = payload["info"]["version"]
                if version != unquote(parts[2]) or not payload["urls"]:
                    raise ValueError("official version identity differs")
                times = [(provider_time(item["upload_time_iso_8601"]), item["digests"]["sha256"]) for item in payload["urls"]]
                first = min(t for t, _ in times)
                value = (format_utc_timestamp(first), rounded_up_time(first), {h for t, h in times if t == first})
                old = attestations[subject].get(version)
                if old and old[:3] != value:
                    errors["conflicting_version_responses"] += 1
                    attestations[subject][version] = (None, None, set(), None, None)
                else:
                    attestations[subject][version] = (*value, checked_timestamp(source["retrieved_at"]), digest)
            except (OSError, KeyError, ValueError, TypeError):
                errors["invalid_version_response"] += 1
        if i % 40 == 0:
            print(f"Read checked version attestations from {i}/{len(batch_rows)} batches", flush=True)
    return attestations, len(checked), errors


def presence_proof(history, attestations, cutoff):
    """Two matching first-upload artifacts prove the cohort and label zero."""
    start, end = add_calendar_months(cutoff, -12), add_calendar_months(cutoff, 12)
    recent, future = [], []
    for row in history:
        official = attestations.get(row["version"])
        if not official or row["uploaded_at"] != official[0] or row["sha256"] not in official[2]:
            continue
        at = official[1]
        if start < at <= cutoff and start < row["available_at"] <= cutoff:
            recent.append((row["version"], official[4]))
        elif cutoff < at <= end and cutoff < row["available_at"] <= end:
            future.append((row["version"], official[4]))
    return (sorted(recent)[0], sorted(future)[0]) if recent and future else None


def fill_cache(subjects, root, maximum, workers):
    """A bounded, resumable official fetch. No silent retry storm on a broken network."""
    planned = subjects[:maximum]
    counts = Counter()
    if not planned:
        return counts
    root.mkdir(parents=True, exist_ok=True)

    def fetch(subject):
        try:
            payload, receipt = fetch_project(root, subject)
            return "checked" if payload is not None else "not_found"
        except Exception as error:
            return "failed:" + type(error).__name__

    first = fetch(planned[0])
    counts[first] += 1
    if first.startswith("failed:"):
        counts["not_attempted_after_connectivity_failure"] += len(planned) - 1
        return counts
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for status in executor.map(fetch, planned[1:]):
            counts[status] += 1
    return counts


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh verification output directory")
    if args.fetch_limit < 0 or not 1 <= args.workers <= 8:
        raise ValueError("invalid bounded fetch settings")
    hashes = {}
    data = args.data_dir.resolve()
    summary = load_json(data / "summary.json", hashes)
    read_checked(data / "features.parquet", summary["artifact_sha256"]["features.parquet"], hashes)
    manifest = json.loads(read_checked(data / "source-manifest.json", summary["artifact_sha256"]["source-manifest.json"], hashes))
    frame = pl.read_parquet(data / "features.parquet")
    observed = frame.filter(pl.col("label_evidence") == OBSERVED)
    subjects = set(observed["package_id"])
    roots = [p.resolve() for p in args.project_cache_root]
    if args.fetch_cache:
        roots.append(args.fetch_cache.resolve())
    projects, cache_errors = available_projects(subjects, roots, hashes)
    # Prioritize training coverage without looking at the outcomes.
    quantities = Counter(observed.filter(pl.col("split") == "train")["package_id"])
    wanted = sorted(subjects - projects.keys(), key=lambda p: (-quantities[p], broad.stable_rank("publisher", p)))
    fetch_counts = Counter()
    if args.fetch_limit:
        if args.fetch_cache is None:
            raise ValueError("--fetch-limit requires --fetch-cache")
        fetch_counts = fill_cache(wanted, args.fetch_cache.resolve(), args.fetch_limit, args.workers)
        projects, cache_errors = available_projects(subjects, roots, hashes)
    print(f"{len(subjects)} observed package identities; {len(projects)} have official project pointers", flush=True)
    _, batches = audited_mappings(args.review_dir.resolve(), collector_roots(args.collector), hashes)
    versions, checked_versions, version_errors = version_attestations(batches, subjects, hashes)
    histories = cached_histories(manifest, set(projects) | set(versions), hashes)
    records, counts, newly_verified_packages = [], Counter(), set()
    for subject, part in observed.group_by("package_id"):
        subject = subject[0]
        history = histories.get(subject)
        publisher = None
        if subject in projects:
            retrieved, path, digest = projects[subject]
            try:
                publisher = publisher_index(subject, json.loads(read_checked(Path(path), digest, hashes)))
                counts["checked_full_projects"] += 1
            except (OSError, KeyError, ValueError, TypeError):
                counts["invalid_full_projects"] += 1
        for row in part.iter_rows(named=True):
            tier, reason, proof = OBSERVED, "no_additional_verified_material", None
            cutoff = row["cutoff_at"]
            if history:
                if not broad.active_at(history, cutoff) or broad.observed_label(history, cutoff) != row["label"]:
                    raise ValueError("frozen observed label differs from checked history")
                if publisher is not None and retrieved >= row["horizon_end_at"]:
                    tier, reason = evidence_at(history, publisher, cutoff)
                    if tier is None:
                        tier = CONFLICT
                if tier == OBSERVED and row["label"] == 0:
                    proof = presence_proof(history, versions.get(subject, {}), cutoff)
                    if proof:
                        tier, reason = PRESENCE, "matching_official_first_uploads_in_lookback_and_future"
            counts[tier] += 1
            if tier in (FULL, PRESENCE):
                newly_verified_packages.add(subject)
            records.append({"package_id": subject, "cutoff_at": cutoff, "split": row["split"], "label": row["label"],
                            "label_evidence_original": OBSERVED, "additional_evidence": tier, "reason": reason,
                            "project_response_sha256": projects[subject][2] if subject in projects and publisher is not None else None,
                            "lookback_version_proof": proof[0][0] if proof else None,
                            "lookback_response_sha256": proof[0][1] if proof else None,
                            "future_version_proof": proof[1][0] if proof else None,
                            "future_response_sha256": proof[1][1] if proof else None})
    output.mkdir(parents=True)
    proof_columns = ("project_response_sha256", "lookback_version_proof", "lookback_response_sha256", "future_version_proof", "future_response_sha256")
    audit = pl.DataFrame(records, schema_overrides=dict.fromkeys(proof_columns, pl.String), infer_schema_length=1000)
    audit.write_parquet(output / "publisher-review.parquet")
    combined = frame.join(audit.select("package_id", "cutoff_at", "additional_evidence", "reason"),
                          on=["package_id", "cutoff_at"], how="left", validate="1:1")
    combined = combined.with_columns(pl.coalesce("additional_evidence", "label_evidence").alias("label_evidence_extended"))
    combined.write_parquet(output / "features-with-publisher-review.parquet")
    atomic_bytes(output / "remaining-project-targets.jsonl",
                 drive.jsonl({"package_id": p, "train_landmarks": quantities[p]} for p in wanted if p not in projects))
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result = {"target": broad.TARGET, "original_rows": frame.height, "observed_rows_reviewed": audit.height,
              "additional_full_project_agreement": counts[FULL], "additional_presence_verified": counts[PRESENCE],
              "conflicting_rows_withheld_for_new_experiments": counts[CONFLICT],
              "packages_with_new_verification": len(newly_verified_packages),
              "available_project_pointers": len(projects), "official_version_bodies_checked": checked_versions,
              "remaining_without_project_pointer": len(subjects - projects.keys()),
              "cache_errors": dict(cache_errors), "version_errors": dict(version_errors),
              "fetch": dict(fetch_counts), "verification_counts": dict(counts),
              "by_split": {s: dict(Counter(audit.filter(pl.col("split") == s)["additional_evidence"])) for s in broad.SPLITS},
              "original_holdout_unchanged": True, "new_independent_test": False, "maintenance_cessation_training_eligible": False}
    result["artifact_sha256"] = {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--collector", action="append", required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--project-cache-root", type=Path, action="append", required=True)
    parser.add_argument("--fetch-cache", type=Path)
    parser.add_argument("--fetch-limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output-dir", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
