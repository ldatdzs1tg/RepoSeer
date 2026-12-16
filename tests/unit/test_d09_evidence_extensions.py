import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from scripts import review_d09_evidence_llm
from scripts.build_model_a_auxiliary import proxy_training_rows, release_inputs
from scripts.collect_d09_activity_aggregates import FIELDS, activity_query, checked_rows
from scripts.expand_release_publisher_verification import official_project_url, presence_proof
from scripts.prepare_d09_activity_signals import (
    FEATURE_NAMES,
    activity_at,
    mapping_for,
    month_at,
    normalize_event,
)
from scripts.review_d09_evidence_llm import LiveReviewDraft, ReviewDraft, validate_draft
from scripts.review_d09_terminal_publisher_case import exact_quote
from scripts.triage_d09_evidence import eligible_windows


def test_archive_activity_respects_publication_time_and_reports_missing_coverage():
    repo = "github:repository:12"
    cutoff = "2023-12-31T23:59:59.999Z"
    event = normalize_event({
        "id": "1", "type": "PushEvent", "created_at": "2023-12-01T12:00:00Z",
        "repo": {"id": 12, "name": "x/y"}, "actor": {"id": 9},
        "payload": {"commits": [{"sha": "a" * 40}, {"sha": "a" * 40}]},
    }, "2023-12-01T13:00:00.000Z", "2023-12-01-12.json.gz")
    late = {**event, "id": "2", "available_at": "2024-01-01T00:00:00.000Z"}
    result = activity_at({repo: [event, late]}, {}, {}, repo, "x/y", cutoff)
    assert result["archive_observed_events_12m"] == 1
    assert result["archive_observed_commit_shas_12m"] == 1
    assert result["archive_observed_push_actors_12m"] == 1
    assert result["archive_lagged_name_events_12m"] is None
    assert all(v is None for v in activity_at({}, {}, {}, repo, "x/y", cutoff).values())
    assert set(result) == set(FEATURE_NAMES)


def test_lagged_monthly_features_exclude_cutoff_month_and_missing_range():
    repo, name, cutoff = "github:repository:12", "x/y", "2023-12-31T23:59:59.999Z"
    end = month_at(cutoff) - 1
    values = {repo: {(name, end): 9, (name, end + 1): 999}}
    coverage = {name: [(end - 11, end + 1)]}
    result = activity_at({}, values, coverage, repo, name, cutoff)
    assert result["archive_lagged_name_events_12m"] == 9
    assert result["archive_lagged_name_active_months_12m"] == 1
    assert activity_at({}, values, {name: [(end - 2, end)]}, repo, name, cutoff)["archive_lagged_name_events_12m"] is None
    values[repo][(name, end)] = None
    assert activity_at({}, values, coverage, repo, name, cutoff)["archive_lagged_name_events_3m"] is None


def test_mapping_for_broad_boundary_requires_evidence_available_by_cutoff():
    key = ("pypi:alpha", "2024-12-31T23:59:59.999Z")
    row = {"evidence_available_at": "2024-12-31T23:59:59.999Z"}
    assert mapping_for({key: row}, key[0], "2024-12-31T23:59:59.998Z") is None
    row["evidence_available_at"] = "2024-01-01T00:00:00.000Z"
    assert mapping_for({key: row}, key[0], "2024-12-31T23:59:59.998Z") == row


