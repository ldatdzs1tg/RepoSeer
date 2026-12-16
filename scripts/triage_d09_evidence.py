"""Scan all D09 outcome leads and assemble deduplicated, grounded review packets.

Queue ranking is a retrieval heuristic, not a probability or an outcome
approval. An observed notice is not necessarily its effective cessation date.
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from scripts import propose_d09_labels as base
from scripts import run_d09_drive as drive
from scripts.collect_d09_pilot import provider_time
from scripts.expand_release_publisher_verification import available_projects
from scripts.prepare_d09_activity_signals import audited_mappings, read_checked
from scripts.prepare_release_inactivity_broad import collector_roots, json_lines, load_json
from scripts.propose_d09_labels_v2 import explicit_effective_date, notice_scope
from scripts.train_model_a import DEFAULT_WINDOWS
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, package_id, repo_id

SCHEMA = "d09-grounded-cessation-review-packets-v1"
STRONG = re.compile(
    r"\bunmaintained\b|\bnot (?:actively )?maintained\b|\bno longer (?:\w+ )?maintain"
    r"|\b(?:stop(?:ped)?|ceas(?:e|ed)|end(?:ed|ing)) (?:actively )?maintain"
    r"|\bno (?:further|future|more) (?:releases|updates|support|maintenance)"
    r"|\b(?:will not|won't|cannot|can't) (?:\w+ )?maintain"
    r"|\bend[- ]of[- ]life\b|\bdiscontinued\b|\babandon(?:ed|ing|ment)?\b"
    r"|\barchived\b|\bsunset\b|\bmaintenance mode\b", re.I)
SELF = re.compile(r"\b(?:this|our|the) (?:project|package|repository|repo|library|module|plugin|software)\b"
                  r"|\b(?:i|we) (?:will|can|cannot|won't|have|has|am|are|no longer)\b", re.I)
WEAK = re.compile(r"\b(?:deprecat\w*|archiv\w*|support|maintain\w*|migrat\w*)\b", re.I)
BOT = re.compile(r"(?:\[bot\]|[-_]bot)$", re.I)
MAX_TEXT_CHARS = 18000


def fingerprint(value):
    return hashlib.sha256(drive.canonical_json(value)).hexdigest()


def eligible_windows(cutoffs, observed):
    result = []
    for cutoff in cutoffs:
        horizon = add_calendar_months(cutoff, 12)
        if not cutoff < observed <= horizon:
            continue
        if cutoff < DEFAULT_WINDOWS["validation_start_at"]:
            split, bound = "train", DEFAULT_WINDOWS["validation_start_at"]
        elif cutoff < DEFAULT_WINDOWS["test_start_at"]:
            split, bound = "validation", DEFAULT_WINDOWS["test_start_at"]
        elif cutoff < DEFAULT_WINDOWS["test_end_at"]:
            split, bound = "test", None
        else:
            continue
        if bound is None or horizon < bound:
            result.append({"cutoff_at": cutoff, "horizon_end_at": horizon, "split": split})
    return result


@lru_cache(maxsize=20000)
def exact_name_pattern(subject):
    parts = re.split(r"[-_.]+", subject.removeprefix("pypi:"))
    return re.compile(r"(?<![\w-])" + r"[-_. ]+".join(map(re.escape, parts)) + r"(?![\w-])", re.I)


def rank_evidence(record, subject, mapping, cutoffs, catalog):
    text = record.get("title", "") + "\n" + record.get("excerpt", "")
    strong = bool(STRONG.search(text))
    self_hint = bool(SELF.search(text))
    # Bare deprecation/archival keywords dominate the input. They are not a
    # reason to run expensive scope analysis for every unrelated package.
    if not strong and (not WEAK.search(text) or (not self_hint and not exact_name_pattern(subject).search(text))):
        return None
    scope, excerpt = notice_scope(text, subject)
    publisher = "source_version" in record
    authority = publisher or (record.get("association") in {"OWNER", "MEMBER", "COLLABORATOR"}
                               and not BOT.search(record.get("actor_login", ""))) or record.get("event_type") == "ReleaseEvent"
    if scope == "no_signal" and not (strong and (authority or self_hint)):
        return None
    if scope == "likely_other_scope" and not (strong and authority):
        return None
    observed = record["uploaded_at"] if publisher else base.archive_timestamp(record["event_at"])
    windows = eligible_windows(cutoffs, observed)
    date_hint = explicit_effective_date(text)
    score = {"self_cessation": 8, "scheduled_or_transition": 5, "self_archival_or_migration": 4,
             "ambiguous_scope": 2, "maintenance_continues": 1, "handover_or_resumption": 2,
             "maintainer_scope_uncertain": 3, "likely_other_scope": 0}.get(scope, 0)
    score += 3 * authority + 2 * strong + 2 * self_hint + 3 * bool(date_hint) + 3 * bool(windows)
    if not publisher and mapping is None:
        return None
    return {
        "evidence_id": fingerprint(record), "catalog": catalog, "package_id": subject,
        "repository": mapping["repo_group_id"] if mapping else None,
        "source_url": base.source_url(record, mapping), "source_kind": "publisher_mirror_excerpt" if publisher else "github_mirror_excerpt",
        "observed_at": observed, "effective_date_hint": date_hint, "effective_date_verified": False,
        "authority_hint": bool(authority), "scope_hint": scope, "priority": int(score),
        "candidate_windows": windows, "text": text[:MAX_TEXT_CHARS], "full_source_verified": False,
        "record": {k: record.get(k) for k in ("repo_id", "event_at", "event_type", "number", "comment_id",
                    "release_tag_name", "actor_login", "association", "source_version", "source_name", "artifact_sha256",
                    "title", "excerpt") if k in record},
        "repeat_count": 1, "strict_training_eligible": False,
    }


def catalog_candidates(review, mappings, hashes):
    root = review / "cessation-proposals-v2"
    manifest = load_json(root / "input-manifest.json", hashes)["sha256_by_path"]
    summary = json.loads(read_checked(review / "summary.json", manifest[str((review / "summary.json").resolve())], hashes))
    by_repo, by_package, dates = defaultdict(dict), defaultdict(dict), defaultdict(set)
    for (subject, cutoff), record in mappings.items():
        by_repo[record["repo_group_id"]][subject] = record
        by_package[subject][record["repo_group_id"]] = record
        dates[(subject, record["repo_group_id"])].add(cutoff)
    candidates, counts = {}, Counter()
    for filename in ("official-leads.jsonl", "publisher-notices.jsonl"):
        path = review / filename
        body = read_checked(path, manifest[str(path.resolve())], hashes)
        for wrapped in json_lines(body):
            record = wrapped["record"]
            counts[filename] += 1
            shared_scope = False
            if filename == "publisher-notices.jsonl":
                subject = record["package_id"]
                subjects = [(subject, m) for m in by_package.get(subject, {}).values()] or [(subject, None)]
            else:
                subjects = list(by_repo.get(repo_id(str(record["repo_id"])), {}).items())
                if len(subjects) > 1:
                    text = record.get("title", "") + "\n" + record.get("excerpt", "")
                    named = [(p, m) for p, m in subjects if exact_name_pattern(p).search(text)]
                    if named:
                        subjects = named
                    elif STRONG.search(text) and SELF.search(text):
                        # One unresolved repo-level lead, not N package
                        # assertions for a shared repository or monorepo.
                        counts["shared_repository_scope_requires_review"] += 1
                        shared_scope = True
                        subjects = sorted(subjects)[:1]
                    else:
                        counts["shared_repository_no_package_scope"] += 1
                        subjects = []
            if not subjects:
                counts["no_verified_target_package"] += 1
            for subject, mapping in subjects:
                cuts = dates.get((subject, mapping["repo_group_id"]), ()) if mapping else ()
                evidence = rank_evidence(record, subject, mapping, sorted(cuts), filename)
                if evidence is None:
                    counts["weak_or_other_scope_filtered"] += 1
                    continue
                if shared_scope:
                    evidence["shared_repository_scope_uncertain"] = True
                    evidence["scope_hint"] = "shared_repository_scope_requires_review"
                    evidence["priority"] -= 4
                counts["candidate_evidence_before_dedup"] += 1
                normalized = " ".join(evidence["text"].casefold().split())
                key = subject, evidence["repository"], fingerprint(normalized)
                old = candidates.get(key)
                if old:
                    evidence["repeat_count"] = old["repeat_count"] + 1
                    if (old["observed_at"], old["evidence_id"]) <= (evidence["observed_at"], evidence["evidence_id"]):
                        old["repeat_count"] += 1
                        continue
                candidates[key] = evidence
            if counts[filename] % 10000 == 0:
                print(f"Scanned {counts[filename]} {filename}; retained {len(candidates)} distinct leads", flush=True)
    if counts["official-leads.jsonl"] != summary["totals"]["official_leads"] or counts["publisher-notices.jsonl"] != summary["totals"]["publisher_notices"]:
        raise ValueError("catalog population differs from frozen report")
    return list(candidates.values()), counts


def attach_full(source, text, kind, timestamp, digest, path, **fields):
    """Retain a bounded excerpt of the actual checked source, with its source offset."""
    if len(text) > MAX_TEXT_CHARS:
        hit = STRONG.search(text)
        start = max(0, (hit.start() if hit else 0) - 3000)
    else:
        start = 0
    source.update(text=text[start:start + MAX_TEXT_CHARS], source_text_offset=start,
                  source_text_truncated=start > 0 or start + MAX_TEXT_CHARS < len(text),
                  source_kind=kind, full_source_verified=True, source_observed_at=timestamp,
                  response_sha256=digest, response_path=str(path.resolve()), **fields)


def recover_publisher(targets, batches, hashes):
    wanted = defaultdict(list)
    for e in targets:
        if e["catalog"] == "publisher-notices.jsonl":
            wanted[(e["package_id"], e["record"]["source_version"])].append(e)
    wanted_subjects = {p for p, _ in wanted}
    checked = set()
    for root, expected, rows in batches:
        for row in rows:
            source = row.get("pypi_source")
            if not source or row["package_id"] not in wanted_subjects:
                continue
            parts = urlsplit(source["url"]).path.strip("/").split("/")
            if len(parts) != 4 or urlsplit(source["url"]).netloc != "pypi.org" or urlsplit(source["url"]).scheme != "https":
                continue
            key = row["package_id"], unquote(parts[2])
            if key not in wanted:
                continue
            relative = Path("verification") / source["path"]
            digest = source["content_sha256"]
            if expected.get(relative) != digest or digest in checked:
                continue
            checked.add(digest)
            data = json.loads(read_checked(root / relative, digest, hashes))
            if package_id(data["info"]["name"]) != key[0] or data["info"]["version"] != key[1]:
                continue
            files = {f["digests"]["sha256"] for f in data["urls"]}
            full = data["info"].get("description") or ""
            for e in wanted[key]:
                if not full or e["record"].get("artifact_sha256") not in files or e["full_source_verified"]:
                    continue
                excerpt = " ".join((e["record"].get("excerpt") or "").split())
                if excerpt and excerpt not in " ".join(full.split()):
                    continue
                attach_full(e, full, "checked_pypi_version_description", e["observed_at"], digest, root / relative,
                            official_version=key[1], publisher_artifact_sha256=e["record"]["artifact_sha256"])


def recover_project_descriptions(targets, roots, hashes):
    wanted = defaultdict(list)
    for e in targets:
        if e["catalog"] == "publisher-notices.jsonl" and not e["full_source_verified"]:
            wanted[e["package_id"]].append(e)
    available, _ = available_projects(set(wanted), roots, hashes)
    for subject, (_, path, digest) in available.items():
        data = json.loads(read_checked(Path(path), digest, hashes))
        if package_id(data["info"]["name"]) != subject:
            continue
        version = data["info"]["version"]
        full = data["info"].get("description") or ""
        files = {f["digests"]["sha256"] for f in data["releases"].get(version, [])}
        for e in wanted[subject]:
            excerpt = " ".join((e["record"].get("excerpt") or "").split())
            if (e["record"]["source_version"] == version and e["record"]["artifact_sha256"] in files
                    and full and excerpt and excerpt in " ".join(full.split())):
                attach_full(e, full, "checked_pypi_project_description_of_exact_version", e["observed_at"],
                            digest, Path(path), official_version=version,
                            publisher_artifact_sha256=e["record"]["artifact_sha256"])


def archive_hour(at):
    return at[:10] + "-" + str(int(at[11:13])) + ".json.gz"


def event_text(item, record):
    payload = item.get("payload") or {}
    kind = item["type"]
    if kind == "ReleaseEvent":
        obj = payload.get("release") or {}
        if obj.get("tag_name") != record.get("release_tag_name"):
            return None
        title = obj.get("name") or ""
    elif kind == "IssueCommentEvent":
        obj = payload.get("comment") or {}
        if str(obj.get("id")) != str(record.get("comment_id")) or str((payload.get("issue") or {}).get("number")) != str(record["number"]):
            return None
        title = (payload.get("issue") or {}).get("title") or ""
    else:
        obj = payload.get("pull_request" if kind == "PullRequestEvent" else "issue") or {}
        if str(obj.get("number", payload.get("number"))) != str(record["number"]):
            return None
        title = obj.get("title") or ""
    text = title + "\n" + (obj.get("body") or "")
    # Match the actual event version, not a later edit of the same issue.
    excerpt = (record.get("excerpt") or "").replace("\r\n", "\n")
    if excerpt and excerpt not in text.replace("\r\n", "\n"):
        return None
    return text, obj.get("author_association")


def recover_archive(targets, batches, hashes):
    wanted = defaultdict(list)
    for e in targets:
        if e["catalog"] == "official-leads.jsonl":
            wanted[archive_hour(e["observed_at"])].append(e)
    checked = set()
    for root, expected, rows in batches:
        for row in rows:
            source = row.get("archive_source")
            if not source:
                continue
            hour = source["revision"]["name"]
            if hour not in wanted:
                continue
            relative = Path("verification") / source["path"]
            digest = source["content_sha256"]
            if expected.get(relative) != digest or digest in checked:
                continue
            checked.add(digest)
            for item in json_lines(read_checked(root / relative, digest, hashes)):
                at = rounded_up_time(provider_time(item["created_at"]))
                for e in wanted[hour]:
                    record = e["record"]
                    if e["full_source_verified"] or (str(item["repo"]["id"]), item["type"], at) != (
                        str(record["repo_id"]), record["event_type"], e["observed_at"]):
                        continue
                    if (item.get("actor") or {}).get("login", "").casefold() != str(record.get("actor_login", "")).casefold():
                        continue
                    extracted = event_text(item, record)
                    if extracted:
                        text, association = extracted
                        attach_full(e, text, "checked_original_github_event", at, digest, root / relative,
                                    archive_event_id=str(item["id"]), archive_record_sha256=fingerprint(item),
                                    archive_published_at=source["revision"]["timeCreated"], original_author_association=association)


def pinned_evidence(scans, selected, hashes):
    extras = defaultdict(list)
    seen = set()
    for folder in scans:
        path = folder / "leads.jsonl"
        if not path.is_file():
            continue
        hashes[str(path.resolve())] = drive.file_digest(path)
        for row in json_lines(path.read_bytes()):
            key = row["package_id"], row["repo_group_id"]
            if key not in selected or row.get("source_kind") != "pinned_document":
                continue
            digest = row["source_sha256"]
            if (key, digest) in seen:
                continue
            seen.add((key, digest))
            source = Path(row["source_path"])
            try:
                body = read_checked(source, digest, hashes)
            except OSError:
                continue
            text = body.decode("utf-8", errors="replace")
            scope, _ = notice_scope(text, key[0])
            if scope not in ("self_cessation", "scheduled_or_transition", "self_archival_or_migration", "handover_or_resumption"):
                continue
            e = {"evidence_id": fingerprint([key, digest]), "catalog": "pinned_notice_scan", "package_id": key[0],
                 "repository": key[1], "source_url": row["source_url"], "scope_hint": scope, "authority_hint": True,
                 "observed_at": row["source_timestamp"], "effective_date_hint": explicit_effective_date(text),
                 "effective_date_verified": False, "strict_training_eligible": False}
            attach_full(e, text, "checked_pinned_document", row["source_timestamp"], digest, source, revision=row["revision"])
            extras[key].append(e)
    return extras


def run(args):
    output = args.output_dir.resolve()
    if output.exists() or args.packet_limit < 1:
        raise ValueError("choose a fresh output directory and positive packet limit")
    hashes = {}
    review = args.review_dir.resolve()
    mappings, batches = audited_mappings(review, collector_roots(args.collector), hashes)
    candidates, counts = catalog_candidates(review, mappings, hashes)
    print(f"Scanned {counts['official-leads.jsonl']} GitHub leads and {counts['publisher-notices.jsonl']} publisher notices", flush=True)
    known = set()
    if args.reference_dir:
        reference = args.reference_dir.resolve()
        meta = load_json(reference / "summary.json", hashes)
        for row in json_lines(read_checked(reference / "reviews.jsonl", meta["reviews_sha256"], hashes)):
            known.add(row["snapshot"]["package_id"])
    groups = defaultdict(list)
    for e in candidates:
        groups[(e["package_id"], e["repository"])].append(e)
    for group in groups.values():
        group.sort(key=lambda e: (-e["priority"], e["observed_at"], e["evidence_id"]))
    ordered = sorted(groups, key=lambda k: (k[0] in known, -groups[k][0]["priority"], k[0], k[1] or ""))
    selected = ordered[:args.packet_limit]
    selected.extend(k for k in ordered if k[0] in known and k not in selected and
                    sum(x[0] in known for x in selected) < args.reference_packet_limit)
    top = [e for key in selected for e in groups[key][:4]]
    print(f"{len(groups)} target identities after evidence dedup; recovering sources for {len(top)} review candidates", flush=True)
    recover_publisher(top, batches, hashes)
    recover_project_descriptions(top, [p.resolve() for p in args.project_cache_root], hashes)
    recover_archive(top, batches, hashes)
    pinned = pinned_evidence(args.notice_scan, set(selected), hashes)
    packets = []
    for key in selected:
        evidence = groups[key][:4] + sorted(pinned[key], key=lambda e: e["observed_at"])[:3]
        windows = {(w["cutoff_at"], w["split"]): w for e in groups[key][:4] for w in e["candidate_windows"]}
        packets.append({"packet_id": fingerprint([key, [e["evidence_id"] for e in evidence]]), "schema": SCHEMA,
                        "package_id": key[0], "repo_group_id": key[1], "priority": groups[key][0]["priority"],
                        "previous_review_exists": key[0] in known, "candidate_windows": list(windows.values()),
                        "evidence": [{k: v for k, v in e.items() if k != "record"} for e in evidence],
                        "label": None, "strict_training_eligible": False,
                        "review_status": "requires_independent_outcome_review"})
    output.mkdir(parents=True)
    atomic_bytes(output / "review-packets.jsonl", drive.jsonl(packets))
    atomic_bytes(output / "deduplicated-evidence.jsonl", drive.jsonl(candidates))
    # Preserve the existing conservative negative lead queue; do not promote it.
    draft_dir = review / "cessation-proposals-v2"
    draft_summary = load_json(draft_dir / "summary.json", hashes)
    body = read_checked(draft_dir / "draft-labels.jsonl", draft_summary["drafts_sha256"], hashes)
    negative = [r for r in json_lines(body) if r["suggestion_reason"] == "package_release_anywhere_in_horizon"]
    for row in negative:
        row["review_status"] = "continued_maintenance_followup_required"
    atomic_bytes(output / "negative-review-candidates.jsonl", drive.jsonl(negative))
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result = {"schema": SCHEMA, "catalog_counts": dict(counts), "deduplicated_evidence": len(candidates),
              "candidate_target_groups": len(groups), "packets": len(packets),
              "packets_with_checked_full_source": sum(any(e["full_source_verified"] for e in p["evidence"]) for p in packets),
              "full_source_items": sum(e["full_source_verified"] for p in packets for e in p["evidence"]),
              "packet_scope_hints": dict(Counter(e["scope_hint"] for p in packets for e in p["evidence"])),
              "negative_followup_candidates": len(negative), "new_outcome_approvals": 0, "strict_training_eligible": False,
              "artifact_sha256": {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()}}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--collector", action="append", required=True)
    parser.add_argument("--reference-dir", type=Path)
    parser.add_argument("--notice-scan", type=Path, action="append", default=[])
    parser.add_argument("--project-cache-root", type=Path, action="append", default=[])
    parser.add_argument("--packet-limit", type=int, default=500)
    parser.add_argument("--reference-packet-limit", type=int, default=20)
    parser.add_argument("--output-dir", type=Path, required=True)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
