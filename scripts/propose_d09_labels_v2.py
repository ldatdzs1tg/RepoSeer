"""Broader D09 proposals with reused approvals and retained historical documents."""

import argparse
import bisect
import html
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import polars as pl
from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.prepare_d09_activity_signals import audited_mappings
from scripts.prepare_release_inactivity_broad import collector_roots
from scripts.train_model_a import DEFAULT_WINDOWS
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id
from reposeer.pipelines.d09 import ReviewedD09Target
from reposeer.pipelines.maintenance import MaintenancePipeline

POLICY = "d09-draft-labels-v2"
CEASE = (
    r"(?:no longer (?:actively |being )?(?:maintained|developed|supported)|"
    r"not (?:actively )?maintained(?: anymore)?|unmaintained|abandoned|discontinued|"
    r"(?:development|maintenance) has (?:ceased|stopped|ended)|"
    r"(?:has |have )?reached (?:its |the )?end[- ]of[- ]life)"
)
HANDOVER = re.compile(r"\b(?:new maintainer|now the maintainer|taken over|hand(?:ed)? ?over|maintenance continues|continue(?:s|d)? (?:to )?maintain|actively maintained again)\b", re.I)
FUTURE = re.compile(r"\b(?:will|plan(?:s|ning)? to|going to|intend to)\b", re.I)
OTHER = re.compile(r"\b(?:dependenc(?:y|ies)|python\s+\d|node(?:js)?\s+\d|plugin|original module|upstream|based on|fork of|stale bot)\b", re.I)


def split_at(cutoff):
    if cutoff < DEFAULT_WINDOWS["validation_start_at"]:
        return "train"
    return "validation" if cutoff < DEFAULT_WINDOWS["test_start_at"] else "test"


def notice_scope(text, subject):
    clean = html.unescape(re.sub(r"`+|\*+|(?<!\w)_+|_+(?!\w)", "", text))
    clean = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", clean)
    entity = base.entity_pattern(subject)
    # Keep exact names and explicit self-reference; do not treat all libraries
    # mentioned in a repository discussion as the target package.
    own = re.compile(entity + r"\s+(?:(?:is|are|was|has been)(?:\s+(?:now|currently|officially))?\s+)?" + CEASE, re.I)
    stopped = re.compile(r"\b(?:we|i)\s+(?:(?:have|has|am|are)\s+)?(?:stopped|ceased|no longer)\s+(?:actively\s+)?maintain(?:ing)?\s+" + entity, re.I)
    no_updates = re.compile(r"\bno (?:further|more|future) (?:updates|releases|development)\b[^.!?\n]{0,65}\b(?:for|of|to)\s+" + entity, re.I)
    maintained = re.compile(entity + r"\s+(?:is|remains|will (?:still |continue to )?be)\s+(?:(?:still|actively|currently)\s+)?maintained\b", re.I)
    continuing = re.compile(r"\b(?:we|i)\s+(?:still |will |continue to )*maintain\s+" + entity, re.I)
    scheduled = re.compile(r"\b(?:we|i)\s+will\s+(?:stop|no longer|not)\s+maintain(?:ing)?\s+" + entity, re.I)
    deferred, other, ongoing = [], [], []
    lines = re.split(r"\n+|(?<=[.!?])\s+", clean)
    for index, line in enumerate(lines):
        context = line + " " + " ".join(lines[index + 1:index + 3])
        if own.search(line) or stopped.search(line) or no_updates.search(line):
            if HANDOVER.search(context):
                return "handover_or_resumption", context
            if re.search(r"\b(?:not abandoned|not unmaintained|not discontinued)\b", context, re.I):
                return "maintenance_continues", context
            if re.search(r"no longer (?:actively )?maintained by\b", line, re.I):
                return "maintainer_scope_uncertain", line
            # "No further updates will be provided" describes an ended update
            # policy; a separate dated effective-event check is still required.
            if FUTURE.search(line) and not no_updates.search(line):
                return "scheduled_or_transition", line
            return "self_cessation", line
        if maintained.search(line) or continuing.search(line) or re.search(entity + r"\s+is\s+not\s+(?:abandoned|unmaintained|discontinued)\b", line, re.I):
            ongoing.append(("maintenance_continues", line))
            continue
        if scheduled.search(line):
            return "scheduled_or_transition", line
        if re.search(entity + r"[^.!?\n]{0,35}\b(?:archived|moved|renamed|superseded|deprecated)\b", line, re.I):
            deferred.append(("self_archival_or_migration", line))
            continue
        hits = base.notice_hits(line)
        cessation = [h for h in hits if h["kind"] == "cessation" and h["phrase"] not in base.BARE_AMBIGUOUS]
        if cessation:
            (other if OTHER.search(line) else deferred).append(
                ("likely_other_scope" if OTHER.search(line) else "ambiguous_scope", line)
            )
    if deferred:
        return deferred[0]
    if ongoing:
        return ongoing[0]
    if other:
        return other[0]
    return "no_signal", ""