def test_version_presence_needs_both_exact_artifacts_never_proves_absence():
    cutoff = "2023-09-30T23:59:59.999Z"
    history = [
        {"version": "1", "uploaded_at": "2023-01-01T00:00:00.000Z", "available_at": "2023-01-01T00:00:00.001Z", "sha256": "a" * 64},
        {"version": "2", "uploaded_at": "2024-01-01T00:00:00.000Z", "available_at": "2024-01-01T00:00:00.001Z", "sha256": "b" * 64},
    ]
    proofs = {r["version"]: (r["uploaded_at"], r["uploaded_at"], {r["sha256"]}, "2026-01-01T00:00:00.000Z", "c" * 64)
              for r in history}
    assert presence_proof(history, proofs, cutoff)
    assert presence_proof(history, {"1": proofs["1"]}, cutoff) is None
    proofs["2"] = (*proofs["2"][:2], {"d" * 64}, *proofs["2"][3:])
    assert presence_proof(history, proofs, cutoff) is None
    assert official_project_url("https://pypi.org/pypi/Alpha/json", "pypi:alpha")
    assert not official_project_url("https://example.org/pypi/alpha/json", "pypi:alpha")
    assert not official_project_url("https://pypi.org/pypi/alpha/1/json", "pypi:alpha")


def test_proxy_temporal_and_connected_identity_exclusion():
    cutoff = "2023-09-30T23:59:59.999Z"
    rows = [
        {"horizon_end_at": "2023-03-31T23:59:59.999Z", "identity_group_id": "safe"},
        {"horizon_end_at": "2023-03-31T23:59:59.999Z", "identity_group_id": "exposed"},
        {"horizon_end_at": cutoff, "identity_group_id": "equal"},
        {"horizon_end_at": "2023-12-31T23:59:59.999Z", "identity_group_id": "future"},
    ]
    assert proxy_training_rows(rows, cutoff, {"exposed"}) == rows[:1]


def test_proxy_features_use_only_snapshot_releases():
    cutoff = "2023-09-30T23:59:59.999Z"
    review = {"snapshot": {"package_id": "pypi:alpha", "coverage": [{"data_group": "releases", "status": "complete"}],
                           "releases": [{"package_id": "pypi:alpha", "version": "1", "uploaded_at": "2023-06-01T00:00:00.000Z",
                                         "provenance": {"available_at": "2023-06-01T00:00:00.000Z", "valid_at": "2023-06-01T00:00:00.000Z"}}]},
              "horizon_releases": [{"version": "2"}]}
    assert release_inputs(review, cutoff)["releases_total"] == 1
    review["snapshot"]["releases"][0]["provenance"]["available_at"] = "2024-01-01T00:00:00.000Z"
    with pytest.raises(ValueError, match="postcutoff"):
        release_inputs(review, cutoff)


def packet_fixture(full=False):
    return {"packet_id": "packet", "package_id": "pypi:alpha", "repo_group_id": "github:repository:12",
            "candidate_windows": [], "evidence": [{"evidence_id": "source", "text": "This package is no longer maintained.",
            "source_url": "https://pypi.org/project/alpha/", "authority_hint": True, "full_source_verified": full}]}


def draft_fixture(**kwargs):
    return ReviewDraft.model_validate({"packet_id": "packet", "assessment": "direct_cessation_lead",
        "scope": "exact_package", "authority": "first_party_supported", "effective_date": None,
        "citations": [{"evidence_id": "source", "quote": "This package is no longer maintained."}],
        "explanation": "A statement about the package.", "missing_facts": [], **kwargs})


def test_llm_grounding_downgrades_excerpt_authority_and_never_approves():
    result = validate_draft(packet_fixture(), draft_fixture(), reviewer="test", execution_mode="supplied_review")
    assert result["authority"] == "authority_uncertain"
    assert result["label"] is None and result["strict_training_eligible"] is False
    assert "effective_cessation_date_not_established" in result["missing_facts"]
    assert result["citations"][0]["start_offset"] == 0
    result = validate_draft(packet_fixture(True), draft_fixture(), reviewer="test", execution_mode="supplied_review")
    assert result["full_source_cited"]
    assert result["approval_status"] == "unreviewed"
    with pytest.raises(ValueError, match="verbatim"):
        validate_draft(packet_fixture(), draft_fixture(citations=[{"evidence_id": "source", "quote": "fabricated"}]),
                       reviewer="test", execution_mode="supplied_review")
    with pytest.raises(ValueError, match="not stated"):
        validate_draft(packet_fixture(), draft_fixture(effective_date="2023-12-31"), reviewer="test", execution_mode="supplied_review")
    with pytest.raises(ValueError, match="verbatim"):
        validate_draft(packet_fixture(), draft_fixture(citations=[{
            "evidence_id": "source", "quote": "This package is no longer maintained.", "start_offset": 1,
        }]), reviewer="test", execution_mode="supplied_review")


