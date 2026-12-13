"""File-backed official status from explicit D09 approvals, never collection leads."""

import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from reposeer.analysis.application import OfficialContext, merge_records
from reposeer.contracts.identity import checked_timestamp, format_utc_timestamp, package_id
from reposeer.maintenance.outcomes import OutcomeReview, verify_outcome_material

MAX_OUTCOMES_BYTES = 16 * 1024 * 1024


class ReviewedOutcomeStatusProvider:
    """Reload configured approvals on each check and verify their retained revisions."""

    def __init__(self, paths: Sequence[Path], *, clock: Callable[[], datetime] | None = None):
        self.paths = tuple(Path(path).resolve() for path in paths)
        self.clock = clock or (lambda: datetime.now(UTC))
        if not self.paths or len(set(self.paths)) != len(self.paths):
            raise ValueError("official_outcomes_require_unique_explicit_files")
        self._load()

    def _load(self):
        now = format_utc_timestamp(self.clock())
        reviews = []
        revisions = {}
        for path in self.paths:
            with path.open("rb") as stream:
                body = stream.read(MAX_OUTCOMES_BYTES + 1)
            if len(body) > MAX_OUTCOMES_BYTES:
                raise ValueError("official_outcomes_exceed_16MiB")
            file_sha = hashlib.sha256(body).hexdigest()
            for line in body.decode("utf-8-sig").splitlines():
                if not line.strip():
                    continue
                review = OutcomeReview.model_validate_json(line)
                if review.reviewed_at > now:
                    raise ValueError("official_outcome_review_is_in_the_future")
                if not review.official_events:
                    continue
                verify_outcome_material(review, base_dir=path.parent)
                for event in review.official_events:
                    key = review.package_id, event.ledger_revision, review.reviewed_at
                    if key in revisions and revisions[key] != event:
                        raise ValueError("conflicting_official_outcome_revision")
                    revisions[key] = event
                row_sha = hashlib.sha256(json.dumps(review.model_dump(mode="json"), sort_keys=True,
                                                   ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
                reviews.append((review, f"d09:{file_sha}:{row_sha}"))
        return reviews

    def check(self, subject: str, cutoff_at: str) -> OfficialContext:
        if package_id(subject.removeprefix("pypi:")) != subject:
            raise ValueError("official_status_requires_canonical_package_id")
        checked_timestamp(cutoff_at)
        selected = {}
        for review, namespace in self._load():
            if review.package_id != subject:
                continue
            for event in review.official_events:
                if event.available_at > cutoff_at or event.announced_at > cutoff_at:
                    continue
                previous = selected.get(event.ledger_revision)
                if previous is not None:
                    old_review, old_event, old_namespace = previous
                    if old_review.reviewed_at == review.reviewed_at:
                        if old_event != event:
                            raise ValueError("conflicting_official_outcome_revision")
                        if old_namespace <= namespace:
                            continue
                    elif old_review.reviewed_at > review.reviewed_at:
                        continue
                selected[event.ledger_revision] = review, event, namespace
        statuses, sources, evidence = [], [], []
        for review, event, namespace in selected.values():
            items = [row for row in review.official_evidence if row.evidence_id in event.evidence_ids]
            source_ids = {citation.source_id for row in items for citation in row.citations}
            for source in review.sources:
                if source.source_id in source_ids:
                    renamed = source.model_copy(update={"source_id": f"{namespace}:{source.source_id}"})
                    sources = merge_records(sources, [renamed], "source_id")
            for item in items:
                renamed = item.model_copy(update={
                    "evidence_id": f"{namespace}:{item.evidence_id}",
                    "citations": [citation.model_copy(update={"source_id": f"{namespace}:{citation.source_id}"})
                                  for citation in item.citations],
                })
                evidence = merge_records(evidence, [renamed], "evidence_id")
            statuses.append(event.model_copy(update={
                "evidence_ids": [f"{namespace}:{key}" for key in event.evidence_ids],
            }))
        # Keep logical event revisions for supersession. Namespaced source/evidence
        # IDs bind the exact approval file and record, plus each source content hash.
        return OfficialContext(statuses=statuses, sources=sources, evidence=evidence)
