"""A separate, retrospective PyPI benchmark; never a maintenance-cessation label.

Package-only identities are legitimate here because the features and target
come from PyPI, not GitHub. Known repository IDs and shared explicit GitHub
URLs are conservatively connected for split isolation (URLs are not verified
repository identities).
"""

import hashlib
import json
from collections import defaultdict
from datetime import timedelta

from reposeer.collectors.package.repository_mapping import _root_url
from reposeer.contracts.identity import (
    add_calendar_months,
    checked_timestamp,
    format_utc_timestamp,
    package_id,
)
from reposeer.features.release_inactivity import dt
from reposeer.modeling.identity_groups import IDENTITY_GROUP_COLUMN, IdentityGroups

PROTOCOL_VERSION = "release-inactivity-pypi-census-broad-v1"
GRAPH_VERSION = "pypi-packages-with-known-repos-and-source-url-guards-v1"
TARGET = "no_new_pypi_version_12m"
VERIFIED = "cross_source_verified"
OBSERVED = "archive_observed"
SPLITS = ("train", "validation", "test")


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def stable_rank(*values):
    return hashlib.sha256(canonical(list(values))).hexdigest()


def checked_subject(subject):
    if not isinstance(subject, str) or not subject.startswith("pypi:") or package_id(subject[5:]) != subject:
        raise ValueError("expected a canonical PyPI package ID")
    return subject


def source_url(value):
    """Return a root GitHub URL key, never infer an ID from a URL."""
    try:
        return _root_url(value).casefold()
    except (TypeError, ValueError, AttributeError):
        return None


class BroadIdentityGroups:
    """Package singletons plus verified ID and conservative URL connections."""

    def __init__(self, packages, edges=(), urls=()):
        self.verified = IdentityGroups(edges)
        subjects = set(map(checked_subject, packages)) | {p for p, _ in self.verified.edges}
        self.packages = tuple(sorted(subjects))
        normalized = set()
        for subject, url in urls:
            checked_subject(subject)
            if source_url(url) != url or subject not in subjects:
                raise ValueError("invalid source URL guard")
            normalized.add((subject, url))
        self.urls = tuple(sorted(normalized))
        parents = {package: package for package in self.packages}
        self.repositories = defaultdict(set)

        def find(node):
            parents.setdefault(node, node)
            while parents[node] != node:
                parents[node] = parents[parents[node]]
                node = parents[node]
            return node

        def connect(first, second):
            a, b = find(first), find(second)
            if a != b:
                parents[max(a, b)] = min(a, b)

        for subject, repo in self.verified.edges:
            self.repositories[subject].add(repo)
            connect(subject, repo)
        for subject, url in self.urls:
            connect(subject, "source-url:" + url)
        components = defaultdict(list)
        for node in sorted(parents):
            components[find(node)].append(node)
        self.groups = {}
        for component in components.values():
            group = "broad:sha256:" + stable_rank(GRAPH_VERSION, component)
            self.groups.update((node, group) for node in component)

    def group_for(self, package):
        return self.groups[checked_subject(package)]

    def repo_for(self, package):
        """No fabricated repository ID for an unmapped or ambiguous package."""
        repos = self.repositories.get(package, set())
        return next(iter(repos)) if len(repos) == 1 else None

    def manifest(self):
        return {"version": GRAPH_VERSION, "packages": list(self.packages),
                "verified_edges": [list(edge) for edge in self.verified.edges],
                "source_url_guards": [list(edge) for edge in self.urls]}

    @classmethod
    def from_manifest(cls, manifest):
        if manifest.get("version") != GRAPH_VERSION:
            raise ValueError("unexpected broad identity graph version")
        graph = cls(manifest["packages"], manifest["verified_edges"], manifest["source_url_guards"])
        if graph.manifest() != manifest:
            raise ValueError("noncanonical broad identity graph")
        return graph

    def summary(self):
        groups = {self.group_for(p) for p in self.packages}
        return {"version": GRAPH_VERSION, "sha256": hashlib.sha256(canonical(self.manifest())).hexdigest(),
                "packages": len(self.packages), "verified_edges": len(self.verified.edges),
                "packages_with_verified_repository": len(self.repositories),
                "verified_repositories": len({r for _, r in self.verified.edges}),
                "source_url_guards": len(self.urls), "identity_groups": len(groups)}


def conservative_availability(timestamp):
    """The archive has millisecond precision; conservatively wait one tick."""
    return format_utc_timestamp(dt(checked_timestamp(timestamp)) + timedelta(milliseconds=1))


def latest_safe_cutoff(window_end):
    """Collection's upper bound is exclusive; keep the final horizon inside it."""
    return add_calendar_months(format_utc_timestamp(dt(window_end) - timedelta(milliseconds=1)), -12)


def development_cutoffs(quarter_cutoffs, test_cutoff):
    return tuple(c for c in sorted(set(quarter_cutoffs)) if add_calendar_months(c, 12) < test_cutoff)


def active_at(history, cutoff):
    start = add_calendar_months(cutoff, -12)
    return any(start < r["available_at"] <= cutoff for r in history)


def boundary_uncertain(history, cutoff):
    """A truncated first-upload timestamp exactly on a decision boundary is ambiguous."""
    boundaries = {cutoff, add_calendar_months(cutoff, 12)}
    boundaries.update(add_calendar_months(cutoff, -n) for n in (3, 6, 12, 24))
    return any(r["uploaded_at"] in boundaries for r in history)