def explicit_effective_date(text):
    match = re.search(r"\b(?:as of|since|effective(?: from| on)?|ceased on|stopped on)\s+(\d{4}-\d{2}-\d{2})\b", text, re.I)
    if not match:
        return None
    try:
        date = datetime.strptime(match[1], "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    return format_utc_timestamp(date)


def evidence(row, catalog, subject, mapping):
    text = row.get("title", "") + "\n" + row.get("excerpt", "")
    scope, excerpt = notice_scope(text, subject)
    if scope == "no_signal":
        return None
    publisher = "source_version" in row
    authoritative = publisher or row.get("event_type") == "ReleaseEvent" or (
        row.get("association") in {"OWNER", "MEMBER", "COLLABORATOR"}
        and not re.search(r"(?:\[bot\]|[-_]bot)$", row.get("actor_login", ""), re.I)
    )
    return {
        "observed_at": row["uploaded_at"] if publisher else base.archive_timestamp(row["event_at"]),
        "scope_signal": scope, "authority_hint": authoritative,
        "effective_at": explicit_effective_date(excerpt), "effective_date_verified": False,
        "source_url": base.source_url(row, mapping), "catalog": str(catalog),
        "record_sha256": drive.digest(drive.canonical_json(row)), "excerpt": " ".join(excerpt.split()[:20]),
    }


def release_index(files, subjects):
    grouped = defaultdict(dict)
    for index, (sha, path) in enumerate(files.items(), 1):
        if drive.file_digest(path) != sha:
            raise ValueError("release response changed after its audit")
        for row in base.rows(path):
            subject = package_id(row["name"])
            if subject not in subjects or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]):
                continue
            at = base.archive_timestamp(row["uploaded_at"])
            # The exact normalized PyPI package and artifact digest identify
            # its release; a changed repository URL does not erase the upload.
            grouped[subject][(at, row["version"])] = {
                "observed_at": at, "version": row["version"], "package_id": subject,
                "source_url": f"https://pypi.org/pypi/{quote(row['name'], safe='')}/{quote(row['version'], safe='')}/json",
                "response_path": str(path), "response_sha256": sha, "artifact_sha256": row["sha256"],
            }
        if index % 100 == 0:
            print(f"Checked {index}/{len(files)} retained release responses", flush=True)
    result = {}
    for subject, values in grouped.items():
        ordered = sorted(values.values(), key=lambda r: r["observed_at"])
        result[subject] = [r["observed_at"] for r in ordered], ordered
    return result


