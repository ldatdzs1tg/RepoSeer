"""Regression coverage for the offline demo on a live-configured server."""

from time import monotonic, sleep
from unittest.mock import Mock

import pytest

from reposeer.demo import dependencies
from reposeer.demo.api import AnalysisJobs, Submission
from reposeer.demo.replay import load_cached_replay


def complete_job(jobs, submission):
    until = monotonic() + 5
    while monotonic() < until:
        result = jobs.get(submission["id"])
        if result["status"] not in ("queued", "running"):
            assert result["status"] == "complete"
            return result
        sleep(0.01)
    pytest.fail("demo job did not complete")


def test_real_package_replays_quick_analysis_and_grounded_specialists():
    live = Mock()
    status = dependencies.DependencyStatus(
        live_collection=True, specialist_status="configured_unverified"
    )
    jobs = AnalysisJobs(
        live, replay=load_cached_replay(), dependencies=status, live_specialists=True
    )
    try:
        with pytest.raises(ValueError, match="invalid_replay_scenario"):
            jobs.submit(Submission(source="replay", scenario="../../arbitrary"))
        quick = complete_job(
            jobs, jobs.submit(Submission(source="replay", scenario="strawberry-django-plus"))
        )
        assert quick["report"]["package_id"] == "pypi:strawberry-django-plus"
        assert quick["report"]["cutoff_at"] == quick["replay"]["cutoff_at"]
        assert quick["replay"]["evidence_observed_at"] > quick["report"]["cutoff_at"]
        assert quick["report"]["reason_code"] == "model_not_configured"
        assert quick["research_preview"]["eligible_specialist_count"] == 3

        child = complete_job(jobs, jobs.submit_research(quick["id"]))["research"]
        assert child["overall_status"] == "complete"
        assert child["live_provider_calls"] == 0
        assert child["replay"]["specialist_mode"] == "curated_replay"
        assert len(child["grounding"]) == 3
        assert all(row["temporal_state"] == "after_cutoff" for row in child["grounding"])
        assert not live.mock_calls
        assert status.specialist["status"] == "configured_unverified"
    finally:
        jobs.close()


def test_public_checks_are_separate_and_cached(monkeypatch):
    probe = Mock(side_effect=lambda url: "reachable" if "pypi.org" in url else "unreachable")
    monkeypatch.setattr(dependencies, "check_public_endpoint", probe)
    offline = dependencies.DependencyStatus(live_collection=False, specialist_status="replay_only")
    assert offline.report()["pypi"]["status"] == "not_enabled"
    probe.assert_not_called()

    live = dependencies.DependencyStatus(
        live_collection=True, specialist_status="configured_unverified"
    )
    first = live.report()
    assert first["pypi"]["status"] == "reachable"
    assert first["github"]["status"] == "unreachable"
    assert live.report() == first
    assert probe.call_count == 2
    live.observe_specialists({"provider_diagnostics": [{"success": False}]})
    assert live.report()["specialist_provider"]["status"] == "unavailable"
    assert probe.call_count == 2
