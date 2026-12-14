from copy import deepcopy

from scripts import label_d09_release_inactivity as initial
from scripts import refine_d09_release_inactivity as refined
from tests.unit.test_label_d09_release_inactivity import HISTORY, PROJECT, RECEIPT
from tests.unit.test_propose_d09_labels import MAPPING, NOW


def test_old_artifact_discrepancy_does_not_prevent_empty_window_agreement():
    mapping = MAPPING | {"cutoff_at": "2022-12-31T23:59:59.999Z"}
    project = deepcopy(PROJECT)
    project["releases"]["1"][0]["digests"]["sha256"] = "e" * 64
    row = initial.classify(mapping, HISTORY, project, RECEIPT, NOW)
    assert row["label"] is None
    result = refined.refine_row(row, HISTORY, project, NOW)
    assert result["label"] == 1 and result["window_census_verified"]
    assert not result["full_census_verified"] and not result["maintenance_cessation_inferred"]


def test_missing_release_in_target_window_is_not_filled_as_inactive():
    project = deepcopy(PROJECT)
    del project["releases"]["2"]
    row = initial.classify(MAPPING, HISTORY, project, RECEIPT, NOW)
    assert refined.refine_row(row, HISTORY, project, NOW)["label"] is None


def test_different_dates_crossing_cutoff_remain_unknown():
    project = deepcopy(PROJECT)
    project["releases"]["2"][0]["upload_time_iso_8601"] = "2021-01-02T00:00:00.000Z"
    row = initial.classify(MAPPING, HISTORY, project, RECEIPT, NOW)
    assert refined.refine_row(row, HISTORY, project, NOW)["label"] is None


def test_same_window_versions_can_establish_release_despite_changed_artifacts():
    project = deepcopy(PROJECT)
    project["releases"]["2"][0]["digests"]["sha256"] = "e" * 64
    row = initial.classify(MAPPING, HISTORY, project, RECEIPT, NOW)
    assert row["label"] is None
    result = refined.refine_row(row, HISTORY, project, NOW)
    assert result["label"] == 0 and result["verified_releases_in_horizon"] == 1
    assert result["artifact_verified_releases_in_horizon"] == 0


def test_existing_boundary_verified_presence_is_never_replaced():
    history = [HISTORY[0], {"version": "2", "uploaded_at": MAPPING["cutoff_at"], "sha256": "b" * 64}]
    project = deepcopy(PROJECT)
    project["releases"]["2"][0]["upload_time_iso_8601"] = "2021-12-31T23:59:59.999500Z"
    row = initial.classify(MAPPING, history, project, RECEIPT, NOW)
    assert refined.refine_row(row, history, project, NOW)["label"] == 0


def test_empty_historical_or_publisher_records_do_not_prove_inactivity():
    mapping = MAPPING | {"cutoff_at": "2022-12-31T23:59:59.999Z"}
    no_history = initial.classify(mapping, [], PROJECT, RECEIPT, NOW)
    assert refined.refine_row(no_history, [], PROJECT, NOW)["label"] is None
    project = deepcopy(PROJECT)
    project["releases"] = {"1": [], "2": []}
    no_files = initial.classify(mapping, HISTORY, project, RECEIPT, NOW)
    assert refined.refine_row(no_files, HISTORY, project, NOW)["label"] is None
