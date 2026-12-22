"""Run the standalone demo backend; frontend is a separate process."""

from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import typer
from polars.exceptions import PolarsError

from reposeer.agents import MultiAgentCoordinator
from reposeer.agents.provider import (
    AgentLLMSettings,
    ReplayBundle,
    ReplaySpecialistLLM,
    create_specialist_llm,
)
from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import StoredAnalysisBackend
from reposeer.analysis.collection_backend import CollectionAnalysisBackend
from reposeer.analysis.official_status import ReviewedOutcomeStatusProvider
from reposeer.collection.http.client import HTTPClient
from reposeer.demo.api import AnalysisJobs, make_server
from reposeer.demo.dependencies import DependencyStatus, demo_network_wait
from reposeer.demo.experimental_model import ExperimentalModelA
from reposeer.demo.replay import load_cached_replay
from reposeer.demo.research_models import ResearchModelSuite
from reposeer.pipelines.collection import CollectionPipeline


def specialist_status(*, live: bool, replay: bool) -> str:
    if replay:
        return 'replay_only'
    if not live:
        return 'not_enabled'
    try:
        settings = AgentLLMSettings()
        key = settings.openrouter_api_key if settings.provider == 'openrouter' else settings.openai_api_key
        if settings.model.strip() and key.get_secret_value().strip() and find_spec('openai'):
            return 'configured_unverified'
    except (ValueError, OSError, ImportError):
        pass
    return 'not_configured'


def demo_api(
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8765,
    origin: Annotated[str, typer.Option(help='Exact allowed frontend origin.')] = 'http://localhost:5173',
    input_bundle: Annotated[list[Path] | None, typer.Option(exists=True, dir_okay=False)] = None,
    official_outcomes: Annotated[list[Path] | None, typer.Option(exists=True, dir_okay=False,
        help='Reviewed D09 outcome JSONL; retained source hashes and citations are checked.')] = None,
    model: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    experimental_model: Annotated[Path | None, typer.Option(exists=True, dir_okay=False,
        help='Optional unreleased Model A for a separate research-only score.')] = None,
    research_models_dir: Annotated[Path | None, typer.Option(exists=True, file_okay=False,
        help='Directory containing the frozen D09 research experiments. Defaults to d09 under the data directory.')] = None,
    mock_dir: Annotated[Path | None, typer.Option(exists=True, file_okay=False)] = None,
    data_dir: Annotated[Path, typer.Option()] = Path('data'),
    live: Annotated[bool, typer.Option(help='Explicit opt-in to current network collection.')] = False,
    agent_replay: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
    agent_live: Annotated[bool, typer.Option(help='Explicit opt-in to paid live specialist LLM calls.')] = False,
) -> None:
    """Serve /api/analyses on loopback. No frontend framework or web dependency required."""
    if live and input_bundle:
        raise typer.BadParameter('--live cannot be combined with --input-bundle')
    if agent_replay and agent_live:
        raise typer.BadParameter('--agent-replay and --agent-live are mutually exclusive')
    parsed = urlsplit(origin)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise typer.BadParameter('--origin must be an exact HTTP(S) origin without a path')
    jobs = None
    server = None
    providers = []

    def agent_factory():
        if agent_replay:
            if agent_replay.stat().st_size > 4 * 1024 * 1024:
                raise ValueError('agent_replay_exceeds_4MiB')
            provider = ReplaySpecialistLLM(ReplayBundle.model_validate_json(agent_replay.read_bytes()))
        else:
            if not providers:
                providers.append(create_specialist_llm())
            provider = providers[0]
            provider.call_diagnostics.clear()
        return MultiAgentCoordinator(provider, execution_mode='live' if agent_live else 'replay',
                                     max_llm_calls=3, max_review_calls=0,
                                     max_candidates_per_agent=3, max_excerpt_chars=2000, max_output_items=3)
    try:
        backend = CollectionAnalysisBackend(data_dir, collection_factory=partial(
            CollectionPipeline, http_factory=partial(HTTPClient, sleep=demo_network_wait),
        )) if live else StoredAnalysisBackend.from_files(
            input_bundle if input_bundle is not None else sorted((data_dir / 'analysis_inputs').glob('*.json')))
        prepared_demo = isinstance(backend, StoredAnalysisBackend) and any(
            bundle.core.snapshot.package_id == 'pypi:synthetic-demo' for bundle in backend.bundles)
        jobs = AnalysisJobs(ApplicationOrchestrator(backend, model_path=model,
            official_status_provider=ReviewedOutcomeStatusProvider(official_outcomes) if official_outcomes else None,
            agent_factory=agent_factory if agent_replay or agent_live else None,
            reports_dir=data_dir / 'reports/analysis', data_dir=data_dir), mock_dir,
            prepared_demo_available=prepared_demo, replay=load_cached_replay(data_dir),
            dependencies=DependencyStatus(live_collection=live, specialist_status=specialist_status(
                live=agent_live, replay=agent_replay is not None,
            )), live_specialists=agent_live,
            experimental_model=ExperimentalModelA(experimental_model) if experimental_model else None,
            research_models=ResearchModelSuite(research_models_dir or data_dir / 'd09'))
        server = make_server(jobs, port, origin)
        typer.echo(f'RepoSeer API ready: http://127.0.0.1:{port}/api/health; frontend origin: {origin}')
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, KeyError, TypeError, PolarsError):
        typer.echo('API stopped: invalid_configuration_or_port_unavailable', err=True)
        raise typer.Exit(2) from None
    finally:
        if server:
            server.server_close()
        if jobs:
            jobs.close()
        for provider in providers:
            try:
                provider.close()
            except Exception:
                pass
