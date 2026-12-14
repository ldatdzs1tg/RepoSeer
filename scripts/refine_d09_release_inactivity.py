"""Resolve inactivity rows when both release censuses agree on the target window."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from scripts import label_d09_release_inactivity as original
from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.collect_d09_pilot import provider_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id

POLICY = "release-inactivity-window-v2"


def window_versions(history, payload, subject, start, end):
    if package_id(payload["info"]["name"]) != subject:
        raise ValueError("publisher package identity differs")
    start_at, end_at = provider_time(start), provider_time(end)
    historical = {r["version"] for r in history if start_at < provider_time(r["uploaded_at"]) <= end_at}
    publisher = set()
    for version, files in payload["releases"].items():
        if files:
            first = min(provider_time(item["upload_time_iso_8601"]) for item in files)
            if start_at < first <= end_at:
                publisher.add(version)
    return historical, publisher


def refine_row(row, history, payload, checked_at):
    result = {**row, "policy": POLICY, "initial_policy": row["policy"],
        "window_census_verified": row["full_census_verified"], "verification_basis": "original_verified_census",
        "artifact_verified_releases_in_horizon": row["verified_releases_in_horizon"]}
    cutoff, horizon = row["cutoff_at"], row["horizon_end_at"]
    if horizon > checked_at:
        return result
    historical, publisher = window_versions(history, payload, row["package_id"], cutoff, horizon)
    past = {r["version"] for r in history if provider_time(r["uploaded_at"]) <= provider_time(cutoff)}
    bound_prior_version = any(version in past and files and min(provider_time(f["upload_time_iso_8601"]) for f in files) <= provider_time(cutoff)
        for version, files in payload["releases"].items())
    agreement = historical == publisher and (bool(historical) or bound_prior_version)
    if agreement:
        result["window_census_verified"] = True
        # Existing verified presence remains authoritative at precision
        # boundaries. Refinement resolves only previously unknown labels.
        if row["label"] is None:
            result.update(label=0 if historical else 1,
                label_status="released" if historical else "release_inactive",
                reason="historical_and_publisher_window_censuses_agree",
                verification_basis="cross_source_window_version_agreement",
                release_count_in_horizon=len(historical), window_version_count=len(historical),
                verified_releases_in_horizon=len(historical),
                label_available_at=max(horizon, row["publisher_retrieved_at"], checked_at),
                verified_at=checked_at)
    else:
        result["window_census_verified"] = False
    if result["recently_active_at_cutoff"] is None:
        previous_history, previous_publisher = window_versions(history, payload, row["package_id"], add_calendar_months(cutoff, -12), cutoff)
        if previous_history == previous_publisher and (bool(previous_history) or bound_prior_version):
            result["recently_active_at_cutoff"] = bool(previous_history)
            result["lookback_window_census_verified"] = True
    return result


def run(args):
    source, output = args.input_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a new output directory")
    summary = base.json_file(source / "summary.json")
    if summary["target"] != original.TARGET:
        raise ValueError("input is not the separate release-inactivity target")
    labels_path = source / "release-inactivity-labels.jsonl"
    if drive.file_digest(labels_path) != summary["labels_sha256"]:
        raise ValueError("input release labels changed")
    manifest = base.json_file(source / "input-manifest.json")
    rows = list(base.rows(labels_path))
    subjects = {r["package_id"] for r in rows if r["label"] is None or r["recently_active_at_cutoff"] is None}
    files = {sha: Path(path) for path, sha in manifest["historical_response_sha256_by_path"].items()}
    history, conflicts = original.histories(files, subjects)
    payloads = {}
    checked_at = format_utc_timestamp(datetime.now(UTC))
    final, resolved = [], Counter()
    for row in rows:
        subject = row["package_id"]
        if subject not in conflicts and subject in subjects and row.get("publisher_source_path"):
            if subject not in payloads:
                path = Path(row["publisher_source_path"])
                expected = manifest["sha256_by_path"].get(str(path))
                if expected != row["publisher_sha256"] or drive.file_digest(path) != expected:
                    raise ValueError("publisher response differs from checked input")
                payloads[subject] = base.json_file(path)
            result = refine_row(row, history.get(subject, []), payloads[subject], checked_at)
        else:
            result = {**row, "policy": POLICY, "initial_policy": row["policy"],
                "window_census_verified": row["full_census_verified"], "verification_basis": "original_verified_census",
                "artifact_verified_releases_in_horizon": row["verified_releases_in_horizon"]}
        if row["label"] is None and result["label"] is not None:
            resolved[str(result["label"])] += 1
        final.append(result)
    counts = Counter("unknown" if r["label"] is None else str(r["label"]) for r in final)
    active = Counter("unknown" if r["label"] is None else str(r["label"]) for r in final if r["recently_active_at_cutoff"] is True)
    output.mkdir(parents=True)
    atomic_bytes(output / "release-inactivity-labels.jsonl", drive.jsonl(final))
    atomic_bytes(output / "recently-active-labels.jsonl", drive.jsonl(r for r in final if r["recently_active_at_cutoff"] is True))
    unknown = [r for r in final if r["label"] is None]
    atomic_bytes(output / "remaining-unknown-cases.jsonl", drive.jsonl(unknown))
    packages = {}
    for row in unknown:
        packages.setdefault(row["package_id"], row)
    atomic_bytes(output / "remaining-unknown-package-targets.jsonl", drive.jsonl(packages.values()))
    result = {**summary, "policy": POLICY, "generated_at": checked_at, "labels": dict(counts),
        "recently_active_at_cutoff_labels": dict(active), "resolved_by_window_agreement": dict(resolved),
        "unknown_reasons": dict(Counter(r["reason"] for r in final if r["label"] is None)),
        "verification_bases": dict(Counter(r["verification_basis"] for r in final)),
        "unknown_packages": len(packages),
        "labels_sha256": drive.file_digest(output / "release-inactivity-labels.jsonl")}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    atomic_bytes(output / "input-manifest.json", drive.canonical_json({**manifest,
        "initial_labels_sha256": summary["labels_sha256"], "initial_manifest_sha256": drive.file_digest(source / "input-manifest.json"),
        "refinement_implementation_sha256": drive.file_digest(Path(__file__))}))
    report = ["# Automatic 12-month release-inactivity labels", "",
        f"Rows: {len(final):,}; no new version (1): {counts['1']:,}; new version (0): {counts['0']:,}; unknown: {counts['unknown']:,}.", "",
        "This is a separate target for first uploads of new PyPI version identifiers in (cutoff, cutoff + 12 months]. It is not a maintenance-cessation label.",
        "A publisher-verified historical upload proves label 0. Label 1 requires either a complete matching historical/publisher census or agreement of both censuses that the target window contains no new versions.",
        "Window agreement resolves unrelated discrepancies in old versions or artifact digests without treating a disagreement inside the target window as inactivity. Every source response is retained and checksum-bound. These are observational release-history labels, not a guarantee against omissions shared by both providers.",
        "New artifacts on an existing version do not count as a new version. Subsequently yanked versions with uploaded files still count.",
        "Unknown remains for disagreements in the target window, unavailable publisher projects, input conflicts, errors, or unfinished horizons. No empty/missing source is treated as proof of inactivity.",
        "recently-active-labels.jsonl selects rows with observed activity during the prior 12 months, for studying onset of inactivity instead of repeatedly counting projects already quiet at cutoff.",
        "Use cutoff-time features and chronological/repository separation. Select this target explicitly when fitting; do not pass it to the current confirmed-cessation trainer as interchangeable ground truth. No model was trained.", ""]
    atomic_bytes(output / "REPORT.md", "\n".join(report).encode())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
