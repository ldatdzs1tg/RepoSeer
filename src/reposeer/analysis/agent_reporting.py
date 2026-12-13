"""Project grounded D07 output to report-only T-021 evidence; never promote E2 events."""

from itertools import chain

from reposeer.agents import MultiAgentRunRequest, MultiAgentRunResult
from reposeer.agents.intake import ROUTES, SPECIALISTS, IntakeSummary, request_id_for
from reposeer.agents.orchestrator import (
    ResearchRoutingAudit,
    ResearchSourceLocator,
    SpecialistRoutingDecision,
    bound_research_request,
)
from reposeer.analysis.application_inputs import (
    AnalysisBundle,
    AnalysisSession,
    PackageContext,
    ResearchEvidence,
)
from reposeer.analysis.data_gaps import DataGap
from reposeer.analysis.research_evidence import (
    external_evidence,
    pypi_evidence,
    select_evidence,
    usable_candidate,
)
from reposeer.contracts.analysis import (
    AgentProvenance,
    AnalysisCoverage,
    AnalysisEvidence,
    EvidenceCitation,
    FinalReport,
    SourceProvenance,
)
from reposeer.contracts.specialist_agents import (
    ResearchCandidate,
    ResearchHandoffRequest,
    validate_agent_pair,
    validate_research_handoff_pair,
)

CONTEXTS = {'package_specific': 'direct_package', 'function_level': 'same_function',
            'alternative_level': 'alternative'}
KINDS = dict(zip(SPECIALISTS, ('maintenance', 'functional_demand', 'migration'), strict=True))


def session_evidence(session: AnalysisSession) -> tuple[ResearchEvidence, ...]:
    if session.bundle and session.bundle.agents is not None:
        return ()  # Prepared handoff retains the original candidates and IDs.
    report = session.report
    repo_id = report.mapping.repo_id if report.mapping else None
    local = tuple(item for item in session.research_evidence if item.package_id == report.package_id
                  and (item.repo_id is None or item.repo_id == repo_id))
    package = session.package
    fallback = (pypi_evidence(package) if package and package.package_id == report.package_id
                and not any(item.native_record_type == 'pypi' for item in local) else ())
    return select_evidence(chain(local, fallback, external_evidence(session.bundle.external if session.bundle else None)))


def agent_request(bundle: AnalysisBundle | None, analysis_run_id: str, *,
                  report: FinalReport | None = None, package: PackageContext | None = None,
                  gaps: list[DataGap] | None = None,
                  selected: tuple[ResearchEvidence, ...] | None = None) -> MultiAgentRunRequest:
    if bundle and bundle.agents is not None:
        data = bundle.agents.model_dump()
        data['analysis_run_id'] = analysis_run_id
        for lane in ('research_requests', 'strict_requests'):
            for child in data[lane]:
                child['analysis_run_id'] = analysis_run_id
        return MultiAgentRunRequest.model_validate(data)

    core = bundle.core if bundle else None
    subject = report.package_id if report else core.snapshot.package_id
    cutoff = report.cutoff_at if report else core.snapshot.cutoff_at
    mapping = report.mapping if report else core.mapping
    external = bundle.external if bundle else None
    legacy = report is None and gaps is None and selected is None
    if legacy:
        documents = [document for document in (external.documents if external else ())
                     if document.relevance.decision == 'relevant' and document.article.content_text]
        candidates = [ResearchCandidate(
            candidate_id=document.source_id, source_ref=document.source_id,
            source_url=document.article.canonical_url, source_kind='external',
            relevance_status='relevant', topic_hint=None, text_excerpt=document.article.content_text[:10000],
            published_at=document.article.published_at, available_at=document.article.content_available_at,
            fetched_at=document.article.provenance.retrieved_at,
        ) for document in documents[:50]]
        by_kind = dict.fromkeys(SPECIALISTS, candidates)
        seen = len(documents)
        truncated = sum(len(row.article.content_text) > 10000 for row in documents[:50])
    else:
        if selected is None:
            selected = select_evidence(chain(pypi_evidence(package) if package else (), external_evidence(external)))
        by_kind = {kind: [item.candidate() for item in selected if item.topic_hint == ROUTES[kind][0]]
                   for kind in SPECIALISTS}
        seen = len({item.source_ref for item in selected})
        truncated = len({item.source_ref for item in selected if item.text_truncated})
    requests = []
    for kind, candidates in by_kind.items():
        refs = {item.source_ref for item in candidates}
        questions = [gap.research_question for gap in gaps or () if gap.suggested_specialist == kind
                     and gap.research_question and refs.intersection(gap.source_refs)]
        repository_refs = [item.source_ref for item in selected or ()
                           if item.source_ref in refs and item.context_scope == 'repository']
        if repository_refs:
            questions.append('Which conclusions apply only to the repository? Repository-level sources: '
                             + ', '.join(dict.fromkeys(repository_refs)))
        requests.append(ResearchHandoffRequest(
            schema_version='0.1.0', record_type='specialist_research_request',
            analysis_run_id=analysis_run_id, request_id=request_id_for(analysis_run_id, kind),
            agent_kind=kind, package_id=subject, repo_id=mapping.repo_id if mapping else None,
            cutoff_at=cutoff, package_description=None, description_source_refs=[],
            candidates=candidates, research_questions=questions,
        ))
    retained = len({item.source_ref for child in requests for item in child.candidates})
    return MultiAgentRunRequest(
        schema_version='0.1.0', record_type='multi_agent_run_request',
        analysis_run_id=analysis_run_id, package_id=subject, cutoff_at=cutoff,
        research_requests=requests, strict_requests=[],
        intake_summary=IntakeSummary(records_seen=seen, accepted_candidates=seen,
            retained_candidates=retained, omitted_candidates=seen - retained, truncated_excerpts=truncated),
    )


