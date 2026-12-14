"""Automatically label future PyPI release inactivity as a separate D09 target."""

import argparse
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.collect_d09_pilot import run_lock
from scripts.prepare_d09_model_a import checked_release_census, fetch_project
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id
from reposeer.exceptions import HTTPClientError, RateLimitExceededError

TARGET = "no_new_pypi_version_12m"
POLICY = "release-inactivity-census-v1"


def histories(files, subjects):
    grouped, conflicts = defaultdict(dict), set()
    for index, (sha, path) in enumerate(files.items(), 1):
        if drive.file_digest(path) != sha:
            raise ValueError("historical release response changed after its audit")
        for raw in base.rows(path):
            subject = package_id(raw["name"])
            if subject not in subjects:
                continue
            row = {**raw, "uploaded_at": base.archive_timestamp(raw["uploaded_at"])}
            previous = grouped[subject].get(row["version"])
            if previous is None or row["uploaded_at"] < previous["uploaded_at"]:
                grouped[subject][row["version"]] = row
            elif row["uploaded_at"] == previous["uploaded_at"] and row["sha256"] != previous["sha256"]:
                conflicts.add(subject)
        if index % 100 == 0:
            print(f"Checked {index}/{len(files)} retained history responses", flush=True)
    return {p: sorted(values.values(), key=lambda r: (r["uploaded_at"], r["version"])) for p, values in grouped.items()}, conflicts


def empty_row(mapping, reason):
    return {"target": TARGET, "policy": POLICY, "package_id": mapping["package_id"],
        "repo_group_id": mapping["repo_group_id"], "cutoff_at": mapping["cutoff_at"],
        "horizon_end_at": add_calendar_months(mapping["cutoff_at"], 12), "label": None,
        "label_status": "unknown", "reason": reason, "full_census_verified": False,
        "verified_releases_in_horizon": 0, "release_count_in_horizon": None,
        "recently_active_at_cutoff": None, "label_available_at": None,
        "maintenance_cessation_inferred": False}


def classify(mapping, history, payload, receipt, observed_at, *, census_cache=None):
    subject, cutoff = mapping["package_id"], mapping["cutoff_at"]
    row = empty_row(mapping, "census_not_verified")
    horizon = row["horizon_end_at"]
    if horizon > observed_at:
        return row | {"reason": "horizon_not_finished"}
    if payload is None:
        return row | {"reason": "publisher_project_unavailable"}
    cache = {} if census_cache is None else census_cache

    def census(end):
        if end not in cache:
            cache[end] = checked_release_census(subject, history, payload, end)
        return cache[end]

    verified, complete = census(horizon)
    # available_at rounds up the publisher's sub-millisecond timestamp, which
    # keeps uploads at the cutoff/horizon boundaries on the correct side.
    future = [r for r in verified if cutoff < r["available_at"] <= horizon]
    before, before_complete = census(cutoff)
    lookback_start = add_calendar_months(cutoff, -12)
    recent = [r for r in before if lookback_start < r["available_at"] <= cutoff]
    row.update(full_census_verified=complete, verified_releases_in_horizon=len(future),
        release_count_in_horizon=len(future) if complete else None,
        recently_active_at_cutoff=True if recent else False if before_complete else None,
        lookback_census_verified=before_complete,
        source_url=receipt["url"], publisher_retrieved_at=receipt["retrieved_at"],
        publisher_sha256=receipt["content_sha256"], verified_at=observed_at)
    if future:
        row.update(label=0, label_status="released", reason="verified_new_version_in_horizon",
            first_verified_release_at=min(r["available_at"] for r in future),
            label_available_at=max(receipt["retrieved_at"], observed_at))
    elif complete:
        row.update(label=1, label_status="release_inactive", reason="complete_census_with_zero_new_versions",
            label_available_at=max(horizon, receipt["retrieved_at"], observed_at))
    else:
        row.update(reason="incomplete_or_conflicting_release_census")
    return row