def load_references(directories, input_hashes):
    exact, events = {}, defaultdict(dict)
    pipeline = MaintenancePipeline()
    checked = set()
    for directory in directories:
        directory = directory.resolve()
        summary = base.json_file(directory / "summary.json")
        reviews = directory / "reviews.jsonl"
        manifest_path = directory / "source-manifest.json"
        if drive.file_digest(reviews) != summary["reviews_sha256"] or drive.file_digest(manifest_path) != summary["source_manifest_sha256"]:
            raise ValueError("prepared reference reviews or source manifest changed")
        manifest = base.json_file(manifest_path)
        by_sha = defaultdict(list)
        for path, sha in manifest.items():
            by_sha[sha].append(Path(path))
        label_rows = {}
        for path, sha in summary["artifact_hashes"].items():
            if Path(path).name != "package_labels.parquet":
                continue
            if drive.file_digest(Path(path)) != sha:
                raise ValueError("prepared reference label artifact changed")
            input_hashes[path] = sha
            for row in pl.read_parquet(path).iter_rows(named=True):
                label_rows[(row["package_id"], row["cutoff_at"], row["repo_group_id"])] = row
        for raw in base.rows(reviews):
            review = ReviewedD09Target.model_validate(raw)
            paths = {}
            outcome_ids = set(review.official_search_sources)
            outcome_ids.update(c.source_id for item in review.official_evidence for c in item.citations)
            if review.followup is not None:
                outcome_ids.update(review.followup.source_ids)
            for source in review.sources:
                # Reuse outcome facts only. Mapping archive provenance uses a
                # record hash, not a response-file hash, and the new cutoff's
                # mapping has already been independently checked above.
                if source.source_id not in outcome_ids:
                    continue
                candidates = by_sha.get(source.content_sha256, [])
                path = next((p for p in candidates if p.is_file()), None)
                if path is None:
                    raise ValueError("prepared reference lacks retained source bytes")
                if (str(path), source.content_sha256) not in checked:
                    if drive.file_digest(path) != source.content_sha256:
                        raise ValueError("prepared reference source changed")
                    checked.add((str(path), source.content_sha256))
                input_hashes[str(path)] = source.content_sha256
                paths[source.source_id] = path
            for item in review.official_evidence:
                for citation in item.citations:
                    body = paths[citation.source_id].read_text(encoding="utf-8")
                    if body[citation.start_offset:citation.end_offset] != citation.quote:
                        raise ValueError("prepared reference citation differs from retained source")
            label = pipeline.evaluate_horizon_label(
                package_id=review.snapshot.package_id, repo_id=review.mapping.repo_id,
                cutoff_at=review.snapshot.cutoff_at, observation_end_at=review.reviewed_at,
                official_events=review.official_events, horizon_releases=review.horizon_releases,
                horizon_activities=review.horizon_activities, horizon_coverage_complete=review.followup is not None,
                horizon_coverage_available_at=review.followup.verified_at if review.followup else None,
            )
            key = review.snapshot.package_id, review.snapshot.cutoff_at, review.mapping.repo_group_id
            if key not in label_rows or label.label != label_rows[key]["label"]:
                raise ValueError("recomputed reference label differs from prepared artifact")
            if label.label in (0, 1):
                reference = {"package_id": key[0], "cutoff_at": key[1], "repo_group_id": key[2],
                    "label": label.label, "reviewed_at": review.reviewed_at, "reviews_path": str(reviews),
                    "reviews_sha256": summary["reviews_sha256"], "verifier": review.verifier}
                if key in exact and exact[key]["label"] != reference["label"]:
                    raise ValueError("prepared references disagree")
                exact[key] = reference
            for event in review.official_events:
                event_key = review.snapshot.package_id, review.mapping.repo_group_id
                prior = events[event_key].get(event.ledger_revision)
                if prior and prior.model_dump() != event.model_dump():
                    raise ValueError("conflicting approved ledger revisions")
                events[event_key][event.ledger_revision] = event
        for path in (directory / "summary.json", reviews, manifest_path):
            input_hashes[str(path)] = drive.file_digest(path)
    return exact, {key: list(value.values()) for key, value in events.items()}


def document_evidence(scans, input_hashes):
    result, checked, seen = defaultdict(list), {}, set()
    for directory in scans:
        path = directory / "leads.jsonl"
        input_hashes[str(path.resolve())] = drive.file_digest(path)
        for row in base.rows(path):
            # Pinned documents have immutable bytes. Issue bodies and pages
            # require individual author/edit checks and are already event leads.
            if row.get("source_kind") != "pinned_document":
                continue
            key = row["package_id"], row["repo_group_id"], row["source_sha256"], row["source_timestamp"]
            if key in seen:
                continue
            seen.add(key)
            source = Path(row["source_path"])
            sha = row["source_sha256"]
            if str(source) not in checked:
                if drive.file_digest(source) != sha:
                    raise ValueError("pinned notice document checksum differs")
                checked[str(source)] = sha
            elif checked[str(source)] != sha:
                raise ValueError("notice source revisions disagree")
            input_hashes[str(source)] = sha
            scope, excerpt = notice_scope(source.read_text(encoding="utf-8", errors="replace"), row["package_id"])
            if scope != "no_signal":
                result[key[:2]].append({"observed_at": row["source_timestamp"], "scope_signal": scope,
                    "authority_hint": True, "effective_at": explicit_effective_date(excerpt),
                    "effective_date_verified": False, "source_url": row["source_url"],
                    "response_path": str(source), "response_sha256": sha,
                    "revision": row["revision"], "excerpt": " ".join(excerpt.split()[:20])})
    return result


