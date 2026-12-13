"""Current release inventory completeness, first uploads and availability boundaries."""

from uuid import uuid4

import pytest

from reposeer.collectors.package.release_census import current_release_census
from reposeer.contracts.models import RawRecord
from reposeer.features.package import PackageFeatures

NOW = "2026-11-24T12:00:00.000Z"


def file(uploaded, **extra):
    return {"upload_time_iso_8601": uploaded, **extra}


def observation(releases):
    return RawRecord(
        schema_version="0.1.0", record_type="raw_record", raw_record_id=f"raw:{uuid4()}",
        run_id=str(uuid4()), source="pypi_json", source_record_type="dependency_metadata",
        source_record_id="demo-pkg", package_id="pypi:demo-pkg", repo_id=None,
        source_url="https://pypi.org/pypi/demo-pkg/json", retrieved_at=NOW,
        event_at=None, available_at=None, http_status=None, raw_body_sha256=None,
        payload={"info": {"name": "Demo_Pkg"}, "releases": releases},
    )


def features(census):
    return PackageFeatures.compute("pypi:demo-pkg", census.cutoff_at, census.releases, [census.coverage]).features


def test_versions_use_first_file_upload_and_preserve_yanked_release_occurrence():
    raw = observation({
        "1.0": [file("2026-11-01T00:00:00Z"), file("2024-01-01T00:00:00Z")],
        "2.0": [file("2026-08-24T12:00:00Z", yanked=True)],
        "3.0": [file(NOW)],
    })
    census = current_release_census(raw, cutoff_at=NOW)
    assert census.coverage.status == "complete" and census.coverage.records_observed == 3
    assert [row.uploaded_at for row in census.releases] == [
        "2024-01-01T00:00:00.000Z", "2026-08-24T12:00:00.000Z", NOW]
    calculated = features(census)
    assert calculated["releases_total"] == 3
    assert calculated["release_count_3m"] == 1  # exclude the exact lower boundary and later wheel of 1.0
    assert calculated["release_count_6m"] == calculated["release_count_12m"] == 2
    assert calculated["days_since_latest_release"] == 0
    for row in census.releases:
        assert row.provenance.raw_record_ids == [raw.raw_record_id]
        assert row.provenance.valid_at == row.provenance.available_at == NOW
        assert row.provenance.temporal_basis == "observation"
        assert row.repo_id is None and row.is_yanked is None
        assert row.requires_python is None and row.dependencies is None
    changed = current_release_census(observation({"1.0": [file(NOW)]}), cutoff_at=NOW)
    assert changed.payload_sha256 != census.payload_sha256


def test_current_observation_cannot_establish_a_past_census_even_when_uploads_are_old():
    census = current_release_census(observation({"1.0": [file("2024-01-01T00:00:00Z")]}),
                                    cutoff_at="2026-11-24T11:59:59.999Z")
    assert census.coverage.status == "unavailable"
    assert census.coverage.missing_reason == "historical_unavailable"
    assert census.releases == [] and all(value is None for value in features(census).values())


@pytest.mark.parametrize("inventory", [[], {"1.0": []}, {"1.0": None}, {"1.0": [None]},
    {"1.0": [file(None)]}, {"1.0": [file("2026-01-01")]},
    {"1.0": [file("2026-11-24T12:00:00.000001Z")]},  # do not round future microseconds into the cutoff
    {"1.0": [file("0001-01-01T00:00:00Z")]},
    {"1.0": [file("not a date")]}, {"1.0": [file(NOW), {}]}])
def test_incomplete_or_malformed_inventory_never_turns_into_known_counts(inventory):
    census = current_release_census(observation(inventory), cutoff_at=NOW)
    assert census.coverage.status in {"partial", "unavailable"}
    assert census.coverage.missing_reason == "parse_error" and census.issues
    assert all(value is None for value in features(census).values())


def test_empty_and_missing_inventories_have_different_meanings():
    empty = current_release_census(observation({}), cutoff_at=NOW)
    assert empty.coverage.status == "complete"
    assert features(empty)["releases_total"] == features(empty)["release_count_12m"] == 0
    assert features(empty)["package_age_days"] is None
    missing = current_release_census(observation(None), cutoff_at=NOW)
    assert missing.coverage.status == "unavailable" and missing.coverage.missing_reason == "not_collected"
    assert all(value is None for value in features(missing).values())


def test_release_inventory_requires_the_matching_official_package_endpoint():
    raw = observation({})
    for changed in [raw.model_copy(update={"source_url": "https://pypi.org/pypi/other/json"}),
                    raw.model_copy(update={"payload": {"info": {"name": "other"}, "releases": {}}}),
                    raw.model_copy(update={"source_record_type": "github_repository"})]:
        with pytest.raises(ValueError):
            current_release_census(changed, cutoff_at=NOW)


def test_offset_timestamps_are_normalized_before_calculating_windows():
    census = current_release_census(observation({"1.0": [file("2026-11-24T19:00:00+07:00")]}), cutoff_at=NOW)
    assert census.releases[0].uploaded_at == NOW
    assert features(census)["release_count_3m"] == 1


def test_microseconds_after_the_lower_window_boundary_stay_inside_the_window():
    census = current_release_census(observation({
        "1.0": [file("2026-08-24T12:00:00.000001Z")],
    }), cutoff_at=NOW)
    assert census.releases[0].uploaded_at == "2026-08-24T12:00:00.001Z"
    assert features(census)["release_count_3m"] == 1