def observed_label(history, cutoff):
    horizon = add_calendar_months(cutoff, 12)
    return int(not any(cutoff < r["available_at"] <= horizon for r in history))


def allocate_groups(graph, validation_candidates, test_candidates, publisher_subjects, exposed_groups, seed):
    """Use only identities, source availability and pre-cutoff activity.

    The fixed chronological test and validation snapshots reserve 20% of
    eligible groups each; ineligible and previously exposed groups can train.
    Evaluation selects one package per group before outcome/source agreement.
    """
    exposures = set(exposed_groups)
    all_groups = {graph.group_for(p) for p in graph.packages}
    if not exposures <= all_groups:
        raise ValueError("prior exposure outside frozen identity graph")
    chosen = {"validation": {}, "test": {}}
    for split, packages in (("validation", validation_candidates), ("test", test_candidates)):
        for package in packages:
            group = graph.group_for(package)
            rank = (package in publisher_subjects, stable_rank("eval-package", seed, package))
            if group not in chosen[split] or rank > chosen[split][group][0]:
                chosen[split][group] = rank, package
    assignments, evaluation = {}, {}
    for group in sorted(all_groups):
        bucket = int(stable_rank(PROTOCOL_VERSION, seed, group)[:16], 16) % 10000
        split = "train"
        if group not in exposures and bucket < 2000 and group in chosen["test"]:
            split = "test"
        elif group not in exposures and 2000 <= bucket < 4000 and group in chosen["validation"]:
            split = "validation"
        assignments[group] = split
        if split != "train":
            evaluation[group] = chosen[split][group][1]
    return assignments, evaluation


def split_counts(rows):
    return {
        "rows": len(rows),
        "packages": len({r["package_id"] for r in rows}),
        "identity_groups": len({r[IDENTITY_GROUP_COLUMN] for r in rows}),
        "known_repositories": len({r["repo_group_id"] for r in rows if r["repo_group_id"] is not None}),
        "without_unique_verified_repository": sum(r["repo_group_id"] is None for r in rows),
        "labels": {str(v): sum(r["label"] == v for r in rows) for v in (0, 1)},
        "evidence": {tier: sum(r["label_evidence"] == tier for r in rows) for tier in (VERIFIED, OBSERVED)},
        "verified_labels": {str(v): sum(r["label"] == v and r["label_evidence"] == VERIFIED for r in rows) for v in (0, 1)},
    }


def validate_splits(sets, protocol, graph, allocation):
    """Fail closed if a prepared artifact drifts from its frozen protocol."""
    if set(sets) != set(SPLITS) or protocol.get("version") != PROTOCOL_VERSION or protocol.get("target") != TARGET:
        raise ValueError("unexpected broad dataset protocol")
    if protocol["identity_grouping"] != graph.summary():
        raise ValueError("broad identity manifest differs from frozen protocol")
    dev = protocol["development_cutoffs"]
    test, validation = protocol["test_cutoff"], protocol["validation_cutoff"]
    end = protocol["archive_window_end_exclusive"]
    if not dev or sorted(set(dev)) != dev or validation != dev[-1] or any(add_calendar_months(c, 12) >= test for c in dev):
        raise ValueError("development outcome overlaps the future test")
    if not add_calendar_months(test, 12) < end or protocol["evaluation_as_of"] < end:
        raise ValueError("test horizon exceeds complete collection window")
    exposed = set(protocol["prior_exposed_groups"])
    assignments = {r["identity_group_id"]: r for r in allocation}
    if len(assignments) != len(allocation) or set(assignments) != {graph.group_for(p) for p in graph.packages}:
        raise ValueError("incomplete frozen group allocation")
    seen, group_folds = set(), {}
    for split, rows in sets.items():
        for row in rows:
            subject, cutoff = row["package_id"], checked_timestamp(row["cutoff_at"])
            group = graph.group_for(subject)
            if row[IDENTITY_GROUP_COLUMN] != group or row["repo_group_id"] != graph.repo_for(subject):
                raise ValueError("identity differs from frozen graph")
            if group_folds.setdefault(group, split) != split or assignments[group]["split"] != split:
                raise ValueError("identity leaks across broad splits")
            if (subject, cutoff) in seen:
                raise ValueError("duplicate package-cutoff")
            seen.add((subject, cutoff))
            if row["split"] != split or row["target"] != TARGET or type(row["label"]) is not int or row["label"] not in (0, 1):
                raise ValueError("invalid target or label")
            if row["label_evidence"] not in (OBSERVED, VERIFIED) or row["maintenance_cessation_inferred"] is not False:
                raise ValueError("unexpected label evidence")
            if row["horizon_end_at"] != add_calendar_months(cutoff, 12) or row["horizon_end_at"] >= end:
                raise ValueError("incomplete 12-month outcome")
            if not row["horizon_end_at"] <= checked_timestamp(row["label_available_at"]) <= protocol["evaluation_as_of"]:
                raise ValueError("invalid retrospective label-availability timestamp")
            if split == "train" and cutoff not in dev:
                raise ValueError("train cutoff outside development period")
            if split != "train":
                if group in exposed or assignments[group]["evaluation_package"] != subject:
                    raise ValueError("previously exposed or unselected evaluation package")
                if cutoff != (test if split == "test" else validation):
                    raise ValueError("evaluation cutoff changed")
        if split != "train" and len({r[IDENTITY_GROUP_COLUMN] for r in rows}) != len(rows):
            raise ValueError("multiple evaluation rows in identity group")
