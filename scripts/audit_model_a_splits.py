"""Check chronological Model A split feasibility from a reviewed D09 run."""

import argparse
import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

import polars as pl

from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    normalize_pypi_name,
    parse_repo_id,
)
from reposeer.modeling.identity_groups import (
    IDENTITY_GROUP_COLUMN,
    IdentityGroups,
    assert_identity_disjoint,
)

SPLITS = ("train", "validation", "test")


def attach_verified_mapping(row: dict, mapping: dict) -> dict:
    """Retain a verified mapping even when no reviewed outcome exists yet."""
    if mapping.get("status") != "mapping_sources_matched":
        return row
    if (mapping["package_id"], mapping["cutoff_at"]) != (row["package_id"], row["cutoff_at"]):
        raise ValueError("verified mapping belongs to a different package-cutoff")
    repository = mapping["repo_group_id"]
    parse_repo_id(repository)
    if mapping.get("repo_id", repository) != repository or (
        row.get("repo_group_id") is not None and row["repo_group_id"] != repository
    ):
        raise ValueError("reviewed and verified repository mappings disagree")
    return {**row, "repo_group_id": repository}


def materialize_splits(
    universe: Iterable[dict],
    strict_rows: Iterable[dict],
    *,
    fold_fit_at: str,
    validation_start_at: str,
    selection_freeze_at: str,
    test_start_at: str,
    test_end_at: str,
    evaluation_as_of: str,
    purpose: str = "prospective_backtest",
    identity_groups: IdentityGroups | None = None,
) -> tuple[dict[str, list[dict]], dict]:
    """Return component-disjoint rows and the audit for the same split plan."""
    times = {
        "fold_fit_at": fold_fit_at,
        "validation_start_at": validation_start_at,
        "selection_freeze_at": selection_freeze_at,
        "test_start_at": test_start_at,
        "test_end_at": test_end_at,
        "evaluation_as_of": evaluation_as_of,
    }
    for timestamp in times.values():
        checked_timestamp(timestamp)
    if purpose not in {"prospective_backtest", "retrospective_analysis"}:
        raise ValueError("unsupported split evaluation purpose")
    ordered = (
        (
            fold_fit_at
            < validation_start_at
            < selection_freeze_at
            < test_start_at
            < test_end_at
            <= evaluation_as_of
        )
        if purpose == "prospective_backtest"
        else (
            validation_start_at < test_start_at < test_end_at <= evaluation_as_of
            and fold_fit_at <= selection_freeze_at <= evaluation_as_of
        )
    )
    if not ordered:
        raise ValueError("split windows and decision times are out of order")

    def split_at(cutoff: str) -> str | None:
        if cutoff < validation_start_at:
            return "train"
        if cutoff < test_start_at:
            return "validation"
        return "test" if cutoff < test_end_at else None

    seen = {}
    cohorts = Counter()
    groups = {split: set() for split in SPLITS}
    for row in universe:
        package, cutoff = row["package_id"], checked_timestamp(row["cutoff_at"])
        name = package.removeprefix("pypi:")
        if package != f"pypi:{normalize_pypi_name(name)}" or (package, cutoff) in seen:
            raise ValueError("invalid or duplicate D09 eligibility row")
        group = row.get("repo_group_id")
        if group is not None:
            parse_repo_id(group)
        seen[(package, cutoff)] = group
        split = split_at(cutoff)
        if split is not None:
            cohorts[split] += 1

    # Build connectivity before inspecting any labels or temporal eligibility.
    # Even an unlabeled or purged mapping can connect two otherwise distinct repos.
    graph = IdentityGroups.from_rows(
        {"package_id": package, "repo_group_id": repo}
        for (package, _), repo in seen.items()
    )
    if identity_groups is not None:
        graph = graph.union(identity_groups)
    for package, cutoff in seen:
        split, group = split_at(cutoff), graph.group_for_package(package)
        if split is not None and group is not None:
            # Reserve later cohort identities even if their row has no usable label
            # or its repository mapping is missing at that particular cutoff.
            groups[split].add(group)

    eligible = {split: [] for split in SPLITS}
    counts = {split: Counter() for split in SPLITS}
    decisions = {"train": fold_fit_at, "validation": selection_freeze_at, "test": evaluation_as_of}
    boundaries = {"train": validation_start_at, "validation": test_start_at}
    strict_keys = set()
    for row in strict_rows:
        key = (row["package_id"], row["cutoff_at"])
        cutoff, horizon = checked_timestamp(key[1]), checked_timestamp(row["outcome_end_at"])
        label_at = checked_timestamp(row["label_available_at"])
        label, group = row["label"], row["repo_group_id"]
        event_id = row.get("event_id")
        if (
            key in strict_keys
            or seen.get(key) is None
            or seen[key] != group
            or row["repo_id"] != group
            or horizon != add_calendar_months(cutoff, 12)
            or row["horizon_end_at"] != horizon
            or row["in_risk_set"] is not True
            or type(label) is not int
            or label not in (0, 1)
            or label_at <= cutoff
            or (label == 0 and label_at < horizon)
            or (event_id is not None and (not isinstance(event_id, str) or not event_id.strip()))
        ):
            raise ValueError(f"invalid strict D09 row: {key}")
        if label == 1:
            event_at = checked_timestamp(row["event_effective_at"])
            if not cutoff < event_at <= min(horizon, label_at):
                raise ValueError(f"positive cessation lies outside its eligible horizon: {key}")
        strict_keys.add(key)
        split = split_at(cutoff)
        if split is None:
            continue
        counts[split]["strict_rows_before_purge"] += 1
        if split in boundaries and horizon >= boundaries[split]:
            counts[split]["overlapping_horizon"] += 1
        elif horizon > decisions[split]:
            counts[split]["horizon_not_mature_at_decision"] += 1
        elif label_at > decisions[split]:
            counts[split]["label_unavailable_at_decision"] += 1
        else:
            eligible[split].append({
                **row,
                IDENTITY_GROUP_COLUMN: graph.group_for(key[0], group),
            })

    def stats(rows: list[dict]) -> dict:
        classes = Counter(row["label"] for row in rows)
        return {
            "rows": len(rows),
            "labels": {str(label): classes[label] for label in (0, 1)},
            "repo_groups": len({row["repo_group_id"] for row in rows}),
            "identity_groups": len({row[IDENTITY_GROUP_COLUMN] for row in rows}),
            "both_classes": bool(classes[0] and classes[1]),
        }

    later_groups, later_events = set(), set()
    selected, audits = {}, {}
    for split in reversed(SPLITS):
        strict = [
            row for row in eligible[split]
            if row[IDENTITY_GROUP_COLUMN] not in later_groups
            and row.get("event_id") not in later_events
        ]
        selected[split] = strict
        disjoint = stats(strict)
        audits[split] = {
            "cohort_rows": cohorts[split],
            "strict_rows_before_purge": counts[split]["strict_rows_before_purge"],
            "purged": {
                key: counts[split][key]
                for key in (
                    "overlapping_horizon",
                    "horizon_not_mature_at_decision",
                    "label_unavailable_at_decision",
                )
            },
            "chronological": stats(eligible[split]),
            # Keep the legacy field for report consumers. Both fields describe
            # the stricter connected-identity purge, not repo-only isolation.
            "repo_group_disjoint": disjoint,
            "identity_group_disjoint": disjoint,
            "group_or_event_purged": len(eligible[split]) - len(strict),
        }
        later_groups.update(groups[split])
        later_events.update(row["event_id"] for row in eligible[split] if row.get("event_id"))
    assert_identity_disjoint(selected, graph)
    return {split: selected[split] for split in SPLITS}, {
        "purpose": purpose,
        "prospective_accuracy_claim_supported": purpose == "prospective_backtest",
        "status": "both_classes_in_each_disjoint_split"
        if all(audit["repo_group_disjoint"]["both_classes"] for audit in audits.values())
        else "insufficient_classes_after_purge",
        "decision_times_utc": times,
        "group_priority": list(reversed(SPLITS)),
        "identity_grouping": {
            **graph.summary(),
            "scope": "universe_and_supplied_mappings" if identity_groups is not None else "universe",
        },
        "input_strict_rows": len(strict_keys),
        "splits": {split: audits[split] for split in SPLITS},
    }


