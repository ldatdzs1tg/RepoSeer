"""Retained D09 approvals through status checks, CLI and the HTTP application boundary."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.integration.test_demo_api import running_api, wait_job
from typer.testing import CliRunner

from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import AnalysisBundle, StoredAnalysisBackend
from reposeer.analysis.official_status import ReviewedOutcomeStatusProvider
from reposeer.cli.app import app
from reposeer.contracts.analysis import validate_final_report

EXAMPLES = Path(__file__).resolve().parents[2] / 'examples/application'
CUTOFF = '2026-10-01T00:00:00.000Z'
NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


def save(path, *rows):
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


@pytest.fixture
def approved(tmp_path):
    notice = b'Synthetic notice.\r\nCessation has been confirmed.'
    (tmp_path / 'notice.txt').write_bytes(notice)
    source = dict(
        source_id='notice', source='project_docs', source_url='https://example.test/demo/notice',
        source_record_id=None, revision='notice-1', content_sha256=hashlib.sha256(notice).hexdigest(),
        query_set_hash=None, retrieved_at=CUTOFF, valid_at=CUTOFF, available_at=CUTOFF,
        temporal_basis='observation', raw_record_ids=['raw:00000000-0000-4000-8000-000000000001'],
        missing_fields=[],
    )
    evidence = dict(
        evidence_id='confirmed', package_id='pypi:synthetic-demo', origin='official',
        context='direct_package', signal_type='maintenance', claim='Synthetic reviewed cessation.',
        event_at=CUTOFF, use='official_status', exclusion_reason=None, uncertainty=None, agent=None,
        citations=[dict(source_id='notice', quote='Synthetic notice.', start_offset=0, end_offset=17)],
    )
    event = dict(
        event_type='MAINTENANCE_CEASED', cessation_confirmed=True, announced_at=CUTOFF,
        effective_at=CUTOFF, verified_at=CUTOFF, revoked_at=None, ledger_revision='notice-1',
        verifier='synthetic-reviewer', verification_policy_version='synthetic-d09',
        evidence_ids=['confirmed'], available_at=CUTOFF,
    )
    row = dict(
        package_id='pypi:synthetic-demo', repo_id='github:repository:900000001',
        cutoff_at='2025-12-31T23:59:59.999Z', verifier='synthetic-reviewer',
        reviewed_at='2026-10-02T00:00:00.000Z', sources=[source], source_paths={'notice': 'notice.txt'},
        official_search_sources=['notice'], official_evidence=[evidence], official_events=[event], followup=None,
    )
    path = tmp_path / 'approved.jsonl'
    save(path, row)
    return path, row


def provider(path):
    return ReviewedOutcomeStatusProvider([path], clock=lambda: NOW)


def runtime(path, bundles=()):
    return ApplicationOrchestrator(StoredAnalysisBackend(bundles), clock=lambda: NOW,
                                   official_status_provider=provider(path))


def test_approved_status_returns_without_collection_or_a_model_and_binds_the_exact_approval(approved):
    path, _ = approved
    report = runtime(path).analyze_repository('synthetic-demo', purpose='current_inference')
    assert report.result_status == 'already_abandoned' and report.mapping is None
    assert {'prediction', 'core_prediction', 'probability'}.isdisjoint(report.model_dump())
    assert len(report.evidence) == len(report.sources) == 1
    assert hashlib.sha256(path.read_bytes()).hexdigest() in report.evidence[0].evidence_id
    assert report.official_status.ledger_revision == 'notice-1'
    assert validate_final_report(report.model_dump_json()) == report


def test_quick_and_research_keep_reviewed_status_without_creating_a_prediction(approved):
    path, _ = approved
    service = runtime(path)
    session = service.analyze_quick('synthetic-demo', purpose='current_inference')
    original = session.report.model_dump_json()
    assert session.report.result_status == 'already_abandoned'
    assert session.bundle is None
    research = service.analyze_research(session)
    assert research['overall_status'] == 'unavailable'
    assert research['reason'] == 'agent_provider_unavailable'
    assert session.report.model_dump_json() == original
    assert {'prediction', 'core_prediction', 'probability'}.isdisjoint(session.report.model_dump())


def test_approved_future_plan_and_unconfirmed_archive_are_not_confirmed_cessation(approved):
    path, row = approved
    row['official_events'][0].update(cessation_confirmed=False, effective_at='2027-01-01T00:00:00.000Z')
    save(path, row)
    report = runtime(path).analyze_repository('synthetic-demo')
    assert report.result_status == 'scheduled_cessation' and report.within_horizon
    assert 'prediction' not in report.model_dump()
    row['official_events'][0].update(event_type='ARCHIVED', effective_at=CUTOFF)
    save(path, row)
    report = runtime(path).analyze_repository('synthetic-demo')
    assert report.result_status == 'insufficient_evidence'
    assert 'official_status' not in report.model_dump()


def test_approvals_do_not_leak_to_another_package_or_an_unavailable_cutoff(approved):
    path, _ = approved
    ledger = provider(path)
    assert not ledger.check('pypi:other', CUTOFF).statuses
    assert not ledger.check('pypi:synthetic-demo', '2026-09-30T23:59:59.999Z').statuses
    assert len(ledger.check('pypi:synthetic-demo', CUTOFF).statuses) == 1


@pytest.mark.parametrize('failure', ['source_hash', 'citation', 'missing_source', 'missing_evidence',
    'other_package', 'agent', 'unavailable_source', 'future_review', 'proposal'])
def test_invalid_approval_or_retained_evidence_is_rejected(approved, failure):
    path, row = approved
    if failure == 'source_hash':
        (path.parent / 'notice.txt').write_text('changed revision', encoding='utf-8')
    elif failure == 'citation':
        row['official_evidence'][0]['citations'][0]['quote'] = 'Different notice.'
    elif failure == 'missing_source':
        row['source_paths']['notice'] = 'absent.txt'
    elif failure == 'missing_evidence':
        row['official_events'][0]['evidence_ids'] = ['absent']
    elif failure == 'other_package':
        row['official_evidence'][0]['package_id'] = 'pypi:other'
    elif failure == 'agent':
        row['official_evidence'][0]['origin'] = 'agent'
    elif failure == 'unavailable_source':
        row['sources'][0]['available_at'] = None
    elif failure == 'future_review':
        row['reviewed_at'] = '2027-01-01T00:00:00.000Z'
    elif failure == 'proposal':
        row = {'package_id': 'pypi:synthetic-demo', 'proposal': 1}
    save(path, row)
    with pytest.raises((ValueError, OSError)):
        provider(path)


def test_sources_are_reverified_when_the_running_provider_is_checked_again(approved):
    path, _ = approved
    ledger = provider(path)
    (path.parent / 'notice.txt').write_bytes(b'corrupt source')
    with pytest.raises(ValueError, match='checksum'):
        ledger.check('pypi:synthetic-demo', CUTOFF)


def test_cutoff_repeats_deduplicate_but_conflicting_same_time_revisions_are_rejected(approved):
    path, row = approved
    second = deepcopy(row)
    second['cutoff_at'] = '2024-12-31T23:59:59.999Z'
    save(path, row, second)
    assert len(provider(path).check('pypi:synthetic-demo', CUTOFF).statuses) == 1
    second['official_events'][0]['event_type'] = 'REPLACED'
    save(path, row, second)
    with pytest.raises(ValueError, match='conflicting_official_outcome_revision'):
        provider(path)


def test_later_reviewed_revocation_replaces_embedded_status_without_resurrection(approved):
    path, row = approved
    ledger = provider(path)
    context = ledger.check('pypi:synthetic-demo', CUTOFF)
    bundle = AnalysisBundle.model_validate_json((EXAMPLES / 'synthetic_bundle.json').read_bytes())
    bundle.core.official_status = context.statuses[0]
    bundle.core.official_evidence = context.evidence
    bundle.core.sources.extend(context.sources)
    service = ApplicationOrchestrator(StoredAnalysisBackend([bundle]), clock=lambda: NOW,
        official_status_provider=ledger, model_path=EXAMPLES / 'synthetic_model_a.json')
    assert service.analyze_repository('synthetic-demo').result_status == 'already_abandoned'
    revoked = deepcopy(row)
    revoked['reviewed_at'] = '2026-11-02T00:00:00.000Z'
    revoked['official_events'][0].update(revoked_at='2026-11-01T00:00:00.000Z',
        available_at='2026-11-01T00:00:00.000Z', verified_at='2026-11-02T00:00:00.000Z')
    save(path, row, revoked)
    report = service.analyze_repository('synthetic-demo', cutoff_at='2026-11-03T00:00:00.000Z')
    # No matching feature snapshot at this cutoff, but the revoked status must not return.
    assert report.result_status == 'insufficient_evidence'
    old = service.analyze_repository('synthetic-demo', cutoff_at=CUTOFF)
    assert old.result_status == 'already_abandoned'
    # Revoke at the bundle cutoff to exercise the lower-level CORE status path too.
    revoked['official_events'][0].update(revoked_at=CUTOFF, available_at=CUTOFF)
    save(path, row, revoked)
    assert service.analyze_repository('synthetic-demo', cutoff_at=CUTOFF).result_status == 'predicted'


def test_negative_followup_approvals_never_become_known_status(approved):
    path, row = approved
    row['official_events'] = []
    row['official_evidence'] = []
    save(path, row)
    assert not provider(path).check('pypi:synthetic-demo', CUTOFF).statuses
    assert runtime(path).analyze_repository('synthetic-demo').result_status == 'insufficient_evidence'


def test_known_status_reaches_the_real_cli_and_http_api(approved, tmp_path):
    path, _ = approved
    output = tmp_path / 'report.json'
    result = CliRunner().invoke(app, ['analyze-repository', 'synthetic-demo',
        '--official-outcomes', str(path), '--output', str(output)])
    assert result.exit_code == 0, result.output
    assert validate_final_report(output.read_bytes()).result_status == 'already_abandoned'
    with running_api(runtime(path)) as (client, _):
        response = client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'}})
        assert response.status_code == 202
        report = validate_final_report(wait_job(client, response.json()['id'])['report'])
        assert report.result_status == 'already_abandoned' and 'prediction' not in report.model_dump()


def test_demo_api_option_injects_the_checked_provider_at_startup(approved, monkeypatch, tmp_path):
    import importlib
    module = importlib.import_module('reposeer.cli.demo_api')
    path, _ = approved
    observed = []

    def server(jobs, *args):
        class Probe:
            def serve_forever(self, **kwargs):
                observed.append(jobs.orchestrator.analyze_repository('synthetic-demo'))
                raise KeyboardInterrupt

            def server_close(self):
                pass
        return Probe()

    monkeypatch.setattr(module, 'make_server', server)
    result = CliRunner().invoke(app, ['demo-api', '--official-outcomes', str(path), '--data-dir', str(tmp_path / 'app')])
    assert result.exit_code == 0, result.output
    assert len(observed) == 1 and observed[0].result_status == 'already_abandoned'
