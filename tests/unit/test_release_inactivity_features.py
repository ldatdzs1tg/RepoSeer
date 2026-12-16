import math

import pytest
from scripts import prepare_release_inactivity as prepare

from reposeer.features.release_inactivity import FEATURE_NAMES, compute_features
from reposeer.modeling.identity_groups import IDENTITY_GROUP_COLUMN, IdentityGroups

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
    group = next(
        repo for i in range(1, 100)
        if prepare.group_split(
            IdentityGroups([("pypi:example", repo := f"github:repository:{i}")]).group_for("pypi:example", repo)
        ) == "test"
    )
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


def test_connected_group_selection_is_label_blind_and_uses_unselected_bridges():
    def candidate(subject, repo, cutoff, active=True, label=None):
        return {"package_id": f"pypi:{subject}", "repo_group_id": f"github:repository:{repo}",
            "cutoff_at": cutoff, "horizon_end_at": prepare.add_calendar_months(cutoff, 12),
            "recently_active_at_cutoff": active, "label": label}

    for i in range(1, 100):
        rows = [
            candidate("early", i, "2024-03-31T23:59:59.999Z", label=0),
            candidate("bridge", i, "2020-01-01T00:00:00.000Z", active=False),
            candidate("bridge", i + 100, "2021-01-01T00:00:00.000Z", active=False),
            candidate("late", i + 100, "2024-12-31T23:59:59.999Z", label=None),
        ]
        graph = IdentityGroups.from_rows(rows)
        group = graph.group_for(rows[0]["package_id"], rows[0]["repo_group_id"])
        if prepare.group_split(group) == "test":
            break
    else:
        pytest.fail("could not find a deterministic test identity")
    chosen, audit = prepare.select_cohort(rows)
    assert [r["package_id"] for r in chosen] == ["pypi:late"]
    assert chosen[0]["label"] is None
    assert {r[IDENTITY_GROUP_COLUMN] for r in audit.values()} == {group}
    assert {r["split"] for r in audit.values()} == {"test"}
    assert [r["package_id"] for r in prepare.select_cohort(
        [{**r, "label": 1} for r in reversed(rows)]
    )[0]] == ["pypi:late"]
    chosen, audit = prepare.select_cohort(rows, excluded_test_groups={group})
    assert not chosen
    assert audit[(rows[-1]["package_id"], rows[-1]["cutoff_at"])]["disposition"] == "prior_experiment_identity_excluded_from_test"