def checked_checkpoint(path, fingerprint):
    if not path.exists():
        return None
    saved = base.json_file(path)
    if saved.get("input_fingerprint") != fingerprint:
        return None
    if saved.get("status") != "checked":
        return None
    source = saved.get("publisher_source")
    if source and (not Path(source["path"]).is_file() or drive.file_digest(Path(source["path"])) != source["sha256"]):
        return None
    return saved


def collect_package(subject, mappings, history, cache_dir, output, *, conflict=False):
    fingerprint = drive.digest(drive.canonical_json({"target": TARGET, "policy": POLICY,
        "mapping_cutoffs": [(r["cutoff_at"], r["repo_group_id"]) for r in mappings], "history": history,
        "implementation_sha256": drive.file_digest(Path(__file__))}))
    checkpoint = output / "checkpoints" / (drive.digest(subject.encode()) + ".json")
    saved = checked_checkpoint(checkpoint, fingerprint)
    if saved:
        return saved
    now = format_utc_timestamp(datetime.now(UTC))
    result = {"package_id": subject, "input_fingerprint": fingerprint, "publisher_source": None}
    try:
        if conflict:
            result.update(status="input_conflict", rows=[empty_row(r, "conflicting_historical_first_upload") for r in mappings])
        else:
            payload, receipt = fetch_project(cache_dir, subject)
            if payload is None:
                result.update(status="publisher_unavailable", rows=[empty_row(r, "publisher_project_unavailable") for r in mappings])
            else:
                folder = cache_dir / "projects" / drive.digest(subject.encode())
                source = folder / receipt["path"]
                if drive.file_digest(source) != receipt["content_sha256"]:
                    raise ValueError("publisher response checksum mismatch")
                result["publisher_source"] = {"path": str(source), "sha256": receipt["content_sha256"]}
                census_cache = {}
                result.update(status="checked", rows=[classify(r, history, payload, receipt, now, census_cache=census_cache) for r in mappings])
                for row in result["rows"]:
                    row["publisher_source_path"] = str(source)
    except (HTTPClientError, RateLimitExceededError, ValueError, OSError) as error:
        result.update(status="error", error_type=type(error).__name__, error=str(error)[:300],
            rows=[empty_row(r, "publisher_or_census_error") for r in mappings])
    atomic_bytes(checkpoint, drive.canonical_json(result), immutable=False)
    return result


