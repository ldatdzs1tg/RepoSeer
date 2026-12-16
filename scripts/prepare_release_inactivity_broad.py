"""Build a broad PyPI release-inactivity benchmark from checked D09 collection bodies.

Use original collector directories when a frozen review snapshot is unavailable.
Every cohort, distribution receipt/body and mapping file must match the audit
manifest byte-for-byte. No networking, sampling retries, or maintenance labels.
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

import polars as pl
from scripts import run_d09_drive as drive
from scripts.collect_d09_batch import (
    EXTENDED_CUTOFFS,
    RESULT_PAGE_SIZE,
    WINDOW_END,
    archive_timestamp,
    distribution_query,
    explicit_sources,
)
from scripts.collect_d09_pilot import provider_time
from scripts.prepare_release_inactivity import prior_experiment_identities
from scripts.verify_d09_evidence import rounded_up_time
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    package_id,
)
from reposeer.features import release_inactivity as features
from reposeer.modeling import release_inactivity_broad as broad
from reposeer.modeling.identity_groups import IDENTITY_GROUP_COLUMN


def sha(body):
    return hashlib.sha256(body).hexdigest()


def checked_body(path, expected, hashes):
    path = path.resolve()
    body = path.read_bytes()
    if sha(body) != expected:
        raise ValueError(f"checked input differs from manifest: {path}")
    if hashes.setdefault(str(path), expected) != expected:
        raise ValueError(f"conflicting source hashes: {path}")
    return body


def load_json(path, hashes):
    body = path.resolve().read_bytes()
    if hashes.setdefault(str(path.resolve()), sha(body)) != sha(body):
        raise ValueError(f"source changed while preparing: {path}")
    return json.loads(body)


def json_lines(body):
    for line in body.splitlines():
        row = json.loads(line)
        if not isinstance(row, dict) or "exception" in row:
            raise ValueError("incomplete or malformed JSONL response")
        yield row


def distribution_names(query):
    """Parse only the generated, bounded D09 query (PyPI names have no quotes)."""
    match = re.search(r"WHERE name IN \(([^)]*)\) AND upload_time <", query)
    if not match:
        raise ValueError("expected frozen distribution query")
    tokens = match.group(1).split(", ")
    if not tokens or any(not re.fullmatch(r"'[A-Za-z0-9._-]+'", t) for t in tokens):
        raise ValueError("unexpected distribution query name")
    names = {t[1:-1] for t in tokens}
    if len(names) != len(tokens):
        raise ValueError("duplicate query names")
    return names


def checked_distributions(shard, bodies):
    """Revalidate receipt SQL, bounded query, page exhaustion and row membership."""
    prefix = shard / "sources"
    meta = sorted(p for p in bodies if p.parent == prefix and p.name.startswith("distributions") and p.suffix == ".json")
    pages = [p for p in meta if p.stem.startswith("distributions-page-")]
    if pages:
        expected = [prefix / f"distributions-page-{i:03d}.json" for i in range(len(pages))]
        if pages != expected:
            raise ValueError("missing distribution page")
        selected = pages
    else:
        selected = [prefix / "distributions.json"]
        if meta != selected:
            raise ValueError("missing distribution receipt")
    names, after = None, None
    retrieved, rows, refs, all_refs = [], [], set(), set()
    # Even unused cached revisions must still be anchored in the audit.
    for path in meta:
        receipt = json.loads(bodies[path])
        name = receipt["path"]
        if not re.fullmatch(r"sources/distributions(?:-page-\d{3})?-[0-9a-f]{64}\.jsonl", name):
            raise ValueError("unexpected distribution receipt path")
        raw = shard / Path(name)
        if raw not in bodies or sha(bodies[raw]) != receipt["content_sha256"]:
            raise ValueError("distribution body missing or changed")
        all_refs.add(receipt["content_sha256"])
    for i, path in enumerate(selected):
        receipt = json.loads(bodies[path])
        query = receipt["query"]
        query_names = distribution_names(query)
        if names is None:
            names = query_names
        if names != query_names or query != distribution_query(names, after, page=bool(pages)):
            raise ValueError("distribution query differs from frozen complete census")
        if sha(query.encode()) != receipt["query_sha256"]:
            raise ValueError("distribution query checksum differs")
        observed_at = checked_timestamp(receipt["retrieved_at"])
        if observed_at <= WINDOW_END:
            raise ValueError("distribution census retrieved before full window elapsed")
        retrieved.append(observed_at)
        raw = shard / receipt["path"]
        refs.add(receipt["content_sha256"])
        part = list(json_lines(bodies[raw]))
        if pages and (len(part) > RESULT_PAGE_SIZE or (i < len(selected) - 1 and len(part) != RESULT_PAGE_SIZE)
                      or (i == len(selected) - 1 and len(part) >= RESULT_PAGE_SIZE)):
            raise ValueError("paginated distribution census is not exhausted")
        pairs = set()
        for row in part:
            key = row["name"], row["version"]
            if row["name"] not in names or not isinstance(row["version"], str) or not row["version"] or key in pairs:
                raise ValueError("distribution row outside cohort or duplicate version")
            if pages and after is not None and key <= after:
                raise ValueError("distribution pages are not strictly ordered")
            pairs.add(key)
            after = key
            row["uploaded_at"] = archive_timestamp(row["uploaded_at"])
            if row["uploaded_at"] >= WINDOW_END or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]):
                raise ValueError("distribution row outside covered time or missing artifact digest")
            rows.append(row)
    return names, rows, max(retrieved), all_refs


def batch_inputs(manifest):
    batches = defaultdict(dict)
    for path, digest in manifest.items():
        parts = PureWindowsPath(path).parts
        if "batches" not in parts:
            continue
        index = parts.index("batches")
        batch = parts[index + 1]
        relative = Path(*parts[index + 2:])
        if relative.as_posix() in ("cohort.json", "collection.json", "verification/summary.json", "verification/mapping_evidence.jsonl") or (
            len(relative.parts) == 3 and relative.parts[0].startswith("shard-")
            and relative.parts[1] == "sources" and relative.name.startswith("distributions")
            and relative.suffix in (".json", ".jsonl")
        ):
            batches[batch][relative] = digest
    return batches


def collector_roots(values):
    roots = defaultdict(list)
    for spec in values:
        plan, separator, value = spec.partition("=")
        if not separator or not plan:
            raise ValueError("--collector expects PLAN=PATH")
        root = Path(value).resolve()
        if (root / "batches").is_dir():
            roots[plan].append(root)
        else:
            roots[plan].extend(p for p in sorted(root.glob("member-*")) if (p / "batches").is_dir())
    return roots


def matched_batch(batch, expected, roots, hashes):
    required = {Path("cohort.json"), Path("collection.json"), Path("verification/summary.json"), Path("verification/mapping_evidence.jsonl")}
    if not required <= expected.keys():
        raise ValueError(f"batch {batch} is missing audited cohort/mapping files")
    errors = []
    for root in roots:
        try:
            candidate = root / "batches" / batch
            if not candidate.is_dir():
                continue
            local_hashes = {}
            bodies = {relative: checked_body(candidate / relative, digest, local_hashes)
                      for relative, digest in expected.items()}
            for key, value in local_hashes.items():
                if hashes.setdefault(key, value) != value:
                    raise ValueError("conflicting checked input")
            return bodies
        except (OSError, ValueError) as error:
            errors.append(str(error))
    raise ValueError(f"no readable collector exactly matches audited {batch}: {errors[:2]}")


def checked_collection(review, roots, registry, hashes, label_manifest):
    report = load_json(review / "summary.json", hashes)
    if report["status"] != "ready_for_review":
        raise ValueError("combined review is not ready")
    histories, seen_at, packages = {}, {}, {}
    edges, urls, releases, conflicts, rejected = set(), set(), set(), set(), Counter()
    totals = Counter()
    batch_stats = []
    for plan in report["plans"]:
        name = plan["name"]
        audit = review / "plans" / name / "audit"
        ready = load_json(audit.parent / "audit-ready.json", hashes)
        summary = json.loads(checked_body(audit / "summary.json", ready["summary_sha256"], hashes))
        expected = batch_inputs(load_json(audit / "input-manifest.json", hashes)["sha256_by_path"])
        if len(summary["audited_batches"]) != plan["completed"]:
            raise ValueError("audited batch count differs from combined review")
        for number, batch in enumerate(summary["audited_batches"], 1):
            bodies = matched_batch(batch, expected[batch], roots[name], hashes)
            cohort = json.loads(bodies[Path("cohort.json")])["packages"]
            subjects = {}
            names = {}
            for package in cohort:
                subject = broad.checked_subject(package["package_id"])
                official = registry.get(subject)
                if official is None or official["first_upload_at"] != package["first_upload_at"] or not set(package["source_names"]) <= set(official["source_names"]):
                    raise ValueError("batch cohort differs from checked combined registry")
                if subject in subjects or subject in packages:
                    raise ValueError(f"duplicate collected package: {subject}")
                subjects[subject] = official
                for source in package["source_names"]:
                    if source in names or package_id(source) != subject:
                        raise ValueError("invalid or duplicated source name in cohort")
                    names[source] = subject
            packages.update(subjects)
            shards = sorted({p.parent.parent for p in bodies if p.name.startswith("distributions") and p.suffix == ".json"})
            covered, local = set(), defaultdict(dict)
            for shard in shards:
                shard_names, rows, retrieved, receipt_hashes = checked_distributions(shard, bodies)
                releases.update(receipt_hashes)
                if covered & shard_names or not shard_names <= names.keys():
                    raise ValueError("distribution query overlaps shards or leaves frozen cohort")
                covered.update(shard_names)
                for source in shard_names:
                    subject = names[source]
                    seen_at[subject] = max(seen_at.get(subject, retrieved), retrieved)
                for row in rows:
                    subject, version, timestamp = names[row["name"]], row["version"], row["uploaded_at"]
                    records = local[subject]
                    previous = records.get(version)
                    if previous is None or timestamp < previous["uploaded_at"]:
                        records[version] = {"version": version, "uploaded_at": timestamp, "sha256": row["sha256"],
                                            "available_at": broad.conservative_availability(timestamp)}
                    elif timestamp == previous["uploaded_at"] and row["sha256"] != previous["sha256"]:
                        conflicts.add(subject)
                    for link in explicit_sources(row):
                        url = broad.source_url(link)
                        if url:
                            urls.add((subject, url))
                    totals["distribution_rows"] += 1
            if covered != names.keys():
                raise ValueError("incomplete distribution query coverage of frozen cohort")
            for subject, package in subjects.items():
                history = sorted(local[subject].values(), key=lambda r: (r["uploaded_at"], r["version"]))
                if subject in conflicts:
                    rejected["conflicting_first_artifact"] += 1
                elif not history or history[0]["uploaded_at"] != package["first_upload_at"]:
                    rejected["lifetime_first_upload_disagrees_or_missing"] += 1
                else:
                    histories[subject] = history
            mapping_path = Path("verification/mapping_evidence.jsonl")
            mapping_receipt = json.loads(bodies[Path("verification/summary.json")])
            if mapping_receipt["path"] != mapping_path.name or mapping_receipt["content_sha256"] != sha(bodies[mapping_path]):
                raise ValueError("mapping receipt differs from checked mapping body")
            verified_rows = 0
            for row in json_lines(bodies[mapping_path]):
                if row["status"] != "mapping_sources_matched":
                    continue
                subject = broad.checked_subject(row["package_id"])
                if subject not in subjects:
                    raise ValueError("verified mapping outside batch cohort")
                edges.add((subject, row["repo_group_id"]))
                url = broad.source_url(row.get("repo_url"))
                if url:
                    urls.add((subject, url))
                verified_rows += 1
            totals["verified_mapping_rows"] += verified_rows
            totals["batches"] += 1
            batch_stats.append({"plan": name, "batch": batch, "packages": len(subjects), "shards": len(shards),
                                "accepted_histories": sum(p in histories for p in subjects), "verified_mapping_rows": verified_rows})
            if number % 10 == 0 or number == len(summary["audited_batches"]):
                print(f"Checked {name}: {number}/{len(summary['audited_batches'])} batches, {len(histories)} usable histories total", flush=True)
    if totals["batches"] != report["totals"]["completed_batches"] or len(packages) != report["totals"]["gathered_packages"]:
        raise ValueError("collected package/batch population differs from review")
    if totals["verified_mapping_rows"] != report["totals"]["verified_package_cutoff_mappings"]:
        raise ValueError("verified mapping population differs from review")
    if releases != set(label_manifest["historical_response_sha256_by_path"].values()):
        raise ValueError("audited historical response revisions differ from release label manifest")
    return packages, histories, seen_at, edges, urls, totals, rejected, batch_stats


def publisher_sources(labels_dir, manifest, hashes):
    """Read existing checked source pointers, not previous outcome values."""
    summary = load_json(labels_dir / "summary.json", hashes)
    if summary["target"] != broad.TARGET:
        raise ValueError("publisher label artifact is for a different target")
    body = checked_body(labels_dir / "release-inactivity-labels.jsonl", summary["labels_sha256"], hashes)
    sources = {}
    for row in json_lines(body):
        path, digest, at = row.get("publisher_source_path"), row.get("publisher_sha256"), row.get("publisher_retrieved_at")
        if not (path and digest and at):
            continue
        if manifest["sha256_by_path"].get(path) != digest:
            raise ValueError("publisher source is not anchored in the label manifest")
        value = (Path(path), digest, checked_timestamp(at))
        if sources.setdefault(row["package_id"], value) != value:
            raise ValueError("multiple publisher revisions for a frozen package")
    return sources


def publisher_index(subject, payload):
    if package_id(payload["info"]["name"]) != subject:
        raise ValueError("publisher package identity mismatch")
    versions = {}
    for version, files in payload["releases"].items():
        if not files:
            continue
        times = [(provider_time(f["upload_time_iso_8601"]), f["digests"]["sha256"]) for f in files]
        first = min(at for at, _ in times)
        versions[version] = (format_utc_timestamp(first), rounded_up_time(first), {digest for at, digest in times if at == first})
    return versions


def evidence_at(history, publisher, cutoff):
    """Verify the actual label window, not merely the number of releases.

    A known conflict about recent activity or existence of a future release
    is withheld, rather than treated as a negative or a gold annotation.
    """
    if publisher is None:
        return broad.OBSERVED, "no_checked_publisher_census"
    start, end = add_calendar_months(cutoff, -12), add_calendar_months(cutoff, 12)
    mirror = {r["version"]: r for r in history if start < r["available_at"] <= end}
    official = {v: item for v, item in publisher.items() if start < item[1] <= end}
    if not any(item[1] <= cutoff for item in official.values()) or (
        any(r["available_at"] > cutoff for r in mirror.values()) != any(item[1] > cutoff for item in official.values())
    ):
        return None, "publisher_disagrees_on_cohort_or_target"
    if mirror.keys() == official.keys() and all(
        row["uploaded_at"] == official[v][0] and row["sha256"] in official[v][2]
        and (row["available_at"] <= cutoff) == (official[v][1] <= cutoff)
        for v, row in mirror.items()
    ):
        return broad.VERIFIED, "complete_lookback_and_horizon_version_timestamp_artifact_agreement"
    return broad.OBSERVED, "publisher_not_full_window_agreement"


def prior_identities(directories, hashes):
    """Keep all earlier fitted/evaluated subjects out of a new holdout.

    Strict legacy datasets contain only verified mappings. Broad datasets also
    expose package-only subjects and conservative source-URL components.
    """
    legacy, packages, edges, urls, exposed = [], set(), set(), set(), set()
    for directory in directories:
        root = directory.resolve()
        summary = load_json(root / "summary.json", hashes)
        if summary["target"] != broad.TARGET:
            raise ValueError("prior dataset has a different target")
        if (summary.get("identity_grouping") or {}).get("version") != broad.GRAPH_VERSION:
            legacy.append(root)
            continue
        manifest = json.loads(checked_body(
            root / "identity-groups.json", summary["artifact_sha256"]["identity-groups.json"], hashes))
        graph = broad.BroadIdentityGroups.from_manifest(manifest)
        packages.update(graph.packages)
        edges.update(graph.verified.edges)
        urls.update(graph.urls)
        for split in broad.SPLITS:
            name = f"{split}.parquet"
            path = root / name
            checked_body(path, summary["artifact_sha256"][name], hashes)
            for row in pl.read_parquet(path, columns=["package_id", "repo_group_id", IDENTITY_GROUP_COLUMN]).to_dicts():
                subject = row["package_id"]
                if graph.group_for(subject) != row[IDENTITY_GROUP_COLUMN] or graph.repo_for(subject) != row["repo_group_id"]:
                    raise ValueError("earlier broad split differs from its identity graph")
                exposed.add(subject)
    prior, strict_exposed, prior_hashes = prior_experiment_identities(legacy)
    edges.update(prior.edges)
    packages.update(p for p, _ in prior.edges)
    exposed.update(p for p, _ in strict_exposed)
    for path, digest in prior_hashes.items():
        if hashes.setdefault(path, digest) != digest:
            raise ValueError("prior source checksum differs")
    return packages, edges, urls, exposed


def run(args):
    review, output = args.review_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh output directory")
    hashes = {}
    # Preserve the exact executed preparation code independently of later
    # branch edits; the source manifest will refer to these frozen copies.
    implementation = {path.name: path.read_bytes() for path in (
        Path(__file__), Path(broad.__file__), Path(features.__file__),
        Path(distribution_query.__code__.co_filename), Path(prior_experiment_identities.__code__.co_filename),
    )}
    registry = load_json(review / "combined-model-registry.json", hashes)
    if drive.digest(drive.canonical_json(registry["packages"])) != registry["packages_sha256"]:
        raise ValueError("combined registry checksum differs")
    labels_dir = args.labels_dir.resolve() if args.labels_dir else review / "release-inactivity-v2"
    label_manifest = load_json(labels_dir / "input-manifest.json", hashes)
    sources = publisher_sources(labels_dir, label_manifest, hashes)
    packages, histories, seen_at, edges, urls, totals, rejected, batches = checked_collection(
        review, collector_roots(args.collector), registry["packages"], hashes, label_manifest)
    prior_packages, prior_edges, prior_urls, exposed = prior_identities(args.prior_dataset, hashes)
    graph = broad.BroadIdentityGroups(set(packages) | prior_packages, edges | prior_edges, urls | prior_urls)
    exposed_groups = {graph.group_for(subject) for subject in exposed}
    test = broad.latest_safe_cutoff(WINDOW_END)
    dev = broad.development_cutoffs(EXTENDED_CUTOFFS, test)
    validation = dev[-1]
    assignments, evaluation = broad.allocate_groups(
        graph, (p for p, h in histories.items() if broad.active_at(h, validation)),
        (p for p, h in histories.items() if broad.active_at(h, test)), set(sources), exposed_groups, args.seed)
    allocation = [{IDENTITY_GROUP_COLUMN: group, "split": split, "evaluation_package": evaluation.get(group)}
                  for group, split in sorted(assignments.items())]
    output.mkdir(parents=True)
    atomic_bytes(output / "identity-groups.json", broad.canonical(graph.manifest()))
    atomic_bytes(output / "group-allocation.json", broad.canonical(allocation))
    records, eligibility = [], []
    counts = Counter()
    publisher_failures = Counter()
    print(f"Frozen group allocation: {Counter(assignments.values())}; preparing quarterly development landmarks", flush=True)
    for number, (subject, history) in enumerate(sorted(histories.items()), 1):
        group = graph.group_for(subject)
        split = assignments[group]
        active = [c for c in dev if broad.active_at(history, c)]
        counts["active_development_landmarks"] += len(active)
        counts["active_test_landmarks"] += broad.active_at(history, test)
        if split == "train":
            selected = active
        elif evaluation[group] == subject:
            selected = [validation if split == "validation" else test]
        else:
            selected = []
        counts["selected_before_evidence_checks"] += len(selected)
        if not selected:
            continue
        publisher, publisher_at = None, None
        if subject in sources:
            path, digest, publisher_at = sources[subject]
            try:
                payload = json.loads(checked_body(path, digest, hashes))
                publisher = publisher_index(subject, payload)
                counts["publisher_packages_checked"] += 1
            except (OSError, ValueError, KeyError, TypeError) as error:
                # Do not certify a corrupted or unavailable secondary source.
                publisher_failures[type(error).__name__] += 1
        for cutoff in selected:
            entry = {"package_id": subject, IDENTITY_GROUP_COLUMN: group, "split": split, "cutoff_at": cutoff}
            horizon = add_calendar_months(cutoff, 12)
            if broad.boundary_uncertain(history, cutoff):
                entry["disposition"] = "timestamp_precision_boundary_uncertain"
            else:
                tier, reason = evidence_at(history, publisher, cutoff)
                if tier is None:
                    entry["disposition"] = reason
                else:
                    record = {
                        **entry, "repo_group_id": graph.repo_for(subject), "horizon_end_at": horizon,
                        "target": broad.TARGET, "feature_schema": features.SCHEMA_VERSION,
                        "label": broad.observed_label(history, cutoff), "label_evidence": tier,
                        "label_evidence_reason": reason, "maintenance_cessation_inferred": False,
                        "label_available_at": max(seen_at[subject], publisher_at) if tier == broad.VERIFIED else seen_at[subject],
                        "release_feature_coverage": "checked_archive_lifetime",
                        **features.compute_features(history, cutoff),
                    }
                    records.append(record)
                    entry["disposition"] = "included"
                    entry["label_evidence"] = tier
            counts[entry["disposition"]] += 1
            eligibility.append(entry)
        if number % 2000 == 0:
            print(f"Prepared {number}/{len(histories)} histories; {len(records)} supervised rows", flush=True)
    if not records:
        raise ValueError("no supervised release-inactivity rows")
    now = format_utc_timestamp(datetime.now(UTC))
    protocol = {"version": broad.PROTOCOL_VERSION, "target": broad.TARGET, "seed": args.seed,
                "identity_grouping": graph.summary(), "prior_exposed_groups": sorted(exposed_groups),
                "evaluation_as_of": now, "archive_window_end_exclusive": WINDOW_END,
                "development_cutoffs": list(dev), "validation_cutoff": validation, "test_cutoff": test,
                "group_allocation": "20% fixed future test / 20% fixed development validation among independently eligible unexposed groups; remaining groups train",
                "development_split": "same historical development calendar, disjoint groups; every development horizon ends strictly before test cutoff",
                "selection": "evaluation subject chosen before label/feature verification, prefer known publisher source pointer and tie-break by SHA256",
                "training_evidence": "all qualifying observed archive rows plus independently verified windows; conflicting known labels excluded",
                "test_evidence": "verified labels for primary metrics; archive-observed holdout reported separately",
                "identity_limitation": "package identities, checked repository IDs and observed root source URL guards; unobserved repository aliases cannot be certified disjoint",
                "population": "recently active PyPI packages in completed D09 collection batches, no GitHub mapping requirement",
                "target_scope": "no new PyPI version in next 12 months; NOT maintenance cessation",
                "purpose": "retrospective_analysis", "prospective_accuracy_claim_supported": False}
    sets = {s: [r for r in records if r["split"] == s] for s in broad.SPLITS}
    broad.validate_splits(sets, protocol, graph, allocation)
    overrides = {name: pl.Float64 for name in features.FEATURE_NAMES} | {"repo_group_id": pl.String, "label": pl.Int64}
    frame = pl.DataFrame(records, schema_overrides=overrides, infer_schema_length=1000).sort("split", IDENTITY_GROUP_COLUMN, "package_id", "cutoff_at")
    frame.write_parquet(output / "features.parquet")
    for split in broad.SPLITS:
        frame.filter(pl.col("split") == split).write_parquet(output / f"{split}.parquet")
    pl.DataFrame(eligibility, schema_overrides={"label_evidence": pl.String}, infer_schema_length=None).write_parquet(output / "eligibility.parquet")
    atomic_bytes(output / "protocol.json", drive.canonical_json(protocol))
    atomic_bytes(output / "batch-audit.json", drive.canonical_json(batches))
    atomic_bytes(output / "feature-spec.json", drive.canonical_json({"schema": features.SCHEMA_VERSION, "features": list(features.FEATURE_NAMES)}))
    for filename, body in implementation.items():
        path = output / f"implementation-{filename}"
        atomic_bytes(path, body)
        hashes[str(path.resolve())] = sha(body)
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result = {
        "target": broad.TARGET, "feature_schema": features.SCHEMA_VERSION, "generated_at": now,
        "source_review": str(review), "source_batches": totals["batches"], "collected_packages": len(packages),
        "usable_release_histories": len(histories), "distribution_rows": totals["distribution_rows"],
        "verified_mapping_rows": totals["verified_mapping_rows"], "rejected_histories": dict(rejected),
        "publisher_source_pointers": len(sources), "publisher_source_errors": dict(publisher_failures),
        "prepared_rows": len(records), "counts": dict(counts),
        "splits": {s: broad.split_counts(sets[s]) for s in broad.SPLITS},
        "identity_grouping": graph.summary(), "prior_exposed_groups": len(exposed_groups),
        "maintenance_cessation_training_eligible": False, "prospective_accuracy_claim_supported": False,
        "artifact_sha256": {p.name: drive.file_digest(p) for p in output.iterdir() if p.is_file()},
    }
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--labels-dir", type=Path)
    parser.add_argument("--collector", action="append", required=True, help="PLAN=collector root or parent containing member-* roots; repeat per source")
    parser.add_argument("--prior-dataset", type=Path, action="append", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == "__main__":
    main()
