"""Snapshot every shared D09 plan and create one provenance-preserving review folder."""

import argparse
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from scripts import audit_d09_readiness as audit
from scripts import d09_team as team
from scripts import discover_d09_outcomes as publisher
from scripts import run_d09_drive as drive
from scripts.build_d09_reviewed import load_universe
from scripts.collect_d09_batch import parse_rows
from scripts.collect_d09_pilot import stored_source_matches
from scripts.d09_notice_signals import PUBLISHER_NOTICE_PHRASES
from scripts.d09_team_store import filesystem_path, ready_bundles, ready_manifest, safe_name
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import add_calendar_months
from reposeer.exceptions import HTTPClientError, RateLimitExceededError


def capture(team_root, output):
    path = output / "inputs.json"
    if path.exists():
        saved = team.json_file(path)
        if saved["team_root"] != str(team_root.absolute()):
            raise ValueError("resume with the original shared team folder")
        return saved
    plans, unavailable = [], []
    for shared in sorted(team_root.iterdir()):
        if not shared.is_dir() or not (shared / "team-plan.json").exists():
            continue
        try:
            plan = team.load_plan(shared)
            selected = team.best_batches(shared, plan)
        except (OSError, ValueError) as error:
            unavailable.append({"plan": shared.name, "error": str(error)})
            continue
        bundles = {
            str(index): {
                "path": directory.relative_to(shared).as_posix(),
                "manifest_sha256": drive.digest(drive.canonical_json(manifest)),
                "complete": manifest["metadata"]["complete"],
            }
            for index, (directory, manifest) in selected.items()
        }
        plans.append(
            {"name": shared.name, "shared_dir": str(shared), "plan": plan, "bundles": bundles}
        )
    if not plans:
        raise ValueError("no ready D09 team plans are available")
    saved = {
        "captured_at": team.now(),
        "team_root": str(team_root.absolute()),
        "plans": plans,
        "unavailable_plans": unavailable,
    }
    atomic_bytes(path, drive.canonical_json(saved))
    return saved


def snapshot(entry, output, include_archive_cache=False):
    directory = output / "plans" / entry["name"] / "snapshot"
    ready = directory.parent / "snapshot-ready.json"
    if ready.exists():
        if include_archive_cache:
            team.pull_cache(Path(entry["shared_dir"]), directory, entry["plan"])
        return directory
    shared, plan = Path(entry["shared_dir"]), entry["plan"]
    selected = {}
    for index, pinned in entry["bundles"].items():
        source = shared / safe_name(pinned["path"])
        manifest = ready_manifest(source)
        if drive.digest(drive.canonical_json(manifest)) != pinned["manifest_sha256"]:
            raise ValueError("a captured checkpoint manifest changed")
        selected[int(index)] = source, manifest
    directory.mkdir(parents=True, exist_ok=True)
    team.install_bootstrap(shared, directory, plan)
    cache_index = directory.parent / "archive-cache-index.json"
    if not cache_index.exists():
        caches = [
            {"source": str(path), "manifest": manifest}
            for path, manifest in ready_bundles(shared / "cache")
            if team.same_plan(manifest["metadata"], plan)
        ]
        atomic_bytes(cache_index, drive.canonical_json(caches))
    # Batch bundles already retain every source proof required by the audit.
    if include_archive_cache:
        team.pull_cache(shared, directory, plan)
    for index in sorted(selected):
        print(f"Restoring {entry['name']} batch {index + 1}", flush=True)
        team.restore_batches(shared, directory, plan, [index], selected=selected)
    atomic_bytes(
        ready, drive.canonical_json({"plan_id": plan["plan_id"], "bundles": entry["bundles"]})
    )
    return directory


def audit_snapshot(root, directory, completed):
    if not completed:
        return None, {"status": "no_completed_batches", "counts": {}}
    saved = directory / "audit-ready.json"
    if saved.exists():
        record = team.json_file(saved)
        result = Path(record["directory"])
        manifest = team.json_file(result / "input-manifest.json")
        if any(drive.file_digest(Path(p)) != sha for p, sha in manifest["sha256_by_path"].items()):
            raise ValueError("an audited snapshot source changed")
        if drive.file_digest(result / "summary.json") != record["summary_sha256"]:
            raise ValueError("a saved audit summary changed")
        return result, team.json_file(result / "summary.json")
    destination = directory / "audit"
    if destination.exists():
        destination = directory / f"audit-retry-{uuid.uuid4().hex[:8]}"
    result = audit.run(
        SimpleNamespace(
            run_dir=root,
            inventory_dir=root / "team-inventory",
            output_dir=destination,
            reviews=[],
            as_of=None,
            source_checks=None,
            sample_per_split=100,
        )
    )
    atomic_bytes(
        saved,
        drive.canonical_json(
            {
                "directory": str(destination.resolve()),
                "summary_sha256": drive.file_digest(destination / "summary.json"),
            }
        ),
    )
    return destination, result


