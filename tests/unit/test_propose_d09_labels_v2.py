from types import SimpleNamespace

import pytest
from scripts import propose_d09_labels_v2 as labels
from scripts import run_d09_drive as drive
from tests.unit.test_propose_d09_labels import MAPPING, NOW, checked_snapshot
from tools.coordination._common import atomic_bytes

from reposeer.maintenance.labels import HistoricalOfficialStatus


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We have stopped maintaining this library.", "self_cessation"),
        ("No further updates will be provided for this package.", "self_cessation"),
        ("Sample-lib has reached end of life.", "self_cessation"),
        ("This project is no longer maintained.", "self_cessation"),
        ("This project is no longer maintained by Alice; Bob is now the maintainer.", "handover_or_resumption"),
        ("This project is no longer maintained by Alice.", "maintainer_scope_uncertain"),
        ("Our library is still maintained.", "maintenance_continues"),
        ("This project is not abandoned.", "maintenance_continues"),
        ("This project is actively maintained.\nLater:\nThis project is discontinued.", "self_cessation"),
        ("We will stop maintaining this project.", "scheduled_or_transition"),
        ("This project is archived.", "self_archival_or_migration"),
        ("This project has moved to a new repository.", "self_archival_or_migration"),
        ("The Python 3.7 dependency is no longer maintained.", "likely_other_scope"),
        ("This project is based on OldLib that is no longer maintained.", "likely_other_scope"),
        ("UNMAINTAINED", "ambiguous_scope"),
        ("daily = [Parameters.SUNSET]", "no_signal"),
    ],
)
def test_scope_wording_and_counterexamples(text, expected):
    assert labels.notice_scope(text, "pypi:sample-lib")[0] == expected


def event(**changes):
    fields = {
        "event_type": "MAINTENANCE_CEASED", "cessation_confirmed": True,
        "announced_at": "2022-05-01T00:00:00.000Z", "effective_at": "2022-05-01T00:00:00.000Z",
        "verified_at": "2022-05-02T00:00:00.000Z", "available_at": "2022-05-02T00:00:00.000Z",
        "revoked_at": None, "ledger_revision": "event-v1", "verifier": "independent-review",
        "verification_policy_version": "v1", "evidence_ids": ["notice-1"],
    }
    return HistoricalOfficialStatus.model_validate(fields | changes)


def notice(scope="self_cessation", **changes):
    return {"scope_signal": scope, "authority_hint": True, "observed_at": "2022-05-01T00:00:00.000Z", "effective_at": None} | changes


def test_release_early_in_year_is_used_and_silence_is_not_abandonment():
    result = labels.propose(MAPPING, [], {"observed_at": "2022-01-01T00:00:00.000Z"}, NOW)
    assert result["suggested_label"] == 0
    assert result["suggestion_reason"] == "package_release_anywhere_in_horizon"
    assert result["label"] is None and not result["coverage_verified"]
    silent = labels.propose(MAPPING, [], None, NOW)
    assert silent["suggested_label"] is None


def test_incomplete_horizon_and_release_at_cutoff_still_abstain():
    result = labels.propose(MAPPING, [], {"observed_at": "2022-01-01T00:00:00.000Z"}, "2022-02-01T00:00:00.000Z")
    assert result["suggestion_reason"] == "horizon_not_finished"
    boundary = labels.propose(MAPPING, [], {"observed_at": MAPPING["cutoff_at"]}, NOW)
    assert boundary["suggested_label"] is None


def test_approved_effective_date_takes_priority_over_release_heuristic():
    result = labels.propose(MAPPING, [], {"observed_at": "2022-12-01T00:00:00.000Z"}, NOW, official_events=[event()])
    assert result["suggested_label"] == 1
    assert result["evidence_tier"] == "approved_event"
    excluded = labels.propose(MAPPING | {"cutoff_at": "2022-06-30T23:59:59.999Z"}, [], None, NOW, official_events=[event()])
    assert excluded["disposition"] == "excluded_known_status" and excluded["suggested_label"] is None


def test_negative_reference_cannot_be_transferred_to_another_window():
    ref = {k: MAPPING[k] for k in ("package_id", "repo_group_id", "cutoff_at")} | {"label": 0}
    result = labels.propose(MAPPING, [], None, NOW, reference=ref)
    assert result["suggested_label"] == 0 and result["evidence_tier"] == "approved_reference"
    with pytest.raises(ValueError, match="another package-cutoff"):
        labels.propose(MAPPING | {"cutoff_at": "2022-03-31T23:59:59.999Z"}, [], None, NOW, reference=ref)