def test_llm_scope_guard_and_calendar_date_normalization():
    packet = packet_fixture(True)
    packet["evidence"][0]["shared_repository_scope_uncertain"] = True
    result = validate_draft(packet, draft_fixture(), reviewer="test", execution_mode="supplied_review")
    assert result["scope"] == "repository_only"
    assert "shared_repository_requires_package_specific_evidence" in result["missing_facts"]
    packet["evidence"][0]["text"] = "0.3 (2020.03.15): formally terminate maintenance."
    draft = draft_fixture(effective_date="2020-03-15", citations=[{"evidence_id": "source", "quote": "0.3 (2020.03.15)"}])
    result = validate_draft(packet, draft, reviewer="test", execution_mode="supplied_review")
    assert result["effective_date_extracted"] == "2020-03-15"
    assert result["effective_date_verified"] is False


@pytest.mark.parametrize(("effective_date", "warning"), [
    ("2024-03-31", "review_date_not_cited"),
    ("2024-02-30", "review_invalid_date"),
])
def test_live_grounding_keeps_checked_citation_when_date_is_unverified(effective_date, warning):
    packet = packet_fixture(full=True)
    quote = "This package will no longer be maintained after 03/31/2024."
    packet["evidence"][0]["text"] = quote
    draft = draft_fixture(assessment="future_cessation_plan", effective_date=effective_date,
                          citations=[{"evidence_id": "source", "quote": quote}])

    result = validate_draft(packet, draft, reviewer="test", execution_mode="live_provider")

    assert result["assessment"] == "future_cessation_plan"
    assert result["citations"][0]["quote"] == quote
    assert result["effective_date_extracted"] is None and result["effective_date_verified"] is False
    assert warning in result["missing_facts"] and result["strict_training_eligible"] is False


@pytest.mark.parametrize(("status", "refs", "stage", "error_code"), [
    ("completed", [2], None, None),
    ("completed", None, "response_parse", "invalid_structured_output"),
    ("incomplete", None, "response_parse", "llm_incomplete_output"),
    ("completed", [0], "evidence_validation", "review_unknown_citation"),
    ("completed", [3], "evidence_validation", "review_unknown_citation"),
])
def test_d09_live_resolves_source_spans_and_saves_rejection_diagnostics(monkeypatch, status, refs, stage, error_code):
    packet = packet_fixture(full=True)
    source = packet["evidence"][0]
    quote = source["text"]
    source["text"] = f"{quote}\r\n{quote}"
    draft = None if refs is None else LiveReviewDraft(
        **draft_fixture().model_dump(exclude={"packet_id", "citations"}), citation_refs=refs,
    )
    raw = Mock(text=json.dumps({"status": status, "incomplete_details": {"reason": "max_output_tokens"}
                               if status == "incomplete" else None}))
    raw.parse.return_value = SimpleNamespace(output=[], output_parsed=draft)
    adapter = Mock(model_id="test-model", max_output_tokens=1000)
    adapter.client.responses.with_raw_response.parse.return_value = raw
    monkeypatch.setattr(review_d09_evidence_llm, "create_specialist_llm", lambda **_: adapter)

    results, failures = review_d09_evidence_llm.live_reviews(
        {packet["packet_id"]: packet}, SimpleNamespace(provider="openrouter"), limit=1, model=None,
    )

    adapter.client.close.assert_called_once()
    params = adapter.client.responses.with_raw_response.parse.call_args.kwargs
    assert params["store"] is False and params["text_format"] is LiveReviewDraft
    request = json.loads(params["input"][1]["content"])
    assert request["evidence"][0]["spans"] == [{"ref": 1, "text": quote}, {"ref": 2, "text": quote}]
    if error_code is None:
        assert not failures and results[0]["strict_training_eligible"] is False
        assert results[0]["prompt_version"] == review_d09_evidence_llm.LIVE_PROMPT_VERSION
        cite, = results[0]["citations"]
        assert cite["start_offset"] == len(quote) + 2
        assert source["text"][cite["start_offset"]:cite["end_offset"]] == cite["quote"] == quote
        return
    assert not results
    failure, = failures
    assert failure["stage"] == stage and failure["error_code"] == error_code
    assert failure["response_status"] == status
    if status == "incomplete":
        assert failure["incomplete_reason"] == "max_output_tokens"
        raw.parse.assert_not_called()
    if error_code == "invalid_structured_output":
        assert failure["parse_failure"] == "missing_parsed_output"


