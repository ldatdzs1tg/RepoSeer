"""The demo's bundled, network-independent real package replay."""

import json
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path

from reposeer.agents import MultiAgentCoordinator
from reposeer.agents.provider import ReplayBundle, ReplaySpecialistLLM
from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import (
    AnalysisBundle,
    PackageContext,
    StoredAnalysisBackend,
)


@dataclass(frozen=True)
class CachedReplay:
    orchestrator: ApplicationOrchestrator
    package: PackageContext
    cutoff_at: str

    @property
    def metadata(self) -> dict:
        name = self.package.package_id.removeprefix("pypi:")
        return {
            "id": name,
            "package_name": name,
            "cutoff_at": self.cutoff_at,
            "evidence_observed_at": self.package.source.retrieved_at,
            "specialist_mode": "curated_replay",
        }

    def analyze_quick(self):
        session = self.orchestrator.analyze_quick(self.package.package_id, cutoff_at=self.cutoff_at)
        return replace(session, package=self.package)


def load_cached_replay(data_dir: Path | None = None) -> CachedReplay:
    payload = json.loads(files(__package__).joinpath("cached_package.json").read_bytes())
    bundle = AnalysisBundle.model_validate(payload["bundle"])
    package = PackageContext.model_validate(payload["package"])
    if package.package_id != bundle.core.snapshot.package_id:
        raise ValueError("cached demo package does not match its feature snapshot")
    replay = ReplayBundle.model_validate(payload["specialists"])
    orchestrator = ApplicationOrchestrator(
        StoredAnalysisBackend([bundle]),
        agent_coordinator=MultiAgentCoordinator(
            ReplaySpecialistLLM(replay), execution_mode="replay"
        ),
        reports_dir=data_dir / "reports/analysis" if data_dir is not None else None,
        data_dir=data_dir,
    )
    return CachedReplay(orchestrator, package, bundle.core.snapshot.cutoff_at)
