"""Shadow-check dated terminal PyPI releases in bulk using retained evidence."""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

import polars as pl
from scripts.build_d09_weak_outcomes import BLOCKING_REASONS, protected_identities
from scripts.expand_release_publisher_verification import cached_histories, official_project_url
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import (
    evidence_at,
    json_lines,
    load_json,
    publisher_index,
)
from scripts.run_d09_drive import file_digest, jsonl
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import checked_timestamp, package_id
from reposeer.modeling import release_inactivity_broad as broad

POLICY = "d09-terminal-publisher-shadow-v2"
INACTIVE = "Development Status :: 7 - Inactive"
NOTICE = re.compile(
    r"no longer (?:(?:being|actively) )?(?:maintain|support)|discontinue support|unmaintained|"
    r"formally deprecat|maintenance (?:has ended|ceased)|final version|"
    r"stopped maintaining|no further (?:updates|releases)",
    re.I,
)
SECTION = re.compile(
    r"(?m)^\s*(?P<version>\d[\w.+!-]*)\s*\((?P<date>\d{4}[.-]\d{2}[.-]\d{2})\)\s*$"
)
RETIREMENT_HEADING = re.compile(
    r"(?im)^[ \t]*(?:unmaintained|maintenance ended)[ \t]*\((?P<date>\d{4}-\d{2}-\d{2})\)[ \t]*$"
    r"\n(?:[=-]+\n)?\s*(?P<statement>(?:I|we) stopped maintaining this (?:package|project|library)\b[^\n]*)"
)
FORMAL = re.compile(r"formally deprecate and archive (?:this|the) (?:project|package)[;.!]", re.I)
RETIRED = re.compile(
    r"this (?:standalone app|package|project|library) is "
    r"(?:not maintained|unmaintained|no longer maintained)\s*[.!]",
    re.I,
)
TODAY = re.compile(r"effective today|(?:do not|don't) expect any changes since today", re.I)
NO_FURTHER_UPDATES = re.compile(
    r"no further updates will be provided for this (?:package|project|library)\s*[.!]"
    r"|we will (?:not|no longer) (?:publish|release) (?:any )?"
    r"(?:new versions|updates) (?:of|for) this (?:package|project|library)\s*[.!]",
    re.I,
)
REGISTRY_FINAL = re.compile(
    r"this (?:project|package) is archived on pypi(?:\.org)?(?: too)? and will not receive any further updates?\s*\.\s*"
    r"the final version is [`']?(?P<version>[\w.+!-]+)[`']?\s*\.(?=\s|$)",
    re.I,
)


def cite(match, offset=0):
    return {
        "quote": match[0],
        "start_offset": offset + match.start(),
        "end_offset": offset + match.end(),
    }


def classify_notice(description, subject, version, day, classifiers):
    """Narrow positive templates. Anything else stays a discovery lead."""
    if not NOTICE.search(description):
        return None, []
    if INACTIVE in classifiers:
        if (retired := RETIREMENT_HEADING.search(description)) and retired["date"] == day:
            return "dated_publisher_retirement", [cite(retired)]
        sections = list(SECTION.finditer(description))
        for index, heading in enumerate(sections):
            if (heading["version"], heading["date"].replace(".", "-")) != (version, day):
                continue
            stop = sections[index + 1].start() if index + 1 < len(sections) else len(description)
            block = description[heading.end() : min(stop, heading.end() + 900)]
            formal, retired = FORMAL.search(block), RETIRED.search(block)
            if formal and retired and formal.start() < retired.start():
                return "dated_formal_changelog", [
                    cite(heading),
                    cite(formal, heading.end()),
                    cite(retired, heading.end()),
                ]
        name = re.escape(subject.removeprefix("pypi:")).replace(r"\-", "[-_.]")
        immediate = re.compile(
            rf"(?im)^\s*(?:the )?(?:authors|maintainers) of "
            rf"(?:[a-z0-9._-]+ and )?{name}(?: and [a-z0-9._-]+)? "
            rf"decided to discontinue support of\s+(?:this package|these libraries)\b"
        )
        if start := immediate.search(description):
            paragraph = re.split(
                r"\n[ \t]*\n", description[start.end() : start.end() + 480], maxsplit=1
            )[0]
            if today := TODAY.search(paragraph):
                return "immediate_publisher_support_end", [cite(start), cite(today, start.end())]
        closure = re.compile(
            rf"(?im)^[ \t>*#]*(?:this (?:project|package|library)|{name}) is "
            rf"(?:deprecated and )?(?:no longer (?:actively )?maintained|unmaintained)\s*[.!]"
        )
        if start := closure.search(description[:2500]):
            end = NO_FURTHER_UPDATES.search(description, start.end(), start.end() + 300)
            prefix = description[: start.start()]
            if end and prefix.count("```") % 2 == 0 and prefix.count("~~~") % 2 == 0:
                return "explicit_terminal_release_notice", [cite(start), cite(end)]
    if (final := REGISTRY_FINAL.search(description)) and final["version"] == version:
        return "registry_final_version", [cite(final)]
    return "ambiguous_terminal_language", []