def test_d09_check_plans_full_sources_and_skips_only_checked_successes(tmp_path, monkeypatch):
    runner = review_d09_evidence_llm
    packets = tmp_path / "packets"
    packets.mkdir()
    rows = [dict(packet_fixture(full=key != "excerpt"), packet_id=key) for key in ("done", "excerpt", "retry", "new")]
    body = runner.drive.jsonl(rows)
    (packets / "review-packets.jsonl").write_bytes(body)
    summary = runner.drive.canonical_json({"artifact_sha256": {"review-packets.jsonl": runner.drive.digest(body)}})
    (packets / "summary.json").write_bytes(summary)
    prior = tmp_path / "prior"
    prior.mkdir()
    previous = runner.drive.jsonl([{
        "packet_id": "done", "package_id": rows[0]["package_id"], "repo_group_id": rows[0]["repo_group_id"],
        "execution_mode": "live_provider", "prompt_version": runner.LIVE_PROMPT_VERSION,
    }])
    (prior / "assessments.jsonl").write_bytes(previous)
    (prior / "failures.jsonl").write_bytes(runner.drive.jsonl([{"packet_id": "retry", "error_code": "provider_timeout"}]))
    (prior / "summary.json").write_bytes(runner.drive.canonical_json({
        "execution_mode": "live", "prompt_version": runner.LIVE_PROMPT_VERSION, "validated_assessments": 1,
        "packet_summary_sha256": runner.drive.digest(summary),
        "artifact_sha256": {"assessments.jsonl": runner.drive.digest(previous)},
    }))
    mock_live = Mock()
    monkeypatch.setattr(runner, "live_reviews", mock_live)
    monkeypatch.setattr(runner, "provider_status", lambda _: (None, True))
    args = SimpleNamespace(packet_dir=packets, output_dir=tmp_path / "plan", mode="check", responses=None,
                           model=None, max_calls=1, full_sources_only=True, resume_from=[prior])

    result = runner.run(args)

    assert result["eligible_packets"] == 3 and result["already_reviewed"] == 1
    assert result["pending_packets"] == 2 and result["planned_calls"] == 1
    plan = (args.output_dir / "planned-packets.jsonl").read_bytes().splitlines()
    assert [json.loads(line)["packet_id"] for line in plan] == ["retry"]
    mock_live.assert_not_called()
    (prior / "assessments.jsonl").write_bytes(b"")
    args.output_dir = tmp_path / "tampered"
    with pytest.raises(ValueError, match="prior assessment artifact changed"):
        runner.run(args)
    assert not args.output_dir.exists()