def propose(mapping, notices, release, observed_at, *, reference=None, official_events=()):
    subject, cutoff, repo = mapping["package_id"], mapping["cutoff_at"], mapping["repo_group_id"]
    horizon = add_calendar_months(cutoff, 12)
    row = {"package_id": subject, "repo_group_id": repo, "repo_url": mapping["repo_url"],
        "cutoff_at": cutoff, "horizon_end_at": horizon, "split": split_at(cutoff),
        "label": None, "suggested_label": None, "policy": POLICY, "approval_status": "unreviewed",
        "strict_training_eligible": False, "confidence_calibrated": False, "coverage_verified": False,
        "evidence_tier": "unknown", "disposition": "undecided", "evidence": [], "flags": []}
    if reference:
        if (reference["package_id"], reference["cutoff_at"], reference["repo_group_id"]) != (subject, cutoff, repo):
            raise ValueError("approved exact outcome belongs to another package-cutoff")
        return {**row, "suggested_label": reference["label"], "suggestion_reason": "approved_exact_outcome_reused",
            "evidence_tier": "approved_reference", "disposition": "suggested", "reference": reference,
            "approval_status": "existing_reference_verified", "coverage_verified": reference["label"] == 0}
    if official_events:
        outcome = MaintenancePipeline().evaluate_horizon_label(
            package_id=subject, repo_id=repo, cutoff_at=cutoff, observation_end_at=observed_at,
            official_events=official_events, horizon_coverage_complete=False,
        )
        if outcome.label == 1 or not outcome.in_risk_set:
            return {**row, "suggested_label": outcome.label, "suggestion_reason": "approved_event_applied_to_cutoff",
                "evidence_tier": "approved_event", "disposition": "suggested" if outcome.in_risk_set else "excluded_known_status",
                "event_effective_at": outcome.event_effective_at, "reference_event": outcome.official_status.model_dump(),
                "flags": ["reused_event_not_a_new_independent_event"]}
    relevant = [n for n in notices if n["observed_at"] <= min(horizon, observed_at)]
    own = [n for n in relevant if n["scope_signal"] == "self_cessation" and n["authority_hint"]]
    active = [n for n in relevant if n["scope_signal"] == "maintenance_continues" and n["authority_hint"] and cutoff < n["observed_at"]]
    unresolved = [n for n in relevant if n["scope_signal"] in {"ambiguous_scope", "maintainer_scope_uncertain", "scheduled_or_transition"}
        or (n["scope_signal"] == "self_cessation" and not n["authority_hint"])]
    before = [n for n in own if (n.get("effective_at") or n["observed_at"]) <= cutoff]
    within = [n for n in own if cutoff < (n.get("effective_at") or n["observed_at"]) <= horizon]
    if before:
        row.update(suggestion_reason="preexisting_status_needs_review", evidence=before[:3])
    elif within:
        notice = min(within, key=lambda n: n.get("effective_at") or n["observed_at"])
        event_at = notice.get("effective_at") or notice["observed_at"]
        if (release and event_at < release["observed_at"] <= horizon) or any(n["observed_at"] > event_at for n in active):
            row.update(suggestion_reason="cessation_maintenance_conflict", evidence=[notice, *([release] if release else []), *active[:1]])
        else:
            row.update(suggested_label=1, suggestion_reason="direct_package_cessation_statement", evidence=[notice],
                evidence_tier="direct_statement", disposition="suggested")
        row["flags"].append("effective_date_and_risk_set_need_review")
    elif unresolved:
        row.update(suggestion_reason="unresolved_scope_authority_or_schedule", evidence=unresolved[:3])
    elif horizon > observed_at:
        row.update(suggestion_reason="horizon_not_finished")
    elif release and cutoff < release["observed_at"] <= horizon:
        row.update(suggested_label=0, suggestion_reason="package_release_anywhere_in_horizon", evidence=[release],
            evidence_tier="package_release", disposition="suggested")
        row["flags"] += ["full_followup_and_official_search_not_verified", "release_repository_url_not_required"]
    elif active:
        row.update(suggested_label=0, suggestion_reason="first_party_package_maintenance_statement", evidence=active[:2],
            evidence_tier="direct_statement", disposition="suggested")
        row["flags"].append("full_followup_and_official_search_not_verified")
    else:
        row.update(suggestion_reason="no_package_maintenance_or_cessation_evidence")
    if any(n["scope_signal"] == "self_archival_or_migration" for n in relevant):
        row["flags"].append("archival_or_migration_context_present")
    return row


