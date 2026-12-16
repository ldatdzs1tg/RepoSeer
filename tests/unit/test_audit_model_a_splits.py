import pytest
from scripts.audit_model_a_splits import attach_verified_mapping, audit_splits, materialize_splits

from reposeer.contracts.identity import add_calendar_months
from reposeer.modeling.identity_groups import IDENTITY_GROUP_COLUMN, IdentityGroups

TIMES = {
    "fold_fit_at": "2022-12-31T23:59:59.999Z",
    "validation_start_at": "2023-01-01T00:00:00.000Z",
    "selection_freeze_at": "2024-09-30T23:59:59.999Z",
    "test_start_at": "2024-10-01T00:00:00.000Z",
    "test_end_at": "2025-01-01T00:00:00.000Z",
    "evaluation_as_of": "2026-01-01T00:00:00.000Z",
}


def row(name, cutoff, group, *, label=0, available_at=None, event=None):
    cutoff_at = f"{cutoff}T23:59:59.999Z"
    horizon = add_calendar_months(cutoff_at, 12)
    identity = f"github:repository:{group}"
    return {
        "package_id": f"pypi:{name}",
        "cutoff_at": cutoff_at,
        "repo_id": identity,
        "repo_group_id": identity,
        "outcome_end_at": horizon,
        "horizon_end_at": horizon,
        "label_available_at": available_at or horizon,
        "label": label,
        "in_risk_set": True,
        "event_effective_at": horizon if label == 1 else None,
        "event_id": event,
    }


def test_purges_overlapping_horizons_late_labels_and_heldout_groups():
    train_overlap = row("overlap", "2022-06-30", 1)
    train_late = row("late", "2021-12-31", 2, available_at="2023-01-02T00:00:00.000Z")
    train_shared = row("shared-early", "2021-09-30", 3)
    val_shared_event = row("event-early", "2023-06-30", 4, label=1, event="same-notice")
    test_event = row("event-late", "2024-12-31", 5, label=1, event="same-notice")
    holdout_unknown = row("shared-late", "2024-12-31", 3)
    rows = [train_overlap, train_late, train_shared, val_shared_event, test_event]
    splits, result = materialize_splits([*rows, holdout_unknown], rows, **TIMES)
    graph = IdentityGroups.from_rows([*rows, holdout_unknown])
    assert splits == {"train": [], "validation": [], "test": [
        {**test_event, IDENTITY_GROUP_COLUMN: graph.group_for(test_event["package_id"], test_event["repo_group_id"])}
    ]}
    assert result["splits"]["train"]["purged"]["overlapping_horizon"] == 1
    assert result["splits"]["train"]["purged"]["label_unavailable_at_decision"] == 1
    assert result["splits"]["train"]["group_or_event_purged"] == 1
    assert result["splits"]["validation"]["group_or_event_purged"] == 1
    assert result["splits"]["test"]["repo_group_disjoint"]["labels"] == {"0": 0, "1": 1}
    assert result["status"] == "insufficient_classes_after_purge"


def test_retrospective_mode_preserves_real_review_dates_without_claiming_prospective_accuracy():
    now = "2026-01-01T00:00:00.000Z"
    sample = row("reviewed-now", "2021-12-31", 9, available_at=now)
    times = {**TIMES, "fold_fit_at": now, "selection_freeze_at": now}
    with pytest.raises(ValueError, match="out of order"):
        audit_splits([sample], [sample], **times)
    result = audit_splits([sample], [sample], **times, purpose="retrospective_analysis")
    assert result["splits"]["train"]["chronological"]["rows"] == 1
    assert result["prospective_accuracy_claim_supported"] is False
    times["fold_fit_at"] = "2025-12-31T00:00:00.000Z"
    late = audit_splits([sample], [sample], **times, purpose="retrospective_analysis")
    assert late["splits"]["train"]["purged"]["label_unavailable_at_decision"] == 1


def test_package_migration_and_unlabeled_transitive_bridge_reserve_holdout():
    early = row("first", "2021-09-30", 10)
    late = row("second", "2024-12-31", 20)
    bridges = [row("migration", "2020-01-01", 10), row("migration", "2025-01-01", 20)]
    # One bridge is outside every split and neither has a strict outcome.
    splits, audit = materialize_splits([early, late, *bridges], [early, late], **TIMES)
    assert not splits["train"]
    assert len(splits["test"]) == 1
    assert audit["identity_grouping"]["identity_groups"] == 1
    assert audit["splits"]["train"]["group_or_event_purged"] == 1
    assert audit["splits"]["test"]["identity_group_disjoint"]["identity_groups"] == 1