def manifest_for(root, key, hashes):
    summary = load_json(root / "summary.json", hashes)
    path = root / "source-manifest.json"
    return summary, json.loads(read_checked(path, summary[key][path.name], hashes))


def project_sources(manifest, hashes):
    sources = defaultdict(set)
    missing = Counter()
    for filename, digest in manifest.items():
        path = Path(filename)
        if path.name == "release-inactivity-labels.jsonl":
            for row in json_lines(read_checked(path, digest, hashes)):
                source = row.get("publisher_source_path")
                checksum = row.get("publisher_sha256")
                retrieved = row.get("publisher_retrieved_at")
                if source and checksum and retrieved and manifest.get(source) == checksum:
                    subject = broad.checked_subject(row["package_id"])
                    url = f"https://pypi.org/pypi/{subject[5:]}/json"
                    sources[subject].add((checked_timestamp(retrieved), source, checksum, url))
        elif path.name == "receipt.json" and path.parent.parent.name == "projects":
            try:
                receipt = json.loads(read_checked(path, digest, hashes))
                if receipt.get("status") == "not_found":
                    continue
                url = receipt["url"]
                subject = package_id(unquote(urlsplit(url).path.strip("/").split("/")[1]))
                if not official_project_url(url, subject):
                    raise ValueError("expected official PyPI project endpoint")
                name = receipt["path"]
                if (
                    Path(name).name != name
                    or manifest.get(str(path.parent / name)) != receipt["content_sha256"]
                ):
                    raise ValueError("unanchored project body")
                sources[subject].add(
                    (
                        checked_timestamp(receipt["retrieved_at"]),
                        str(path.parent / name),
                        receipt["content_sha256"],
                        url,
                    )
                )
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                missing["unusable_project_receipt"] += 1
    return sources, missing


def publisher_documents(sources, subjects, hashes, counts):
    for number, subject in enumerate(sorted(subjects & sources.keys()), 1):
        if number % 1000 == 0:
            print(f"Scanned {number:,} retained project records", flush=True)
        newest = max(source[0] for source in sources[subject])
        choices = sorted(source for source in sources[subject] if source[0] == newest)
        if len({source[2] for source in choices}) != 1:
            counts["conflicting_latest_project_revisions"] += 1
            continue
        retrieved, filename, digest, url = choices[-1]
        try:
            payload = json.loads(read_checked(Path(filename), digest, hashes))
            if package_id(payload["info"]["name"]) != subject:
                raise ValueError("publisher package identity differs")
        except (OSError, ValueError, TypeError, KeyError):
            counts["unusable_project_body"] += 1
            continue
        counts["checked_project_document"] += 1
        yield (
            subject,
            payload,
            {
                "url": url,
                "path": filename,
                "sha256": digest,
                "retrieved_at": retrieved,
            },
        )


def version_identity(url, subject):
    parsed = urlsplit(url)
    parts = list(map(unquote, parsed.path.strip("/").split("/")))
    if (parsed.scheme, parsed.netloc, parsed.query, parsed.fragment) != (
        "https",
        "pypi.org",
        "",
        "",
    ):
        return None
    if (
        len(parts) == 4
        and parts[0] == "pypi"
        and parts[3] == "json"
        and package_id(parts[1]) == subject
    ):
        return parts[2]
    return None


