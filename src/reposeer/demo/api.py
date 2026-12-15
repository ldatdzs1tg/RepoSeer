"""Local JSON API. Frontend assets and filesystem paths are never served here."""

import json
import socket
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import AnalysisInputError, AnalysisSession, AnalyzeRequest
from reposeer.analysis.collection_backend import CollectionAnalysisBackend
from reposeer.collectors.package.release_census import CurrentReleaseCensus
from reposeer.contracts.analysis import validate_final_report
from reposeer.contracts.identity import add_calendar_months, canonical_github_url, checked_timestamp

SCENARIOS = {
    'core': ('CORE prediction', 'final_report_core.json'),
    'enhanced': ('ENHANCED prediction', 'final_report_enhanced.json'),
    'fallback': ('CORE fallback', 'final_report.json'),
    'abandoned': ('Known cessation', 'final_report_already_abandoned.json'),
    'scheduled': ('Scheduled cessation', 'final_report_scheduled_cessation.json'),
    'no-score': ('No score', 'final_report_no_score.json'),
}


SAFE_INPUT_ERRORS = {
    'invalid_identifier', 'github_mapping_unresolved', 'github_package_selection_required',
    'requested_repository_does_not_match_package', 'package_selection_mismatch',
    'resolved_package_mismatch', 'cutoff_cannot_be_in_the_future',
}