def test_prior_experiment_reads_checked_identities_and_rejects_changed_inputs(tmp_path):
    import json

    import polars as pl

    old = tmp_path / "old"
    old.mkdir()
    for i, split in enumerate(("train", "validation", "test"), 1):
        pl.DataFrame({"package_id": [f"pypi:p{i}"], "repo_group_id": [f"github:repository:{i}"],
            "label": [i % 2]}).write_parquet(old / f"{split}.parquet")
    summary = {"target": prepare.labels.TARGET,
        "artifact_sha256": {p.name: prepare.drive.file_digest(p) for p in old.iterdir()}}
    (old / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    graph, exposed, hashes = prepare.prior_experiment_identities([old])
    assert len(graph.group_ids) == len(exposed) == 3
    assert len(hashes) == 4
    (old / "test.parquet").write_bytes(b"modified")
    with pytest.raises(ValueError, match="changed or is unchecked"):
        prepare.prior_experiment_identities([old])


def test_preparer_freezes_the_full_checked_mapping_graph(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import polars as pl

    from reposeer.modeling.identity_groups import IDENTITY_GROUPS_FILE

    root, source, output = tmp_path / "review", tmp_path / "labels", tmp_path / "dataset"
    root.mkdir()
    source.mkdir()
    for i in range(1, 100):
        rows = [
            {"package_id": "pypi:early", "repo_group_id": f"github:repository:{i}", "cutoff_at": "2024-03-31T23:59:59.999Z"},
            {"package_id": "pypi:late", "repo_group_id": f"github:repository:{i+100}", "cutoff_at": "2024-12-31T23:59:59.999Z"},
        ]
        bridges = [
            {"package_id": "pypi:bridge", "repo_group_id": f"github:repository:{i}", "cutoff_at": "2020-01-01T00:00:00.000Z"},
            {"package_id": "pypi:bridge", "repo_group_id": f"github:repository:{i+100}", "cutoff_at": "2021-01-01T00:00:00.000Z"},
        ]
        graph = IdentityGroups.from_rows(rows + bridges)
        group = graph.group_for(rows[0]["package_id"], rows[0]["repo_group_id"])
        if prepare.group_split(group) == "test":
            break
    else:
        pytest.fail("could not find a test component")
    mappings = {(r["package_id"], r["cutoff_at"]): dict(r) for r in rows + bridges}
    monkeypatch.setattr(prepare.base, "checked_inputs", lambda _: (mappings, {}, {}))
    publisher = root / "publisher.json"
    publisher.write_text(json.dumps({"info": {"name": "late"}}), encoding="utf-8")
    publisher_sha = prepare.drive.file_digest(publisher)
    for row in rows:
        row.update(target=prepare.labels.TARGET, label=0, recently_active_at_cutoff=True,
            horizon_end_at=prepare.add_calendar_months(row["cutoff_at"], 12),
            label_available_at="2026-01-01T00:00:00.000Z",
            publisher_source_path=str(publisher), publisher_sha256=publisher_sha)
    label_path = source / "release-inactivity-labels.jsonl"
    label_path.write_bytes(prepare.drive.jsonl(rows))
    (source / "summary.json").write_text(json.dumps({"target": prepare.labels.TARGET,
        "labels_sha256": prepare.drive.file_digest(label_path)}), encoding="utf-8")
    (source / "input-manifest.json").write_text(json.dumps({"historical_response_sha256_by_path": {},
        "sha256_by_path": {str(publisher): publisher_sha}}), encoding="utf-8")
    registry = {"pypi:late": {"first_upload_at": "2019-01-01T00:00:00.000Z"}}
    (root / "combined-model-registry.json").write_text(json.dumps({"packages": registry,
        "packages_sha256": prepare.drive.digest(prepare.drive.canonical_json(registry))}), encoding="utf-8")
    monkeypatch.setattr(prepare.labels, "histories", lambda *_: ({}, set()))
    monkeypatch.setattr(prepare, "feature_record", lambda row, *_: {
        **{name: 1.0 for name in FEATURE_NAMES}, **row, "release_feature_coverage": "lifetime",
        "feature_schema": prepare.features.SCHEMA_VERSION,
    })
    args = SimpleNamespace(review_dir=root, labels_dir=source, output_dir=output, seed=42)
    summary = prepare.run(args)
    assert summary["prepared_rows"] == summary["splits"]["test"]["identity_groups"] == 1
    assert summary["identity_grouping"] == graph.summary()
    assert (output / IDENTITY_GROUPS_FILE).read_bytes() == graph.manifest_bytes()
    frame = pl.read_parquet(output / "test.parquet")
    assert frame["package_id"].to_list() == ["pypi:late"]
    assert frame[IDENTITY_GROUP_COLUMN].to_list() == [group]

    # An otherwise filtered mapping must not be able to poison the graph.
    rows[0]["repo_group_id"] = "github:repository:9999"
    rows[0]["recently_active_at_cutoff"] = False
    label_path.write_bytes(prepare.drive.jsonl(rows))
    (source / "summary.json").write_text(json.dumps({"target": prepare.labels.TARGET,
        "labels_sha256": prepare.drive.file_digest(label_path)}), encoding="utf-8")
    args.output_dir = tmp_path / "invalid"
    with pytest.raises(ValueError, match="does not match the checked repository mapping"):
        prepare.run(args)
    assert not args.output_dir.exists()