def prior_documents(manifest, reference_sources, reference, subjects, hashes):
    refs = defaultdict(set)
    for filename, digest in manifest.items():
        path = Path(filename)
        if path.name == "version-receipts.jsonl":
            for receipt in json_lines(read_checked(path, digest, hashes)):
                subject, url = receipt["package_id"], receipt["url"]
                if subject not in subjects:
                    continue
                version = version_identity(url, subject)
                if (
                    version != receipt["version"]
                    or manifest.get(receipt["path"]) != receipt["content_sha256"]
                ):
                    raise ValueError("publisher version receipt differs from the source manifest")
                refs[(subject, version)].add(
                    (
                        checked_timestamp(receipt["retrieved_at"]),
                        receipt["path"],
                        receipt["content_sha256"],
                        url,
                    )
                )
            continue
        if path.name != "mapping_evidence.jsonl":
            continue
        for row in json_lines(read_checked(path, digest, hashes)):
            subject = row["package_id"]
            source = row.get("pypi_source")
            if subject not in subjects or not source:
                continue
            key = Path(source["path"])
            if len(key.parts) != 2 or key.parts[0] != "pypi":
                continue
            full = str(path.parent / key)
            if manifest.get(full) != source.get("content_sha256"):
                continue
            version = version_identity(source["url"], subject)
            if not version:
                continue
            refs[(subject, version)].add(
                (
                    checked_timestamp(source["retrieved_at"]),
                    full,
                    source["content_sha256"],
                    source["url"],
                )
            )
    # Reuse the official version captures retained by the reviewed sample.
    # Its outcome decisions are read separately for reporting, after rule evaluation.
    paths_by_digest = defaultdict(list)
    for path, digest in reference_sources.items():
        paths_by_digest[digest].append(path)
    for record in reference:
        subject = record["snapshot"]["package_id"]
        if subject not in subjects:
            continue
        for source in record["sources"]:
            url = source.get("source_url", "")
            version = version_identity(url, subject)
            if not version:
                continue
            digest = source["content_sha256"]
            paths = sorted(path for path in paths_by_digest[digest] if Path(path).is_file())
            if paths:
                refs[(subject, version)].add(
                    (checked_timestamp(source["retrieved_at"]), paths[0], digest, url)
                )
    return refs


def prior_result(subject, version, archive, refs, hashes):
    choices = refs.get((subject, version), set())
    checked, conflict = [], False
    for at, filename, digest, url in sorted(choices):
        try:
            payload = json.loads(read_checked(Path(filename), digest, hashes))
            if payload["info"]["version"] != version:
                raise ValueError("previous version identity differs")
            prior = publisher_index(subject, {**payload, "releases": {version: payload["urls"]}})[
                version
            ]
            if (
                prior[0] != archive["uploaded_at"]
                or archive["sha256"] not in prior[2]
                or at < prior[1]
            ):
                raise ValueError("previous version does not match the archived first artifact")
            checked.append({"url": url, "path": filename, "sha256": digest, "retrieved_at": at})
            conflict |= NOTICE.search(payload["info"].get("description") or "") is not None
        except (OSError, ValueError, TypeError, KeyError):
            return "previous_release_evidence_conflict", None
    if conflict:
        return "possible_earlier_cessation_notice", checked[-1]
    if not checked:
        return "previous_release_description_unavailable", None
    return None, checked[-1]


def match_archive(row, publisher):
    version = publisher.get(row["version"])
    return bool(version and version[0] == row["uploaded_at"] and row["sha256"] in version[2])


