"""Explicitly reviewed D09 outcomes and their retained evidence material."""

import hashlib
from pathlib import Path

from pydantic import Field, model_validator

from reposeer.contracts.analysis import AnalysisEvidence, SourceProvenance
from reposeer.contracts.models import (
    ContractModel,
    NonEmpty,
    PackageId,
    RepoId,
    UtcTimestamp,
    unique,
)
from reposeer.maintenance.labels import HistoricalOfficialStatus, ReviewedFollowup


class OutcomeReview(ContractModel):
    package_id: PackageId
    repo_id: RepoId
    cutoff_at: UtcTimestamp | None = None
    verifier: NonEmpty
    reviewed_at: UtcTimestamp
    sources: list[SourceProvenance] = Field(min_length=1)
    source_paths: dict[NonEmpty, NonEmpty]
    official_search_sources: list[NonEmpty] = Field(min_length=1)
    official_evidence: list[AnalysisEvidence] = Field(default_factory=list)
    official_events: list[HistoricalOfficialStatus] = Field(default_factory=list)
    followup: ReviewedFollowup | None = None

    @model_validator(mode="after")
    def check_review_scope(self):
        sources = {row.source_id: row for row in self.sources}
        unique([row.source_id for row in self.sources], "outcome source IDs")
        if set(sources) != set(self.source_paths):
            raise ValueError("every reviewed source requires a retained local revision")
        if any(row.retrieved_at > self.reviewed_at for row in self.sources):
            raise ValueError("outcome review cannot predate evidence retrieval")
        unique(self.official_search_sources, "official search sources")
        if not set(self.official_search_sources) <= sources.keys():
            raise ValueError("official search references missing sources")
        if self.followup is not None and self.cutoff_at is None:
            raise ValueError("negative follow-up approval must identify one package-cutoff")
        if self.cutoff_at is None and not self.official_events:
            raise ValueError("a package-wide review requires explicit official events")
        evidence = {row.evidence_id: row for row in self.official_evidence}
        unique([row.evidence_id for row in self.official_evidence], "outcome evidence IDs")
        unique([row.ledger_revision for row in self.official_events], "outcome ledger revisions")
        for row in self.official_evidence:
            if row.package_id != self.package_id or row.use != "official_status":
                raise ValueError("official outcome evidence must be directly scoped to its package")
            if any(citation.source_id not in sources for citation in row.citations):
                raise ValueError("official outcome citation references missing sources")
        for event in self.official_events:
            if max(event.available_at, event.verified_at) > self.reviewed_at:
                raise ValueError("official outcome event must be verified by its review time")
            if not set(event.evidence_ids) <= evidence.keys():
                raise ValueError("official outcome event references missing evidence")
            for key in event.evidence_ids:
                for citation in evidence[key].citations:
                    sources[citation.source_id].require_as_of(event.available_at)
        return self


def verify_outcome_material(review: OutcomeReview, *, base_dir: Path | None = None) -> None:
    """Verify hashes and citation offsets against the same retained bytes, without network."""
    cited = {citation.source_id for row in review.official_evidence for citation in row.citations}
    texts = {}
    for source in review.sources:
        path = Path(review.source_paths[source.source_id])
        if not path.is_absolute() and base_dir is not None:
            path = base_dir / path
        digest, chunks = hashlib.sha256(), []
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                if source.source_id in cited:
                    chunks.append(chunk)
        if digest.hexdigest() != source.content_sha256:
            raise ValueError("outcome source checksum mismatch")
        if source.source_id in cited:
            # Match the universal-newline convention used when reviews were written.
            texts[source.source_id] = b"".join(chunks).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    for row in review.official_evidence:
        for citation in row.citations:
            if texts[citation.source_id][citation.start_offset:citation.end_offset] != citation.quote:
                raise ValueError("official outcome citation does not match its source revision")
