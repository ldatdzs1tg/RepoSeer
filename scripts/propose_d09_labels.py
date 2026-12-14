"""Propose evidence-linked D09 labels in bulk without creating outcome approvals."""

import argparse
import bisect
import html
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from scripts import run_d09_drive as drive
from scripts.audit_d09_readiness import split_at
from scripts.collect_d09_batch import archive_timestamp, explicit_sources
from scripts.d09_notice_signals import notice_hits
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id

POLICY = "d09-draft-labels-v1"
STATUS = (
    r"(?:no longer (?:actively |being )?(?:maintained|developed)|"
    r"not (?:actively )?maintained(?: anymore)?|unmaintained|"
    r"abandoned|discontinued|development has (?:ceased|stopped|ended)|"
    r"maintenance has (?:ended|stopped))"
)
THIRD_PARTY = re.compile(
    r"\b(?:dependenc(?:y|ies)|python\s+\d|node(?:js)?\s+\d|plugin|"
    r"original module|upstream|based on|fork of|stale bot)\b", re.I
)
FUTURE = re.compile(r"\b(?:will|plan(?:s|ning)? to|going to|intend to)\b", re.I)
BARE_AMBIGUOUS = {"sunset", "sunsetting", "end of life", "end-of-life"}


def json_file(path):
    return json.loads(Path(path).read_bytes())


def rows(path):
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


@lru_cache(maxsize=16000)
def entity_pattern(subject):
    name = subject.removeprefix("pypi:")
    named = r"[-_. ]+".join(re.escape(p) for p in re.split(r"[-_.]+", name))
    # Explicit self-reference or the exact package name. Repository names can
    # identify a different package in a monorepo, so they are not aliases here.
    return rf"(?:\b(?:this|our)\s+(?:project|package|repo(?:sitory)?|library)\b|(?<![\w-]){named}(?![\w-]))"


def notice_scope(text, subject):
    """Classify search evidence; none of these categories is an approved label."""
    text = html.unescape(re.sub(r"`+|\*+|(?<!\w)_+|_+(?!\w)", "", text))
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    entity = entity_pattern(subject)
    own = re.compile(
        entity + r"\s+(?:(?:is|are|has been)(?:\s+(?:now|currently|officially))?\s+)?" + STATUS,
        re.I,
    )
    future = re.compile(entity + r"[^.!?\n]{0,70}\b(?:will|plan(?:s|ning)? to|going to)\b", re.I)
    ambiguous, other = [], []
    for line in re.split(r"\n+|(?<=[.!?])\s+", text):
        if own.search(line):
            if FUTURE.search(line):
                return "scheduled_or_transition", line
            return "self_cessation", line
        hits = [h for h in notice_hits(line) if h["kind"] == "cessation"]
        if hits and future.search(line):
            return "scheduled_or_transition", line
        hits = [h for h in hits if h["phrase"] not in BARE_AMBIGUOUS]
        if hits:
            (other if THIRD_PARTY.search(line) else ambiguous).append(line)
    if ambiguous:
        return "ambiguous_scope", ambiguous[0]
    if other:
        return "likely_other_scope", other[0]
    return "no_cessation_signal", ""


def source_url(row, mapping=None):
    if "source_version" in row:
        return f"https://pypi.org/pypi/{quote(row['source_name'], safe='')}/{quote(row['source_version'], safe='')}/json"
    root = mapping["repo_url"].rstrip("/")
    if row["event_type"] == "ReleaseEvent":
        return root + "/releases/tag/" + quote(row.get("release_tag_name", ""), safe="")
    result = root + ("/pull/" if row["event_type"] == "PullRequestEvent" else "/issues/") + str(row["number"])
    comment = str(row.get("comment_id") or "0")
    return result + ("#issuecomment-" + comment if comment != "0" else "")


