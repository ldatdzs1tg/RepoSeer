from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from scripts import d09_team as team
from scripts import finish_d09_existing as finish
from tests.unit import test_d09_team as fixtures
from tests.unit.test_d09_team import checkpoint, write

prepared_team = fixtures.prepared_team


def options(shared, work, *, preview=False):
    return SimpleNamespace(
        team_root=shared.parent, plan=[shared.name], work_base=work,
        archive_workers=16, plan_only=preview,
    )


def test_queue_skips_complete_checkpoints_and_retains_partial_batches(prepared_team):
    root, shared, plan = prepared_team
    checkpoint(root, 3, pending=True)
    team.publish_batches(root, shared, plan, 2, [3])
    state = finish.load_state(shared)
    assert state["complete"] == {0, 1}
    assert finish.pending_members(state) == [(1, [2, 5]), (2, [3]), (3, [4])]


def test_preview_does_not_start_or_overwrite_running_progress(prepared_team, tmp_path, monkeypatch):
    _, shared, _ = prepared_team
    work = tmp_path / "finish"
    write(work / "progress.json", {"status": "running"})
    monkeypatch.setattr(finish, "run_launcher", lambda *_: pytest.fail("preview started a collector"))
    assert finish.run(options(shared, work, preview=True)) == 0
    assert team.json_file(work / "preview.json")["remaining_batches"] == 4
    assert team.json_file(work / "progress.json") == {"status": "running"}


def test_runs_all_unfinished_members_and_publishes_to_original_plan(prepared_team, tmp_path, monkeypatch):
    root, shared, plan = prepared_team
    checkpoint(root, 3)
    team.publish_batches(root, shared, plan, 2, [3])
    calls = []

    def launch(folder, member, work, workers):
        calls.append(member)
        assert folder == shared and workers == 16
        assert work == tmp_path / "finish" / shared.name / f"member-{member:02d}"
        for index in plan["assignments"][str(member)]:
            checkpoint(root, index)
        team.publish_batches(root, shared, plan, member, plan["assignments"][str(member)])
        return 0

    monkeypatch.setattr(finish, "run_launcher", launch)
    work = tmp_path / "finish"
    assert finish.run(options(shared, work)) == 0
    assert calls == [1, 3]
    result = team.json_file(work / "progress.json")
    assert result["status"] == "completed"
    assert result["completed_batches"] == 6 and result["remaining_batches"] == 0


def test_fresh_remote_owner_is_preserved_and_stale_or_same_instance_can_resume(tmp_path):
    now = datetime.now(UTC)
    heartbeat = {"state": "running", "updated_at": now.isoformat(), "instance_id": "other"}
    assert finish.remotely_active(heartbeat, tmp_path, now)
    assert not finish.remotely_active(heartbeat, tmp_path, now + timedelta(minutes=11))
    write(tmp_path / ".d09-team-session.json", {"instance_id": "other"})
    assert not finish.remotely_active(heartbeat, tmp_path, now)
    with team.run_lock(tmp_path):
        assert finish.remotely_active(heartbeat, tmp_path, now)


def test_invalid_checkpoint_publisher_is_rejected(prepared_team):
    root, shared, plan = prepared_team
    checkpoint(root, 4)
    team.publish_batches(root, shared, plan, 1, [4])
    with pytest.raises(ValueError, match="does not own"):
        finish.load_state(shared)


def test_missing_seed_checkpoint_is_not_silently_treated_as_complete(prepared_team, monkeypatch):
    _, shared, _ = prepared_team
    monkeypatch.setattr(finish, "best_checkpoints", lambda *_: {})
    with pytest.raises(ValueError, match="seed checkpoint is unavailable"):
        finish.load_state(shared)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_unfinished_or_failed_launcher_never_reports_success(prepared_team, tmp_path, monkeypatch, exit_code):
    _, shared, _ = prepared_team
    monkeypatch.setattr(finish, "run_launcher", lambda *_: exit_code)
    work = tmp_path / "finish"
    with pytest.raises(ValueError, match="no further progress|Member launcher stopped"):
        finish.run(options(shared, work))
    result = team.json_file(work / "progress.json")
    assert result["status"] == "needs_attention" and result["remaining_batches"] == 4


def test_existing_matching_local_work_is_reused(prepared_team, tmp_path):
    _, shared, plan = prepared_team
    work_base = tmp_path / "finish"
    saved = tmp_path / "old-collector/member-01"
    write(saved / ".d09-team.json", {"plan_id": plan["plan_id"], "member": 1})
    assert finish.work_directory(finish.load_state(shared), 1, work_base) == saved


def test_interrupt_requests_checkpointed_stop_and_waits_for_child(tmp_path, monkeypatch):
    stopped = []

    class Child:
        done = False

        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt
            self.done = True
            return 0

        def poll(self):
            return 0 if self.done else None

    child = Child()
    monkeypatch.setattr(finish.subprocess, "Popen", lambda *_: child)
    monkeypatch.setattr(team, "request_stop", lambda args: stopped.append(args.work_dir))
    with pytest.raises(KeyboardInterrupt):
        finish.run_launcher(tmp_path / "shared", 1, tmp_path / "work", 16)
    assert child.done and stopped == [tmp_path / "work"]
