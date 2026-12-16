"""Independently reviewed, explicitly dated terminal publisher release case.

Not a bulk labeling rule or LLM auto-approval. A reviewer must identify the
exact prior and terminal artifacts, dated formal cessation language, and
provide the case-specific rationale. Preserve the original preparation.
"""

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from scripts import run_d09_drive as drive
from scripts.build_d09_reviewed import build_reviewed
from scripts.collect_d09_batch import archive_timestamp
from scripts.collect_d09_pilot import provider_time
from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import json_lines, load_json
from scripts.train_model_a import load_prepared
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import add_calendar_months, format_utc_timestamp, package_id
from reposeer.maintenance.outcomes import OutcomeReview, verify_outcome_material
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.identity_groups import IdentityGroups
from reposeer.pipelines.d09 import ReviewedD09Target
from reposeer.storage.features.parquet import FeatureStorage


def exact_quote(text, quote, source_id):
    start = text.find(quote)
    if start < 0:
        raise ValueError("review citation is absent from retained source bytes")
    return {"source_id": source_id, "quote": quote, "start_offset": start, "end_offset": start + len(quote)}


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh reviewed preparation directory")
    if not args.reviewer.strip() or not args.rationale.strip():
        raise ValueError("explicit independent review rationale required")
    prepared = args.prepared_dir.resolve()
    summary, universe, _, hashes = load_prepared(prepared)
    record = next((r for r in json_lines((prepared / "reviews.jsonl").read_bytes())
                   if (r["snapshot"]["package_id"], r["snapshot"]["cutoff_at"]) == (args.package, args.cutoff)), None)
    if record is None or record["official_events"] or record["followup"]:
        raise ValueError("case requires a previously unapproved checked snapshot")
    snapshot = record["snapshot"]
    coverage = next(row for row in snapshot["coverage"] if row["data_group"] == "releases")
    if coverage["status"] != "complete" or not snapshot["releases"]:
        raise ValueError("no complete cutoff release census")
    before = max(snapshot["releases"], key=lambda r: r["uploaded_at"])
    if before["version"] != args.previous_version:
        raise ValueError("supplied previous release is not the latest checked pre-cutoff version")
    source_manifest = json.loads((prepared / "source-manifest.json").read_bytes())

    def retained(source_id):
        prov = next(s for s in record["sources"] if s["source_id"] == source_id)
        matching = [Path(p) for p, h in source_manifest.items() if h == prov["content_sha256"]]
        if not matching:
            raise ValueError(f"source {source_id} has no retained body")
        path = matching[0]
        data = read_checked(path, prov["content_sha256"], hashes)
        return prov, path, data

    earlier, old_path, old_body = retained("mapping-pypi")
    publisher, terminal_path, terminal_body = retained("project-observation")
    prior, current = json.loads(old_body), json.loads(terminal_body)
    if any(package_id(p["info"]["name"]) != args.package for p in (prior, current)):
        raise ValueError("official publisher package identity differs")
    if prior["info"]["version"] != args.previous_version or current["info"]["version"] != args.terminal_version:
        raise ValueError("publisher versions differ from reviewed case")
    if not prior["urls"] or not current["releases"][args.terminal_version]:
        raise ValueError("missing actual publisher distribution")
    if not args.terminal_release_statement and not any("Development Status :: 7 - Inactive" == c for c in current["info"]["classifiers"]):
        raise ValueError("terminal publisher response is not explicitly inactive")
    # The independent reviewer reads both complete descriptions. These guards
    # require absence of an earlier explicit cessation and an actual dated
    # formal termination statement, not simply a deprecated dependency.
    old_description = prior["info"].get("description") or ""
    if re.search(r"unmaintained|no longer maintained|not maintained|formally deprecate|archived", old_description, re.I):
        raise ValueError("possible earlier cessation in previous publisher version")
    description = current["info"].get("description") or ""
    if any(q not in description for q in (args.formal_quote, args.cessation_quote, args.date_quote)):
        raise ValueError("required dated formal cessation statements absent from terminal description")
    if args.terminal_release_statement and args.immediate_discontinuation:
        raise ValueError("choose one explicit manual review basis")
    if args.immediate_discontinuation:
        if ("decided to discontinue support" not in args.formal_quote.casefold()
                or "expect any changes since today" not in args.cessation_quote.casefold()
                or args.date_quote.casefold() != "since today"):
            raise ValueError("immediate cessation requires explicit discontinuation and effective-today wording")
    elif args.terminal_release_statement:
        if ("final version" not in args.formal_quote.casefold() or args.terminal_version not in args.formal_quote
                or not re.search(r"no further|not receive any further|no more updates|no longer maintained", args.cessation_quote, re.I)
                or not args.corroboration_url or not args.corroboration_url.startswith("https://github.com/")
                or args.corroboration_date != args.publication_date or not args.corroboration_note
                or "archiv" not in args.date_quote.casefold()):
            raise ValueError("explicit final-version/no-update statement and independently reviewed same-day repository archive required")
    elif "formally" not in args.formal_quote.casefold() or not re.search(r"not maintained|unmaintained|no longer maintained", args.cessation_quote, re.I):
        raise ValueError("reviewed statements must concern actual formal cessation")
    files = current["releases"][args.terminal_version]
    first = min(files, key=lambda f: provider_time(f["upload_time_iso_8601"]))
    upload = format_utc_timestamp(provider_time(first["upload_time_iso_8601"]))
    effective = rounded_up_time(provider_time(first["upload_time_iso_8601"]))
    artifact = first["digests"]["sha256"]
    if effective[:10] != args.publication_date or not args.cutoff < effective <= add_calendar_months(args.cutoff, 12):
        raise ValueError("dated formal terminal release is outside the reviewed 12-month horizon")
    if any(provider_time(f["upload_time_iso_8601"]) > provider_time(first["upload_time_iso_8601"])
           for version, files in current["releases"].items() if version != args.terminal_version for f in files):
        raise ValueError("a subsequent distinct version contradicts the terminal-release assertion")
    if not any(r["version"] == args.terminal_version and r["uploaded_at"] == upload for r in record["horizon_releases"]):
        raise ValueError("terminal version absent from checked horizon release census")
    mirror = None
    for name, digest in source_manifest.items():
        path = Path(name)
        if not path.name.startswith("distributions") or path.suffix != ".jsonl":
            continue
        body = read_checked(path, digest, hashes)
        for row in json_lines(body):
            if package_id(row["name"]) == args.package and row["version"] == args.terminal_version:
                if row["sha256"] != artifact or archive_timestamp(row["uploaded_at"]) != upload:
                    raise ValueError("terminal publisher artifact differs from the historical distribution")
                mirror = path, digest
    if mirror is None:
        raise ValueError("no matching independent terminal distribution")

    now = format_utc_timestamp(datetime.now(UTC))
    old = {**earlier, "source_id": "outcome-pre-terminal-publisher"}
    terminal = {**publisher, "source_id": "outcome-terminal-publisher"}
    raw = terminal_body.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    citations = [exact_quote(raw, q, terminal["source_id"]) for q in
                 (args.formal_quote, args.cessation_quote, args.date_quote)]
    evidence_id = args.package.removeprefix("pypi:") + "-formal-terminal-release"
    event = {"event_type": "MAINTENANCE_CEASED", "cessation_confirmed": True,
             "announced_at": effective, "effective_at": effective, "available_at": now, "verified_at": now,
             "revoked_at": None, "ledger_revision": f"{args.package}:{artifact}",
             "verifier": args.reviewer, "verification_policy_version": "0.2.0", "evidence_ids": [evidence_id]}
    approval = OutcomeReview.model_validate({
        "package_id": args.package, "repo_id": record["mapping"]["repo_id"], "cutoff_at": args.cutoff,
        "reviewed_at": now, "verifier": args.reviewer, "sources": [old, terminal],
        "source_paths": {old["source_id"]: str(old_path.resolve()), terminal["source_id"]: str(terminal_path.resolve())},
        "official_search_sources": [old["source_id"], terminal["source_id"]],
        "official_evidence": [{"evidence_id": evidence_id, "signal_type": "maintenance", "origin": "official",
                               "context": "direct_package", "package_id": args.package, "claim": args.rationale,
                               "event_at": effective, "citations": citations, "use": "official_status",
                               "agent": None, "uncertainty": None, "exclusion_reason": None}],
        "official_events": [event], "followup": None,
    })
    verify_outcome_material(approval)
    record.update(reviewed_at=now, verifier=args.reviewer, sources=[*record["sources"], old, terminal],
                  official_search_sources=approval.official_search_sources,
                  official_evidence=[r.model_dump() for r in approval.official_evidence],
                  official_events=[r.model_dump() for r in approval.official_events])
    record = ReviewedD09Target.model_validate(record).model_dump()
    registry = load_json(args.registry.resolve(), hashes)
    subject_first = registry["packages"][args.package]["first_upload_at"]
    if drive.digest(drive.canonical_json(registry["packages"])) != registry["packages_sha256"]:
        raise ValueError("registry differs")
    snapshots, labels, strict, eligibility = build_reviewed({(args.package, args.cutoff): subject_first}, [record], now)
    if strict.height != 1 or strict["label"][0] != 1:
        raise ValueError("confirmed outcome did not produce a strict positive row")

    frozen = args.broad_dataset.resolve()
    frozen_summary = load_json(frozen / "summary.json", hashes)
    graph = broad.BroadIdentityGroups.from_manifest(json.loads(read_checked(
        frozen / "identity-groups.json", frozen_summary["artifact_sha256"]["identity-groups.json"], hashes)))
    identity = graph.verified.union(IdentityGroups.from_rows(eligibility))
    output.mkdir(parents=True)
    directory = output / "reviewed"
    directory.mkdir()
    for name, frame in (("repository_package_snapshots.parquet", snapshots), ("package_labels.parquet", labels), ("strict_e0_rows.parquet", strict)):
        FeatureStorage().save_features(directory / name, frame)
    atomic_bytes(directory / "eligibility.json", drive.canonical_json(eligibility))
    atomic_bytes(output / "identity-groups.json", identity.manifest_bytes())
    atomic_bytes(output / "outcome-approval.jsonl", drive.jsonl([approval.model_dump()]))
    hashes[str((output / "outcome-approval.jsonl").resolve())] = drive.file_digest(output / "outcome-approval.jsonl")
    if args.terminal_release_statement:
        # A human/assistant observation of a public page is supplementary,
        # not a purported byte-for-byte retained historical API revision.
        note = output / "independent-corroboration.json"
        atomic_bytes(note, drive.canonical_json({"source_url": args.corroboration_url,
            "observed_archive_calendar_date": args.corroboration_date,
            "reviewer_observation": args.corroboration_note, "reviewed_at": now,
            "retained_raw_historical_source": False, "official_outcome_citations_are_local_publisher_bytes": True}))
        hashes[str(note.resolve())] = drive.file_digest(note)
    atomic_bytes(output / "reviews.jsonl", drive.jsonl([record]))
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    artifacts = {str(p.resolve()): drive.file_digest(p) for p in directory.iterdir()}
    artifacts[str((output / "identity-groups.json").resolve())] = drive.file_digest(output / "identity-groups.json")
    result = {"status": "prepared", "purpose": "retrospective_analysis", "reviewed_at": now,
              "strict_rows": 1, "strict_class_counts": {"0": 0, "1": 1}, "complete_release_censuses": 1,
              "reviewed_directories": [str(directory.resolve())], "artifact_hashes": artifacts,
              "reviews_sha256": drive.file_digest(output / "reviews.jsonl"),
              "source_manifest_sha256": drive.file_digest(output / "source-manifest.json"), "identity_grouping": identity.summary(),
              "reviewed_package": args.package, "cutoff_at": args.cutoff, "formal_cessation_effective_at": effective,
              "terminal_distribution_sha256": artifact, "historical_response_sha256": mirror[1],
              "independent_case_review": True, "automatically_approved_by_llm": False}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("prepared-dir", "registry", "broad-dataset", "output-dir"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("package", "cutoff", "previous-version", "terminal-version", "formal-quote",
                 "cessation-quote", "date-quote", "publication-date", "reviewer", "rationale"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--terminal-release-statement", action="store_true")
    parser.add_argument("--immediate-discontinuation", action="store_true")
    parser.add_argument("--corroboration-url")
    parser.add_argument("--corroboration-date")
    parser.add_argument("--corroboration-note")
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
