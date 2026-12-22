"""Optional research score from a frozen, unreleased Model A artifact."""

from hashlib import sha256
from pathlib import Path

from reposeer.analysis.application_inputs import AnalysisSession
from reposeer.contracts.identity import checked_timestamp
from reposeer.modeling.model_a import ModelA


class ExperimentalModelA:
    def __init__(self, path: Path):
        body = path.read_bytes()
        self.model = ModelA.from_bytes(body)
        self.artifact_sha256 = sha256(body).hexdigest()
        artifact = self.model.artifact
        if (artifact['release_eligible'] or artifact['purpose'] != 'retrospective_analysis'
                or artifact['feature_set'] != 'E0'):
            raise ValueError('expected_unreleased_retrospective_model_a')
        self.frozen_at = checked_timestamp(artifact['frozen_at'])

    def score(self, session: AnalysisSession) -> dict | None:
        report = session.report
        # Reuse the normal preflight. A release gate is not a feature-validation failure.
        if (report.result_status != 'insufficient_evidence' or report.reason_code not in {
            'model_not_configured', 'model_release_gates_not_met',
        } or session.bundle is None or self.frozen_at > report.generated_at):
            return None
        if not any(row.coverage_id == 'core-releases' and row.status == 'complete'
                   and row.historical_validity == 'verified' for row in report.coverage):
            return None
        snapshot = session.bundle.core.snapshot
        if (snapshot.package_id, snapshot.cutoff_at) != (report.package_id, report.cutoff_at):
            return None
        values = snapshot.features.model_dump()
        artifact = self.model.artifact
        # Withhold the research score when an informative numeric feature is absent.
        # Features with zero coefficients do not need to be observed.
        for name, weight in zip(artifact['features'], artifact['weights'][:len(values)], strict=True):
            if weight != 0 and values[name] is None:
                return None
        result = self.model.predict_snapshot(snapshot, experimental=True)
        if result['result_status'] != 'experimental_score':
            return None
        return {
            'analysis_run_id': report.analysis_run_id,
            'package_id': report.package_id,
            'cutoff_at': report.cutoff_at,
            'horizon_end_at': report.horizon_end_at,
            'model_version': artifact['model_version'],
            'model_sha256': self.artifact_sha256,
            'model_frozen_at': self.frozen_at,
            'score': result['probability'],
            'coverage': result['coverage'],
            'calibration_status': result['calibration_status'],
            'purpose': 'retrospective_analysis',
            'release_eligible': False,
            'limitations': [
                'Research score from a case-selected development sample. Population calibration and independent evaluation are pending.',
                'Model fitting may postdate the feature cutoff. The score is exploratory and has no approved risk thresholds.',
            ],
        }