def test_d09_bulk_preserves_checkpoints_and_retries_only_unresolved_packets(tmp_path, monkeypatch):
    runner = review_d09_evidence_llm
    packets = tmp_path / "packets"
    packets.mkdir()
    packet_ids = [f"packet-{i}" for i in range(103)]
    body = runner.drive.jsonl([dict(packet_fixture(full=True), packet_id=key) for key in packet_ids])
    (packets / "review-packets.jsonl").write_bytes(body)
    (packets / "summary.json").write_bytes(runner.drive.canonical_json({
        "artifact_sha256": {"review-packets.jsonl": runner.drive.digest(body)},
    }))
    draft = LiveReviewDraft(
        **draft_fixture().model_dump(exclude={"packet_id", "citations"}), citation_refs=[1],
    )
    raw = Mock(text=json.dumps({"status": "completed"}))
    raw.parse.return_value = SimpleNamespace(output=[], output_parsed=draft)
    adapter = Mock(model_id="test-model", max_output_tokens=1000)
    parse = adapter.client.responses.with_raw_response.parse
    monkeypatch.setattr(runner, "create_specialist_llm", lambda **_: adapter)
    monkeypatch.setattr(runner, "provider_status", lambda _: (SimpleNamespace(provider="openrouter"), True))
    args = SimpleNamespace(packet_dir=packets, output_dir=tmp_path / "bulk", mode="live", responses=None,
                           model=None, max_calls=0, all_pending=True, full_sources_only=True,
                           resume_from=[], resume=True)

    parse.side_effect = [raw, KeyboardInterrupt()]
    interrupted = runner.run(args)
    assert interrupted["run_status"] == "interrupted"
    assert interrupted["planned_calls"] == 103 and interrupted["remaining_packets"] == 102
    assert interrupted["validated_assessments"] == 1

    parse.side_effect = runner.ProviderError("provider_rate_limited")
    limited = runner.run(args)
    assert limited["run_status"] == "blocked" and limited["stop_reason"] == "provider_rate_limited"
    assert limited["resumed_assessments"] == 1 and limited["newly_validated_assessments"] == 0
    failure, = map(json.loads, (args.output_dir / "failures.jsonl").read_bytes().splitlines())
    assert failure["packet_id"] == packet_ids[1]

    parse.reset_mock(side_effect=True)
    parse.return_value = raw
    completed = runner.run(args)
    assert completed["run_status"] == "completed" and completed["remaining_packets"] == 0
    assert completed["newly_validated_assessments"] == 102
    assert parse.call_count == 102
    assessments = list(map(json.loads, (args.output_dir / "assessments.jsonl").read_bytes().splitlines()))
    assert [a["packet_id"] for a in assessments] == packet_ids
    assert all(a["label"] is None and not a["strict_training_eligible"] for a in assessments)
    assert runner.run(args)["newly_validated_assessments"] == 0
    assert parse.call_count == 102

    args.full_sources_only = False
    with pytest.raises(ValueError, match="live run selection changed"):
        runner.run(args)
    assert parse.call_count == 102


def test_manual_publisher_approval_requires_exact_local_byte_span():
    assert exact_quote("first and terminal notice", "terminal notice", "publisher") == {
        "source_id": "publisher", "quote": "terminal notice", "start_offset": 10, "end_offset": 25,
    }
    with pytest.raises(ValueError):
        exact_quote("earlier active version", "unmaintained", "publisher")


def test_candidate_window_purges_development_horizon_overlap():
    cutoffs = ["2020-09-30T23:59:59.999Z", "2021-03-31T23:59:59.999Z"]
    result = eligible_windows(cutoffs, "2021-06-01T00:00:00.000Z")
    assert [r["cutoff_at"] for r in result] == cutoffs[:1]


def test_aggregate_plan_guards_file_time_and_never_turns_absent_repo_into_zero():
    cutoff = "2024-12-31T23:59:59.999Z"
    repos = ["github:repository:12", "github:repository:13"]
    sql = activity_query(cutoff, repos)
    assert "file_time <=" in sql and "2024-12-29 23:59:59.999" in sql
    rows = checked_rows({"cutoff_at": cutoff, "repo_ids": repos}, [{"repo_id": "12", **dict.fromkeys(FIELDS, 0)}])
    by_repo = {r["repo_group_id"]: r for r in rows}
    assert by_repo[repos[0]][FIELDS[0]] == 0
    assert by_repo[repos[1]][FIELDS[0]] is None