def merge_registry(groups, output):
    packages, sources = {}, []
    for group in groups.values():
        path = group["run_dir"] / "historical-registry.json"
        registry = team.json_file(path)
        if drive.digest(drive.canonical_json(registry["packages"])) != registry["packages_sha256"]:
            raise ValueError("a cohort registry checksum differs")
        for subject, package in registry["packages"].items():
            if subject in packages and packages[subject] != package:
                raise ValueError(f"cohort registries disagree about {subject}")
            packages[subject] = package
        sources.append({"path": str(path.resolve()), "sha256": drive.file_digest(path)})
    result = {
        "purpose": "model_a_sample_assembly",
        "packages": packages,
        "packages_sha256": drive.digest(drive.canonical_json(packages)),
        "source_registries": sources,
    }
    atomic_bytes(output / "combined-model-registry.json", drive.canonical_json(result))
    return len(packages)


def add_evidence(index, row, origin):
    key = drive.digest(drive.canonical_json(row))
    item = index.setdefault(key, {"record": row, "origins": []})
    if origin not in item["origins"]:
        item["origins"].append(origin)


def catalog(entry, root, audit_dir, candidates, leads, gathered):
    checked = {}
    if audit_dir:
        checked = {
            (r["package_id"], r["cutoff_at"]): r
            for r in parse_rows((audit_dir / "eligibility.jsonl").read_bytes())
        }
    for raw_index, pinned in entry["bundles"].items():
        batch = root / "batches" / f"batch-{int(raw_index):05d}"
        origin = {"plan": entry["name"], "batch": int(raw_index) + 1, "path": str(batch.resolve())}
        gathered.update(r["package_id"] for r in team.json_file(batch / "cohort.json")["packages"])
        mappings = {}
        summary_path = batch / "verification/summary.json"
        if summary_path.exists():
            receipt = team.json_file(summary_path)
            if not stored_source_matches(batch / "verification", receipt):
                raise ValueError("snapshot mapping evidence checksum differs")
            mappings = {
                (r["package_id"], r["cutoff_at"]): r["status"]
                for r in parse_rows((batch / "verification" / receipt["path"]).read_bytes())
            }
        for key in load_universe(batch):
            row = candidates.setdefault(
                key,
                {
                    "package_id": key[0],
                    "cutoff_at": key[1],
                    "horizon_end_at": add_calendar_months(key[1], 12),
                    "observations": [],
                    "label": None,
                },
            )
            row["observations"].append(
                {
                    **origin,
                    "batch_complete": pinned["complete"],
                    "audit_checked": key in checked,
                    "mapping_status": checked.get(key, {}).get(
                        "mapping_status", mappings.get(key, "no_single_id_candidate")
                    ),
                    "disposition": checked.get(key, {}).get(
                        "disposition",
                        "verification_pending" if not pinned["complete"] else "audit_required",
                    ),
                }
            )
        if not pinned["complete"] or audit_dir is None:
            _, material = audit.mirror_material(batch, {})
            for row in material:
                add_evidence(leads, row, origin)
    if audit_dir:
        for row in parse_rows((audit_dir / "official-leads.jsonl").read_bytes()):
            add_evidence(
                leads, row, {"plan": entry["name"], "path": str(audit_dir / "official-leads.jsonl")}
            )


