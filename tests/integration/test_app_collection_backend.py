"""Exercise the T-020 → T-022 adapter using real pipelines and fake HTTP only."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from scripts.smoke_mvp_live import check_api
from tests.integration.test_external_crawl_pipeline import HTML
from tests.unit.processing.test_normalization import activity_raw, repository_raw

from reposeer.agents import MultiAgentCoordinator
from reposeer.agents.provider import ResearchDraft, ResearchInsightDraft
from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import AnalysisInputError, AnalyzeRequest
from reposeer.analysis.collection_backend import CollectionAnalysisBackend, observation_source
from reposeer.clients.github import GitHubClient
from reposeer.clients.pypi import PyPIClient
from reposeer.collection.http.client import HTTPClient
from reposeer.collectors.external.crawler.safety import URLPolicy
from reposeer.demo.api import AnalysisJobs, Submission, _repository_visualization
from reposeer.pipelines.collection import CollectionPipeline
from reposeer.pipelines.external import ExternalPipeline
from reposeer.pipelines.external_crawl import ExternalCrawlPipeline
from reposeer.services.activity_batch_service import ActivityBatchService
from reposeer.storage.raw.jsonl import JsonlStorage

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


@pytest.fixture
def acquisition(tmp_path):
    calls, paths = [], []
    options = {'unmapped': False, 'metadata_failure': False, 'excluded': False, 'homepage': False,
               'release_inventory': None}

    def handler(request):
        calls.append(request)
        if request.url.host == 'pypi.org':
            if options.get('pypi_unavailable'):
                return httpx.Response(404, text='upstream publisher response')
            info = {'name': 'synthetic-demo', 'description': 'A Python toolkit for offline processing.',
                    'project_urls': {
                        'Home' if options['unmapped'] else 'Homepage' if options['homepage'] else 'Source':
                        'https://github.com/synthetic/demo'}}
            info.update(options.get('pypi_info', {}))
            return httpx.Response(200, json={'info': info, 'releases': options['release_inventory']})
        if request.url.host == 'api.github.com':
            parts = request.url.path.split('/')
            if len(parts) == 4:
                if options.get('github_rate_limited'):
                    return httpx.Response(429, headers={'Retry-After': '600'})
                if options['metadata_failure']:
                    return httpx.Response(403, text='sensitive provider response')
                payload = repository_raw().payload
                payload.update(id=900000001, full_name='synthetic/demo', private=False,
                               topics=['flask'], html_url='https://github.com/synthetic/demo')
                if options['excluded']:
                    payload['fork'] = True
                return httpx.Response(200, json=payload)
            group = {'pulls': 'pull_requests'}.get(parts[4], parts[4])
            overrides = options.get('activity', {}).get(group, [{}])
            return httpx.Response(200, json=[activity_raw(group, **changes).payload for changes in overrides])
        if request.url.host == 'hn.algolia.com':
            return httpx.Response(200, json={'hits': [{'objectID': '42', 'title': 'Synthetic package guide',
                'url': 'https://blog.example/synthetic-demo', 'created_at': '2026-09-01T00:00:00Z'}], 'nbPages': 1})
        if request.url.host == 'blog.example':
            html = HTML.replace('synthetic package', 'synthetic-demo package')
            html = html.replace('</article>', '<p>Use <a href="https://github.com/synthetic/demo">synthetic-demo</a> for Python workflows.</p></article>')
            return httpx.Response(200, text=html, headers={'content-type': 'text/html; charset=utf-8'})
        pytest.fail(f'Unexpected mock HTTP request: {request.url.host}')

    with HTTPClient(transport=httpx.MockTransport(handler), max_retries=1) as http:
        github = GitHubClient(http_client=http)

        def factory(storage_paths, *, clock):
            paths.append(storage_paths)
            return CollectionPipeline(
                storage_paths, clock=clock, pypi_factory=lambda: PyPIClient(http_client=http),
                activity_factory=lambda **kw: ActivityBatchService(client=github, **kw),
                discovery_factory=lambda **kw: ExternalPipeline(http_client=http, **kw),
                crawl_factory=lambda **kw: ExternalCrawlPipeline(http_client=http,
                    policy=URLPolicy(lambda host: ['93.184.216.34']), **kw),
            )

        backend = CollectionAnalysisBackend(tmp_path, collection_factory=factory, clock=lambda: NOW)
        yield backend, calls, paths, options


def test_github_quota_failure_keeps_package_context_and_no_score(acquisition):
    backend, _, _, options = acquisition
    options['github_rate_limited'] = True
    session = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_quick('synthetic-demo')
    assert session.report.reason_code == 'github_rate_limited'
    assert 'prediction' not in session.report.model_dump()
    assert session.package.package_id == 'pypi:synthetic-demo'


def test_current_collection_isolated_per_run_has_null_features_without_historical_proof(acquisition):
    backend, calls, paths, _ = acquisition
    runtime = ApplicationOrchestrator(backend, clock=lambda: NOW)
    first = runtime.analyze_repository('synthetic-demo', purpose='current_inference')
    second = runtime.analyze_repository('synthetic-demo', purpose='current_inference')
    assert first.result_status == second.result_status == 'insufficient_evidence'
    assert first.reason_code == 'no_usable_core_features'
    assert 'prediction' not in first.model_dump()
    assert first.mapping.scope_quality == 'repository_only'
    assert first.mapping.available_at == first.cutoff_at == '2026-11-24T12:00:00.000Z'
    assert all(row.records_observed is None for row in first.coverage)
    assert len(paths) == 2 and paths[0].base_dir != paths[1].base_dir
    assert paths[0].base_dir.name == first.analysis_run_id
    assert paths[1].base_dir.name == second.analysis_run_id
    assert all(request.url.host in {'pypi.org', 'api.github.com'} for request in calls)
    assert (paths[0].metadata_dir / 'collection_runs').is_dir()
    assert (paths[0].metadata_dir / 'analysis_bundle.json').is_file()
    assert (paths[0].features_dir / 'repository_package_snapshots/repository_package_snapshots.parquet').is_file()


@pytest.mark.parametrize(('scenario', 'unmapped'), [('mapped', False), ('unmapped', True)])
def test_smoke_checks_http_release_features_and_unmapped_state(acquisition, scenario, unmapped):
    backend, _, _, options = acquisition
    options['unmapped'] = unmapped
    options['release_inventory'] = {'1.0': [{'upload_time_iso_8601': '2026-11-01T00:00:00Z'}]}
    runtime = ApplicationOrchestrator(backend, clock=lambda: NOW)

    result = check_api(runtime, {scenario: 'pypi:synthetic-demo'}, timeout=15)

    assert result['browser_preflight']
    assert result['scenarios'][scenario]['has_package_overview']
    assert result['pass'], result


def test_live_mapping_is_not_backdated_for_a_historical_cutoff(acquisition):
    backend, _, _, _ = acquisition
    session = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_quick(
        'synthetic-demo', cutoff_at='2026-10-01T00:00:00.000Z')
    report = session.report
    assert _repository_visualization(backend.data_dir, session) is None
    assert report.result_status == 'mapping_history_unverified'
    assert report.reason_code == 'mapping_unavailable_at_cutoff'
    assert report.mapping.available_at > report.cutoff_at
    assert 'prediction' not in report.model_dump()


def test_live_github_requires_package_selection_and_rechecks_the_actual_mapping(acquisition):
    backend, calls, _, _ = acquisition
    with pytest.raises(AnalysisInputError, match='github_package_selection_required'):
        backend.resolve(AnalyzeRequest(identifier='https://github.com/synthetic/demo'))
    assert not calls
    session = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_quick(
        'https://github.com/other/repository', package_name='synthetic-demo')
    assert session.report.result_status == 'mapping_unresolved'
    assert session.report.reason_code == 'requested_repository_does_not_match_package'
    assert session.package is None and not session.research_evidence
    assert 'prediction' not in session.report.model_dump()


def test_github_source_failure_preserves_explicitly_selected_package_context(acquisition):
    backend, calls, _, options = acquisition
    options['metadata_failure'] = True
    runtime = ApplicationOrchestrator(backend, clock=lambda: NOW)
    session = runtime.analyze_quick('https://github.com/synthetic/demo', package_name='synthetic-demo')

    assert session.report.reason_code == 'collection_stage_failed'
    assert session.report.mapping is None and session.bundle is None
    assert session.package.package_id == 'pypi:synthetic-demo'
    assert {source.source for source in session.report.sources} == {'pypi_json'}
    before = len(calls)
    _, _, _, audit = runtime.prepare_research(session)
    assert [row.agent_kind for row in audit.routing if row.should_run] == ['functional_trend_demand']
    assert {source.context_scope for source in audit.sources} == {'package'}
    assert len(calls) == before


@pytest.mark.parametrize('repository,expected', [
    ('synthetic/demo', 'already_abandoned'), ('other/repository', 'mapping_unresolved'),
])
def test_known_package_status_does_not_bypass_live_github_mapping_verification(acquisition, repository, expected):
    from pathlib import Path

    from tests.integration.test_app_orchestrator import Ledger, official_context

    from reposeer.analysis.application_inputs import AnalysisBundle

    backend, calls, _, _ = acquisition
    bundle = AnalysisBundle.model_validate_json(
        (Path(__file__).resolve().parents[2] / 'examples/application/synthetic_bundle.json').read_bytes())
    report = ApplicationOrchestrator(backend, clock=lambda: NOW,
        official_status_provider=Ledger(official_context(bundle))).analyze_repository(
        f'https://github.com/{repository}', package_name='synthetic-demo')
    assert report.result_status == expected
    assert 'prediction' not in report.model_dump()
    assert any(row.url.host == 'api.github.com' for row in calls)


def test_missing_mapping_never_infers_a_repository_from_the_package_name(acquisition):
    backend, calls, paths, options = acquisition
    options['unmapped'] = True
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository('synthetic-demo')
    assert report.result_status == 'mapping_unresolved'
    assert report.reason_code == 'package_repository_mapping_unresolved'
    assert report.mapping is None
    assert not any(row.url.host == 'api.github.com' for row in calls)
    manifest = json.loads(next((paths[0].metadata_dir / 'collection_runs').glob('integration_*.json')).read_bytes())
    assert manifest['processing']['status'] == 'skipped'
    assert manifest['errors'] == []


def test_live_homepage_candidate_is_independently_verified_without_inventing_core_history(acquisition):
    backend, calls, paths, options = acquisition
    options['homepage'] = True
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository('synthetic-demo')
    assert report.mapping.repo_id == 'github:repository:900000001'
    assert report.mapping.scope_quality == 'repository_only'
    assert report.result_status == 'insufficient_evidence'
    assert report.reason_code == 'no_usable_core_features'
    assert 'prediction' not in report.model_dump()
    assert any(call.url.host == 'api.github.com' for call in calls)
    bundle = json.loads((paths[0].metadata_dir / 'analysis_bundle.json').read_bytes())
    assert len(bundle['mapping_evidence']) == 2


def test_current_pypi_inventory_supplies_six_release_features_with_raw_lineage(acquisition):
    backend, calls, paths, options = acquisition
    options['release_inventory'] = {
        '1.0': [{'upload_time_iso_8601': '2024-01-01T00:00:00Z'},
                {'upload_time_iso_8601': '2026-11-01T00:00:00Z'}],
        '2.0': [{'upload_time_iso_8601': '2026-10-01T00:00:00Z'}],
    }
    request = AnalyzeRequest(identifier='synthetic-demo', purpose='current_inference')
    bundle = backend.collect(backend.resolve(request), request, str(uuid4()))
    snapshot = bundle.core.snapshot
    assert snapshot.features.releases_total == 2
    assert snapshot.features.release_count_3m == snapshot.features.release_count_12m == 1
    known = {name for name, value in snapshot.features.model_dump().items() if value is not None}
    assert len(known) == 6 and snapshot.features.commit_count_12m is None
    release_coverage = next(row for row in snapshot.coverage if row.data_group == 'releases')
    assert release_coverage.status == 'complete' and release_coverage.records_observed == 2
    assert all(row.status == 'unavailable' for row in snapshot.coverage if row.data_group != 'releases')
    pypi = bundle.mapping_evidence[0]
    assert snapshot.raw_record_ids == [pypi.raw_record_id]
    assert bundle.core.core_coverage_sources == {'releases': ['source:' + pypi.raw_record_id]}
    source = next(row for row in bundle.core.sources if row.source_id == 'source:' + pypi.raw_record_id)
    source.require_as_of(snapshot.cutoff_at)
    census = json.loads((paths[0].metadata_dir / 'release_census.json').read_bytes())
    assert census['payload_sha256'] == source.content_sha256
    assert census['raw_record_id'] == pypi.raw_record_id and not census['issues']
    assert bundle.core.limitations and 'Deleted' in bundle.core.limitations[1]
    assert sum(call.url.host == 'pypi.org' for call in calls) == 1
    saved = json.loads((paths[0].metadata_dir / 'analysis_bundle.json').read_bytes())
    assert saved['core']['snapshot']['features']['releases_total'] == 2
    assert saved['core']['limitations'] == bundle.core.limitations


@pytest.mark.parametrize('partial', [False, True])
def test_quick_visualization_uses_retained_inventory_and_preserves_report(acquisition, monkeypatch, partial):
    backend, calls, paths, options = acquisition
    options['release_inventory'] = {
        '1.0': [{'upload_time_iso_8601': '2024-01-01T00:00:00Z'},
                {'upload_time_iso_8601': '2026-11-01T00:00:00Z'}],
        '2.0': [{'upload_time_iso_8601': '2026-10-01T00:00:00Z'}],
    }
    options['activity'] = {
        'commits': [{'commit': {'committer': {'date': '2026-11-01T00:00:00Z'}, 'message': 'Observed commit'}}],
        'issues': [{}, {'id': 1001, 'number': 2, 'pull_request': {}}],
        'pull_requests': [
            {'merged': True, 'merged_at': '2024-01-03T00:00:00Z', 'closed_at': '2024-01-03T00:00:00Z'},
            {'id': 2001, 'number': 2, 'state': 'closed', 'merged': False},
        ],
        'contributors': [],
    }
    if partial:
        options['release_inventory']['0.1'] = []
    app = ApplicationOrchestrator(backend, data_dir=backend.data_dir, clock=lambda: NOW)
    session = app.analyze_quick('synthetic-demo')
    monkeypatch.setattr(app, 'analyze_quick', lambda *_args, **_options: session)
    before = session.report.model_dump(mode='json')
    submission = Submission(source='orchestrator', request=AnalyzeRequest(identifier='synthetic-demo'))

    def publish():
        jobs = AnalysisJobs(app)
        try:
            job = jobs.submit(submission)
            jobs.quick_executor.shutdown(wait=True)
        finally:
            jobs.close()
        result = jobs.get(job['id'])
        assert result['status'] == 'complete' and result['report'] == before
        return result

    job = publish()
    chart = job['visualization']['release_activity']
    repository = job['visualization']['repository_activity']
    assert repository['scope'] == 'repository' and repository['repository_id'] == before['mapping']['repo_id']
    assert repository['groups']['commits']['count'] == 1
    assert repository['groups']['issues']['states'] == {'closed': 1}
    assert repository['groups']['pull_requests']['states'] == {'merged': 1, 'closed': 1}
    assert repository['groups']['contributors']['count'] == 0
    assert repository['monthly_commits'][-2:] == [
        {'month': '2026-10', 'count': None}, {'month': '2026-11', 'count': 1},
    ]
    assert repository['recent_activity'][0]['title'] == 'Observed commit'
    assert job['features'] == session.bundle.core.snapshot.features.model_dump(exclude_none=True)
    assert chart['dated_versions_observed'] == 2
    assert chart['versions_listed'] == (3 if partial else 2)
    assert chart['versions_without_usable_dates'] == int(partial)
    if partial:
        assert job['features'] == {}
        assert before['reason_code'] == 'no_usable_core_features'
        assert chart['measurement_basis'] == 'observed_inventory'
        assert chart['coverage_status'] == 'partial' and chart['issues'] == ['version_without_dated_files']
    else:
        assert job['features']['releases_total'] == 2
        assert chart['measurement_basis'] == 'complete_inventory'
    assert chart['cutoff_at'] == before['cutoff_at'] and chart['observed_at'] == session.package.source.retrieved_at
    assert len(chart['monthly_counts']) == 12
    assert chart['monthly_counts'][-2:] == [
        {'month': '2026-10', 'count': 1, 'partial_month': False},
        {'month': '2026-11', 'count': None if partial else 0, 'partial_month': True},
    ]
    assert chart['recent_releases'] == [
        {'version': '2.0', 'uploaded_at': '2026-10-01T00:00:00.000Z'},
        {'version': '1.0', 'uploaded_at': '2024-01-01T00:00:00.000Z'},
    ]
    assert chart['cumulative_counts'] == [{'period': '2024', 'count': 1}, {'period': '2026', 'count': 2}]

    manifest_path, = (paths[0].metadata_dir / 'collection_runs').glob('integration_*.json')
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    target, = manifest['targets']
    target['activity_group_statuses'] = [
        item for item in target['activity_group_statuses'] if item['group'] != 'contributors'
    ]
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    assert publish()['visualization']['repository_activity']['groups']['contributors'] == {
        'count': None, 'collection_status': 'not_collected',
    }
    target['repo_id'] = 'github:repository:123'
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    assert publish()['visualization'] == {'release_activity': chart}
    manifest_path.write_bytes(manifest_bytes)

    commits_path = paths[0].raw_dir / 'github/commits.jsonl'
    initial_raw = commits_path.read_bytes()
    original, = JsonlStorage().read_contract_records(commits_path)
    duplicate = original.model_copy(update={'raw_record_id': f'raw:{uuid4()}'})
    commits_path.write_bytes(initial_raw + (duplicate.model_dump_json() + '\n').encode())
    session.report.sources.append(observation_source(duplicate))
    assert _repository_visualization(backend.data_dir, session)['groups']['commits']['count'] == 1
    session.report.sources.pop()
    assert publish()['visualization'] == {'release_activity': chart}  # Unbound raw source.
    commits_path.write_bytes(initial_raw)

    with monkeypatch.context() as patch:
        def fail(*_args):
            raise RuntimeError('internal supplement failure')
        patch.setattr('reposeer.demo.api._repository_visualization', fail)
        assert publish()['visualization'] == {'release_activity': chart}

    path = paths[0].metadata_dir / 'release_census.json'
    census = json.loads(path.read_bytes())
    path.write_text(json.dumps({**census, 'cutoff_at': '2025-12-01T00:00:00.000Z'}), encoding='utf-8')
    assert 'release_activity' not in publish()['visualization']
    path.write_text(json.dumps({**census, 'observed_at': '2026-12-01T00:00:00.000Z'}), encoding='utf-8')
    assert 'release_activity' not in publish()['visualization']
    wrong_source = json.loads(json.dumps(census))
    wrong_source['releases'][0]['provenance']['source_url'] = 'https://pypi.org/pypi/different-package/json'
    path.write_text(json.dumps(wrong_source), encoding='utf-8')
    assert 'release_activity' not in publish()['visualization']
    path.write_text('{invalid', encoding='utf-8')
    assert 'release_activity' not in publish()['visualization']
    assert sum(call.url.host == 'pypi.org' for call in calls) == 1


def test_quick_homepage_analysis_keeps_release_features_and_context_without_a_configured_model(acquisition):
    backend, calls, _, options = acquisition
    options['homepage'] = True
    options['release_inventory'] = {'1.0': [{'upload_time_iso_8601': '2024-01-01T00:00:00Z'}]}
    session = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_quick('synthetic-demo')
    assert session.report.result_status == 'insufficient_evidence'
    assert session.report.reason_code == 'model_not_configured'
    assert 'prediction' not in session.report.model_dump()
    assert session.bundle.core.snapshot.features.releases_total == 1
    assert sum(value is not None for value in session.bundle.core.snapshot.features.model_dump().values()) == 6
    assert session.package.description == 'A Python toolkit for offline processing.'
    assert session.package.release_count == 1
    assert session.report.mapping.repo_id == 'github:repository:900000001'
    assert session.bundle.mapping_evidence == []
    assert all(call.url.host in {'pypi.org', 'api.github.com'} for call in calls)


def test_observed_release_inventory_does_not_override_the_historical_mapping_gate(acquisition):
    backend, _, paths, options = acquisition
    options['release_inventory'] = {'1.0': [{'upload_time_iso_8601': '2024-01-01T00:00:00Z'}]}
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository(
        'synthetic-demo', cutoff_at='2026-10-01T00:00:00.000Z')
    assert report.reason_code == 'mapping_unavailable_at_cutoff'
    assert report.result_status == 'mapping_history_unverified' and 'prediction' not in report.model_dump()
    bundle = json.loads((paths[0].metadata_dir / 'analysis_bundle.json').read_bytes())
    assert all(value is None for value in bundle['core']['snapshot']['features'].values())


def test_malformed_inventory_stays_unknown_instead_of_becoming_zero(acquisition):
    backend, _, paths, options = acquisition
    options['release_inventory'] = {'1.0': [{'upload_time_iso_8601': '2024-01-01T00:00:00Z'}], '2.0': []}
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository('synthetic-demo')
    assert report.result_status == 'insufficient_evidence' and report.reason_code == 'no_usable_core_features'
    assert 'prediction' not in report.model_dump()
    bundle = json.loads((paths[0].metadata_dir / 'analysis_bundle.json').read_bytes())
    assert all(value is None for value in bundle['core']['snapshot']['features'].values())
    assert report.coverage[0].status == 'partial'


@pytest.mark.parametrize('condition,expected', [('metadata_failure', 'failed'), ('excluded', 'unsupported')])
def test_acquisition_errors_distinguish_source_failure_from_unsupported_scope(acquisition, condition, expected):
    backend, _, _, options = acquisition
    options[condition] = True
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository('synthetic-demo')
    assert report.result_status == expected
    assert 'prediction' not in report.model_dump()
    assert 'sensitive provider response' not in report.model_dump_json()


def test_unavailable_pypi_source_has_a_specific_reason_and_no_research(acquisition):
    backend, calls, _, options = acquisition
    options['pypi_unavailable'] = True
    runtime = ApplicationOrchestrator(backend, clock=lambda: NOW)
    session = runtime.analyze_quick('synthetic-demo')

    assert session.report.result_status == 'failed'
    assert session.report.reason_code == 'pypi_evidence_unavailable'
    assert session.package is None and session.report.mapping is None
    assert [call.url.host for call in calls] == ['pypi.org']
    assert 'upstream publisher response' not in session.report.model_dump_json()
    _, _, _, audit = runtime.prepare_research(session)
    assert all(not route.should_run for route in audit.routing)
    assert len(calls) == 1


def test_live_external_context_does_not_certify_a_complete_source_census(acquisition):
    backend, calls, paths, _ = acquisition
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository(
        'synthetic-demo', include_external_insights=True)
    assert report.result_status == 'insufficient_evidence'
    assert report.external_insights_status == 'partial'
    assert report.evidence
    sources = {row.source_id: row for row in report.sources}
    for item in report.evidence:
        if item.use == 'feature':
            for citation in item.citations:
                sources[citation.source_id].require_as_of(report.cutoff_at)
    external_coverage = [row for row in report.coverage if row.stage == 'external']
    assert external_coverage and all(row.source_coverage == 'unknown' for row in external_coverage)
    assert all(row.historical_validity == 'unverified' for row in external_coverage)
    assert any(row.url.host == 'hn.algolia.com' for row in calls)
    assert any(row.url.host == 'blog.example' for row in calls)
    manifest = next((paths[0].metadata_dir / 'collection_runs').glob('integration_*.json'))
    assert json.loads(manifest.read_bytes())['child_run_ids']['external_crawl']


def test_quick_with_unresolved_mapping_uses_exact_pypi_description_for_research(acquisition):
    backend, calls, _, options = acquisition
    options['unmapped'] = True
    options['release_inventory'] = {'1.0': []}
    options['pypi_info'] = {
        'description': 'A Python toolkit for offline processing with an integration for NumPy.',
    }
    received = []

    class FakeLLM:
        model_id = 'test-only'

        def research(self, request):
            received.append(request)
            return ResearchDraft(insights=[ResearchInsightDraft(
                source_ref=request.candidates[0].source_ref,
                supporting_quote=request.candidates[0].text_excerpt,
                statement='The package description describes offline processing.',
                limitation='Only the supplied package description was examined.',
            )], information_gaps=[], enrichment_suggestions=[])

    moments = (NOW + timedelta(seconds=index) for index in range(100))

    def clock():
        return next(moments)

    backend.clock = clock
    runtime = ApplicationOrchestrator(backend, clock=clock,
        agent_factory=lambda: MultiAgentCoordinator(FakeLLM(), execution_mode='replay', clock=clock))
    session = runtime.analyze_quick('synthetic-demo', include_agents=True, include_external_insights=True)
    assert session.report.result_status == 'mapping_unresolved' and session.report.mapping is None
    assert session.report.cutoff_at < session.package.source.retrieved_at <= session.report.generated_at
    assert session.bundle is None and session.package.source.source_url == 'https://pypi.org/pypi/synthetic-demo/json'
    assert not received and [row.url.host for row in calls] == ['pypi.org']
    result = runtime.analyze_research(session)
    assert session.package.release_count == 1
    assert len(received) == result['provider_calls'] == 1
    child = received[0]
    assert child.agent_kind == 'functional_trend_demand' and child.research_questions and child.repo_id is None
    assert child.package_description is None and child.description_source_refs == []
    assert child.candidates[0].text_excerpt == session.package.description
    assert [row['reason_code'] for row in result['routing']] == ['no_relevant_evidence', 'ready', 'no_relevant_evidence']
    assert sum(row['error_code'] == 'no_usable_text' for row in result['specialists']) == 2
    assert result['grounding'][0]['temporal_state'] == 'after_cutoff'
    assert result['sources'][0]['text_field'] == 'info.description'
    assert result['sources'][0]['raw_record_ids'] == session.package.source.raw_record_ids
    assert result['sources'][0]['context_scope'] == 'package'
    assert result['report_evidence'] == []
    assert [row.url.host for row in calls] == ['pypi.org']


def test_live_quick_reuses_verified_native_fields_and_keeps_quotes_research_only(acquisition):
    backend, calls, _, options = acquisition
    start = 'This project has a maintainer. ' + 'Diagnostic details. ' * 160
    maintenance = 'Support policy: security fixes only for version 1.'
    migration = 'Can we migrate to pandas for tabular processing?'
    distinct = 'Can we migrate to pandas for tabular processing on version 2?'
    options['pypi_info'] = {'description': '[![Build](https://example.org/badge)](https://example.org/build)',
                            'summary': 'Processes large offline data tables.'}
    options['activity'] = {
        'issues': [
            {'id': 1000, 'number': 1, 'body': start + maintenance, 'html_url': 'https://github.com/synthetic/demo/issues/1'},
            {'id': 1001, 'number': 2, 'body': migration, 'html_url': 'https://github.com/synthetic/demo/issues/2'},
            {'id': 1002, 'number': 3, 'body': 'This maintainer has resigned.', 'html_url': 'https://github.com/other/repo/issues/3'},
            {'id': 1003, 'number': 4, 'body': f'## {migration}', 'html_url': 'https://github.com/synthetic/demo/issues/4'},
            {'id': 1005, 'number': 6, 'body': distinct, 'html_url': 'https://github.com/synthetic/demo/issues/6'},
            {'id': 1006, 'number': 7, 'body': 'The serializer replaces a tag instead of raising an error.',
             'html_url': 'https://github.com/synthetic/demo/issues/7'},
            {'id': 1004, 'number': 5, 'body': 'The project is unmaintained.',
             'html_url': 'https://github.com/synthetic/demo/issues/../../../other/repo/issues/5'},
        ],
        'pull_requests': [{'title': 'Fix test', 'body': 'Discussed compatibility with version 2.'}],
        'commits': [{'commit': {'message': 'Warn about end of support for version 1.', 'committer': {'date': '2024-01-01T00:00:00Z'}}}],
        'releases': [{'name': 'Maintenance policy update', 'body': 'The maintainer stepped down.'}],
    }
    received = []

    class FakeLLM:
        model_id = 'test-only'

        def research(self, request):
            received.append(request)
            candidate = next((row for row in request.candidates if maintenance in row.text_excerpt), request.candidates[0])
            return ResearchDraft(insights=[
                ResearchInsightDraft(source_ref=candidate.source_ref,
                    supporting_quote=maintenance if maintenance in candidate.text_excerpt else candidate.text_excerpt,
                    statement='The supplied source describes this context.', limitation='One source is available.'),
                ResearchInsightDraft(source_ref='foreign-source', supporting_quote=candidate.text_excerpt,
                    statement='This reference is outside the handoff.', limitation='Synthetic invalid citation.'),
            ], information_gaps=[], enrichment_suggestions=[])

    runtime = ApplicationOrchestrator(backend, clock=lambda: NOW,
        agent_factory=lambda: MultiAgentCoordinator(FakeLLM(), execution_mode='replay', clock=lambda: NOW))
    session = runtime.analyze_quick('synthetic-demo', cutoff_at='2026-10-01T00:00:00.000Z')
    before, call_count = session.report.model_dump(), len(calls)
    assert session.report.result_status == 'mapping_history_unverified' and not received
    assert not session.bundle.mapping_evidence
    result = runtime.analyze_research(session)
    assert result['provider_calls'] == len(received) == 3
    assert session.report.model_dump() == before and len(calls) == call_count
    assert result['report_evidence'] == [] and len(result['grounding']) == 3
    assert all(row['temporal_state'] == 'after_cutoff' for row in result['grounding'])
    assert all(row['should_run'] and row['selected_source_count'] <= 3 and row['selected_text_chars'] <= 6000
               for row in result['routing'])
    assert all(len(item.text_excerpt) <= 2000 for child in received for item in child.candidates)
    passages = [item.text_excerpt for child in received for item in child.candidates]
    assert sum(migration in text for text in passages) == 1 and distinct in passages
    assert any('Discussed compatibility with version 2.' in text for text in passages)
    assert not any('serializer replaces a tag' in text for text in passages)
    _, _, _, preview = runtime.prepare_research(session)
    assert result['routing'] == [row.model_dump(mode='json') for row in preview.routing]
    assert {child.agent_kind: {item.source_ref for item in child.candidates} for child in received} == {
        row.agent_kind: set(row.selected_source_refs) for row in preview.routing
    }
    assert all('other/repo' not in str(row) for row in result['sources'])
    receipt = next(row for row in result['grounding'] if row['supporting_quote'] == maintenance)
    locator = next(row for row in result['sources'] if row['source_id'] == receipt['source_ref'])
    excerpt = next(row.text_excerpt for child in received for row in child.candidates if row.source_ref == locator['source_id'])
    offset = locator['text_start_offset']
    assert offset > 0 and (start + maintenance)[offset:offset + len(excerpt)] == excerpt
    assert locator['text_field'] == 'body' and locator['text_truncated']
    assert locator['source_record_id'] == 'issue:1000' and locator['raw_record_ids']
    assert locator['context_scope'] == 'repository'
    assert locator['source_url'] == 'https://github.com/synthetic/demo/issues/1'
    assert locator['provenance_url'] == receipt['source_url'] == 'https://api.github.com/repos/synthetic/demo/issues'
    assert any(row['text_field'] == 'info.summary' for row in result['sources'])