def audit_splits(universe: Iterable[dict], strict_rows: Iterable[dict], **plan) -> dict:
    return materialize_splits(universe, strict_rows, **plan)[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--d09-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--identity-review-dir", action="append", type=Path, default=[])
    parser.add_argument(
        "--purpose",
        choices=("prospective_backtest", "retrospective_analysis"),
        default="prospective_backtest",
    )
    for name in (
        "fold-fit-at",
        "validation-start-at",
        "selection-freeze-at",
        "test-start-at",
        "test-end-at",
        "evaluation-as-of",
    ):
        parser.add_argument(f"--{name}", required=True)
    args = vars(parser.parse_args())
    directory, output = args.pop("d09_dir"), args.pop("output")
    review_dirs = args.pop("identity_review_dir")
    try:
        summary = json.loads((directory / "summary.json").read_bytes())
        universe = json.loads((directory / "eligibility.json").read_bytes())
        strict = directory / "strict_e0_rows.parquet"
        rows = pl.read_parquet(strict).to_dicts() if strict.is_file() else []
        if len(rows) != summary["strict_rows"] or len(universe) != summary["universe_rows"]:
            raise ValueError("D09 artifacts do not match the build summary")
        if review_dirs:
            from scripts.build_identity_groups import checked_review_identity_groups

            graph, _ = checked_review_identity_groups(review_dirs)
            args["identity_groups"] = graph
        audit = audit_splits(universe, rows, **args)
        write_json_atomic(output, audit)
    except (OSError, ValueError, KeyError, pl.exceptions.PolarsError) as error:
        parser.exit(1, f"Model A split audit stopped: {error}\n")
    print(f"Model A split audit: {output.resolve()}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
