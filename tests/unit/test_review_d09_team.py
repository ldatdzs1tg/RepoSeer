from types import SimpleNamespace

import pytest
from scripts import d09_team as team
from scripts import review_d09_team as review
from scripts import run_d09_drive as drive
from scripts.build_d09_reviewed import load_universe
from tests.unit.test_d09_team import checkpoint, source_run
from tools.coordination._common import atomic_bytes

from reposeer.exceptions import RateLimitExceededError


def checked_batch(root, index, pending=False):
    batch = checkpoint(root, index, pending=pending)
    path = batch / "verification/mapping_evidence.jsonl"
    rows = review.parse_rows(path.read_bytes())
    rows[0]["cutoff_at"] = "2020-03-31T23:59:59.999Z"
    body = drive.jsonl(rows)
    path.write_bytes(body)
    summary = team.json_file(batch / "verification/summary.json")
    summary["content_sha256"] = drive.digest(body)
    (batch / "verification/summary.json").write_bytes(drive.canonical_json(summary))
    return batch


@pytest.fixture
def published_plans(tmp_path, monkeypatch):
    original = source_run(tmp_path / "original")
    checked_batch(original, 0)
    checked_batch(original, 1, pending=True)
    checked_batch(original, 3)
    extra = source_run(tmp_path / "extra", count=7)
    checked_batch(extra, 0)
    client = tmp_path / "README.md"
    client.write_text("fixture")
    monkeypatch.setattr(team, "runtime_files", lambda: {"README.md": client})
    base = tmp_path / "shared"
    for name, root, first, last in (
        ("plan-a", original, 1, 3),
        ("plan-b", original, 4, 6),
        ("plan-c", extra, 1, 1),
    ):
        team.initialize(
            SimpleNamespace(
                shared_dir=base / name,
                source_run=root,
                inventory_dir=root / "inventory",
                members=2,
                start_batch=first,
                stop_after_batches=last,
            )
        )
    calls = []

    def audit(args):
        calls.append(args.run_dir)
        args.output_dir.mkdir(parents=True, exist_ok=False)
        completed, _ = review.audit.completed_batches(args.run_dir)
        rows = []
        sources = {}
        for batch, _ in completed:
            key = min(load_universe(batch))
            rows.append(
                {
                    "package_id": key[0],
                    "cutoff_at": key[1],
                    "mapping_status": "mapping_sources_matched",
                    "disposition": "review_missing",
                }
            )
            path = batch / "cohort.json"
            sources[str(path)] = drive.file_digest(path)
        result = {
            "status": "not_train_ready",
            "counts": {"completed_batches": len(completed), "strict_rows": 0},
        }
        atomic_bytes(args.output_dir / "summary.json", drive.canonical_json(result))
        atomic_bytes(
            args.output_dir / "input-manifest.json",
            drive.canonical_json({"sha256_by_path": sources}),
        )
        atomic_bytes(args.output_dir / "eligibility.jsonl", drive.jsonl(rows))
        atomic_bytes(
            args.output_dir / "official-leads.jsonl",
            drive.jsonl([{"package_id": "pypi:p0", "evidence": "same notice"}]),
        )
        return result

    monkeypatch.setattr(review.audit, "run", audit)
    options = SimpleNamespace(
        team_root=base,
        output_dir=tmp_path / "report",
        publisher_cache_dir=tmp_path / "publisher-cache",
        skip_publisher_discovery=False,
    )
    return options, original, calls


def test_all_plans_include_pending_but_publisher_search_runs_once_per_registry(
    published_plans, monkeypatch
):
    args, original, audits = published_plans
    searches = []

    def search(group, cache):
        searches.append(set(group["gathered"]))
        return {"status": "complete"}, [
            {"package_id": "pypi:p0", "label": None, "excerpt": "same publisher notice"}
        ]

    monkeypatch.setattr(review, "publisher_notices", search)
    result = review.run(args)
    assert result["status"] == "ready_for_review"
    assert result["totals"]["plans"] == 3
    assert result["totals"]["cohorts"] == len(searches) == 2
    assert result["totals"]["completed_batches"] == 3
    assert result["totals"]["unfinished_checkpoints"] == 1
    assert result["totals"]["batches_without_ready_checkpoint"] == 3
    assert result["totals"]["gathered_packages"] == 3
    assert result["totals"]["registry_packages"] == 7
    assert result["totals"]["official_leads"] == result["totals"]["publisher_notices"] == 1
    assert result["totals"]["verified_package_cutoff_mappings"] == 2
    candidates = review.parse_rows((args.output_dir / "review-candidates.jsonl").read_bytes())
    pending_subject = team.json_file(original / "batches/batch-00001/cohort.json")["packages"][0][
        "package_id"
    ]
    pending = next(r for r in candidates if r["package_id"] == pending_subject)
    assert not pending["observations"][0]["audit_checked"]
    assert pending["label"] is None
    review.run(args)
    assert len(audits) == 3


def test_snapshot_uses_captured_bundle_even_when_publisher_has_newer_work(published_plans):
    args, original, _ = published_plans
    args.output_dir.mkdir()
    saved = review.capture(args.team_root, args.output_dir)
    entry = next(r for r in saved["plans"] if r["name"] == "plan-a")
    batch = original / "batches/batch-00001"
    path = batch / "verification/mapping_evidence.jsonl"
    rows = review.parse_rows(path.read_bytes())
    rows[0]["status"] = "mapping_sources_matched"
    body = drive.jsonl(rows)
    path.write_bytes(body)
    summary = team.json_file(batch / "verification/summary.json")
    summary.update(content_sha256=drive.digest(body), statuses={"mapping_sources_matched": 1})
    (batch / "verification/summary.json").write_bytes(drive.canonical_json(summary))
    shared = args.team_root / "plan-a"
    team.publish_batches(original, shared, team.load_plan(shared), 0, [1])
    root = review.snapshot(entry, args.output_dir)
    assert team.json_file(root / "batches/batch-00001/verification/summary.json")["statuses"] == {
        "archive_download_pending": 1
    }


def test_publisher_quota_keeps_audits_and_can_resume(published_plans, monkeypatch):
    args, _, audits = published_plans

    def quota(*args):
        raise RateLimitExceededError("quota", reset_timestamp=12345)

    monkeypatch.setattr(review, "publisher_notices", quota)
    result = review.run(args)
    assert result["status"] == "needs_attention"
    assert (args.output_dir / "REPORT.md").exists()
    assert all(c["retry_after_epoch"] == 12345 for c in result["cohorts"].values())
    monkeypatch.setattr(review, "publisher_notices", lambda *args: ({"status": "complete"}, []))
    assert review.run(args)["status"] == "ready_for_review"
    assert len(audits) == 3


def test_combined_registry_rejects_conflicting_package_history(tmp_path):
    groups = {}
    for i, date in enumerate(("2018-01-01", "2019-01-01")):
        root = tmp_path / str(i)
        packages = {"pypi:p0": {"first_upload_at": date}}
        atomic_bytes(
            root / "historical-registry.json",
            drive.canonical_json(
                {
                    "packages": packages,
                    "packages_sha256": drive.digest(drive.canonical_json(packages)),
                }
            ),
        )
        groups[str(i)] = {"run_dir": root}
    with pytest.raises(ValueError, match="registries disagree"):
        review.merge_registry(groups, tmp_path)
    assert not (tmp_path / "combined-model-registry.json").exists()
