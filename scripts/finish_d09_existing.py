"""Run unfinished members of existing D09 plans sequentially on this computer."""

import argparse
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from scripts import d09_team as team
from scripts.d09_team_store import SyncPending, ready_manifest

from reposeer.collection.persistence import write_json_atomic

DEFAULT_PLANS = (
    "model-a-team-v1",
    "model-a-extra-101-218-v1",
    "model-a-outside-team-v1",
)


def best_checkpoints(shared, plan):
    """Apply the existing checkpoint checks with concurrent metadata reads."""
    paths = sorted(p.parent for p in (shared / "batches").glob("batch-*/*/READY.json"))
    accepted = team.accepted_plan_ids(plan)

    def read(path):
        try:
            return path, ready_manifest(path)
        except SyncPending:
            return path, None

    best = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        for path, manifest in pool.map(read, paths):
            if manifest is None or manifest["metadata"].get("plan_id") not in accepted:
                continue
            metadata = manifest["metadata"]
            index, member = metadata["batch_index"], metadata["member"]
            assigned = (
                range(plan.get("batch_start", 0), plan["batch_limit"])
                if member == 0
                else plan["assignments"].get(str(member), [])
            )
            if index not in assigned:
                raise ValueError("checkpoint publisher does not own this batch")
            key = (metadata["complete"], metadata["verified_rows"], manifest["published_at"])
            if index not in best or key > best[index][0]:
                best[index] = key, path, manifest
    return best


def load_state(shared):
    plan = team.load_plan(shared)
    best = best_checkpoints(shared, plan)
    complete = {i for i, (_, _, m) in best.items() if m["metadata"]["complete"]}
    heartbeats = {}
    for member in plan["assignments"]:
        path = shared / "members" / f"member-{int(member):02d}.json"
        try:
            heartbeats[member] = team.json_file(path)
        except (FileNotFoundError, json.JSONDecodeError):
            heartbeats[member] = {"state": "not_started"}
    scope = set(range(plan.get("batch_start", 0), plan["batch_limit"]))
    assignable = {i for indices in plan["assignments"].values() for i in indices}
    if scope - complete - assignable:
        raise ValueError(f"{shared.name}: a completed seed checkpoint is unavailable; restore it first")
    return {"shared": shared, "plan": plan, "complete": complete, "heartbeats": heartbeats}


def pending_members(state):
    return [
        (int(member), sorted(set(indices) - state["complete"]))
        for member, indices in sorted(state["plan"]["assignments"].items(), key=lambda x: int(x[0]))
        if set(indices) - state["complete"]
    ]


def work_directory(state, member, work_base):
    default = work_base / state["shared"].name / f"member-{member:02d}"
    accepted = team.accepted_plan_ids(state["plan"])
    paths = [default / ".d09-team.json"]
    paths += sorted(work_base.glob("*/member-*/.d09-team.json"))
    paths += sorted(work_base.parent.glob("*/member-*/.d09-team.json"))
    for marker in dict.fromkeys(paths):
        if marker.is_file():
            saved = team.json_file(marker)
            if saved.get("member") == member and saved.get("plan_id") in accepted:
                return marker.parent
    return default


def remotely_active(heartbeat, work, now=None):
    if heartbeat.get("state") != "running":
        return False
    updated = datetime.fromisoformat(heartbeat["updated_at"].replace("Z", "+00:00"))
    if (now or datetime.now(UTC)) - updated >= timedelta(minutes=10):
        return False
    session = work / ".d09-team-session.json"
    if session.is_file() and team.json_file(session).get("instance_id") == heartbeat.get("instance_id"):
        if (work / "run.lock").is_file():
            try:
                with team.run_lock(work):
                    pass
            except (OSError, ValueError):
                return True
        return False
    return True


def remaining(state):
    plan = state["plan"]
    return plan["batch_limit"] - plan.get("batch_start", 0) - len(state["complete"])


def report(states, work_base, status):
    plans = []
    for state in states:
        plan = state["plan"]
        jobs = []
        for member, indices in pending_members(state):
            work = work_directory(state, member, work_base)
            jobs.append({
                "member": member,
                "unfinished_batches": [i + 1 for i in indices],
                "work_dir": str(work),
                "active_elsewhere": remotely_active(state["heartbeats"][str(member)], work),
            })
        plans.append({
            "plan": state["shared"].name,
            "scope": plan["batch_limit"] - plan.get("batch_start", 0),
            "completed": len(state["complete"]),
            "remaining": remaining(state),
            "members": jobs,
        })
    return {
        "checked_at": team.now(), "status": status,
        "completed_batches": sum(p["completed"] for p in plans),
        "remaining_batches": sum(p["remaining"] for p in plans), "plans": plans,
    }