def test_no_reference_or_text_can_override_explicit_conflicts():
    result = labels.propose(MAPPING, [notice()], {"observed_at": "2022-12-01T00:00:00.000Z"}, NOW)
    assert result["suggested_label"] is None and result["suggestion_reason"] == "cessation_maintenance_conflict"
    result = labels.propose(MAPPING, [notice("ambiguous_scope")], {"observed_at": "2022-12-01T00:00:00.000Z"}, NOW)
    assert result["suggested_label"] is None


def test_unverified_cessation_authority_still_requires_resolution():
    result = labels.propose(MAPPING, [notice(authority_hint=False)], {"observed_at": "2022-12-01T00:00:00.000Z"}, NOW)
    assert result["suggested_label"] is None
    assert result["suggestion_reason"] == "unresolved_scope_authority_or_schedule"


def test_handover_is_not_cessation_and_does_not_block_release_evidence():
    result = labels.propose(MAPPING, [notice("handover_or_resumption")], {"observed_at": "2022-01-01T00:00:00.000Z"}, NOW)
    assert result["suggested_label"] == 0
    alone = labels.propose(MAPPING, [notice("self_archival_or_migration")], None, NOW)
    assert alone["suggested_label"] is None


def test_direct_maintenance_statement_can_help_without_a_release():
    result = labels.propose(MAPPING, [notice("maintenance_continues")], None, NOW)
    assert result["suggested_label"] == 0 and result["evidence_tier"] == "direct_statement"


def test_effective_date_is_extracted_only_when_explicit():
    assert labels.explicit_effective_date("This package is unmaintained since 2021-10-01.") == "2021-10-01T00:00:00.000Z"
    assert labels.explicit_effective_date("This package is unmaintained. Version 2021-10-01.") is None


def test_pinned_documents_are_verified_and_mutation_is_rejected(tmp_path):
    scan = tmp_path / "scan"
    document = scan / "readme.txt"
    atomic_bytes(document, b"We have stopped maintaining this library.")
    atomic_bytes(scan / "leads.jsonl", drive.jsonl([{
        "package_id": "pypi:sample-lib", "repo_group_id": "github:repository:12", "source_kind": "pinned_document",
        "source_path": str(document), "source_sha256": drive.file_digest(document),
        "source_timestamp": "2022-05-01T00:00:00.000Z", "source_url": "https://github.com/team/sample-lib/blob/abc/README.md", "revision": "abc",
    }]))
    hashes = {}
    found = labels.document_evidence([scan], hashes)
    assert found[("pypi:sample-lib", "github:repository:12")][0]["scope_signal"] == "self_cessation"
    document.write_bytes(b"Changed source")
    with pytest.raises(ValueError, match="checksum differs"):
        labels.document_evidence([scan], {})


def test_bulk_run_uses_named_package_release_despite_changed_repo_url(tmp_path):
    root, source = checked_snapshot(tmp_path)
    data = list(labels.base.rows(source))
    data[0]["uploaded_at"] = "2022-01-01 00:00:00.000"
    data[0]["project_urls"] = ["Source,https://github.com/new-team/new-repo"]
    source.write_bytes(drive.jsonl(data))
    receipt = source.parent / "distributions.json"
    atomic_bytes(receipt, drive.canonical_json({"path": "sources/distributions-body.jsonl", "content_sha256": drive.file_digest(source)}), immutable=False)
    manifest_path = tmp_path / "audit/input-manifest.json"
    manifest = labels.base.json_file(manifest_path)
    manifest["sha256_by_path"][str(source)] = drive.file_digest(source)
    atomic_bytes(manifest_path, drive.canonical_json(manifest), immutable=False)
    output = tmp_path / "v2"
    summary = labels.run(SimpleNamespace(review_dir=root, output_dir=output))
    assert summary["suggested_labels"] == {"0": 1}
    row = next(labels.base.rows(output / "draft-labels.jsonl"))
    assert row["label"] is None and row["split"] == "train"
    with pytest.raises(ValueError, match="new output directory"):
        labels.run(SimpleNamespace(review_dir=root, output_dir=output))
