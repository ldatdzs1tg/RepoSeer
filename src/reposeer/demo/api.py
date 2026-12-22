"""Local JSON API. Frontend assets and filesystem paths are never served here."""

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

from polars.exceptions import PolarsError
from pydantic import BaseModel, ConfigDict, ValidationError

from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import AnalysisInputError, AnalysisSession, AnalyzeRequest
from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.analysis import validate_final_report
from reposeer.contracts.identity import canonical_github_url
from reposeer.demo.dependencies import DependencyStatus
from reposeer.demo.experimental_model import ExperimentalModelA
from reposeer.demo.replay import CachedReplay
from reposeer.demo.research_models import ResearchModelSuite

SCENARIOS = {
    'core': ('CORE prediction', 'final_report_core.json'),
    'enhanced': ('ENHANCED prediction', 'final_report_enhanced.json'),
    'fallback': ('CORE fallback', 'final_report.json'),
    'abandoned': ('Known cessation', 'final_report_already_abandoned.json'),
    'scheduled': ('Scheduled cessation', 'final_report_scheduled_cessation.json'),
    'no-score': ('No score', 'final_report_no_score.json'),
}


class Submission(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    source: Literal['mock', 'orchestrator', 'replay']
    scenario: str | None = None
    request: AnalyzeRequest | None = None


class AnalysisJobs:
    """Independent single-worker queues with bounded session retention."""

    def __init__(self, orchestrator: ApplicationOrchestrator, mock_dir: Path | None = None, *,
                 prepared_demo_available: bool = False, replay: CachedReplay | None = None,
                 dependencies: DependencyStatus | None = None, live_specialists: bool = False,
                 experimental_model: ExperimentalModelA | None = None,
                 research_models: ResearchModelSuite | None = None):
        self.orchestrator = orchestrator
        self.prepared_demo_available = prepared_demo_available
        self.replay = replay
        self.dependencies = dependencies
        self.live_specialists = live_specialists
        self.experimental_model = experimental_model
        self.research_models = research_models
        self.mocks = {}
        if mock_dir is not None:
            for key, (_, filename) in SCENARIOS.items():
                self.mocks[key] = validate_final_report((mock_dir / filename).read_bytes()).model_dump(mode='json')
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.sessions: dict[str, AnalysisSession] = {}
        self.quick_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='reposeer-quick')
        self.research_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='reposeer-research')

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
        elif submission.source == 'replay':
            if (self.replay is None or submission.request is not None
                    or submission.scenario != self.replay.metadata['id']):
                raise ValueError('invalid_replay_scenario')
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
        self.research_executor.submit(self._run_research, job_id, session, parent['source'], perf_counter())
        return response

    def _run_research(self, job_id: str, session: AnalysisSession, source: str, queued_at: float) -> None:
        started = perf_counter()
        with self.lock:
            self.jobs[job_id]['status'] = 'running'
        try:
            runtime = self.replay.orchestrator if source == 'replay' else self.orchestrator
            result = runtime.analyze_research(session)
            if source == 'replay':
                result['replay'] = self.replay.metadata
                result['live_provider_calls'] = 0
            elif self.live_specialists and self.dependencies:
                self.dependencies.observe_specialists(result)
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
            runtime = self.orchestrator
            if submission.source == 'mock':
                report = self.mocks[submission.scenario]
            elif submission.source == 'replay':
                runtime = self.replay.orchestrator
                session = self.replay.analyze_quick()
                report = session.report
            else:
                options = submission.request.model_dump(exclude={'identifier'})
                if not (submission.request.include_agents or submission.request.include_external_insights) and hasattr(self.orchestrator, 'analyze_quick'):
                    session = self.orchestrator.analyze_quick(submission.request.identifier, **options)
                    report = session.report
                else:
                    report = self.orchestrator.analyze_repository(submission.request.identifier, **options)
            payload = {'report': validate_final_report(report).model_dump(mode='json')}
            if submission.source == 'replay':
                payload['replay'] = self.replay.metadata
            if session is not None:
                payload['timings'] = {
                    'quick_collection_duration_ms': session.collection_duration_ms,
                    'quick_total_duration_ms': round((perf_counter() - started) * 1000),
                }
                if session.package is not None:
                    payload['package'] = session.package.model_dump(mode='json', exclude={'description_truncated'})
                if session.bundle:
                    payload['features'] = session.bundle.core.snapshot.features.model_dump(exclude_none=True)
                if self.experimental_model is not None:
                    try:
                        score = self.experimental_model.score(session)
                        if score is not None:
                            if runtime.data_dir is not None:
                                path = runtime.data_dir / 'analysis_runs' / session.analysis_run_id / 'experimental_model_a.json'
                                write_json_atomic(path, score)
                            payload['experimental_model_a'] = score
                    except (OSError, ValueError, TypeError, KeyError):
                        payload['experimental_model_a_error'] = 'research_score_unavailable'
                if self.research_models is not None:
                    try:
                        run_dir = (runtime.data_dir / 'analysis_runs' / session.analysis_run_id
                                   if runtime.data_dir is not None else None)
                        models = self.research_models.score(session, run_dir)
                        if models is not None:
                            payload['research_models'] = models
                            if run_dir is not None:
                                write_json_atomic(run_dir / 'research_models.json', models)
                    except (OSError, ValueError, TypeError, KeyError, PolarsError):
                        payload['research_models_error'] = 'research_scores_unavailable'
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
                # Preview is optional and uses only the validated Quick Analysis session.
                try:
                    _, gaps, _, audit = runtime.prepare_research(session)
                    payload['research_preview'] = {
                        'routing': [decision.model_dump(mode='json', include={
                            'agent_kind', 'should_run', 'reason_code', 'selected_source_count',
                        }) for decision in audit.routing],
                        'data_gaps': [gap.model_dump(mode='json', exclude={'source_refs'}) for gap in gaps],
                        'eligible_specialist_count': sum(decision.should_run for decision in audit.routing),
                        'provider_configured': (runtime.agent_coordinator is not None
                                                or runtime.agent_factory is not None),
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
            if safe_code not in {'github_mapping_unresolved', 'github_package_selection_required',
                                 'cutoff_cannot_be_in_the_future'}:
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
                                   'cached_replay': jobs.replay.metadata if jobs.replay else None})
            elif self.path == '/api/dependencies' and jobs.dependencies is not None:
                if self.headers.get('Origin') not in (None, allowed_origin):
                    self.respond(403, {'error': 'origin_not_allowed'})
                    return
                self.respond(200, jobs.dependencies.report())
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
            except (ValueError, ValidationError) as error:
                if str(error) == 'quick_analysis_required':
                    self.respond(409, {'error': 'quick_analysis_required'})
                else:
                    self.respond(422, {'error': 'invalid_submission'})
            except OverflowError:
                self.respond(429, {'error': 'analysis_queue_full'})
            else:
                self.respond(202, result)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server