def progress_signature(states, work_base):
    signature = []
    for state in states:
        signature.append(tuple(sorted(state["complete"])))
        for member, _ in pending_members(state):
            work = work_directory(state, member, work_base)
            proof_count = sum(1 for _ in (work / "archive-cache/archives").glob("*.json"))
            proof_count += sum(1 for _ in work.glob("batches/*/verification/archives/*.json"))
            partial_bytes = sum(p.stat().st_size for p in (work / "archive-cache").glob("*.part"))
            partial_bytes += sum(p.stat().st_size for p in work.glob("batches/*/verification/*.part"))
            signature.append((state["shared"].name, member, proof_count, partial_bytes))
    return signature


def run_launcher(shared, member, work, workers):
    command = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(shared / "Start-Member.ps1"), "-Member", str(member),
        "-WorkDir", str(work), "-ArchiveWorkers", str(workers),
    ]
    process = subprocess.Popen(command)
    try:
        return process.wait()
    except KeyboardInterrupt:
        print("Stopping and waiting for the member to save its checkpoint.", flush=True)
        try:
            team.request_stop(SimpleNamespace(work_dir=work))
        except (OSError, ValueError):
            pass
        while process.poll() is None:
            try:
                process.wait(timeout=1)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                continue
        raise


def run(args):
    shared_dirs = [args.team_root / name for name in (args.plan or DEFAULT_PLANS)]
    states = [load_state(shared) for shared in shared_dirs]
    status = report(states, args.work_base, "preview" if args.plan_only else "running")
    print(json.dumps(status, indent=2), flush=True)
    if args.plan_only:
        write_json_atomic(args.work_base / "preview.json", status)
        return 0
    args.work_base.mkdir(parents=True, exist_ok=True)
    with team.run_lock(args.work_base):
        write_json_atomic(args.work_base / "progress.json", status)
        while True:
            states = [load_state(shared) for shared in shared_dirs]
            if not any(remaining(s) for s in states):
                status = report(states, args.work_base, "completed")
                write_json_atomic(args.work_base / "progress.json", status)
                print("All existing batches are complete.", flush=True)
                return 0
            before = progress_signature(states, args.work_base)
            attempted = False
            for state in states:
                for member, _ in pending_members(state):
                    fresh = load_state(state["shared"])
                    unfinished = dict(pending_members(fresh)).get(member, [])
                    if not unfinished:
                        continue
                    work = work_directory(fresh, member, args.work_base)
                    if remotely_active(fresh["heartbeats"][str(member)], work):
                        print(f"{fresh['shared'].name} member {member}: already running; checking again later.", flush=True)
                        continue
                    attempted = True
                    print(f"Running {fresh['shared'].name}, member {member}: {len(unfinished)} unfinished batches, {args.archive_workers} workers.", flush=True)
                    if run_launcher(fresh["shared"], member, work, args.archive_workers):
                        status = report([load_state(p) for p in shared_dirs], args.work_base, "needs_attention")
                        write_json_atomic(args.work_base / "progress.json", status)
                        raise ValueError("Member launcher stopped; read its message and rerun this command to resume")
                    write_json_atomic(args.work_base / "progress.json", report(
                        [load_state(p) for p in shared_dirs], args.work_base, "running"
                    ))
            states = [load_state(shared) for shared in shared_dirs]
            if not any(remaining(s) for s in states):
                continue
            if attempted and progress_signature(states, args.work_base) == before:
                write_json_atomic(args.work_base / "progress.json", report(states, args.work_base, "needs_attention"))
                raise ValueError("Unfinished batches made no further progress; saved checkpoints are preserved. Check the member output before retrying")
            if not attempted:
                print("Remaining assignments are currently running elsewhere; checking again in 60 seconds.", flush=True)
                time.sleep(60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team-root", type=Path, required=True)
    parser.add_argument("--work-base", type=Path, required=True)
    parser.add_argument("--plan", action="append")
    parser.add_argument("--archive-workers", type=int, choices=range(1, 17), default=16)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        print("Stopped; rerun the same command to resume unfinished work.", flush=True)
        return 130
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Existing-batch collection stopped: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
