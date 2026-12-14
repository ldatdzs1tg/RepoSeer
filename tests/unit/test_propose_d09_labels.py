from types import SimpleNamespace

import pytest
from scripts import propose_d09_labels as labels
from scripts import run_d09_drive as drive
from tools.coordination._common import atomic_bytes

MAPPING = {
    "package_id": "pypi:sample-lib", "repo_group_id": "github:repository:12",
    "repo_url": "https://github.com/team/sample-lib", "cutoff_at": "2021-12-31T23:59:59.999Z",
    "status": "mapping_sources_matched",
}
NOW = "2026-11-15T12:00:00.000Z"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("This package is not maintained anymore.", "self_cessation"),
        ("Sample_lib is now **UNMAINTAINED**.", "self_cessation"),
        ("This project has been abandoned.", "self_cessation"),
        ("This project is based on OldLib that is no longer maintained.", "likely_other_scope"),
        ("Python 3.7 is no longer maintained so we drop compatibility.", "likely_other_scope"),
        ("The grpc-stubs dependency will not be updated.", "likely_other_scope"),
        ("This project will no longer maintain this package.", "scheduled_or_transition"),
        ("daily = [Parameters.SUNSET]", "no_cessation_signal"),
        ("Something is no longer maintained.", "ambiguous_scope"),
        ("Our library is no longer maintained. Use Other instead.", "self_cessation"),
    ],
)
def test_package_scope_and_future_tense(text, expected):
    assert labels.notice_scope(text, "pypi:sample-lib")[0] == expected


def notice(at="2022-03-01T00:00:00.000Z", scope="self_cessation", authority=True):
    return {"observed_at": at, "scope_signal": scope, "authority_hint": authority}


def test_self_notice_proposes_one_but_does_not_invent_effective_date_or_approval():
    result = labels.propose(MAPPING, [notice()], None, NOW)
    assert result["suggested_label"] == 1
    assert result["label"] is None and result["approval_status"] == "unreviewed"
    assert not result["strict_training_eligible"] and not result["confidence_calibrated"]
    assert "notice_observation_is_not_verified_effective_date" in result["flags"]


def test_unknown_source_authority_cannot_propose_positive():
    assert labels.propose(MAPPING, [notice(authority=False)], None, NOW)["suggested_label"] is None


def test_notice_at_cutoff_is_preexisting_and_after_horizon_is_not_positive():
    result = labels.propose(MAPPING, [notice(MAPPING["cutoff_at"])], None, NOW)
    assert result["suggestion_reason"] == "preexisting_status_candidate"
    assert result["suggested_label"] is None
    later = labels.propose(MAPPING, [notice("2023-01-01T00:00:00.000Z")], None, NOW)
    assert later["suggested_label"] is None
    boundary = labels.propose(MAPPING, [notice("2022-12-31T23:59:59.999Z")], None, NOW)
    assert boundary["suggested_label"] == 1


def test_late_release_is_only_a_weak_negative_and_silence_stays_unknown():
    release = {"observed_at": "2022-12-30T00:00:00.000Z"}
    result = labels.propose(MAPPING, [], release, NOW)
    assert result["suggested_label"] == 0 and result["label"] is None
    assert not result["coverage_verified"]
    assert "full_followup_not_verified" in result["flags"]
    assert labels.propose(MAPPING, [], None, NOW)["suggested_label"] is None
    assert labels.propose(MAPPING, [], release, "2022-12-30T01:00:00.000Z")["suggested_label"] is None


def test_ambiguous_scope_and_resumed_releases_abstain():
    release = {"observed_at": "2022-12-30T00:00:00.000Z"}
    assert labels.propose(MAPPING, [notice(scope="ambiguous_scope")], release, NOW)["suggested_label"] is None
    result = labels.propose(MAPPING, [notice()], release, NOW)
    assert result["suggested_label"] is None
    assert result["suggestion_reason"] == "release_after_notice_needs_resolution"


def checked_snapshot(tmp_path):
    snapshot = tmp_path / "snapshot"
    batch = snapshot / "batches/batch-00000"
    mapping_path = batch / "verification/mapping.jsonl"
    atomic_bytes(mapping_path, drive.jsonl([MAPPING]))
    atomic_bytes(batch / "verification/summary.json", drive.canonical_json({"path": "mapping.jsonl"}))
    source = batch / "shard-0000/sources/distributions-body.jsonl"
    atomic_bytes(source, drive.jsonl([{
        "name": "sample-lib", "version": "1.0", "uploaded_at": "2022-12-30 00:00:00.000",
        "sha256": "a" * 64, "project_urls": ["Source,https://github.com/team/sample-lib"],
    }]))
    atomic_bytes(source.parent / "distributions.json", drive.canonical_json({
        "path": "sources/distributions-body.jsonl", "content_sha256": drive.file_digest(source),
    }))
    audit = tmp_path / "audit"
    atomic_bytes(audit / "summary.json", drive.canonical_json({"run_dir": str(snapshot), "audited_batches": ["batch-00000"]}))
    atomic_bytes(audit / "input-manifest.json", drive.canonical_json({"sha256_by_path": {
        str(mapping_path): drive.file_digest(mapping_path), str(source): drive.file_digest(source),
    }}))
    root = tmp_path / "review"
    atomic_bytes(root / "summary.json", drive.canonical_json({"status": "ready_for_review", "plans": [{"audit_dir": str(audit)}]}))
    for name in ("official-leads.jsonl", "publisher-notices.jsonl"):
        atomic_bytes(root / name, b"")
    return root, source


def test_bulk_run_preserves_decisions_and_rejects_changed_audited_inputs(tmp_path):
    root, source = checked_snapshot(tmp_path)
    decisions = root / "outcome-review-round-v1/member-01-decisions.jsonl"
    atomic_bytes(decisions, drive.jsonl([{"reviewer": "already reviewed", "label": 1}]))
    before = decisions.read_bytes()
    output = tmp_path / "drafts"
    summary = labels.run(SimpleNamespace(review_dir=root, output_dir=output))
    assert summary["suggested_labels"] == {"0": 1} and summary["approved_labels"] == 0
    assert decisions.read_bytes() == before
    assert list(labels.rows(output / "draft-labels.jsonl"))[0]["label"] is None
    with pytest.raises(ValueError, match="new output directory"):
        labels.run(SimpleNamespace(review_dir=root, output_dir=output))
    source.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed after the audit"):
        labels.run(SimpleNamespace(review_dir=root, output_dir=tmp_path / "changed-source-drafts"))