def research_routing(request: MultiAgentRunRequest, selected: tuple[ResearchEvidence, ...], *,
                     max_sources: int = 3, max_chars: int = 2000) -> ResearchRoutingAudit:
    by_kind = {child.agent_kind: child for child in request.research_requests}
    has_text = any((child.package_description or '').strip() or any(usable_candidate(row) for row in child.candidates)
                   for child in by_kind.values())
    routing = []
    for kind in SPECIALISTS:
        original = by_kind.get(kind)
        child = bound_research_request(original, max_sources, max_chars, count_description=True) if original else None
        candidates = [row for row in child.candidates if usable_candidate(row)] if child else []
        description = child.package_description if child and child.package_description else ''
        refs = list(dict.fromkeys([row.source_ref for row in candidates]
                                  + (child.description_source_refs if description.strip() else [])))
        routing.append(SpecialistRoutingDecision(agent_kind=kind, should_run=bool(refs),
            reason_code='ready' if refs else 'no_relevant_evidence' if has_text else 'no_usable_text',
            selected_candidate_ids=[row.candidate_id for row in candidates],
            selected_source_refs=refs, selected_source_count=len(refs),
            selected_text_chars=sum(len(row.text_excerpt) for row in candidates) + len(description)))
    locators = [
        ResearchSourceLocator(
            agent_kind=decision.agent_kind, source_id=item.source_ref, source_url=item.display_url or item.source.source_url,
            provenance_url=item.source.source_url, raw_record_ids=item.source.raw_record_ids,
            source_record_id=item.source.source_record_id, revision=item.source.revision or item.source.content_sha256,
            text_field=item.text_field, text_start_offset=item.text_start_offset,
            text_truncated=item.text_truncated or len(item.text_excerpt) > max_chars,
            context_scope=item.context_scope, native_record_type=item.native_record_type,
            retrieved_at=item.source.retrieved_at, available_at=item.available_at,
        )
        for decision in routing for item in selected
        if item.topic_hint == ROUTES[decision.agent_kind][0] and item.source_ref in decision.selected_source_refs
    ]
    return ResearchRoutingAudit(routing=routing, sources=locators)


