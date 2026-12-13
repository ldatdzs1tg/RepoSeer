"""Exercise the T-020 → T-022 adapter using real pipelines and fake HTTP only."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from tests.integration.test_external_crawl_pipeline import HTML
from tests.unit.processing.test_normalization import activity_raw, repository_raw

from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import AnalysisInputError, AnalyzeRequest
from reposeer.analysis.collection_backend import CollectionAnalysisBackend
from reposeer.clients.github import GitHubClient
from reposeer.clients.pypi import PyPIClient
from reposeer.collection.http.client import HTTPClient
from reposeer.collectors.external.crawler.safety import URLPolicy
from reposeer.pipelines.collection import CollectionPipeline
from reposeer.pipelines.external import ExternalPipeline
from reposeer.pipelines.external_crawl import ExternalCrawlPipeline
from reposeer.services.activity_batch_service import ActivityBatchService

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)


@pytest.fixture
def acquisition(tmp_path):
    calls, paths = [], []
    options = {'unmapped': False, 'metadata_failure': False, 'excluded': False, 'homepage': False,
               'release_inventory': None}

    def handler(request):
        calls.append(request)
        if request.url.host == 'pypi.org':
            return httpx.Response(200, json={'info': {'name': 'synthetic-demo',
                'description': 'A Python toolkit for offline processing.', 'project_urls': {
                'Home' if options['unmapped'] else 'Homepage' if options['homepage'] else 'Source': 'https://github.com/synthetic/demo'}},
                'releases': options['release_inventory']})
        if request.url.host == 'api.github.com':
            parts = request.url.path.split('/')
            if len(parts) == 4:
                if options['metadata_failure']:
                    return httpx.Response(403, text='sensitive provider response')
                payload = repository_raw().payload
                payload.update(id=900000001, full_name='synthetic/demo', private=False,
                               topics=['flask'], html_url='https://github.com/synthetic/demo')
                if options['excluded']:
                    payload['fork'] = True
                return httpx.Response(200, json=payload)
            return httpx.Response(200, json=[activity_raw({'pulls': 'pull_requests'}.get(parts[4], parts[4])).payload])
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


def test_live_mapping_is_not_backdated_for_a_historical_cutoff(acquisition):
    backend, _, _, _ = acquisition
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository(
        'synthetic-demo', cutoff_at='2026-10-01T00:00:00.000Z')
    assert report.result_status == 'mapping_history_unverified'
    assert report.reason_code == 'mapping_unavailable_at_cutoff'
    assert report.mapping.available_at > report.cutoff_at
    assert 'prediction' not in report.model_dump()


def test_live_github_requires_package_selection_and_rechecks_the_actual_mapping(acquisition):
    backend, calls, _, _ = acquisition
    with pytest.raises(AnalysisInputError, match='github_package_selection_required'):
        backend.resolve(AnalyzeRequest(identifier='https://github.com/synthetic/demo'))
    assert not calls
    report = ApplicationOrchestrator(backend, clock=lambda: NOW).analyze_repository(
        'https://github.com/other/repository', package_name='synthetic-demo')
    assert report.result_status == 'mapping_unresolved'
    assert report.reason_code == 'requested_repository_does_not_match_package'
    assert 'prediction' not in report.model_dump()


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
    from reposeer.agents import MultiAgentCoordinator
    from reposeer.agents.provider import ResearchDraft, ResearchInsightDraft

    backend, calls, _, options = acquisition
    options['unmapped'] = True
    received = []

    class FakeLLM:
        model_id = 'test-only'

        def research(self, request):
            received.append(request)
            return ResearchDraft(insights=[ResearchInsightDraft(
                source_ref=request.description_source_refs[0],
                supporting_quote=request.package_description,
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
    assert len(received) == result['provider_calls'] == 2
    assert all(row.research_questions and row.repo_id is None for row in received)
    assert all(row.package_description == session.package.description for row in received)
    assert all(row.description_source_refs == [session.package.source.source_id] for row in received)
    assert any(row['error_code'] == 'no_usable_text' for row in result['specialists'])
    assert len(result['report_evidence']) == 2
    assert [row.url.host for row in calls] == ['pypi.org']
