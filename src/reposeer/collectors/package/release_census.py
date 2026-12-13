"""Current PyPI release inventory; never backdate a newly observed census."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Literal

from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    package_id,
)
from reposeer.contracts.models import (
    ContractModel,
    Coverage,
    PackageRelease,
    Provenance,
    RawRecord,
    TimeRange,
)

POLICY_VERSION = "pypi-current-release-inventory-1"
INVENTORY_LIMITATIONS = [
    "Release features describe the versions and files retained in the observed PyPI project JSON inventory.",
    "Deleted releases/files and an earlier first upload removed from PyPI are not reconstructed.",
    "The current release inventory does not verify package history before its observation time.",
]


class CurrentReleaseCensus(ContractModel):
    policy_version: Literal["pypi-current-release-inventory-1"] = POLICY_VERSION
    raw_record_id: str
    payload_sha256: str
    cutoff_at: str
    observed_at: str
    releases: list[PackageRelease]
    coverage: Coverage
    issues: list[str]
    limitations: list[str]


def current_release_census(raw: RawRecord, *, cutoff_at: str) -> CurrentReleaseCensus:
    """Deduplicate versions by their earliest retained file upload, with fail-closed coverage."""
    checked_timestamp(cutoff_at)
    if (raw.source != "pypi_json" or raw.source_record_type != "dependency_metadata"
            or raw.package_id is None
            or raw.source_url != f"https://pypi.org/pypi/{raw.package_id.removeprefix('pypi:')}/json"):
        raise ValueError("release_census_requires_package_pypi_observation")
    info = raw.payload.get("info")
    if not isinstance(info, dict) or package_id(info.get("name")) != raw.package_id:
        raise ValueError("release_census_package_identity_mismatch")
    releases, issues = [], set()
    digest = hashlib.sha256(json.dumps(raw.payload, sort_keys=True, ensure_ascii=False,
                                      separators=(",", ":")).encode()).hexdigest()

    def result(status, reason, *, window=None):
        return CurrentReleaseCensus(
            raw_record_id=raw.raw_record_id, payload_sha256=digest, cutoff_at=cutoff_at,
            observed_at=raw.retrieved_at, releases=releases,
            coverage=Coverage(data_group="releases", status=status, time_range=window,
                              records_observed=len(releases), missing_reason=reason),
            issues=sorted(issues), limitations=INVENTORY_LIMITATIONS,
        )

    if raw.retrieved_at > cutoff_at:
        return result("unavailable", "historical_unavailable")
    inventory = raw.payload.get("releases")
    if inventory is None:
        return result("unavailable", "not_collected")
    if not isinstance(inventory, dict):
        issues.add("invalid_release_inventory")
        return result("unavailable", "parse_error")
    observed = datetime.fromisoformat(raw.retrieved_at)
    provenance = Provenance(
        source=raw.source, source_url=raw.source_url, retrieved_at=raw.retrieved_at,
        valid_at=raw.retrieved_at, available_at=raw.retrieved_at, temporal_basis="observation",
        raw_record_ids=[raw.raw_record_id], missing_fields=[],
    )
    for version, files in sorted(inventory.items()):
        if not isinstance(version, str) or not version.strip() or not isinstance(files, list) or not files:
            issues.add("version_without_dated_files")
            continue
        uploads = []
        for file in files:
            try:
                timestamp = file.get("upload_time_iso_8601") if isinstance(file, dict) else None
                if not isinstance(timestamp, str):
                    raise ValueError("missing upload timestamp")
                uploaded = datetime.fromisoformat(timestamp)
                if uploaded.tzinfo is None or uploaded.utcoffset() is None or uploaded > observed:
                    raise ValueError("unverified upload time")
                if uploaded <= datetime.min.replace(tzinfo=UTC) + timedelta(milliseconds=1):
                    raise ValueError("upload timestamp has no supported preceding window")
                canonical = format_utc_timestamp(uploaded)
                # Preserve half-open boundaries when the provider supplies microseconds.
                if datetime.fromisoformat(canonical) < uploaded:
                    canonical = format_utc_timestamp(datetime.fromisoformat(canonical) + timedelta(milliseconds=1))
                uploads.append((uploaded, canonical, file))
            except (ValueError, TypeError, OverflowError):
                issues.add("invalid_file_upload_timestamp")
        if not uploads:
            continue
        _, uploaded_at, first_file = min(uploads, key=lambda row: row[0])
        requires_python = first_file.get("requires_python")
        releases.append(PackageRelease(
            schema_version="0.1.0", record_type="package_release", package_id=raw.package_id,
            repo_id=None, version=version, uploaded_at=uploaded_at,
            requires_python=requires_python if isinstance(requires_python, str) and requires_python.strip() else None,
            dependencies=None, is_yanked=None, yanked_reason=None, yanked_status_at=None,
            provenance=provenance,
        ))
    if issues:
        return result("partial" if releases else "unavailable", "parse_error")
    start = add_calendar_months(cutoff_at, -12)
    if releases:
        first = min(row.uploaded_at for row in releases)
        start = min(start, format_utc_timestamp(datetime.fromisoformat(first) - timedelta(milliseconds=1)))
    return result("complete", None, window=TimeRange(start_at=start, end_at=cutoff_at))