class Submission(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source: Literal['mock', 'orchestrator']
    scenario: str | None = None
    request: AnalyzeRequest | None = None


def _release_visualization(data_dir: Path, session: AnalysisSession) -> dict | None:
    # Only a current-run census tied to the validated PyPI observation can provide
    # calendar-month zeros. Partial inventories can still show dated versions.
    package = session.package
    if package is None:
        return None
    report = session.report
    path = data_dir / 'analysis_runs' / report.analysis_run_id / 'metadata' / 'release_census.json'
    with path.open('rb') as stream:
        limit = 8 * 1024 * 1024
        document = stream.read(limit + 1)
    if len(document) > limit:
        return None
    census = CurrentReleaseCensus.model_validate_json(document)
    observed = checked_timestamp(census.observed_at)
    cutoff = report.cutoff_at
    source = package.source
    coverage = census.coverage
    complete = coverage.status == 'complete'
    window = coverage.time_range
    if (package.package_id != report.package_id or source.source != 'pypi_json'
            or source.source_url != f'https://pypi.org/pypi/{report.package_id[5:]}/json'
            or source.retrieved_at != observed or source.available_at != observed
            or census.payload_sha256 != source.revision or census.raw_record_id not in source.raw_record_ids
            or census.cutoff_at != cutoff or observed > cutoff or coverage.data_group != 'releases'
            or (complete and (census.issues or window is None or window.end_at != cutoff))
            or (not complete and (coverage.status != 'partial' or not census.releases))
            or coverage.records_observed != len(census.releases)
            or (package.release_count is not None and package.release_count < len(census.releases))):
        return None

    releases = sorted(census.releases, key=lambda item: (item.uploaded_at, item.version))
    if len({item.version for item in releases}) != len(releases) or any(
        item.package_id != report.package_id or item.repo_id is not None
        or item.uploaded_at > observed or (complete and item.uploaded_at <= window.start_at)
        or item.provenance.source != 'pypi_json' or item.provenance.source_url != source.source_url
        or item.provenance.retrieved_at != observed or item.provenance.available_at != observed
        or item.provenance.raw_record_ids != [census.raw_record_id]
        for item in releases
    ):
        return None

    monthly = Counter(item.uploaded_at[:7] for item in releases)
    cutoff_month = cutoff[:7] + '-01T00:00:00.000Z'
    months = []
    for offset in range(-11, 1):
        start = add_calendar_months(cutoff_month, offset)
        end = add_calendar_months(start, 1)
        month = start[:7]
        month_complete = complete and window.start_at <= start <= observed
        count = monthly[month] if month_complete else monthly.get(month) if not complete else None
        months.append({'month': month, 'count': count, 'partial_month': start <= observed < end})

    annual = Counter(item.uploaded_at[:4] for item in releases)
    running_count = 0
    cumulative = []
    years = sorted(annual)
    for index, year in enumerate(years):
        running_count += annual[year]
        if index >= max(0, len(years) - 24):
            cumulative.append({'period': year, 'count': running_count})
    if len(years) > 24:
        cumulative[0]['period'] = '≤ ' + cumulative[0]['period']
    chart = {
        'status': 'available', 'cutoff_at': cutoff, 'observed_at': observed,
        'measurement_basis': 'complete_inventory' if complete else 'observed_inventory',
        'dated_versions_observed': len(releases),
        'issues': [issue[:120] for issue in census.issues[:8]],
        'coverage_status': coverage.status, 'source_scope': 'package',
        'monthly_counts': months, 'cumulative_counts': cumulative,
        'recent_releases': [{'version': item.version, 'uploaded_at': item.uploaded_at}
                            for item in reversed(releases[-20:])],
        'limitations': [value[:500] for value in census.limitations[:8]],
    }
    if package.release_count is not None:
        chart['versions_listed'] = package.release_count
        chart['versions_without_usable_dates'] = package.release_count - len(releases)
    return chart


class AnalysisJobs:
    """Independent single-worker queues with bounded session retention."""

    def __init__(self, orchestrator: ApplicationOrchestrator, mock_dir: Path | None = None, *,
                 prepared_demo_available: bool = False):
        self.orchestrator = orchestrator
        self.prepared_demo_available = prepared_demo_available
        self.mocks = {}
        if mock_dir is not None:
            for key, (_, filename) in SCENARIOS.items():
                self.mocks[key] = validate_final_report((mock_dir / filename).read_bytes()).model_dump(mode='json')
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.sessions: dict[str, AnalysisSession] = {}
        self.quick_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='reposeer-quick')
        self.research_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='reposeer-research')

    def capabilities(self) -> dict[str, bool]:
        runtime = self.orchestrator
        return {
            'prediction_model_configured': getattr(runtime, 'model_path', None) is not None,
            'official_notice_provider_configured': getattr(runtime, 'official_status_provider', None) is not None,
            'ai_analysis_configured': (getattr(runtime, 'agent_coordinator', None) is not None
                                       or getattr(runtime, 'agent_factory', None) is not None),
            'enhanced_model_configured': getattr(runtime, 'enhanced_model', None) is not None,
            'dependency_dataset_configured': getattr(runtime, 'impact_provider', None) is not None,
            'live_collection': isinstance(getattr(runtime, 'backend', None), CollectionAnalysisBackend),
        }

    def _reserve(self, *, research: bool, protect: str | None = None) -> None:
        active = {'queued', 'running'}
        if sum(job['status'] in active and self._is_research(job) == research
               for job in self.jobs.values()) >= 4:
            raise OverflowError('analysis_queue_full')
        while len(self.jobs) >= 32:
            # Evict completed parents and their children together so a surviving
            # parent cannot accidentally submit a second research task.
            for key, job in self.jobs.items():
                if key == protect or 'parent_id' in job or job['status'] in active:
                    continue
                children = [child for child, row in self.jobs.items() if row.get('parent_id') == key]
                if any(self.jobs[child]['status'] in active for child in children):
                    continue
                break
            else:
                raise OverflowError('analysis_queue_full')
            for old in [key, *children]:
                del self.jobs[old]
                self.sessions.pop(old, None)

    @staticmethod
    def _is_research(job: dict) -> bool:
        return job['source'] == 'research' or bool(job.get('_combined'))

    @staticmethod
    def _public(job: dict) -> dict:
        return {key: value for key, value in job.items() if not key.startswith('_')}

    def submit(self, submission: Submission) -> dict:
        if submission.source == 'mock':
            if submission.request is not None or submission.scenario not in self.mocks:
                raise ValueError('invalid_mock_scenario')
        elif submission.request is None or submission.scenario is not None:
            raise ValueError('analysis_request_required')
        combined = bool(submission.request and submission.request.include_agents)
        with self.lock:
            self._reserve(research=combined)
            job_id = str(uuid4())
            self.jobs[job_id] = {'id': job_id, 'status': 'queued', 'source': submission.source,
                                 '_combined': combined}
            response = self._public(self.jobs[job_id])
        executor = self.research_executor if combined else self.quick_executor
        executor.submit(self._run, job_id, submission)
        return response

    def submit_research(self, parent_id: str) -> dict:
        with self.lock:
            parent = self.jobs.get(parent_id)
            if parent is None:
                raise KeyError('job_not_found')
            session = self.sessions.get(parent_id)
            if parent['status'] != 'complete' or session is None:
                raise ValueError('quick_analysis_required')
            existing = next((job for job in self.jobs.values() if job.get('parent_id') == parent_id), None)
            if existing:
                return self._public(existing)
            self._reserve(research=True, protect=parent_id)
            job_id = str(uuid4())
            job = {'id': job_id, 'parent_id': parent_id, 'status': 'queued', 'source': 'research'}
            self.jobs[job_id] = job
            response = dict(job)
        self.research_executor.submit(self._run_research, job_id, session, perf_counter())
        return response

    def _run_research(self, job_id: str, session: AnalysisSession, queued_at: float) -> None:
        started = perf_counter()
        with self.lock:
            self.jobs[job_id]['status'] = 'running'
        try:
            result = self.orchestrator.analyze_research(session)
            payload = {'status': 'complete', 'research': result}
        except Exception:
            payload = {'status': 'failed', 'error': 'research_failed'}
        payload['timings'] = {
            'research_queue_duration_ms': round((started - queued_at) * 1000),
            'research_total_duration_ms': round((perf_counter() - started) * 1000),
        }
        with self.lock:
            self.jobs[job_id].update(payload)

    def _run(self, job_id: str, submission: Submission) -> None:
        with self.lock:
            self.jobs[job_id]['status'] = 'running'
        started = perf_counter()
        session = None
        try:
            if submission.source == 'mock':
                report = self.mocks[submission.scenario]
            else:
                options = submission.request.model_dump(exclude={'identifier'})
                if not (submission.request.include_agents or submission.request.include_external_insights) and hasattr(self.orchestrator, 'analyze_quick'):
                    session = self.orchestrator.analyze_quick(submission.request.identifier, **options)
                    report = session.report
                else:
                    report = self.orchestrator.analyze_repository(submission.request.identifier, **options)
            payload = {'report': validate_final_report(report).model_dump(mode='json')}
            if session is not None:
                payload['official_check'] = {
                    'provider_configured': getattr(self.orchestrator, 'official_status_provider', None) is not None,
                    'status': session.official_check_status,
                }
                payload['timings'] = {
                    'quick_collection_duration_ms': session.collection_duration_ms,
                }
                if session.package is not None:
                    payload['package'] = session.package.model_dump(mode='json', exclude={'description_truncated'})
                if session.bundle:
                    payload['features'] = session.bundle.core.snapshot.features.model_dump(exclude_none=True)
                if session.report.mapping:
                    url = next((row.source_url for row in session.report.sources
                                if row.source == 'github_rest' and row.source_id in session.report.mapping.source_ids), None)
                    if url:
                        repository_url = str(url)
                        api_root = 'https://api.github.com/repos/'
                        if repository_url.startswith(api_root):
                            try:
                                repository_url = canonical_github_url(repository_url.removeprefix(api_root))
                            except ValueError:
                                pass  # Keep a reviewed legacy source URL as supplied.
                        payload['repository_url'] = repository_url
                try:
                    data_dir = getattr(self.orchestrator, 'data_dir', None)
                    if data_dir is not None:
                        chart = _release_visualization(data_dir, session)
                        if chart is not None:
                            payload['visualization'] = {'release_activity': chart}
                except Exception:
                    pass  # Missing or invalid display artifacts must not fail Quick Analysis.
                # Preview is optional and uses only the validated Quick Analysis session.
                try:
                    _, gaps, _, audit = self.orchestrator.prepare_research(session)
                    payload['research_preview'] = {
                        'routing': [decision.model_dump(mode='json', include={
                            'agent_kind', 'should_run', 'reason_code', 'selected_source_count',
                        }) for decision in audit.routing],
                        'data_gaps': [gap.model_dump(mode='json', exclude={'source_refs'}) for gap in gaps],
                        'eligible_specialist_count': sum(decision.should_run for decision in audit.routing),
                        'provider_configured': (self.orchestrator.agent_coordinator is not None
                                                or self.orchestrator.agent_factory is not None),
                    }
                except Exception:
                    pass
                payload['timings']['quick_total_duration_ms'] = round((perf_counter() - started) * 1000)
            with self.lock:
                if session is not None:
                    self.sessions[job_id] = session
                self.jobs[job_id].update(status='complete', **payload)
        except AnalysisInputError as error:
            safe_code = str(error)
            if safe_code not in SAFE_INPUT_ERRORS:
                safe_code = 'analysis_failed'
            with self.lock:
                self.jobs[job_id].update(status='failed', error=safe_code)
        except Exception:
            # Errors can contain provider credentials, paths or response bodies.
            with self.lock:
                self.jobs[job_id].update(status='failed', error='analysis_failed')

    def get(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return self._public(job) if job else None

    def close(self) -> None:
        self.quick_executor.shutdown(wait=True, cancel_futures=True)
        self.research_executor.shutdown(wait=True, cancel_futures=True)


def make_server(jobs: AnalysisJobs, port: int = 8765,
                allowed_origin: str = 'http://localhost:5173') -> ThreadingHTTPServer:
    """Bind only loopback; allow one explicit frontend origin, never wildcard CORS."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, status: int, payload: dict) -> None:
            content = json.dumps(payload, allow_nan=False).encode()
            self.send_response(status)
            if self.headers.get('Origin') == allowed_origin:
                self.send_header('Access-Control-Allow-Origin', allowed_origin)
                self.send_header('Vary', 'Origin')
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(content)
            if self.command == 'POST' and not getattr(self, '_body_consumed', False):
                # Closing with unread request bytes can reset the connection on
                # Windows before the client receives its rejection response.
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    deadline, remaining = time.monotonic() + 0.25, 65536
                    while remaining > 0:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            break
                        self.connection.settimeout(timeout)
                        chunk = self.rfile.read1(min(8192, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    pass

        def do_OPTIONS(self):
            if self.headers.get('Origin') != allowed_origin:
                self.respond(403, {'error': 'origin_not_allowed'})
                return
            self.send_response(204)
            self.send_header('Access-Control-Allow-Origin', allowed_origin)
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_GET(self):
            if self.path == '/api/health':
                self.respond(200, {'status': 'ok', 'api_version': '1',
                                   'prepared_demo_available': jobs.prepared_demo_available,
                                   'capabilities': jobs.capabilities()})
            elif self.path == '/api/scenarios':
                self.respond(200, {'scenarios': [{'id': key, 'label': SCENARIOS[key][0]} for key in jobs.mocks]})
            elif self.path.startswith('/api/analyses/'):
                job = jobs.get(self.path.removeprefix('/api/analyses/'))
                self.respond(200 if job else 404, job or {'error': 'job_not_found'})
            else:
                self.respond(404, {'error': 'not_found'})

        def do_POST(self):
            if self.headers.get('Origin') not in (None, allowed_origin):
                self.respond(403, {'error': 'origin_not_allowed'})
                return
            parts = self.path.split('/')
            research = len(parts) == 5 and parts[:3] == ['', 'api', 'analyses'] and parts[4] == 'research'
            if self.path != '/api/analyses' and not research:
                self.respond(404, {'error': 'not_found'})
                return
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                self.respond(415, {'error': 'application_json_required'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16384:
                    self.respond(413, {'error': 'body_limit_16KiB'})
                    return
                body = self.rfile.read(length)
                self._body_consumed = True
                if research:
                    if json.loads(body) != {} or str(UUID(parts[3])) != parts[3]:
                        raise ValueError('invalid_submission')
                    result = jobs.submit_research(parts[3])
                else:
                    result = jobs.submit(Submission.model_validate_json(body))
            except KeyError:
                self.respond(404, {'error': 'job_not_found'})
            except ValidationError as error:
                code = next((str(cause) for item in error.errors(include_input=False, include_url=False)
                             if isinstance(cause := item.get('ctx', {}).get('error'), AnalysisInputError)
                             and str(cause) in SAFE_INPUT_ERRORS), 'invalid_submission')
                self.respond(422, {'error': code})
            except ValueError as error:
                if str(error) == 'quick_analysis_required':
                    self.respond(409, {'error': 'quick_analysis_required'})
                elif (submission := str(error)) in SAFE_INPUT_ERRORS | {'invalid_mock_scenario'}:
                    self.respond(422, {'error': submission})
                else:
                    self.respond(422, {'error': 'invalid_submission'})
            except OverflowError:
                self.respond(429, {'error': 'analysis_queue_full'})
            else:
                self.respond(202, result)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server