def run(args):
    root, output = args.review_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a new output directory; existing reviewer work is preserved")
    now = format_utc_timestamp(datetime.now(UTC))
    collectors = getattr(args, "collector", None)
    if collectors:
        hashes = {}
        mappings, batches = audited_mappings(root, collector_roots(collectors), hashes)
        files = {}
        for batch, expected, _ in batches:
            for path, checksum in expected.items():
                if (path.parts[0].startswith("shard-") and path.parent.name == "sources"
                        and path.name.startswith("distributions") and path.suffix == ".jsonl"):
                    files.setdefault(checksum, batch / path)
    else:
        mappings, files, hashes = base.checked_inputs(root)
    exact, approved_events = load_references(getattr(args, "reference_prepared_dir", []), hashes)
    pinned = document_evidence(getattr(args, "notice_scan", []), hashes)
    releases = release_index(files, {r["package_id"] for r in mappings.values()})
    package_records, repo_records = defaultdict(list), defaultdict(list)
    for name in ("publisher-notices.jsonl", "official-leads.jsonl"):
        catalog = root / name
        hashes[str(catalog)] = drive.file_digest(catalog)
        for wrapped in base.rows(catalog):
            record = wrapped["record"]
            if "package_id" in record:
                package_records[record["package_id"]].append((record, catalog))
            else:
                repo_records["github:repository:" + str(record["repo_id"]).split(":")[-1]].append((record, catalog))
    cache, drafts = {}, []
    for number, ((subject, cutoff), mapping) in enumerate(sorted(mappings.items()), 1):
        repo = mapping["repo_group_id"]
        key = subject, repo, mapping["repo_url"]
        if key not in cache:
            cache[key] = [n for record, catalog in package_records[subject] + repo_records[repo]
                if (n := evidence(record, catalog, subject, mapping))]
            cache[key] += pinned.get((subject, repo), [])
        dates, history = releases.get(subject, ([], []))
        index = bisect.bisect_right(dates, add_calendar_months(cutoff, 12)) - 1
        drafts.append(propose(mapping, cache[key], history[index] if index >= 0 else None, now,
            reference=exact.get((subject, cutoff, repo)), official_events=approved_events.get((subject, repo), ())))
        if number % 5000 == 0:
            print(f"Processed {number}/{len(mappings)} verified cutoffs", flush=True)
    counts = Counter("excluded" if r["disposition"] == "excluded_known_status" else
        "undecided" if r["suggested_label"] is None else str(r["suggested_label"]) for r in drafts)
    old_path = root / "auto-label-drafts-v1/draft-labels.jsonl"
    transitions = Counter()
    if old_path.exists():
        old = {(r["package_id"], r["cutoff_at"]): r for r in base.rows(old_path)}
        for row in drafts:
            prior = old.get((row["package_id"], row["cutoff_at"]))
            if prior:
                before = "undecided" if prior["suggested_label"] is None else str(prior["suggested_label"])
                after = "excluded" if row["disposition"] == "excluded_known_status" else "undecided" if row["suggested_label"] is None else str(row["suggested_label"])
                transitions[f"{before}->{after}"] += 1
        hashes[str(old_path)] = drive.file_digest(old_path)
    summary = {"policy": POLICY, "generated_at": now, "verified_package_cutoffs": len(drafts),
        "unique_packages": len({r["package_id"] for r in drafts}), "unique_repo_groups": len({r["repo_group_id"] for r in drafts}),
        "suggested_labels": dict(counts), "suggestion_reasons": dict(Counter(r["suggestion_reason"] for r in drafts)),
        "evidence_tiers": dict(Counter(r["evidence_tier"] for r in drafts)), "v1_to_v2": dict(transitions),
        "new_outcome_approvals_created": 0, "measured_label_accuracy": None, "training_ready": False,
        "positive_candidate_repo_groups": len({r["repo_group_id"] for r in drafts if r["suggested_label"] == 1}),
        "split_windows": DEFAULT_WINDOWS,
    }
    output.mkdir(parents=True)
    atomic_bytes(output / "draft-labels.jsonl", drive.jsonl(drafts))
    queue = {}
    for row in sorted((r for r in drafts if r["disposition"] == "undecided"), key=lambda r: (r["split"] != "train", r["suggestion_reason"], r["cutoff_at"])):
        queue.setdefault(row["repo_group_id"], row)
    atomic_bytes(output / "remaining-review-queue.jsonl", drive.jsonl(queue.values()))
    atomic_bytes(output / "next-notice-targets.jsonl", drive.jsonl(queue.values()))
    assigned = root / "outcome-review-round-v1/review-cases.jsonl"
    if assigned.exists():
        lookup = {(r["package_id"], r["cutoff_at"]): r for r in drafts}
        atomic_bytes(output / "assigned-review-suggestions.jsonl", drive.jsonl([
            {"review_id": r["review_id"], "assigned_member": r["assigned_member"], **lookup[(r["package_id"], r["cutoff_at"])], "blind_review_first": True}
            for r in base.rows(assigned)]))
        hashes[str(assigned)] = drive.file_digest(assigned)
    hashes[str(root / "summary.json")] = drive.file_digest(root / "summary.json")
    atomic_bytes(output / "input-manifest.json", drive.canonical_json({"sha256_by_path": hashes,
        "release_response_sha256_by_path": {str(path): sha for sha, path in files.items()},
        "implementation_sha256": drive.file_digest(Path(__file__)), "base_implementation_sha256": drive.file_digest(Path(base.__file__))}))
    summary["drafts_sha256"] = drive.file_digest(output / "draft-labels.jsonl")
    atomic_bytes(output / "summary.json", drive.canonical_json(summary))
    report = ["# D09 revised automatic proposals", "", f"Processed {len(drafts):,} verified package-cutoffs.",
        f"Suggested maintained: {counts['0']:,}; suggested cessation: {counts['1']:,}; undecided: {counts['undecided']:,}; excluded known status: {counts['excluded']:,}.", "",
        "A package release anywhere in the 12-month window supports a maintained proposal. It needs the exact PyPI name and an audited artifact digest; a matching repository URL on that release is not required.",
        "The recognizer handles more cessation wording, handovers and continued maintenance, and reads retained pinned documents. Archive/migration wording alone does not prove cessation.",
        "Previously approved exact outcomes are reused separately from automatic guesses. Approved cessation events are applied to other verified cutoffs using the existing maintenance policy; negative follow-up approvals are never blindly propagated to other windows.",
        "Approved-event exclusions are separated from undecided outcomes. Previously assigned reviews and v1 files are unchanged.", "",
        "All proposal-file final labels stay null. Existing verified references remain in their original prepared data. No new formal approvals were created, and automatic-label accuracy remains unmeasured.",
        "New release/text proposals still need checks of full follow-up, official search coverage, effective date and package scope. More suggestions do not establish more reliable training labels.",
        "Remaining undecided cases and repository-disjoint historical evidence targets are in remaining-review-queue.jsonl and next-notice-targets.jsonl.",
        "Split labels now use the actual Model A defaults (validation starts 2022, test starts 2024). No training sample was rebuilt.", ""]
    atomic_bytes(output / "REPORT.md", "\n".join(report).encode())
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--reference-prepared-dir", action="append", type=Path, default=[])
    parser.add_argument("--notice-scan", action="append", type=Path, default=[])
    parser.add_argument("--collector", action="append", default=[],
                        help="Read audited inputs from an alternate PLAN=PATH collector root.")
    args = parser.parse_args()
    print(json.dumps(run(args), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