def test_unmapped_later_package_and_supplemental_graph_are_protected():
    early = row("migration", "2021-09-30", 10)
    later_unknown = {"package_id": "pypi:migration", "cutoff_at": "2024-12-31T23:59:59.999Z"}
    splits, _ = materialize_splits([early, later_unknown], [early], **TIMES)
    assert not splits["train"]

    late = row("different", "2024-12-31", 20)
    graph = IdentityGroups([("pypi:bridge", "github:repository:10"), ("pypi:bridge", "github:repository:20")])
    splits, audit = materialize_splits([early, late], [early, late], identity_groups=graph, **TIMES)
    assert not splits["train"] and len(splits["test"]) == 1
    assert audit["identity_grouping"]["scope"] == "universe_and_supplied_mappings"


def test_verified_unreviewed_mappings_are_preserved_but_conflicts_fail():
    early = row("example", "2021-09-30", 10)
    unreviewed = {k: early[k] for k in ("package_id", "cutoff_at")}
    mapping = {**early, "status": "mapping_sources_matched"}
    assert attach_verified_mapping(unreviewed, mapping)["repo_group_id"] == early["repo_group_id"]
    assert attach_verified_mapping(unreviewed, {**mapping, "status": "unverified"}) == unreviewed
    with pytest.raises(ValueError, match="disagree"):
        attach_verified_mapping({**unreviewed, "repo_group_id": "github:repository:11"}, mapping)


def test_minimum_gate_counts_independent_components_not_repository_ids():
    from scripts.train_model_a import minimum_sample_deficits

    first = row("first", "2021-09-30", 10)
    second = row("second", "2021-11-30", 20, label=1)
    graph = IdentityGroups([("pypi:bridge", "github:repository:10"), ("pypi:bridge", "github:repository:20")])
    _, audit = materialize_splits([first, second], [first, second], identity_groups=graph, **TIMES)
    stats = audit["splits"]["train"]["identity_group_disjoint"]
    assert stats["repo_groups"] == 2 and stats["identity_groups"] == 1
    assert minimum_sample_deficits(audit)["train"]["identity_groups"] == 19


def test_drive_audit_includes_verified_but_unreviewed_mapping(tmp_path):
    import json

    import polars as pl
    from scripts import run_d09_drive as drive

    batch = tmp_path / "batches" / "batch-00001"
    directory = batch / "reviewed" / "checked"
    directory.mkdir(parents=True)
    verification = batch / "verification"
    verification.mkdir()
    early = row("early", "2021-09-30", 10)
    later = row("late", "2024-12-31", 10)
    eligibility = [early, {k: later[k] for k in ("package_id", "cutoff_at")}]
    (directory / "eligibility.json").write_text(json.dumps(eligibility), encoding="utf-8")
    (directory / "summary.json").write_text(json.dumps({"strict_rows": 1}), encoding="utf-8")
    pl.DataFrame([early]).write_parquet(directory / "strict_e0_rows.parquet")
    raw = drive.jsonl([{**later, "status": "mapping_sources_matched"}])
    (verification / "mapping_evidence.jsonl").write_bytes(raw)
    (verification / "summary.json").write_text(json.dumps({
        "path": "mapping_evidence.jsonl", "content_sha256": drive.digest(raw),
    }), encoding="utf-8")
    audit = drive.audit_run(tmp_path, [directory], TIMES["evaluation_as_of"])
    assert audit["splits"]["train"]["group_or_event_purged"] == 1
    assert audit["splits"]["train"]["identity_group_disjoint"]["rows"] == 0
    (verification / "mapping_evidence.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="mapping evidence changed"):
        drive.audit_run(tmp_path, [directory], TIMES["evaluation_as_of"])


def test_model_a_training_reaudits_frozen_identity_graph_before_fit(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from scripts import train_model_a as train

    from reposeer.modeling.identity_groups import IDENTITY_GROUPS_FILE

    data = tmp_path / "data"
    data.mkdir()
    early = row("early", "2020-09-30", 10)
    late = row("late", "2024-12-31", 20)
    graph = IdentityGroups.from_rows([early, late]).union(IdentityGroups([
        ("pypi:bridge", "github:repository:10"), ("pypi:bridge", "github:repository:20"),
    ]))
    path = data / IDENTITY_GROUPS_FILE
    path.write_bytes(graph.manifest_bytes())
    summary = {"identity_grouping": graph.summary(), "source_manifest_sha256": "checked"}
    monkeypatch.setattr(train, "load_prepared", lambda _: (
        summary, [early, late], [early, late], {str(path.resolve()): graph.sha256},
    ))
    args = SimpleNamespace(data_dir=data, output_dir=tmp_path / "run", **train.DEFAULT_WINDOWS)
    result = train.run(args)
    assert result["status"] == "blocked_missing_classes"
    assert (args.output_dir / IDENTITY_GROUPS_FILE).read_bytes() == graph.manifest_bytes()
    audit = json.loads((args.output_dir / "split-audit.json").read_bytes())
    assert audit["splits"]["train"]["group_or_event_purged"] == 1
    assert not (args.output_dir / "model-a.json").exists()

    summary.pop("identity_grouping")
    args.output_dir = tmp_path / "legacy"
    with pytest.raises(ValueError, match="legacy Model A sample"):
        train.run(args)
    assert not args.output_dir.exists()
