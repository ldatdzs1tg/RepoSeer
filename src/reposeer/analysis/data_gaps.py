"""Deterministic questions about the evidence available for one analysis."""

from pydantic import Field

from reposeer.analysis.application_inputs import AnalysisBundle, PackageContext
from reposeer.contracts.analysis import FinalReport
from reposeer.contracts.models import ContractModel
from reposeer.contracts.specialist_agents import Specialist


class DataGap(ContractModel):
    gap_code: str
    category: str
    description: str
    suggested_specialist: Specialist | None = None
    source_refs: list[str] = Field(default_factory=list)
    research_question: str | None = None


def assess_data_gaps(report: FinalReport, package: PackageContext | None,
                     bundle: AnalysisBundle | None = None) -> list[DataGap]:
    gaps = []
    refs = [package.source.source_id] if package else []
    missing = bundle.core.snapshot.missing_fields if bundle else []
    if missing:
        names = ', '.join(row.field_path.removeprefix('features.').replace('_', ' ') for row in missing)
        gaps.append(DataGap(gap_code='quantitative_observations_incomplete', category='quantitative_coverage',
                            description='Missing quantitative features include ' + names + '.'))
    elif report.mapping is None or not report.coverage or any(row.status != 'complete' for row in report.coverage):
        gaps.append(DataGap(gap_code='quantitative_observations_incomplete', category='quantitative_coverage',
                            description='Some quantitative observations or verified mapping are unavailable.'))
    if any(row.historical_validity != 'verified' for row in report.coverage) or report.result_status == 'mapping_history_unverified':
        gaps.append(DataGap(gap_code='historical_proof_missing', category='quantitative_coverage',
                            description='Available observations do not establish historical coverage at the cutoff.'))
    if not bundle or not (bundle.external or bundle.agents):
        gaps.append(DataGap(gap_code='external_evidence_unavailable', category='functional_context',
                            description='This analysis has no supplied external research corpus.'))
    reason = getattr(report, 'reason_code', None)
    if reason and report.result_status not in {'already_abandoned', 'scheduled_cessation'}:
        gaps.append(DataGap(gap_code=reason, category='model_availability',
                            description='Model score unavailable: ' + reason.replace('_', ' ') + '.'))
    if report.result_status not in {'already_abandoned', 'scheduled_cessation'}:
        gaps.append(DataGap(gap_code='maintenance_policy_unverified', category='maintenance_evidence',
            description='Official lifecycle status or support policy needs evidence.',
            suggested_specialist='maintenance_lifecycle', source_refs=refs,
            research_question='Does the supplied evidence distinguish release inactivity from an official end-of-support announcement?'))
    gaps.extend([
        DataGap(gap_code='functional_scope_unverified', category='functional_context',
            description='Supported functionality and use cases need source context.',
            suggested_specialist='functional_trend_demand', source_refs=refs,
            research_question='What functionality and use cases are explicitly described in the supplied text?'),
        DataGap(gap_code='migration_evidence_unverified', category='migration_evidence',
            description='Comparison, compatibility and actual migration require distinct evidence.',
            suggested_specialist='alternatives_migration', source_refs=refs,
            research_question='Does the supplied text describe an alternative, compatibility, or an actual migration?'),
    ])
    return gaps
