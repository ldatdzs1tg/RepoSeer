"""Freeze blinded evidence packets and score adjudicated D09 cessation results."""

import argparse
import json
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from scripts.prepare_d09_activity_signals import read_checked
from scripts.prepare_release_inactivity_broad import json_lines
from scripts.run_d09_drive import file_digest, jsonl
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import package_id
from reposeer.modeling.release_inactivity_broad import stable_rank


def artifact(directory, report, name):
    return read_checked(directory / name, report["artifact_sha256"][name], {})


def freeze(args):
    output = args.output_dir
    if output.exists() or args.limit < 1:
        raise ValueError("use a fresh output directory and a positive audit size")
    shadow = json.loads((args.shadow / "summary.json").read_bytes())
    expansion = json.loads((args.expansion / "summary.json").read_bytes())
    manifest = json.loads(artifact(args.expansion, expansion, "source-manifest.json"))
    new_hashes = set(manifest.values())
    rows = [
        row
        for row in json_lines(artifact(args.shadow, shadow, "event-candidates.jsonl"))
        if not row["protected_identity"] and row["publisher_evidence"]["sha256"] in new_hashes
    ]
    pools = {
        "passes": [row for row in rows if row["status"] == "passes_shadow_checks"],
        "explicit_abstention": [
            row
            for row in rows
            if row["status"] == "abstained"
            and row.get("rule") not in {None, "ambiguous_terminal_language"}
        ],
        "other_lead": [row for row in rows if row.get("rule") == "ambiguous_terminal_language"],
    }
    detected = {row["package_id"] for row in rows}
    quiet = []
    for filename, checksum in manifest.items():
        path = Path(filename)
        if path.name != "receipt.json" or path.parent.parent.name != "projects":
            continue
        receipt = json.loads(read_checked(path, checksum, {}))
        subject = package_id(unquote(urlsplit(receipt["url"]).path.strip("/").split("/")[1]))
        if subject not in detected:
            quiet.append(
                {
                    "package_id": subject,
                    "publisher_evidence": {
                        "url": receipt["url"],
                        "path": str(path.parent / receipt["path"]),
                        "sha256": receipt["content_sha256"],
                        "retrieved_at": receipt["retrieved_at"],
                    },
                }
            )
    pools["no_detected_notice"] = quiet
    packets, key = [], []
    for stratum, candidates in pools.items():
        candidates.sort(
            key=lambda row: stable_rank("d09-blind-sample", args.seed, row["package_id"])
        )
        for row in candidates[: args.limit]:
            package = row["package_id"]
            case = stable_rank("d09-audit-case", args.seed, package)[:24]
            source = row["publisher_evidence"]
            version = row.get("version")
            if version is None:
                body = json.loads(read_checked(Path(source["path"]), source["sha256"], {}))
                version = body["info"]["version"]
            packets.append(
                {
                    "case_id": case,
                    "package_id": package,
                    "version": version,
                    "publisher_evidence": source,
                    "previous_evidence": row.get("previous_evidence"),
                    "previous_version": row.get("previous_version"),
                    "archive_terminal_release": row.get("archive_terminal_release"),
                }
            )
            key.append({"case_id": case, "stratum": stratum})
    packets.sort(key=lambda row: row["case_id"])
    output.mkdir(parents=True)
    atomic_bytes(output / "blind-review.jsonl", jsonl(packets))
    atomic_bytes(output / "sampling-key.jsonl", jsonl(key))
    report = {
        "seed": args.seed,
        "protocol": "d09-publisher-shadow-audit-v1",
        "scope": "new official project captures, sampled by rule outcome; holdout identities excluded",
        "checked_project_captures": expansion["new_cached_project_responses"],
        "pool_sizes": {name: len(pool) for name, pool in pools.items()},
        "sample_sizes": dict(Counter(row["stratum"] for row in key)),
        "shadow_summary_sha256": file_digest(args.shadow / "summary.json"),
        "expansion_summary_sha256": file_digest(args.expansion / "summary.json"),
        "artifact_sha256": {p.name: file_digest(p) for p in output.iterdir() if p.is_file()},
    }
    write_json_atomic(output / "audit-plan.json", report)
    return report


def score(args):
    root = args.audit_dir
    plan = json.loads((root / "audit-plan.json").read_bytes())
    cases = {row["case_id"]: row for row in json_lines(artifact(root, plan, "blind-review.jsonl"))}
    key = {
        row["case_id"]: row["stratum"]
        for row in json_lines(artifact(root, plan, "sampling-key.jsonl"))
    }
    decisions, counts, seen = [*json_lines(args.decisions.read_bytes())], Counter(), set()
    for row in decisions:
        case, verdict = row["case_id"], row["verdict"]
        if (
            case not in cases
            or case in seen
            or not row["reason"].strip()
            or verdict not in ("confirmed", "rejected", "unresolved")
        ):
            raise ValueError("invalid, out-of-sample or duplicate review decision")
        seen.add(case)
        counts[key[case], verdict] += 1
    if seen != cases.keys():
        raise ValueError("the blinded audit still has undecided cases")
    accepted = plan["sample_sizes"].get("passes", 0)
    confirmed = counts["passes", "confirmed"]
    resolved = accepted - counts["passes", "unresolved"]
    result = {
        "audited": len(seen),
        "audit_counts": {
            stratum: {
                verdict: counts[stratum, verdict]
                for verdict in ("confirmed", "rejected", "unresolved")
            }
            for stratum in plan["pool_sizes"]
        },
        "accepted_precision_among_resolved": confirmed / resolved if resolved else None,
        "accepted_precision_bounds_in_sample": [
            confirmed / accepted,
            (confirmed + accepted - resolved) / accepted,
        ]
        if accepted
        else None,
        "shadow_passes_per_1000_project_captures": 1000
        * plan["pool_sizes"]["passes"]
        / plan["checked_project_captures"]
        if plan["checked_project_captures"]
        else None,
        "verified_label_approvals": 0,
        "decisions_sha256": file_digest(args.decisions),
    }
    write_json_atomic(root / "audit-result.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    build = modes.add_parser("freeze")
    build.add_argument("--shadow", required=True, type=Path)
    build.add_argument("--expansion", required=True, type=Path)
    build.add_argument("--output-dir", required=True, type=Path)
    build.add_argument("--seed", type=int, default=42)
    build.add_argument("--limit", type=int, default=12)
    report = modes.add_parser("score")
    report.add_argument("--audit-dir", required=True, type=Path)
    report.add_argument("--decisions", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(freeze(args) if args.mode == "freeze" else score(args), indent=2))


if __name__ == "__main__":
    main()