def run(args):
    root, output, cache = args.review_dir.resolve(), args.output_dir.resolve(), args.project_cache_dir.resolve()
    if output.exists() and not args.resume:
        raise ValueError("output exists; use --resume or choose a new output directory")
    output.mkdir(parents=True, exist_ok=True)
    with run_lock(output):
        mappings, files, input_hashes = base.checked_inputs(root)
        config = {"target": TARGET, "policy": POLICY, "review_dir": str(root), "project_cache_dir": str(cache),
            "mappings_sha256": drive.digest(drive.canonical_json(mappings_to_list(mappings))),
            "implementation_sha256": drive.file_digest(Path(__file__))}
        config_path = output / "run-config.json"
        if config_path.exists() and base.json_file(config_path) != config:
            raise ValueError("resume requires the original inputs and label policy")
        atomic_bytes(config_path, drive.canonical_json(config))
        by_package = defaultdict(list)
        for mapping in mappings.values():
            by_package[mapping["package_id"]].append(mapping)
        historical, conflicts = histories(files, set(by_package))
        for values in by_package.values():
            values.sort(key=lambda r: r["cutoff_at"])
        print(f"Verifying PyPI censuses for {len(by_package)} packages with {args.workers} workers", flush=True)
        results, live = [], Counter()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(collect_package, subject, values, historical.get(subject, []), cache, output,
                conflict=subject in conflicts): subject for subject, values in sorted(by_package.items())}
            for number, future in enumerate(as_completed(futures), 1):
                result = future.result()
                results.append(result)
                for row in result["rows"]:
                    live["unknown" if row["label"] is None else str(row["label"])] += 1
                if number % 100 == 0 or number == len(futures):
                    progress = {"packages_checked": number, "packages_total": len(futures), "rows": sum(live.values()), "labels": dict(live)}
                    atomic_bytes(output / "progress.json", drive.canonical_json(progress), immutable=False)
                    print(json.dumps(progress), flush=True)
        rows = sorted((r for result in results for r in result["rows"]), key=lambda r: (r["package_id"], r["cutoff_at"]))
        counts = Counter("unknown" if r["label"] is None else str(r["label"]) for r in rows)
        active = Counter("unknown" if r["label"] is None else str(r["label"]) for r in rows if r["recently_active_at_cutoff"] is True)
        summary = {"target": TARGET, "policy": POLICY, "generated_at": format_utc_timestamp(datetime.now(UTC)),
            "package_cutoffs": len(rows), "packages": len(by_package), "labels": dict(counts),
            "recently_active_at_cutoff_labels": dict(active), "package_statuses": dict(Counter(r["status"] for r in results)),
            "unknown_reasons": dict(Counter(r["reason"] for r in rows if r["label"] is None)),
            "release_inactivity_is_maintenance_cessation": False,
            "training_target": "separate_from_confirmed_cessation", "model_trained": False}
        atomic_bytes(output / "release-inactivity-labels.jsonl", drive.jsonl(rows), immutable=False)
        atomic_bytes(output / "recently-active-labels.jsonl", drive.jsonl(r for r in rows if r["recently_active_at_cutoff"] is True), immutable=False)
        summary["labels_sha256"] = drive.file_digest(output / "release-inactivity-labels.jsonl")
        atomic_bytes(output / "summary.json", drive.canonical_json(summary), immutable=False)
        input_hashes[str(root / "summary.json")] = drive.file_digest(root / "summary.json")
        input_hashes.update({r["publisher_source"]["path"]: r["publisher_source"]["sha256"] for r in results if r["publisher_source"]})
        atomic_bytes(output / "input-manifest.json", drive.canonical_json({"sha256_by_path": input_hashes,
            "historical_response_sha256_by_path": {str(path): sha for sha, path in files.items()},
            "implementation_sha256": config["implementation_sha256"]}), immutable=False)
        report = ["# Separate 12-month PyPI release-inactivity target", "",
            f"Rows: {len(rows):,}. Release inactive (1): {counts['1']:,}; new version released (0): {counts['0']:,}; unknown: {counts['unknown']:,}.", "",
            "A release means the first upload of a PyPI package version, including subsequently yanked versions. Later files added to an existing version are not new versions.",
            "Label 1 requires the historical and publisher release censuses to agree on all versions, first upload times, and artifact digests through the end of a mature 12-month window, with zero new versions in it.",
            "Label 0 requires at least one publisher-verified historical version first uploaded inside the window. It can be established even if unrelated census entries are incomplete.",
            "Unknown is retained for missing/conflicting history, unavailable publisher data, failures, or unfinished horizons. A missing project is not classified as inactive.",
            "This target measures absence of new PyPI versions. It does not establish project abandonment, cessation of maintenance, or inactivity on GitHub.",
            "All verified mapping cutoffs are included, even packages already quiet at cutoff. recently-active-labels.jsonl restricts to cases with a verified release during the previous 12 months for studying onset of inactivity.",
            "Keep these labels separate from cessation outcomes and select this training target explicitly. Use only cutoff-time features and preserve chronological/repository separation. No model has been trained by this command.",
            "Each package has a resumable checkpoint. Publisher response bytes are cached locally; source paths/hashes are in input-manifest.json.", ""]
        atomic_bytes(output / "REPORT.md", "\n".join(report).encode(), immutable=False)
        return summary


def mappings_to_list(mappings):
    return [mappings[key] for key in sorted(mappings)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--project-cache-dir", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.workers <= 16:
        parser.error("workers must be between 1 and 16")
    print(json.dumps(run(args), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