def publisher_notices(group, cache_root):
    subjects = sorted(group["gathered"])
    if not subjects:
        return {"status": "no_gathered_packages"}, []
    registry = group["run_dir"] / "historical-registry.json"
    scope = drive.jsonl({"package_id": subject} for subject in subjects)
    key = drive.digest(
        drive.canonical_json(
            {
                "registry": drive.file_digest(registry),
                "targets": drive.digest(scope),
                "phrases": sorted(PUBLISHER_NOTICE_PHRASES),
                "publisher_code": drive.file_digest(Path(publisher.__file__)),
            }
        )
    )
    directory = filesystem_path(cache_root.absolute()) / key
    atomic_bytes(directory / "targets.jsonl", scope)
    result = publisher.run(
        SimpleNamespace(
            run_dir=group["run_dir"],
            output_dir=directory,
            targets=directory / "targets.jsonl",
            include_newer=True,
            max_shards=0,
            headlines=False,
        )
    )
    return {"status": "complete", "cache_dir": str(directory), **result}, parse_rows(
        (directory / "publisher-notices.jsonl").read_bytes()
    )


def render(result):
    captured = datetime.fromisoformat(result["captured_at"].replace("Z", "+00:00"))
    local_captured = captured.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# All-member D09 review",
        "",
        f"Captured: {local_captured} Vietnam time (UTC+7)",
        "",
        "| Plan | Scope | Completed | Unfinished checkpoint | No ready checkpoint | Audit |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in result["plans"]:
        audit_label = {
            "not_train_ready": "Checked; labels needed",
            "passes_basic_split_checks": "Checked",
            "no_completed_batches": "No completed batches",
            "failed": "Needs attention",
        }.get(row["audit_status"], row["audit_status"])
        lines.append(
            f"| {row['name']} | {row['scope']} | {row['completed']} | {row['pending']} | {row['unavailable']} | {audit_label} |"
        )
    lines += ["", "## Combined inventory", ""]
    lines += [f"- {key.replace('_', ' ')}: {value}" for key, value in result["totals"].items()]
    lines += [
        "",
        "## Review files",
        "",
        "- `review-candidates.jsonl`: unique package-cutoffs with their source locations and audit status.",
        "- `official-leads.jsonl`: deduplicated repository evidence with origins.",
        "- `publisher-notices.jsonl`: deduplicated publisher evidence with origins.",
        "- `combined-model-registry.json`: checked registry union for later sample assembly.",
        "- `plans/`: separate snapshots and audits. Incomplete batches are retained but not counted as verified.",
        "- `plans/*/archive-cache-index.json`: shared download-cache references. The batch evidence needed for review is copied locally; the broader cache is copied only when requested.",
        "",
        "No outcome labels are inferred. Review and approval are still required before feature preparation and training.",
        "Only ready shared checkpoints are visible here; work that has not synced from another computer is unavailable.",
        "",
        "## Publisher discovery",
        "",
    ]
    for row in result["cohorts"].values():
        lines.append(f"- {', '.join(row['plans'])}: {row['status']}")
    if result["unavailable_plans"]:
        lines += ["", "## Plans without a ready setup", ""] + [
            f"- {row['plan']}: {row['error']}" for row in result["unavailable_plans"]
        ]
    if result["errors"]:
        lines += ["", "## Items needing attention", ""] + [f"- {e}" for e in result["errors"]]
    return "\n".join(lines) + "\n"


