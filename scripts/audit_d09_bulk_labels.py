"""Measure proposal yield and agreement with separate, checked D09 reviews."""

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import polars as pl
from scipy.stats import binomtest
from scripts.audit_model_a_splits import materialize_splits
from scripts.run_d09_drive import file_digest, jsonl
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.modeling.identity_groups import IdentityGroups

BOUNDARY = "2022-01-01T00:00:00.000Z"
RULES = ("first_party_cessation", "release_anywhere", "release_last_90_days")


def load(path):
    return json.loads(path.read_bytes())


def snapshot_key(row):
    return row["package_id"], row["repo_group_id"], row["cutoff_at"]


def proposed_rules(row):
    if row["suggestion_reason"] == "direct_package_cessation_statement":
        return ("first_party_cessation",)
    if row["suggestion_reason"] != "package_release_anywhere_in_horizon":
        return ()
    end = datetime.fromisoformat(row["horizon_end_at"])
    upload = datetime.fromisoformat(row["evidence"][0]["observed_at"])
    return RULES[1:] if end - timedelta(days=90) <= upload <= end else (RULES[1],)


def audit_reference(drafts, rows, rule):
    proposed_label = int(rule == "first_party_cessation")
    matched, checked = [], 0
    for row in rows:
        key = snapshot_key(row)
        if key not in drafts:
            continue
        checked += 1
        if rule in proposed_rules(drafts[key]):
            matched.append(row)
    correct = sum(row["label"] == proposed_label for row in matched)
    interval = binomtest(correct, len(matched)).proportion_ci() if matched else None
    return {
        "reference_rows": len(rows),
        "rows_with_proposal_inputs": checked,
        "proposed": len(matched),
        "correct": correct,
        "precision": correct / len(matched) if matched else None,
        "exact_95_ci": [interval.low, interval.high] if interval else None,
        "disagreements": [
            dict(zip(("package_id", "repo_group_id", "cutoff_at"), snapshot_key(row), strict=True))
            for row in matched
            if row["label"] != proposed_label
        ],
    }


def run(proposal, reference, model_run, holdout, output, seed, audit_size):
    summary_path = proposal / "summary.json"
    summary = load(summary_path)
    drafts_path = proposal / "draft-labels.jsonl"
    if file_digest(drafts_path) != summary["drafts_sha256"]:
        raise ValueError("proposal artifact differs from its summary")
    drafts = {}
    for row in map(json.loads, drafts_path.read_bytes().splitlines()):
        if (
            row["evidence_tier"] in ("approved_reference", "approved_event")
            or row["label"] is not None
            or snapshot_key(row) in drafts
        ):
            raise ValueError("expected distinct proposals from a rule-only run")
        drafts[snapshot_key(row)] = row
    if len(drafts) != summary["verified_package_cutoffs"]:
        raise ValueError("proposal count differs from its summary")

    reference_summary = load(reference / "summary.json")
    graph_path = reference / "identity-groups.json"
    rows_path = reference / "reviewed/strict_e0_rows.parquet"
    eligibility = reference / "reviewed/eligibility.json"
    for path in (graph_path, rows_path, eligibility):
        if file_digest(path) != reference_summary["artifact_hashes"][str(path.resolve())]:
            raise ValueError("reference input differs from its checked digest")
    graph = IdentityGroups.from_manifest(load(graph_path))
    audit_path = model_run / "split-audit.json"
    artifact = load(model_run / "model-a.json")
    if artifact["prepared_summary_sha256"] != file_digest(reference / "summary.json") or artifact[
        "split_audit_sha256"
    ] != file_digest(audit_path):
        raise ValueError("model run and reference do not share a frozen audit")
    frozen = load(audit_path)
    universe = load(eligibility)
    sets, rebuilt = materialize_splits(
        universe,
        pl.read_parquet(rows_path).to_dicts(),
        identity_groups=graph,
        purpose=frozen["purpose"],
        **frozen["decision_times_utc"],
    )
    if rebuilt != frozen or frozen["decision_times_utc"]["validation_start_at"] != BOUNDARY:
        raise ValueError("could not reproduce the reference splits")

    holdout_path = holdout / "review-queue.jsonl"
    if file_digest(holdout_path) != load(holdout / "manifest.json")["queue_sha256"]:
        raise ValueError("holdout queue differs from its frozen digest")
    holdout_subjects = {
        row["package_id"] for row in map(json.loads, holdout_path.read_bytes().splitlines())
    }
    graph = graph.union(IdentityGroups.from_rows(drafts.values()))
    protected = {row["package_id"] for row in universe} | holdout_subjects
    excluded = {graph.group_for_package(subject) or subject for subject in protected}
    pool = []
    for row in drafts.values():
        group = graph.group_for(row["package_id"], row["repo_group_id"])
        if row["horizon_end_at"] < BOUNDARY and group not in excluded:
            pool.append((group, row))
    pool_groups = {group for group, _ in pool}

    def rank(row):
        return sha256(json.dumps([seed, *snapshot_key(row)]).encode()).hexdigest()

    counts = {}
    samples = {}
    for rule in RULES:
        candidates = [(group, row) for group, row in pool if rule in proposed_rules(row)]
        by_group = {}
        for group, row in sorted(candidates, key=lambda item: rank(item[1])):
            by_group.setdefault(group, row)
        counts[rule] = {
            "candidate_snapshots": len(candidates),
            "candidate_identity_groups": len(by_group),
            "identity_yield": len(by_group) / len(pool_groups) if pool_groups else None,
        }
        samples[rule] = list(by_group.values())[:audit_size]
    report = {
        "purpose": "retrospective pilot with a case-selected reference",
        "training_cutoff_pool": {"rows": len(pool), "identity_groups": len(pool_groups)},
        "raw_rule_only_totals": dict(
            Counter(str(row["suggested_label"]) for row in drafts.values())
        ),
        "yield_by_rule": counts,
        "reference_agreement": {
            split: {rule: audit_reference(drafts, sets[split], rule) for rule in RULES}
            for split in ("train", "validation")
        },
        "sample_design": {
            "seed": seed,
            "limit_per_rule": audit_size,
            "unit": "connected_identity_group",
        },
        "inputs": {
            str(path): file_digest(path)
            for path in (drafts_path, audit_path, rows_path, holdout_path)
        },
        "labels_approved_by_audit": 0,
    }
    output.mkdir(parents=True, exist_ok=False)
    for rule, rows in samples.items():
        atomic_bytes(output / f"{rule}-audit-sample.jsonl", jsonl(rows), immutable=True)
    write_json_atomic(output / "summary.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("proposal", "reference", "model-run", "holdout", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--audit-size", type=int, default=20)
    args = parser.parse_args()
    if args.audit_size < 1:
        parser.error("audit size must be positive")
    print(json.dumps(run(**vars(args)), indent=2))


if __name__ == "__main__":
    main()
