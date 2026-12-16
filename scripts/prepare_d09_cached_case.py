"""Build unlabeled D09 snapshots using audited local source bodies."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from scripts import run_d09_drive as drive
from scripts.build_d09_reviewed import build_reviewed
from scripts.discover_d09_repo_notices import checked_targets
from scripts.expand_release_publisher_verification import available_projects
from scripts.prepare_d09_activity_signals import audited_mappings, read_checked
from scripts.prepare_d09_model_a import build_target
from scripts.prepare_release_inactivity_broad import (
    checked_distributions,
    collector_roots,
    load_json,
)
from tools.coordination._common import atomic_bytes

from reposeer.contracts.identity import format_utc_timestamp, package_id
from reposeer.storage.features.parquet import FeatureStorage


def prepare_case(output, key, candidate, package, batch, project_input, hashes):
    root, expected = batch
    history, history_receipt = {}, None
    bodies = {path: read_checked(root / path, digest, hashes) for path, digest in expected.items()
              if path.name.startswith("distributions") and path.suffix in (".json", ".jsonl")
              and path.parts[0].startswith("shard-")}
    for shard in sorted({p.parent.parent for p in bodies if p.suffix == ".json"}):
        names, rows, _, _ = checked_distributions(shard, bodies)
        if not any(package_id(n) == key[0] for n in names):
            continue
        receipts = [json.loads(bodies[p]) for p in sorted(bodies) if p.parent.parent == shard and p.suffix == ".json"]
        history_receipt = receipts[0]
        for row in rows:
            if package_id(row["name"]) != key[0]:
                continue
            old = history.get(row["version"])
            if old is None or row["uploaded_at"] < old["uploaded_at"]:
                history[row["version"]] = row
            elif row["uploaded_at"] == old["uploaded_at"] and row["sha256"] != old["sha256"]:
                raise ValueError("conflicting first artifact")
    if history_receipt is None or not history or min(r["uploaded_at"] for r in history.values()) != package["first_upload_at"]:
        raise ValueError("checked release history absent or incomplete")
    for source in (candidate["pypi_source"], candidate["archive_source"]):
        path = Path("verification") / source["path"]
        if expected.get(path) != source["content_sha256"]:
            raise ValueError("mapping evidence source is not audited")
        read_checked(root / path, source["content_sha256"], hashes)

    _, filename, digest = project_input
    project_path = Path(filename)
    receipt = json.loads((project_path.parent / "receipt.json").read_bytes())
    project = json.loads(read_checked(project_path, digest, hashes))
    now = format_utc_timestamp(datetime.now(UTC))
    output.mkdir(parents=True)
    target, checks = build_target(candidate, package, list(history.values()), history_receipt, project, receipt,
                                  now, census_dir=output / "censuses")
    if not all(checks.values()):
        raise ValueError("the case lacks complete matched cutoff and horizon release censuses")
    for p in (output / "censuses").glob("*.json"):
        hashes[str(p.resolve())] = drive.file_digest(p)
    row = target.model_dump()
    snapshots, labels, strict, eligibility = build_reviewed({key: package["first_upload_at"]}, [row], now)
    if strict.height:
        raise ValueError("cached preparation must not create an outcome")
    directory = output / "reviewed"
    directory.mkdir()
    for name, frame in (("repository_package_snapshots.parquet", snapshots), ("package_labels.parquet", labels)):
        FeatureStorage().save_features(directory / name, frame)
    atomic_bytes(directory / "eligibility.json", drive.canonical_json(eligibility))
    atomic_bytes(output / "reviews.jsonl", drive.jsonl([row]))
    atomic_bytes(output / "source-manifest.json", drive.canonical_json(hashes))
    result = {"status": "prepared", "purpose": "retrospective_analysis", "reviewed_at": now,
              "strict_rows": 0, "strict_class_counts": {"0": 0, "1": 0}, "complete_release_censuses": 1,
              "reviewed_directories": [str(directory.resolve())], "snapshot_inputs": 1,
              "artifact_hashes": {str(p.resolve()): drive.file_digest(p) for p in directory.iterdir()},
              "reviews_sha256": drive.file_digest(output / "reviews.jsonl"),
              "source_manifest_sha256": drive.file_digest(output / "source-manifest.json"), "census_checks": checks}
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def run(args):
    output = args.output_dir.resolve()
    if output.exists():
        raise ValueError("choose a fresh cached preparation directory")
    target_file = getattr(args, "targets", None)
    hashes = {}
    if target_file is None:
        cases = {(args.package, args.cutoff): None}
    else:
        target_file = target_file.resolve()
        targets = checked_targets(target_file, [])
        hashes[str(target_file)] = drive.file_digest(target_file)
        cases = {
            (row["package_id"], row["cutoff_at"]): row["repo_group_id"] for row in targets
        }
    review = args.review_dir.resolve()
    mapping, batches = audited_mappings(review, collector_roots(args.collector), hashes)
    registry = load_json(review / "combined-model-registry.json", hashes)
    packages = registry["packages"]
    if drive.digest(drive.canonical_json(packages)) != registry["packages_sha256"]:
        raise ValueError("combined registry checksum differs")
    selected_batches = {}
    for root, expected, rows in batches:
        for row in rows:
            key = row["package_id"], row["cutoff_at"]
            if key in cases and row["status"] == "mapping_sources_matched":
                selected_batches.setdefault(key, (root, expected))
    available, _ = available_projects(
        {subject for subject, _ in cases}, [p.resolve() for p in args.project_cache_root], hashes
    )

    def prepare(key, expected_repo, destination):
        subject, _ = key
        candidate = mapping.get(key)
        if candidate is None or key not in selected_batches:
            raise ValueError("no audited mapping for the selected cutoff")
        if expected_repo is not None and candidate["repo_id"] != expected_repo:
            raise ValueError("target repository differs from the audited mapping")
        if subject not in available:
            raise ValueError("no checked official project response")
        return prepare_case(destination, key, candidate, packages[subject], selected_batches[key],
                            available[subject], hashes.copy())

    if target_file is None:
        return prepare((args.package, args.cutoff), None, output)

    output.mkdir(parents=True)
    reports = []
    for key, expected_repo in cases.items():
        subject, cutoff = key
        stamp = drive.digest(cutoff.encode())[:12]
        destination = output / subject.removeprefix("pypi:") / stamp
        case = {"package_id": subject, "cutoff_at": cutoff, "repo_group_id": expected_repo}
        try:
            prepare(key, expected_repo, destination)
        except (OSError, ValueError, KeyError) as error:
            case.update(status="incomplete", reason=str(error))
        else:
            case.update(status="prepared", prepared_dir=str(destination))
        print(json.dumps(case), flush=True)
        reports.append(case)
    result = {
        "targets": len(reports),
        "prepared": sum(row["status"] == "prepared" for row in reports),
        "labels_assigned": 0,
        "reports": reports,
    }
    atomic_bytes(output / "summary.json", drive.canonical_json(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--collector", action="append", required=True)
    parser.add_argument("--project-cache-root", action="append", required=True, type=Path)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--package")
    target.add_argument("--targets", type=Path, help="Existing notice target JSONL")
    parser.add_argument("--cutoff")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    if (args.package is None) != (args.cutoff is None):
        parser.error("--package and --cutoff must be used together")
    print(json.dumps(run(args), indent=2))


if __name__ == "__main__":
    main()
