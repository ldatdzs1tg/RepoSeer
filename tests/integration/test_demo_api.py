"""T-028 HTTP boundary: real orchestrator, mock contract, isolation and failures."""

import json
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from reposeer.analysis.application import ApplicationOrchestrator, OfficialContext
from reposeer.analysis.application_inputs import StoredAnalysisBackend
from reposeer.cli.app import app
from reposeer.contracts.analysis import validate_final_report
from reposeer.demo.api import AnalysisJobs, Submission, make_server

ROOT = Path(__file__).resolve().parents[2]
ORIGIN = 'http://localhost:5173'


@contextmanager
def running_api(orchestrator=None):
    runtime = orchestrator or ApplicationOrchestrator(
        StoredAnalysisBackend.from_files([ROOT / 'examples/application/synthetic_bundle.json']),
        model_path=ROOT / 'examples/application/synthetic_model_a.json',
    )
    jobs = AnalysisJobs(runtime, ROOT / 'examples/analysis')
    server = make_server(jobs, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}', timeout=5) as client:
            yield client, jobs
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        jobs.close()


def wait_job(client, job_id):
    for _ in range(100):
        response = client.get(f'/api/analyses/{job_id}')
        assert response.status_code == 200
        job = response.json()
        if job['status'] not in ('queued', 'running'):
            return job
        time.sleep(0.01)
    pytest.fail('job did not finish')


def test_real_orchestrator_runs_through_http_and_preserves_core_fallback():
    with running_api() as (client, _):
        response = client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {
                'identifier': 'synthetic-demo', 'mode_requested': 'ENHANCED',
                'include_dependency_impact': True,
            }}, headers={'Origin': ORIGIN})
        assert response.status_code == 202
        assert response.headers['access-control-allow-origin'] == ORIGIN
        job = wait_job(client, response.json()['id'])
        assert job['source'] == 'orchestrator' and job['status'] == 'complete'
        assert job['official_check'] == {'provider_configured': False, 'status': 'not_configured'}
        report = validate_final_report(job['report'])
        assert report.result_status == 'predicted' and report.prediction.probability == 0.5
        assert report.mode_used == 'CORE' and report.fallback_reason == 'model_b_unavailable'
        assert report.dependency_impact.impact_status == 'unavailable'
        assert job['repository_url'] == 'https://github.com/synthetic/demo'
        assert any(str(source.source_url) == 'https://api.github.com/repos/Synthetic/Demo'
                   for source in report.sources)


@pytest.mark.parametrize('fail_at', [None, 3])
def test_official_lookup_supplement_reports_actual_result(fail_at):
    class Ledger:
        calls = 0

        def check(self, _package, _cutoff):
            self.calls += 1
            if self.calls == fail_at:
                raise RuntimeError('private ledger data')
            return OfficialContext()

    ledger = Ledger()
    runtime = ApplicationOrchestrator(
        StoredAnalysisBackend.from_files([ROOT / 'examples/application/synthetic_bundle.json']),
        model_path=ROOT / 'examples/application/synthetic_model_a.json', official_status_provider=ledger,
    )
    with running_api(runtime) as (client, jobs):
        health = client.get('/api/health').json()
        assert health['capabilities']['official_notice_provider_configured']
        assert ledger.calls == 0
        response = client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'},
        })
        job = wait_job(client, response.json()['id'])
        assert job['official_check'] == {
            'provider_configured': True, 'status': 'failed' if fail_at else 'no_matching_notice',
        }
        assert job['report'] == jobs.sessions[job['id']].report.model_dump(mode='json')
        assert 'private ledger data' not in json.dumps(job)
        assert ledger.calls == 3


def test_every_mock_is_validated_and_known_status_never_contains_a_score():
    with running_api() as (client, _):
        scenarios = client.get('/api/scenarios').json()['scenarios']
        assert {s['id'] for s in scenarios} == {'core', 'enhanced', 'fallback', 'abandoned', 'scheduled', 'no-score'}
        for scenario in scenarios:
            response = client.post('/api/analyses', json={'source': 'mock', 'scenario': scenario['id']})
            job = wait_job(client, response.json()['id'])
            assert job['source'] == 'mock' and job['status'] == 'complete'
            report = validate_final_report(job['report'])
            if scenario['id'] in ('abandoned', 'scheduled', 'no-score'):
                assert report.mode_used is None
                assert 'prediction' not in job['report'] and 'probability' not in job['report']