def check_candidate(
    subject, payload, proof, history, prior_refs, hashes, *, classifier=classify_notice
):
    info = payload["info"]
    description = info.get("description") or ""
    if not NOTICE.search(description):
        return None
    version = info["version"]
    event = {
        "package_id": subject,
        "version": version,
        "publisher_evidence": proof,
        "label": None,
        "strict_training_eligible": False,
        "policy": POLICY,
    }
    try:
        publisher = publisher_index(subject, payload)
        terminal = publisher[version]
    except (ValueError, TypeError, KeyError):
        return {**event, "status": "abstained", "reasons": ["invalid_terminal_release_census"]}
    effective = terminal[1]
    rule, citations = classifier(
        description, subject, version, effective[:10], info.get("classifiers") or []
    )
    event.update(rule=rule, citations=citations, candidate_effective_at=effective)
    if rule == "ambiguous_terminal_language":
        return {**event, "status": "abstained", "reasons": [rule]}
    reasons = []
    if rule == "registry_final_version":
        reasons.append("independent_package_cessation_corroboration_required")
    if (
        proof["retrieved_at"] < effective
        or any(item[1] >= effective for name, item in publisher.items() if name != version)
        or any(row["available_at"] >= effective for row in history if row["version"] != version)
    ):
        reasons.append("later_or_simultaneous_distinct_release")
    match = next((row for row in history if row["version"] == version), None)
    if not match or not match_archive(match, publisher):
        reasons.append("terminal_first_artifact_not_corroborated")
    else:
        event.update(
            archive_terminal_release=match,
            event_id=broad.stable_rank(POLICY, subject, version, match["sha256"]),
        )
    older = [
        row for row in history if row["version"] != version and row["available_at"] < effective
    ]
    if not older:
        reasons.append("previous_archived_release_unavailable")
    else:
        prior = max(older, key=lambda row: (row["uploaded_at"], row["version"]))
        if (
            not match_archive(prior, publisher)
            or sum(row["uploaded_at"] == prior["uploaded_at"] for row in older) != 1
            or any(
                prior["uploaded_at"] <= row[0] < terminal[0]
                for name, row in publisher.items()
                if name not in {version, prior["version"]}
            )
        ):
            reasons.append("previous_release_census_disagrees")
        else:
            reason, source = prior_result(subject, prior["version"], prior, prior_refs, hashes)
            event.update(previous_version=prior["version"], previous_evidence=source)
            if reason:
                reasons.append(reason)
    return {
        **event,
        "status": "abstained" if reasons else "passes_shadow_checks",
        "reasons": reasons,
    }


def project_cutoffs(
    events, dataset, drafts, histories, publisher, graph, protected, observation_end
):
    decisions, rows = Counter(), []
    for row in dataset.iter_rows(named=True):
        subject, cutoff, horizon = row["package_id"], row["cutoff_at"], row["horizon_end_at"]
        event = events.get(subject)
        if event is None or not cutoff < event["candidate_effective_at"] <= horizon:
            continue
        group = graph.group_for(subject)
        draft = drafts.get((subject, cutoff))
        repo = draft["repo_group_id"] if draft else None
        if group in protected or row["split"] != "train":
            decisions["protected_identity_or_non_training_split"] += 1
        elif horizon >= observation_end or event["publisher_evidence"]["retrieved_at"] < horizon:
            decisions["window_not_completely_observed"] += 1
        elif not repo or repo != row["repo_group_id"]:
            decisions["historical_mapping_unavailable"] += 1
        elif draft["suggestion_reason"] in BLOCKING_REASONS:
            decisions["cutoff_evidence_unresolved"] += 1
        elif evidence_at(histories[subject], publisher[subject], cutoff)[0] != broad.VERIFIED:
            decisions["cutoff_censuses_disagree"] += 1
        else:
            rows.append(
                {
                    "package_id": subject,
                    "repo_group_id": repo,
                    "identity_group_id": group,
                    "cutoff_at": cutoff,
                    "horizon_end_at": horizon,
                    "event_id": event["event_id"],
                    "suggested_label": 1,
                    "label": None,
                    "strict_training_eligible": False,
                }
            )
            decisions["shadow_suggested_positive"] += 1
    return decisions, rows


