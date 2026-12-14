"""Deterministic questions about the evidence available for one analysis."""

from itertools import chain

from pydantic import Field

from reposeer.analysis.application_inputs import AnalysisBundle, PackageContext, ResearchEvidence
from reposeer.analysis.research_evidence import external_evidence, pypi_evidence, select_evidence
from reposeer.contracts.analysis import FinalReport
from reposeer.contracts.models import ContractModel
from reposeer.contracts.specialist_agents import ROUTES, Specialist


class DataGap(ContractModel):
    gap_code: str
    category: str
    description: str
    suggested_specialist: Specialist | None = None
    source_refs: list[str] = Field(default_factory=list)
    research_question: str | None = None
    actionable_with_available_evidence: bool = False


def assess_data_gaps(report: FinalReport, package: PackageContext | None,
                     bundle: AnalysisBundle | None = None, *,
                     evidence: tuple[ResearchEvidence, ...] | None = None) -> list[DataGap]:
    gaps = []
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
    if evidence is None:
        evidence = select_evidence(chain(pypi_evidence(package) if package else (),
                                         external_evidence(bundle.external if bundle else None)))
    if bundle and bundle.agents is not None:
        refs = {child.agent_kind: sorted({row.source_ref for row in child.candidates if row.text_excerpt}
                                       | (set(child.description_source_refs) if child.package_description else set()))
                for child in bundle.agents.research_requests}
    else:
        refs = {
            kind: list(dict.fromkeys(item.source_ref for item in evidence if item.topic_hint == topic))
            for kind, (topic, _) in ROUTES.items()
        }

    def add(kind, category, present_code, missing_code, present_text, missing_text, question):
        related = refs.get(kind, [])
        gaps.append(DataGap(
            gap_code=present_code if related else missing_code, category=category,
            description=present_text if related else missing_text, suggested_specialist=kind,
            source_refs=related, research_question=question if related else None,
            actionable_with_available_evidence=bool(related),
        ))

    if report.result_status not in {'already_abandoned', 'scheduled_cessation'}:
        add('maintenance_lifecycle', 'maintenance_evidence', 'maintenance_policy_unverified',
            'lifecycle_text_missing', 'Lifecycle text is available; official status requires independent verification.',
            'No relevant lifecycle or support text is available.',
            'What maintenance or support commitments does the supplied text explicitly describe?')
    add('functional_trend_demand', 'functional_context', 'demand_not_established',
        'functional_text_missing', 'Functional text is available; demand and adoption still need supporting observations.',
        'No meaningful package description or functional discussion is available.',
        'Which capabilities or reported use cases does the supplied text support?')
    add('alternatives_migration', 'migration_evidence', 'migration_unverified',
        'comparative_text_missing', 'Comparative or compatibility text is available; an actual migration still needs evidence.',
        'No relevant alternative, compatibility or migration text is available.',
        'Which relationship does the source describe: comparison, compatibility, replacement, or a reported migration?')
    return gaps