@pytest.mark.parametrize('payload', [
    {'source': 'mock', 'scenario': '../../.env'},
    {'source': 'mock', 'scenario': 'core', 'request': {'identifier': 'foo'}},
    {'source': 'orchestrator'},
    {'source': 'orchestrator', 'scenario': 'core', 'request': {'identifier': 'foo'}},
    {'source': 'orchestrator', 'request': {'identifier': 'foo', 'model': '/tmp/arbitrary.json'}},
    {'source': 'orchestrator', 'request': {'identifier': 'foo', 'official_outcomes': '/tmp/arbitrary.jsonl'}},
    {'source': 'orchestrator', 'request': {'identifier': 'foo', 'include_agents': 'yes'}},
    {'source': 'orchestrator', 'request': {'identifier': 'https://evil.invalid/foo'}},
    {'source': 'orchestrator', 'request': {'identifier': 'foo', 'package_name': 'bar'}},
])
def test_invalid_requests_do_not_enqueue_work(payload):
    with running_api() as (client, jobs):
        response = client.post('/api/analyses', json=payload)
        assert response.status_code == 422
        request = payload.get('request', {})
        if request.get('identifier') == 'https://evil.invalid/foo':
            assert response.json() == {'error': 'invalid_identifier'}
        elif request.get('package_name') == 'bar':
            assert response.json() == {'error': 'package_selection_mismatch'}
        assert not jobs.jobs


def test_http_methods_origins_body_limit_and_routes_are_constrained():
    with running_api() as (client, jobs):
        health = client.get('/api/health').json()
        assert health['status'] == 'ok'
        assert health['capabilities'] == {
            'prediction_model_configured': True, 'official_notice_provider_configured': False,
            'ai_analysis_configured': False, 'enhanced_model_configured': False,
            'dependency_dataset_configured': False, 'live_collection': False,
        }
        assert client.get('/api/analyses/not-a-job').status_code == 404
        assert client.get('/../.env').status_code == 404
        assert client.post('/api/analyses', content='{}').status_code == 415
        assert client.post('/api/analyses', content='x' * 16385,
                           headers={'Content-Type': 'application/json'}).status_code == 413
        assert client.post('/api/analyses', content='{',
                           headers={'Content-Type': 'application/json'}).status_code == 422
        assert client.options('/api/analyses', headers={'Origin': ORIGIN}).status_code == 204
        assert client.options('/api/analyses', headers={'Origin': 'https://other.invalid'}).status_code == 403
        assert client.post('/api/analyses', json={'source': 'mock', 'scenario': 'core'},
                           headers={'Origin': 'https://other.invalid'}).status_code == 403
        assert not jobs.jobs


@pytest.mark.parametrize(('path', 'content', 'headers', 'status'), [
    ('/api/analyses', '{}', {}, 415),
    ('/unknown', '{}', {'Content-Type': 'application/json'}, 404),
    ('/api/analyses', '{}', {'Origin': 'https://other.invalid'}, 403),
    ('/api/analyses', 'x' * 16385, {'Content-Type': 'application/json'}, 413),
    ('/api/analyses', 'x' * 65536, {'Content-Type': 'application/json'}, 413),
], ids=['media-type', 'route', 'origin', 'body-16k-plus-one', 'body-64k'])
def test_rejected_post_delivers_response_with_unread_body(path, content, headers, status):
    with running_api() as (client, jobs):
        for _ in range(20):
            response = client.post(path, content=content, headers=headers)
            assert response.status_code == status
            assert response.json()['error']
        assert not jobs.jobs


def test_oversize_request_is_rejected_before_client_finishes_uploading():
    with running_api() as (client, jobs):
        with socket.create_connection(('127.0.0.1', client.base_url.port), timeout=2) as connection:
            connection.sendall(
                b'POST /api/analyses HTTP/1.1\r\nHost: localhost\r\n'
                b'Content-Type: application/json\r\nContent-Length: 16385\r\n\r\n'
            )
            with connection.makefile('rb') as response:
                assert b'413' in response.readline()
                headers = {}
                while (line := response.readline()) != b'\r\n':
                    key, value = line.decode().split(':', 1)
                    headers[key.lower()] = value.strip()
                body = response.read(int(headers['content-length']))
                assert json.loads(body)['error'] == 'body_limit_16KiB'
        assert not jobs.jobs


def test_worker_failure_is_sanitized_and_queue_is_bounded():
    entered = threading.Event()
    release = threading.Event()

    class BlockedRuntime:
        def analyze_repository(self, *args, **kwargs):
            entered.set()
            release.wait(5)
            raise RuntimeError('secret-provider-key /private/path')

    with running_api(BlockedRuntime()) as (client, _):
        try:
            request = {'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'}}
            first = client.post('/api/analyses', json=request).json()
            assert entered.wait(2)
            assert client.get(f"/api/analyses/{first['id']}").json()['status'] == 'running'
            queued = [client.post('/api/analyses', json=request) for _ in range(3)]
            assert all(response.status_code == 202 for response in queued)
            assert all(response.json()['status'] == 'queued' for response in queued)
            assert client.post('/api/analyses', json=request).status_code == 429
        finally:
            release.set()
        job = wait_job(client, first['id'])
        assert job['status'] == 'failed' and job['error'] == 'analysis_failed'
        assert 'secret' not in json.dumps(job) and 'report' not in job