def run(args):
    if args.output_dir.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    summary, manifest = manifest_for(args.broad, "artifact_sha256", hashes)
    if summary["target"] != broad.TARGET:
        raise ValueError("expected the frozen broad release census")
    artifacts = summary["artifact_sha256"]
    path = args.broad / "identity-groups.json"
    graph = broad.BroadIdentityGroups.from_manifest(
        json.loads(read_checked(path, artifacts[path.name], hashes))
    )
    subjects = set(graph.packages)
    graph, protected, _ = protected_identities(args, graph, hashes)
    reference_summary = load_json(args.reference / "summary.json", hashes)
    reference_index = json.loads(
        read_checked(
            args.reference / "source-manifest.json",
            reference_summary["source_manifest_sha256"],
            hashes,
        )
    )
    reference = list(
        json_lines(
            read_checked(
                args.reference / "reviews.jsonl", reference_summary["reviews_sha256"], hashes
            )
        )
    )
    protocol_path = args.broad / "protocol.json"
    protocol = json.loads(read_checked(protocol_path, artifacts[protocol_path.name], hashes))

    for root in args.publisher_sources:
        _, extra = manifest_for(root, "artifact_sha256", hashes)
        for path, digest in extra.items():
            if manifest.setdefault(path, digest) != digest:
                raise ValueError(f"source revisions conflict: {path}")
    sources, counts = project_sources(manifest, hashes)
    print(
        f"{len(subjects & sources.keys()):,} packages have retained project source pointers",
        flush=True,
    )
    leads = [
        (subject, payload, proof)
        for subject, payload, proof in publisher_documents(sources, subjects, hashes, counts)
        if NOTICE.search(payload["info"].get("description") or "")
    ]
    print(
        f"Checked {counts['checked_project_document']:,} project documents; reconciling {len(leads):,} leads",
        flush=True,
    )
    lead_subjects = {subject for subject, _, _ in leads}
    histories = cached_histories(manifest, lead_subjects, hashes)
    prior_refs = prior_documents(manifest, reference_index, reference, lead_subjects, hashes)
    candidates = [
        check_candidate(subject, payload, proof, histories.get(subject, []), prior_refs, hashes)
        for subject, payload, proof in leads
    ]
    passing = {
        row["package_id"]: row for row in candidates if row["status"] == "passes_shadow_checks"
    }

    drafts = load_json(args.proposals / "summary.json", hashes)
    draft_body = read_checked(
        args.proposals / "draft-labels.jsonl", drafts["drafts_sha256"], hashes
    )
    drafts_by_key = {(row["package_id"], row["cutoff_at"]): row for row in json_lines(draft_body)}
    path = args.broad / "features.parquet"
    read_checked(path, artifacts[path.name], hashes)
    dataset = pl.read_parquet(
        path, columns=["package_id", "repo_group_id", "cutoff_at", "horizon_end_at", "split"]
    )
    publisher = {
        subject: publisher_index(subject, payload)
        for subject, payload, _ in leads
        if subject in passing
    }
    dispositions, cutoffs = project_cutoffs(
        passing,
        dataset,
        drafts_by_key,
        histories,
        publisher,
        graph,
        protected,
        protocol["archive_window_end_exclusive"],
    )
    for row in candidates:
        subject = row["package_id"]
        row["protected_identity"] = graph.group_for(subject) in protected
        row["matches_existing_reviewed_event"] = any(
            review["snapshot"]["package_id"] == subject
            and any(
                event["cessation_confirmed"]
                and event["effective_at"] == row.get("candidate_effective_at")
                for event in review["official_events"]
            )
            for review in reference
        )
    args.output_dir.mkdir(parents=True)
    output = args.output_dir
    atomic_bytes(output / "event-candidates.jsonl", jsonl(candidates))
    atomic_bytes(output / "snapshot-candidates.jsonl", jsonl(cutoffs))
    write_json_atomic(output / "source-manifest.json", hashes)
    report = {
        "policy": POLICY,
        "mode": "shadow",
        "labels_approved": 0,
        "strict_training_eligible": False,
        "cohort_packages": len(subjects),
        "packages_with_project_source_pointers": len(subjects & sources.keys()),
        "source_counts": dict(counts),
        "event_leads": len(candidates),
        "events_passing_shadow_checks": len(passing),
        "passing_events_matching_existing_review": sum(
            row["matches_existing_reviewed_event"] for row in passing.values()
        ),
        "passing_unprotected_events": sum(
            not row["protected_identity"] for row in passing.values()
        ),
        "rule_counts": dict(Counter(row.get("rule", "unclassified") for row in candidates)),
        "abstention_reasons": dict(
            Counter(reason for row in candidates for reason in row["reasons"])
        ),
        "snapshot_dispositions": dict(dispositions),
        "artifact_sha256": {p.name: file_digest(p) for p in output.iterdir() if p.is_file()},
    }
    write_json_atomic(output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("broad", "reference", "holdout", "proposals", "output-dir"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--publisher-sources", action="append", type=Path, default=[])
    parser.add_argument("--exclude-approvals", action="append", type=Path, default=[])
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
