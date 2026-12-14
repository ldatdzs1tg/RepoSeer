from copy import deepcopy
from types import SimpleNamespace

import pytest
from scripts import label_d09_release_inactivity as labels
from scripts import run_d09_drive as drive
from tests.unit.test_propose_d09_labels import MAPPING, NOW, checked_snapshot
from tools.coordination._common import atomic_bytes

HISTORY = [{"version": "1", "uploaded_at": "2021-01-01T00:00:00.000Z", "sha256": "a" * 64},
    {"version": "2", "uploaded_at": "2022-01-01T00:00:00.000Z", "sha256": "b" * 64}]
PROJECT = {"info": {"name": "sample-lib"}, "releases": {
    r["version"]: [{"upload_time_iso_8601": r["uploaded_at"], "digests": {"sha256": r["sha256"]}}] for r in HISTORY}}
RECEIPT = {"url": "https://pypi.org/pypi/sample-lib/json", "content_sha256": "c" * 64, "retrieved_at": NOW}


def test_complete_census_yields_released_and_inactive_windows():
    released = labels.classify(MAPPING, HISTORY, PROJECT, RECEIPT, NOW)
    assert released["label"] == 0 and released["verified_releases_in_horizon"] == 1
    assert released["recently_active_at_cutoff"] is True
    quiet = labels.classify(MAPPING | {"cutoff_at": "2022-12-31T23:59:59.999Z"}, HISTORY, PROJECT, RECEIPT, NOW)
    assert quiet["label"] == 1 and quiet["full_census_verified"]
    assert not quiet["maintenance_cessation_inferred"]


def test_missing_history_is_not_inactivity_but_one_verified_upload_still_proves_zero():
    project = deepcopy(PROJECT)
    project["releases"]["3"] = [{"upload_time_iso_8601": "2022-06-01T00:00:00.000Z", "digests": {"sha256": "d" * 64}}]
    unknown = labels.classify(MAPPING, HISTORY[:1], project, RECEIPT, NOW)
    assert unknown["label"] is None and not unknown["full_census_verified"]
    released = labels.classify(MAPPING, HISTORY, project, RECEIPT, NOW)
    assert released["label"] == 0 and not released["full_census_verified"]
    assert released["release_count_in_horizon"] is None


def test_deleted_version_and_changed_artifact_cannot_certify_zero_uploads():
    mapping = MAPPING | {"cutoff_at": "2022-12-31T23:59:59.999Z"}
    deleted = deepcopy(PROJECT)
    del deleted["releases"]["2"]
    assert labels.classify(mapping, HISTORY, deleted, RECEIPT, NOW)["label"] is None
    changed = deepcopy(PROJECT)
    changed["releases"]["2"][0]["digests"]["sha256"] = "d" * 64
    assert labels.classify(mapping, HISTORY, changed, RECEIPT, NOW)["label"] is None


def test_unfinished_horizon_and_missing_project_remain_unknown():
    assert labels.classify(MAPPING, HISTORY, PROJECT, RECEIPT, "2022-06-01T00:00:00.000Z")["label"] is None
    assert labels.classify(MAPPING, HISTORY, None, RECEIPT, NOW)["reason"] == "publisher_project_unavailable"


def test_new_files_on_old_versions_are_not_new_releases():
    project = deepcopy(PROJECT)
    project["releases"]["1"].append({"upload_time_iso_8601": "2023-03-01T00:00:00.000Z", "digests": {"sha256": "f" * 64}})
    row = labels.classify(MAPPING | {"cutoff_at": "2022-12-31T23:59:59.999Z"}, HISTORY, project, RECEIPT, NOW)
    assert row["label"] == 1 and row["verified_releases_in_horizon"] == 0


def test_publisher_identity_and_version_timestamp_must_match():
    other = deepcopy(PROJECT)
    other["info"]["name"] = "another-package"
    with pytest.raises(ValueError, match="identity differs"):
        labels.classify(MAPPING, HISTORY, other, RECEIPT, NOW)
    changed = deepcopy(PROJECT)
    changed["releases"]["2"][0]["upload_time_iso_8601"] = "2022-02-01T00:00:00.000Z"
    assert labels.classify(MAPPING, HISTORY, changed, RECEIPT, NOW)["label"] is None


def test_submillisecond_upload_after_cutoff_belongs_to_future_window():
    history = [HISTORY[0], {"version": "2", "uploaded_at": MAPPING["cutoff_at"], "sha256": "b" * 64}]
    project = deepcopy(PROJECT)
    project["releases"]["2"][0]["upload_time_iso_8601"] = "2021-12-31T23:59:59.999500Z"
    row = labels.classify(MAPPING, history, project, RECEIPT, NOW)
    assert row["label"] == 0 and row["first_verified_release_at"] == "2022-01-01T00:00:00.000Z"


def test_checkpoint_reuse_requires_matching_input_and_retained_source_bytes(tmp_path):
    source = tmp_path / "source.json"
    atomic_bytes(source, b"source")
    path = tmp_path / "checkpoint.json"
    atomic_bytes(path, drive.canonical_json({"status": "checked", "input_fingerprint": "same", "publisher_source": {"path": str(source), "sha256": drive.file_digest(source)}}))
    assert labels.checked_checkpoint(path, "same") is not None
    assert labels.checked_checkpoint(path, "different") is None
    source.write_bytes(b"modified")
    assert labels.checked_checkpoint(path, "same") is None


def test_resumable_bulk_run_keeps_proxy_separate_and_reuses_checked_checkpoint(tmp_path, monkeypatch):
    root, _source = checked_snapshot(tmp_path)
    project = {"info": {"name": "sample-lib"}, "releases": {"1.0": [{"upload_time_iso_8601": "2022-12-30T00:00:00.000Z", "digests": {"sha256": "a" * 64}}]}}
    cache = tmp_path / "cache"
    folder = cache / "projects" / drive.digest(b"pypi:sample-lib")
    atomic_bytes(folder / "project.json", drive.canonical_json(project))
    receipt = {**RECEIPT, "path": "project.json", "content_sha256": drive.file_digest(folder / "project.json")}
    monkeypatch.setattr(labels, "fetch_project", lambda *_: (project, receipt))
    args = SimpleNamespace(review_dir=root, output_dir=tmp_path / "labels", project_cache_dir=cache, resume=False, workers=2)
    result = labels.run(args)
    assert result["labels"] == {"0": 1} and not result["release_inactivity_is_maintenance_cessation"]
    args.resume = True
    monkeypatch.setattr(labels, "fetch_project", lambda *_: pytest.fail("valid checkpoint should be reused"))
    resumed = labels.run(args)
    assert resumed["labels"] == {"0": 1}
    assert not (root / "labels.jsonl").exists()