def test_jobs_expire_completed_results_instead_of_growing_forever():
    jobs = AnalysisJobs(ApplicationOrchestrator(StoredAnalysisBackend([])), ROOT / 'examples/analysis')
    try:
        for _ in range(40):
            job = jobs.submit(Submission(source='mock', scenario='core'))
            for _ in range(100):
                if jobs.get(job['id'])['status'] == 'complete':
                    break
                time.sleep(0.005)
            else:
                pytest.fail('mock job did not finish')
        assert len(jobs.jobs) == 32
    finally:
        jobs.close()


@pytest.mark.parametrize(('analysis_request', 'error'), [
    ({'identifier': 'https://github.com/unmapped/repository'}, 'github_mapping_unresolved'),
    ({'identifier': 'synthetic-demo', 'cutoff_at': '2099-01-01T00:00:00.000Z'},
     'cutoff_cannot_be_in_the_future'),
])
def test_actionable_input_errors_are_returned_without_a_report(analysis_request, error):
    with running_api() as (client, _):
        response = client.post('/api/analyses', json={'source': 'orchestrator', 'request': analysis_request})
        job = wait_job(client, response.json()['id'])
        assert job['status'] == 'failed' and job['error'] == error
        assert 'report' not in job


def test_invalid_runtime_report_cannot_cross_http_boundary():
    class InvalidRuntime:
        def analyze_repository(self, *args, **kwargs):
            return {'result_status': 'mapping_unresolved', 'probability': 0}

    with running_api(InvalidRuntime()) as (client, _):
        response = client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'}})
        job = wait_job(client, response.json()['id'])
        assert job['status'] == 'failed' and 'report' not in job


def test_cli_rejects_conflicting_or_unusable_configuration():
    runner = CliRunner()
    bundle = str(ROOT / 'examples/application/synthetic_bundle.json')
    replay = str(ROOT / 'examples/application/synthetic_agent_replay.json')
    for args in [
        ['--live', '--input-bundle', bundle],
        ['--agent-live', '--agent-replay', replay],
        ['--origin', 'http://localhost:5173/path'],
        ['--origin', '*'],
    ]:
        assert runner.invoke(app, ['demo-api', *args]).exit_code == 2