def report_agent_output(bundle: AnalysisBundle | None, request: MultiAgentRunRequest,
                        result: MultiAgentRunResult, sources: dict[str, SourceProvenance], *,
                        package: PackageContext | None = None):
    """Keep exact source metadata and offsets; discard unresolved report references."""
    evidence, used, omitted = [], set(), 0
    if any(getattr(result, field) != getattr(request, field)
           for field in ('analysis_run_id', 'package_id', 'cutoff_at')):
        raise ValueError('agent_run_identity_mismatch')
    research_requests = {row.request_id: row for row in request.research_requests}
    strict_requests = {row.request_id: row for row in request.strict_requests}
    for response in result.research_responses:
        # The coordinator may synthesize empty planning requests for missing specialists.
        if response.request_id in research_requests:
            validate_research_handoff_pair(research_requests[response.request_id], response)
        elif response.insights:
            raise ValueError('agent_research_request_missing')
    for response in result.strict_responses:
        validate_agent_pair(strict_requests[response.request_id], response)
    passages = {}
    if package and package.description and sources.get(package.source.source_id) == package.source:
        passages[package.source.source_id] = [(package.description, 0)]
    for document in (bundle.external.documents if bundle and bundle.external else []):
        if document.article.content_text:
            passages.setdefault(document.source_id, []).append((document.article.content_text, 0))
    for child in request.strict_requests:
        for item in child.evidence:
            source = sources.get(item.source_id)
            if source is not None and (
                source.source_url == item.source_url and source.revision == item.source_revision
                and source.source_record_id == item.source_record_id
                and source.content_sha256 == item.source_content_sha256
                and source.available_at == item.available_at
            ):
                passages.setdefault(item.source_id, []).append((item.passage_text, item.passage_start_offset))
    metadata = dict(agent_version=result.agent_version, model_version=result.model_version,
                    prompt_version=result.prompt_version)
    for response in result.strict_responses:
        original_evidence = {item.evidence_id: item for item in strict_requests[response.request_id].evidence}
        for signal in response.signals:
            if any(c.source_id not in sources or any((
                sources[c.source_id].source_url != c.source_url,
                sources[c.source_id].revision != c.source_revision,
                sources[c.source_id].source_record_id != c.source_record_id,
                sources[c.source_id].content_sha256 != original_evidence[c.evidence_id].source_content_sha256,
                sources[c.source_id].available_at != c.available_at,
            )) for c in signal.citations):
                omitted += 1
                continue
            evidence.append(AnalysisEvidence(
                evidence_id='agent:' + signal.signal_id, package_id=result.package_id,
                origin='agent', context=CONTEXTS[signal.context_level],
                signal_type=KINDS[response.agent_kind], claim=signal.statement,
                event_at=signal.event_at, citations=[EvidenceCitation(
                    source_id=c.source_id, quote=c.quote, start_offset=c.start_offset, end_offset=c.end_offset,
                ) for c in signal.citations], use='report_only',
                exclusion_reason='independent_d08_d09_verification_required', uncertainty=signal.uncertainty,
                agent=AgentProvenance(agent_id=response.agent_kind, **metadata),
            ))
            used.update(c.source_id for c in signal.citations)
    insights = {item.insight_id: (response, item) for response in result.research_responses for item in response.insights}
    for receipt in result.research_grounding:
        response, insight = insights[receipt.insight_id]
        if (receipt.request_id != response.request_id or receipt.agent_kind != response.agent_kind
                or receipt.source_ref not in insight.source_refs):
            raise ValueError('research_receipt_identity_mismatch')
        source = sources.get(receipt.source_ref)
        matches = [(text.find(receipt.supporting_quote) + offset) for text, offset
                   in passages.get(receipt.source_ref, []) if receipt.supporting_quote in text]
        if source is None or not matches or (receipt.source_url is not None
                                             and source.source_url != receipt.source_url):
            omitted += 1
            continue
        start = min(matches)
        evidence.append(AnalysisEvidence(
            evidence_id='agent:' + insight.insight_id, package_id=result.package_id, origin='agent',
            context=dict(zip(SPECIALISTS, ('direct_package', 'same_function', 'alternative'),
                             strict=True))[receipt.agent_kind], signal_type=KINDS[receipt.agent_kind],
            claim=insight.statement, event_at=None, citations=[EvidenceCitation(
                source_id=receipt.source_ref, quote=receipt.supporting_quote,
                start_offset=start, end_offset=start + len(receipt.supporting_quote),
            )], use='report_only', exclusion_reason='research_not_independently_verified',
            uncertainty=insight.limitation, agent=AgentProvenance(agent_id=receipt.agent_kind, **metadata),
        ))
        used.add(receipt.source_ref)
    observed = {item.source_ref for child in request.research_requests for item in child.candidates}
    observed.update(item.source_id for child in request.strict_requests for item in child.evidence)
    # Processing completion does not authenticate historical source/processing coverage.
    coverage = AnalysisCoverage(
        coverage_id='application:agents', stage='agent', source_ids=sorted(used),
        status='partial' if observed or evidence else 'unavailable', source_coverage='unknown',
        historical_validity='unverified', window=None,
        records_observed=len(observed) if observed else None,
        eligible_documents=None, processed_documents=None,
        missing_reason='agent_processing_and_history_not_independently_verified',
    )
    return evidence, coverage, omitted