def classify_evidence(row, catalog, subject, mapping):
    text = row.get("title", "") + "\n" + row.get("excerpt", "")
    scope, excerpt = notice_scope(text, subject)
    if scope == "no_cessation_signal":
        return None
    publisher = "source_version" in row
    authoritative_hint = publisher or (
        row.get("association") in {"OWNER", "MEMBER", "COLLABORATOR"}
        and not re.search(r"(?:\[bot\]|[-_]bot)$", row.get("actor_login", ""), re.I)
    ) or row.get("event_type") == "ReleaseEvent"
    return {
        "observed_at": row["uploaded_at"] if publisher else archive_timestamp(row["event_at"]),
        "scope_signal": scope,
        "authority_hint": authoritative_hint,
        "effective_at": None,
        "source_url": source_url(row, mapping),
        "catalog": str(catalog),
        "record_sha256": drive.digest(drive.canonical_json(row)),
        "excerpt": " ".join(excerpt.split()[:20]),
    }


def propose(mapping, notices, release, observed_at):
    cutoff = mapping["cutoff_at"]
    horizon = add_calendar_months(cutoff, 12)
    relevant = [n for n in notices if n["observed_at"] <= min(horizon, observed_at)]
    own = [n for n in relevant if n["scope_signal"] == "self_cessation" and n["authority_hint"]]
    unresolved = [n for n in relevant if n["scope_signal"] != "likely_other_scope" and n not in own]
    before = [n for n in own if n["observed_at"] <= cutoff]
    within = [n for n in own if cutoff < n["observed_at"] <= horizon]
    draft, reason, evidence = None, "insufficient_outcome_evidence", []
    flags = ["unreviewed_automatic_proposal"]
    if before:
        reason, evidence = "preexisting_status_candidate", before[:3]
        flags.append("at_risk_status_needs_verification")
    elif within:
        notice = min(within, key=lambda n: n["observed_at"])
        evidence = [notice]
        if release and notice["observed_at"] < release["observed_at"] <= horizon:
            reason = "release_after_notice_needs_resolution"
            evidence.append(release)
        else:
            draft, reason = 1, "package_self_cessation_notice"
        flags.append("notice_observation_is_not_verified_effective_date")
    elif unresolved:
        reason, evidence = "scope_authority_or_schedule_uncertain", unresolved[:3]
    elif horizon > observed_at:
        reason = "horizon_not_finished"
    elif release and cutoff < release["observed_at"] <= horizon:
        late = format_utc_timestamp(datetime.fromisoformat(horizon.replace("Z", "+00:00")) - timedelta(days=90))
        if release["observed_at"] >= late:
            draft, reason, evidence = 0, "package_release_near_horizon_end", [release]
            flags += ["full_followup_not_verified", "official_search_coverage_not_verified"]
    if any(n["scope_signal"] == "likely_other_scope" for n in relevant):
        flags.append("likely_dependency_or_feature_leads_present")
    return {
        "package_id": mapping["package_id"], "repo_group_id": mapping["repo_group_id"],
        "repo_url": mapping["repo_url"], "cutoff_at": cutoff, "horizon_end_at": horizon,
        "split": split_at(cutoff), "label": None, "suggested_label": draft,
        "suggestion_reason": reason, "approval_status": "unreviewed", "policy": POLICY,
        "confidence_calibrated": False, "strict_training_eligible": False,
        "coverage_verified": False, "flags": flags, "evidence": evidence,
    }