def test_slow_research_keeps_quick_worker_available_and_duplicate_requests_reuse_job(tmp_path):
    from reposeer.agents import MultiAgentCoordinator
    from reposeer.agents.provider import ProviderError, ReplayBundle, ReplaySpecialistLLM

    started, release = threading.Event(), threading.Event()
    calls = []
    providers = []
    examples = ROOT / 'examples/application'
    replay = ReplayBundle.model_validate_json((examples / 'synthetic_agent_replay.json').read_bytes())

    class SlowReplay(ReplaySpecialistLLM):
        def research(self, request):
            calls.append(request.agent_kind)
            if request.agent_kind == 'maintenance_lifecycle':
                started.set()
                assert release.wait(5)
                raise ProviderError('llm_incomplete_output')
            return super().research(request)

    class CountingBackend(StoredAnalysisBackend):
        collection_calls = 0

        def collect(self, *args):
            self.collection_calls += 1
            return super().collect(*args)

    def agent_factory():
        providers.append(SlowReplay(replay))
        return MultiAgentCoordinator(providers[-1], execution_mode='replay')

    backend = CountingBackend.from_files([examples / 'synthetic_bundle.json'])
    runtime = ApplicationOrchestrator(backend, agent_factory=agent_factory, data_dir=tmp_path)
    with running_api(runtime) as (client, _):
        body = {'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'}}
        parent = wait_job(client, client.post('/api/analyses', json=body).json()['id'])
        assert parent['report']['result_status'] != 'predicted' and not calls and not providers
        preview = parent['research_preview']
        assert preview['eligible_specialist_count'] == len(preview['routing']) == 3
        assert preview['provider_configured'] is True
        assert preview['data_gaps'] and 'text_excerpt' not in json.dumps(preview)
        assert all('selected_source_refs' not in row for row in preview['routing'])
        assert backend.collection_calls == 1
        path = '/api/analyses/' + parent['id'] + '/research'
        assert client.post(path, json={'model': '/private/model'}).status_code == 422
        research_id = client.post(path, json={}).json()['id']
        try:
            assert started.wait(3)
            assert client.post(path, json={}).json()['id'] == research_id
            other = wait_job(client, client.post('/api/analyses', json=body).json()['id'])
            assert other['status'] == 'complete'
            assert client.get('/api/analyses/' + research_id).json()['status'] == 'running'
        finally:
            release.set()
        job = wait_job(client, research_id)
        result = job['research']
        assert job['parent_id'] == parent['id']
        assert result['overall_status'] == 'partial' and result['provider_calls'] == len(calls) == 3
        assert sum(bool(row['insights']) for row in result['specialists']) == 2
        assert any(row['error_code'] == 'llm_incomplete_output' and row['information_gaps']
                   for row in result['specialists'])
        assert client.post(path, json={}).json()['id'] == research_id
        assert client.get('/api/analyses/' + parent['id']).json() == parent
        artifact = tmp_path / 'analysis_runs' / parent['report']['analysis_run_id'] / 'agent_result.json'
        artifact_result = json.loads(artifact.read_bytes())
        assert artifact_result['research_routing']['schema_version'] == '0.1.0'
        assert artifact_result['research_routing']['routing'] == result['routing']
        assert preview['routing'] == [{key: row[key] for key in expected}
                                      for expected, row in zip(preview['routing'], result['routing'], strict=True)]
        assert preview['data_gaps'] == [
            {key: value for key, value in gap.items() if key != 'source_refs'} for gap in result['data_gaps']
        ]
        assert backend.collection_calls == 2
        assert all(row['should_run'] for row in result['routing'])
        assert client.post('/api/analyses/00000000-0000-0000-0000-000000000001/research', json={}).status_code == 404
        mock = wait_job(client, client.post('/api/analyses', json={'source': 'mock', 'scenario': 'core'}).json()['id'])
        assert 'research_preview' not in mock
        assert client.post('/api/analyses/' + mock['id'] + '/research', json={}).status_code == 409


def test_unconfigured_research_returns_unavailable_and_preserves_quick_report():
    with running_api() as (client, _):
        parent = wait_job(client, client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'},
        }).json()['id'])
        path = '/api/analyses/' + parent['id']
        job = wait_job(client, client.post(path + '/research', json={}).json()['id'])
        assert job['status'] == 'complete' and job['research']['overall_status'] == 'unavailable'
        assert job['research']['provider_calls'] == 0
        assert parent['research_preview']['provider_configured'] is False
        assert client.get(path).json() == parent


def test_research_without_usable_text_never_initializes_provider():
    def unexpected_provider():
        pytest.fail('Research without text must skip provider initialization')

    runtime = ApplicationOrchestrator(StoredAnalysisBackend([]), agent_factory=unexpected_provider)
    with running_api(runtime) as (client, _):
        parent = wait_job(client, client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'missing-demo'},
        }).json()['id'])
        path = '/api/analyses/' + parent['id']
        research = wait_job(client, client.post(path + '/research', json={}).json()['id'])['research']
        assert research['overall_status'] == 'partial' and research['reason'] is None
        assert research['provider_calls'] == 0 and research['grounding'] == []
        assert len(research['routing']) == 3
        preview = parent['research_preview']
        assert preview['eligible_specialist_count'] == 0
        assert len(preview['routing']) == 3
        assert all(not row['should_run'] and row['reason_code'] == 'no_usable_text' for row in preview['routing'])
        assert preview['data_gaps'] and all(not gap['actionable_with_available_evidence'] for gap in preview['data_gaps'])
        assert all(not row['should_run'] and row['reason_code'] == 'no_usable_text' for row in research['routing'])
        assert all(row['error_code'] == 'no_usable_text' and row['information_gaps'] for row in research['specialists'])
        assert not any(gap['actionable_with_available_evidence'] or gap['research_question'] for gap in research['data_gaps'])
        assert client.get(path).json() == parent


def test_preview_failure_preserves_completed_quick_report(monkeypatch):
    def broken_preview(_self, _session):
        raise RuntimeError('private detail')

    monkeypatch.setattr(ApplicationOrchestrator, 'prepare_research', broken_preview)
    with running_api() as (client, _):
        response = client.post('/api/analyses', json={
            'source': 'orchestrator', 'request': {'identifier': 'synthetic-demo'},
        })
        assert response.status_code == 202
        job = wait_job(client, response.json()['id'])
        assert job['status'] == 'complete'
        assert validate_final_report(job['report']).result_status == 'predicted'
        assert 'research_preview' not in job and 'private detail' not in json.dumps(job)
