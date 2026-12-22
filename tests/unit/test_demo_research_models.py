import json
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import polars as pl
import pytest

from reposeer.analysis.collection_backend import observation_source
from reposeer.collectors.package.release_census import current_release_census
from reposeer.contracts.models import RawRecord
from reposeer.demo.api import AnalysisJobs, Submission
from reposeer.demo.replay import load_cached_replay
from reposeer.demo.research_models import (
    ACTIVITY,
    CORE,
    SILENCE,
    WEAK,
    ResearchModel,
    ResearchModelSuite,
    WeakPublishingModel,
    current_release_features,
)
from reposeer.features.release_inactivity import FEATURE_NAMES, SCHEMA_VERSION


def table(root, name, rows, **metadata):
    root.mkdir()
    path = root / name
    pl.DataFrame(rows).write_parquet(path)
    checksum = sha256(path.read_bytes()).hexdigest()
    (root / "summary.json").write_text(
        json.dumps({**metadata, "artifact_sha256": {name: checksum}})
    )


def test_demo_research_models_match_inputs_and_preserve_the_replay_report(tmp_path):
    replay = load_cached_replay(tmp_path)
    subject = replay.package.package_id
    cutoff = replay.cutoff_at
    repo = replay.analyze_quick().bundle.core.snapshot.repo_group_id
    releases = dict.fromkeys(FEATURE_NAMES, 3.0)
    table(
        tmp_path / "release-inactivity-broad-v1-checked",
        "features.parquet",
        [{"package_id": subject, "cutoff_at": cutoff, **releases}],
        feature_schema=SCHEMA_VERSION,
        target=SILENCE,
    )
    activity = {
        "package_id": subject,
        "cutoff_at": cutoff,
        "activity_repo_group_id": repo,
        **dict.fromkeys(ACTIVITY, 5),
    }
    table(
        tmp_path / "activity-signals-v1",
        "mapped-activity.parquet",
        [
            {**activity, "activity_mapping_available_at": "2022-11-30T00:00:00.000Z"},
            {**activity, "activity_mapping_available_at": "2023-01-01T00:00:00.000Z"},
            {
                **activity,
                "activity_repo_group_id": "github:repository:123",
                "activity_mapping_available_at": cutoff,
            },
        ],
        schema="d09-archive-observed-activity-v1",
    )
    suite = ResearchModelSuite(tmp_path)
    suite.models = [
        ResearchModel(
            "silence",
            "Silence",
            "Publishing silence",
            SILENCE,
            "XGBoost",
            FEATURE_NAMES,
            lambda row: 0.2,
            "a" * 64,
            142238,
        ),
        ResearchModel(
            "github",
            "GitHub",
            "GitHub Model B experiments",
            WEAK,
            "XGBoost",
            (*CORE, *ACTIVITY),
            lambda row: row[ACTIVITY[0]] / 10,
            "b" * 64,
            5030,
            needs_archive=True,
        ),
    ]
    jobs = AnalysisJobs(Mock(), replay=replay, research_models=suite)
    try:
        queued = jobs.submit(Submission(source="replay", scenario=replay.metadata["id"]))
        until = monotonic() + 5
        while (job := jobs.get(queued["id"]))["status"] in {
            "queued",
            "running",
        } and monotonic() < until:
            sleep(0.01)
        assert job["status"] == "complete"
        assert job["report"]["reason_code"] == "model_not_configured"
        assert "prediction" not in job["report"]
        result = job["research_models"]
        assert result["analysis_run_id"] == job["report"]["analysis_run_id"]
        assert result["release_input"] == "archived_release_features"
        assert result["archive_observed_hours_12m"] == 5
        assert [(model["target"], model["score"]) for model in result["models"]] == [
            (SILENCE, 0.2),
            (WEAK, 0.5),
        ]
        assert not result["release_eligible"]
        saved = tmp_path / "analysis_runs" / result["analysis_run_id"] / "research_models.json"
        assert json.loads(saved.read_bytes()) == result
    finally:
        jobs.close()

    suite.activity_rows = suite.activity_rows.filter(pl.col("repo_group_id") != repo)
    result = suite.score(replay.analyze_quick())
    assert result["models"][0]["status"] == "scored"
    assert result["models"][1]["reason"] == "github_archive_coverage_unavailable"


def test_frozen_weak_logistic_uses_imputation_scaling_and_artifact_checksum(tmp_path: Path):
    path = tmp_path / "weak.json"
    artifact = {
        "format": "reposeer.weak-publishing-model.v1",
        "target": WEAK,
        "release_eligible": False,
        "predictor_columns": ["test"],
        "kind": "logistic",
        "impute": [7],
        "mean": [7],
        "scale": [2],
        "coefficient": [1],
        "intercept": 0,
    }
    body = json.dumps(artifact).encode()
    path.write_bytes(body)
    checksum = sha256(body).hexdigest()
    model = WeakPublishingModel(path, checksum, ("test",), "logistic")
    assert model.predict({"test": None}) == pytest.approx(0.5)
    assert model.predict({"test": 9}) == pytest.approx(0.7310585786)
    with pytest.raises(ValueError, match="checksum"):
        WeakPublishingModel(path, "0" * 64, ("test",), "logistic")


def test_current_research_features_use_the_cutoff_inventory_and_its_lineage(tmp_path):
    at = "2026-12-01T00:00:00.000Z"
    subject = "pypi:demo-pkg"
    raw = RawRecord(
        schema_version="0.1.0",
        record_type="raw_record",
        raw_record_id=f"raw:{uuid4()}",
        run_id=str(uuid4()),
        source="pypi_json",
        source_record_type="dependency_metadata",
        source_record_id="demo-pkg",
        package_id=subject,
        repo_id=None,
        source_url="https://pypi.org/pypi/demo-pkg/json",
        retrieved_at=at,
        event_at=None,
        available_at=None,
        http_status=None,
        raw_body_sha256=None,
        payload={
            "info": {"name": "demo-pkg"},
            "releases": {
                "1.0": [{"upload_time_iso_8601": "2026-09-10T00:00:00Z"}],
                "1.1": [{"upload_time_iso_8601": "2026-10-20T00:00:00Z"}],
            },
        },
    )
    census = current_release_census(raw, cutoff_at=at)
    source = observation_source(raw)
    core = SimpleNamespace(
        snapshot=SimpleNamespace(package_id=subject, cutoff_at=at, coverage=[census.coverage]),
        sources=[source],
        core_coverage_sources={"releases": [source.source_id]},
    )
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "release_census.json").write_text(census.model_dump_json())
    session = SimpleNamespace(bundle=SimpleNamespace(core=core, mapping_evidence=[]))
    features, checksum = current_release_features(session, tmp_path)
    assert features["active_release_months_12m"] == 2
    assert features["days_since_latest_release"] == 42
    assert checksum == source.content_sha256
    core.snapshot.cutoff_at = "2026-11-30T23:59:59.999Z"
    assert current_release_features(session, tmp_path) == (None, None)