def checked_inputs(review_dir):
    report = json_file(review_dir / "summary.json")
    if report["status"] != "ready_for_review":
        raise ValueError("finish the combined audit before proposing labels")
    expected, mappings, release_files, mapping_sources = {}, {}, {}, {}
    for plan in report["plans"]:
        if not plan.get("audit_dir"):
            continue
        audit = Path(plan["audit_dir"])
        summary = json_file(audit / "summary.json")
        manifest = json_file(audit / "input-manifest.json")["sha256_by_path"]
        for path, sha in manifest.items():
            key = str(Path(path).resolve())
            if key in expected and expected[key] != sha:
                raise ValueError("audit manifests disagree about a source")
            expected[key] = sha
        for name in summary["audited_batches"]:
            batch = Path(summary["run_dir"]) / "batches" / name
            receipt = json_file(batch / "verification/summary.json")
            path = batch / "verification" / receipt["path"]
            if drive.file_digest(path) != expected.get(str(path.resolve())):
                raise ValueError("mapping source changed after the audit")
            mapping_sources[str(path)] = drive.file_digest(path)
            for row in rows(path):
                if row["status"] != "mapping_sources_matched":
                    continue
                key = row["package_id"], row["cutoff_at"]
                if key in mappings and mappings[key]["repo_group_id"] != row["repo_group_id"]:
                    raise ValueError("conflicting verified repository identities")
                mappings[key] = row
            for meta in batch.glob("shard-*/sources/distributions*.json"):
                receipt = json_file(meta)
                source = meta.parent.parent / receipt["path"]
                if expected.get(str(source.resolve())) != receipt["content_sha256"]:
                    raise ValueError("release response is absent from the audit manifest")
                release_files.setdefault(receipt["content_sha256"], source)
    return mappings, release_files, mapping_sources


def release_index(files, subjects):
    releases = defaultdict(dict)
    for index, (sha, path) in enumerate(files.items(), 1):
        if drive.file_digest(path) != sha:
            raise ValueError("release response changed after the audit")
        for row in rows(path):
            subject = package_id(row["name"])
            if subject not in subjects:
                continue
            repos = explicit_sources(row)
            if len(repos) != 1:
                continue
            repo_url = next(iter(repos))
            at = archive_timestamp(row["uploaded_at"])
            releases[(subject, repo_url.casefold())][(at, row["version"])] = {
                "observed_at": at, "version": row["version"],
                "source_url": f"https://pypi.org/pypi/{quote(row['name'], safe='')}/{quote(row['version'], safe='')}/json",
                "response_path": str(path), "response_sha256": sha,
                "artifact_sha256": row["sha256"],
            }
        if index % 100 == 0:
            print(f"Checked {index}/{len(files)} retained release responses", flush=True)
    result = {}
    for key, values in releases.items():
        ordered = sorted(values.values(), key=lambda r: r["observed_at"])
        result[key] = [r["observed_at"] for r in ordered], ordered
    return result


