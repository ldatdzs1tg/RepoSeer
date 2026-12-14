import math

import pytest
from scripts import prepare_release_inactivity as prepare

from reposeer.features.release_inactivity import FEATURE_NAMES, compute_features

CUTOFF = "2022-12-31T23:59:59.999Z"


def releases(*dates):
    return [{"version": str(i + 1), "available_at": at} for i, at in enumerate(dates)]


def test_feature_windows_boundaries_and_future_invariance():
    rows = releases("2020-01-01T00:00:00.000Z", "2021-12-31T23:59:59.999Z", "2022-06-30T23:59:59.999Z", "2022-09-30T23:59:59.999Z", "2022-12-01T00:00:00.000Z")
    values = compute_features(rows, CUTOFF)
    assert tuple(values) == FEATURE_NAMES
    assert values["release_count_3m"] == 1
    assert values["release_count_6m"] == 2
    assert values["release_count_12m"] == 3
    assert values["release_count_previous_12m"] == 1
    assert values["recent_release_share_3m"] == 1 / 3
    assert values["release_growth_log_ratio"] == math.log(2)
    assert values["active_release_months_12m"] == 3
    assert values == compute_features(rows + [{"version": "future", "available_at": "2023-01-01T00:00:00.000Z"}], CUTOFF)


def test_missing_lifetime_or_cadence_is_not_filled_with_zero():
    row = releases("2022-06-01T00:00:00.000Z")
    values = compute_features(row, CUTOFF, lifetime_complete=False, window_24m_complete=False)
    for name in ("package_age_days", "releases_total", "release_count_previous_12m", "release_growth_log_ratio", "median_release_gap_days_24m", "release_gap_cv_24m", "recency_to_median_gap_ratio"):
        assert values[name] is None
    assert values["release_count_3m"] == 0 and values["release_count_12m"] == 1


def test_bursts_invalid_versions_and_no_recent_release_are_handled():
    rows = releases("2022-12-01T00:00:00.000Z", "2022-12-01T00:00:00.000Z", "2022-12-01T00:00:00.000Z")
    rows[0]["version"] = "not a version"
    values = compute_features(rows, CUTOFF)
    assert values["median_release_gap_days_24m"] == 0
    assert values["release_gap_cv_24m"] is None
    assert values["prerelease_fraction_12m"] is None
    assert math.isfinite(values["recency_to_median_gap_ratio"])
    with pytest.raises(ValueError, match="recently active"):
        compute_features(releases("2020-01-01T00:00:00.000Z"), CUTOFF)


def test_latest_evaluation_cutoff_is_selected_without_target_peeking():
    group = next(f"github:repository:{i}" for i in range(1, 100) if prepare.group_split(f"github:repository:{i}") == "test")
    rows = [{"package_id": "pypi:example", "repo_group_id": group, "cutoff_at": c,
        "horizon_end_at": prepare.add_calendar_months(c, 12), "recently_active_at_cutoff": True, "label": y}
        for c, y in (("2024-03-31T23:59:59.999Z", 1), ("2024-12-31T23:59:59.999Z", None))]
    chosen, audit = prepare.select_cohort(rows)
    assert len(chosen) == 1 and chosen[0]["label"] is None
    changed = [{**r, "label": 0 if r["label"] is None else None} for r in rows]
    assert [r["cutoff_at"] for r in prepare.select_cohort(changed)[0]] == [r["cutoff_at"] for r in chosen]
    assert len({r["repo_group_id"] for r in chosen}) == len(chosen)


def test_horizon_overlap_is_purged_and_group_roles_are_stable():
    row = {"cutoff_at": "2021-03-31T23:59:59.999Z", "horizon_end_at": "2022-03-31T23:59:59.999Z"}
    assert not prepare.temporal_eligibility(row, "train")
    row = {"cutoff_at": "2022-12-31T23:59:59.999Z", "horizon_end_at": "2023-12-31T23:59:59.999Z"}
    assert prepare.temporal_eligibility(row, "validation")
    assert prepare.group_split("github:repository:123") == prepare.group_split("github:repository:123")


def test_window_verification_checks_version_sets_and_first_upload_times():
    history = [{"version": "1", "uploaded_at": "2022-06-01T00:00:00.000Z", "sha256": "a" * 64}]
    payload = {"releases": {"2": [{"upload_time_iso_8601": "2022-06-01T00:00:00.000Z"}]}}
    assert prepare.agreed_window(history, payload, "2021-12-31T23:59:59.999Z", CUTOFF) is None
    payload["releases"] = {"1": [{"upload_time_iso_8601": "2022-06-02T00:00:00.000Z"}]}
    assert prepare.agreed_window(history, payload, "2021-12-31T23:59:59.999Z", CUTOFF) is None
    payload["releases"]["1"][0]["upload_time_iso_8601"] = "2022-06-01T00:00:00.000500Z"
    assert prepare.agreed_window(history, payload, "2021-12-31T23:59:59.999Z", CUTOFF)[0]["available_at"] == "2022-06-01T00:00:00.001Z"