def run(args):
    output = filesystem_path(args.output_dir.absolute())
    output.mkdir(parents=True, exist_ok=True)
    with team.run_lock(output):
        inputs = capture(args.team_root, output)
        plans, groups, candidates, leads, notices, errors = [], {}, {}, {}, {}, []
        completed, available, expected = set(), set(), set()
        for entry in inputs["plans"]:
            name, plan, pinned = entry["name"], entry["plan"], entry["bundles"]
            print(f"Snapshotting {name}: {len(pinned)} available batches", flush=True)
            row = {
                "name": name,
                "scope": plan["batch_limit"] - plan.get("batch_start", 0),
                "completed": sum(r["complete"] for r in pinned.values()),
                "pending": sum(not r["complete"] for r in pinned.values()),
                "unavailable": plan["batch_limit"] - plan.get("batch_start", 0) - len(pinned),
                "audit_status": "pending",
            }
            plans.append(row)
            cohort = plan["targets_sha256"]
            expected.update(
                (cohort, i, plan["batch_hashes"][i])
                for i in range(plan.get("batch_start", 0), plan["batch_limit"])
            )
            try:
                root = snapshot(entry, output, getattr(args, "include_archive_cache", False))
                available.update((cohort, int(i), plan["batch_hashes"][int(i)]) for i in pinned)
                completed.update(
                    (cohort, int(i), plan["batch_hashes"][int(i)])
                    for i, r in pinned.items()
                    if r["complete"]
                )
                registry = team.json_file(root / "historical-registry.json")
                key = registry["packages_sha256"]
                group = groups.setdefault(key, {"run_dir": root, "gathered": set(), "plans": []})
                group["plans"].append(name)
                audit_dir = None
                try:
                    audit_dir, result = audit_snapshot(root, root.parent, row["completed"])
                    row.update(
                        audit_status=result["status"],
                        audit_dir=str(audit_dir) if audit_dir else None,
                        counts=result["counts"],
                    )
                except (OSError, ValueError, KeyError, TypeError) as error:
                    row["audit_status"] = "failed"
                    errors.append(f"{name}: audit: {error}")
                catalog(entry, root, audit_dir, candidates, leads, group["gathered"])
            except (OSError, ValueError, KeyError, TypeError) as error:
                row["audit_status"] = "failed"
                errors.append(f"{name}: snapshot/catalog: {error}")
        registry_packages = 0
        try:
            registry_packages = merge_registry(groups, output)
        except (OSError, ValueError, KeyError) as error:
            errors.append(f"Registry merge: {error}")
        cohort_results = {}
        for key, group in groups.items():
            if args.skip_publisher_discovery:
                cohort_results[key] = {"status": "not_requested", "plans": group["plans"]}
                continue
            print(
                f"Publisher discovery for {len(group['gathered'])} packages across {group['plans']}",
                flush=True,
            )
            try:
                result, found = publisher_notices(group, args.publisher_cache_dir)
                cohort_results[key] = {**result, "plans": group["plans"]}
                for row in found:
                    add_evidence(notices, row, {"cohort": key, "plans": group["plans"]})
            except (OSError, ValueError, KeyError, HTTPClientError) as error:
                result = {"status": "pending", "plans": group["plans"], "error": str(error)}
                if isinstance(error, RateLimitExceededError):
                    result["retry_after_epoch"] = error.reset_timestamp
                cohort_results[key] = result
                errors.append(f"Publisher discovery {key[:12]}: {error}")
        atomic_bytes(
            output / "review-candidates.jsonl",
            drive.jsonl(candidates[k] for k in sorted(candidates)),
            immutable=False,
        )
        atomic_bytes(
            output / "official-leads.jsonl",
            drive.jsonl(leads[k] for k in sorted(leads)),
            immutable=False,
        )
        atomic_bytes(
            output / "publisher-notices.jsonl",
            drive.jsonl(notices[k] for k in sorted(notices)),
            immutable=False,
        )
        result = {
            "status": "needs_attention"
            if errors or inputs["unavailable_plans"]
            else (
                "audited_without_publisher" if args.skip_publisher_discovery else "ready_for_review"
            ),
            "captured_at": inputs["captured_at"],
            "generated_at": team.now(),
            "plans": plans,
            "totals": {
                "plans": len(plans),
                "cohorts": len(groups),
                "planned_batches": len(expected),
                "completed_batches": len(completed),
                "unfinished_checkpoints": len(available - completed),
                "batches_without_ready_checkpoint": len(expected - available),
                "gathered_packages": len(
                    {p for group in groups.values() for p in group["gathered"]}
                ),
                "registry_packages": registry_packages,
                "review_candidates": len(candidates),
                "verified_package_cutoff_mappings": sum(
                    any(
                        o["audit_checked"] and o["mapping_status"] == "mapping_sources_matched"
                        for o in row["observations"]
                    )
                    for row in candidates.values()
                ),
                "official_leads": len(leads),
                "publisher_notices": len(notices),
                "outcome_labels_assigned": 0,
            },
            "cohorts": cohort_results,
            "unavailable_plans": inputs["unavailable_plans"],
            "errors": errors,
        }
        write_json_atomic(output / "summary.json", result)
        atomic_bytes(output / "REPORT.md", render(result).encode(), immutable=False)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--publisher-cache-dir", type=Path, required=True)
    parser.add_argument("--skip-publisher-discovery", action="store_true")
    parser.add_argument("--include-archive-cache", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"All-member review stopped; saved snapshots are preserved: {error}\n")
    print(
        json.dumps(
            {
                "status": result["status"],
                **result["totals"],
                "report": str(args.output_dir / "REPORT.md"),
            },
            indent=2,
        )
    )
    return 2 if result["status"] == "needs_attention" else 0


if __name__ == "__main__":
    raise SystemExit(main())