def run(args):
    root, output = args.review_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a new output directory; existing reviewer work is preserved")
    observed_at = format_utc_timestamp(datetime.now(UTC))
    mappings, files, input_hashes = checked_inputs(root)
    print(f"Proposing outcomes for {len(mappings)} verified package-cutoffs", flush=True)
    by_package, by_repo = defaultdict(list), defaultdict(list)
    catalogs = [root / "publisher-notices.jsonl", root / "official-leads.jsonl"]
    for catalog in catalogs:
        input_hashes[str(catalog)] = drive.file_digest(catalog)
        for wrapped in rows(catalog):
            row = wrapped["record"]
            if not any(h["kind"] == "cessation" for h in notice_hits(row.get("title", "") + "\n" + row.get("excerpt", ""))):
                continue
            if "package_id" in row:
                by_package[row["package_id"]].append((row, catalog))
            else:
                repo = "github:repository:" + str(row["repo_id"]).split(":")[-1]
                by_repo[repo].append((row, catalog))
    releases = release_index(files, {r["package_id"] for r in mappings.values()})
    notice_cache, drafts = {}, []
    for key, mapping in sorted(mappings.items()):
        subject, cutoff = key
        cache_key = subject, mapping["repo_group_id"], mapping["repo_url"]
        if cache_key not in notice_cache:
            notice_cache[cache_key] = [n for row, catalog in by_package[subject] + by_repo[mapping["repo_group_id"]]
                if (n := classify_evidence(row, catalog, subject, mapping))]
        dates, history = releases.get((subject, mapping["repo_url"].casefold()), ([], []))
        index = bisect.bisect_right(dates, add_calendar_months(cutoff, 12)) - 1
        release = history[index] if index >= 0 else None
        drafts.append(propose(mapping, notice_cache[cache_key], release, observed_at))
    counts = Counter("abstain" if r["suggested_label"] is None else str(r["suggested_label"]) for r in drafts)
    summary = {
        "policy": POLICY, "generated_at": observed_at, "source_review": str(root),
        "verified_package_cutoffs": len(drafts), "unique_packages": len({r["package_id"] for r in drafts}),
        "unique_repo_groups": len({r["repo_group_id"] for r in drafts}),
        "suggested_labels": dict(counts), "approved_labels": 0,
        "suggestion_reasons": dict(Counter(r["suggestion_reason"] for r in drafts)),
        "measured_label_accuracy": None, "training_ready": False,
    }
    output.mkdir(parents=True)
    atomic_bytes(output / "draft-labels.jsonl", drive.jsonl(drafts))
    # One representative per repository makes triage manageable. Train cases
    # come first so rule development does not use final-test outcomes.
    queue = {}
    priority = {"package_self_cessation_notice": 0, "release_after_notice_needs_resolution": 1,
        "preexisting_status_candidate": 2, "scope_authority_or_schedule_uncertain": 3,
        "package_release_near_horizon_end": 4, "insufficient_outcome_evidence": 5}
    ordered = sorted(drafts, key=lambda r: (r["split"] != "train", priority.get(r["suggestion_reason"], 6), r["cutoff_at"]))
    for row in ordered:
        queue.setdefault(row["repo_group_id"], row)
    atomic_bytes(output / "repository-review-queue.jsonl", drive.jsonl(queue.values()))
    assigned = root / "outcome-review-round-v1/review-cases.jsonl"
    if assigned.exists():
        lookup = {(r["package_id"], r["cutoff_at"]): r for r in drafts}
        sidecar = [{"review_id": r["review_id"], "assigned_member": r["assigned_member"], **lookup[(r["package_id"], r["cutoff_at"])],
            "blind_review_first": True} for r in rows(assigned)]
        atomic_bytes(output / "assigned-review-suggestions.jsonl", drive.jsonl(sidecar))
        input_hashes[str(assigned)] = drive.file_digest(assigned)
    input_hashes[str(root / "summary.json")] = drive.file_digest(root / "summary.json")
    summary["drafts_sha256"] = drive.file_digest(output / "draft-labels.jsonl")
    atomic_bytes(output / "summary.json", drive.canonical_json(summary))
    atomic_bytes(output / "input-manifest.json", drive.canonical_json({
        "sha256_by_path": input_hashes,
        "release_response_sha256_by_path": {str(path): sha for sha, path in files.items()},
        "implementation_sha256": drive.file_digest(Path(__file__)),
    }))
    report = ["# D09 automatic label proposals", "", f"Verified package-cutoffs processed: **{len(drafts):,}**.",
        f"Suggested 1: **{counts['1']:,}**; suggested 0: **{counts['0']:,}**; abstained: **{counts['abstain']:,}**.",
        "", "These are unvalidated weak labels. Every final label remains null; zero outcome approvals were created.",
        "Accuracy and automation coverage after verification have not been measured.", "",
        "A self-cessation notice suggests 1 but its effective date, package scope, source revision, and at-risk status need verification.",
        "A late package release suggests 0 but does not certify the full follow-up window or complete official-status discovery.",
        "Dependency and feature references are filtered as likely other-scope leads, not as evidence of label 0.", "",
        "Review a small sample independently before reading the suggestions. Use train cases to improve the rules.",
        "Add random cases to the existing case-selected 100 before estimating accuracy or coverage. Measure errors separately by proposed class, source type, and time period.",
        "Keep manually verified validation/test labels; do not evaluate on the automatic labeler's own outputs.",
        "After independent audit, version a separate silver training policy and teach the trainer to accept those records explicitly. The current strict trainer still requires formal approvals.", "",
        "Files: draft-labels.jsonl (all verified cutoffs), repository-review-queue.jsonl (one case per repository),",
        "assigned-review-suggestions.jsonl (comparison sidecar for existing assignments, when present), summary.json, input-manifest.json.",
        "The prior member decision files were not changed. Multiple cutoffs in this output are correlated and are not independent training examples.", ""]
    atomic_bytes(output / "REPORT.md", "\n".join(report).encode())
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
