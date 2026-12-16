"""Freeze connected package/repository identities before model split selection.

Only checked, canonical package-to-repository mappings belong in this graph.
Labels, feature availability and outcome timestamps deliberately play no role
in connectivity. An identity may span multiple repositories or packages.
"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from itertools import combinations

from reposeer.contracts.identity import package_id, parse_repo_id

IDENTITY_GROUPING_VERSION = "package-repository-components-v1"
IDENTITY_GROUP_COLUMN = "identity_group_id"
IDENTITY_GROUPS_FILE = "identity-groups.json"


def _canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _check_package(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("pypi:") or value != package_id(value[5:]):
        raise ValueError("invalid canonical package ID")
    return value


class IdentityGroups:
    """A deterministic bipartite connected-component index of verified edges."""

    def __init__(self, edges: Iterable[tuple[str, str]] = ()):
        checked = set()
        for subject, repository in edges:
            _check_package(subject)
            parse_repo_id(repository)
            checked.add((subject, repository))
        self.edges = tuple(sorted(checked))
        self._edges = frozenset(self.edges)

        parent: dict[str, str] = {}
        size: dict[str, int] = {}

        def find(node: str) -> str:
            if node not in parent:
                parent[node] = node
                size[node] = 1
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for subject, repository in self.edges:
            first, second = find(subject), find(repository)
            if first != second:
                if size[first] < size[second]:
                    first, second = second, first
                parent[second] = first
                size[first] += size[second]

        members = defaultdict(list)
        for node in sorted(parent):
            members[find(node)].append(node)
        self._groups: dict[str, str] = {}
        self._members: dict[str, tuple[str, ...]] = {}
        for component in members.values():
            # Hash the full sorted membership, not the union-find representative.
            # Reordering/duplicating input edges cannot change this identifier.
            group = "identity:sha256:" + hashlib.sha256(
                _canonical_json([IDENTITY_GROUPING_VERSION, component])
            ).hexdigest()
            self._members[group] = tuple(component)
            self._groups.update((node, group) for node in component)

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping]) -> "IdentityGroups":
        edges = set()
        for row in rows:
            subject = _check_package(row["package_id"])
            repository = row.get("repo_group_id")
            if repository is not None:
                parse_repo_id(repository)
                edges.add((subject, repository))
        return cls(edges)

    @classmethod
    def from_manifest(cls, manifest: dict) -> "IdentityGroups":
        if not isinstance(manifest, dict) or manifest.get("version") != IDENTITY_GROUPING_VERSION:
            raise ValueError("unsupported identity grouping manifest")
        edges = manifest.get("edges")
        if not isinstance(edges, list) or any(
            not isinstance(edge, list) or len(edge) != 2 for edge in edges
        ):
            raise ValueError("invalid identity grouping edges")
        graph = cls(tuple(edge) for edge in edges)
        if graph.manifest() != manifest:
            raise ValueError("identity grouping manifest is not canonical or its components differ")
        return graph

    def union(self, *others: "IdentityGroups") -> "IdentityGroups":
        return IdentityGroups(edge for graph in (self, *others) for edge in graph.edges)

    def group_for(self, subject: str, repository: str) -> str:
        """Require the exact checked mapping, not just co-membership in a component."""
        if (subject, repository) not in self._edges:
            raise ValueError(f"package/repository mapping is absent from identity graph: {subject}, {repository}")
        return self._groups[subject]

    def group_for_package(self, subject: str) -> str | None:
        return self._groups.get(_check_package(subject))

    @property
    def group_ids(self) -> frozenset[str]:
        return frozenset(self._members)

    def contains(self, other: "IdentityGroups") -> bool:
        return other._edges <= self._edges

    def manifest(self) -> dict:
        return {
            "version": IDENTITY_GROUPING_VERSION,
            "edges": [list(edge) for edge in self.edges],
        }

    def manifest_bytes(self) -> bytes:
        return _canonical_json(self.manifest())

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.manifest_bytes()).hexdigest()

    def summary(self) -> dict:
        packages = Counter(subject for subject, _ in self.edges)
        repositories = Counter(repository for _, repository in self.edges)
        return {
            "version": IDENTITY_GROUPING_VERSION,
            "sha256": self.sha256,
            "edges": len(self.edges),
            "packages": len(packages),
            "repositories": len(repositories),
            "identity_groups": len(self._members),
            "packages_with_multiple_repositories": sum(n > 1 for n in packages.values()),
            "repositories_with_multiple_packages": sum(n > 1 for n in repositories.values()),
        }


def assert_identity_disjoint(
    sets: Mapping[str, Iterable[Mapping]], graph: IdentityGroups,
) -> dict[str, set[str]]:
    """Fail closed on missing/mismatched group IDs or overlapping components."""
    groups = {}
    for split, rows in sets.items():
        groups[split] = set()
        for row in rows:
            group = graph.group_for(row["package_id"], row["repo_group_id"])
            if row.get(IDENTITY_GROUP_COLUMN) != group:
                raise ValueError("row identity_group_id differs from the checked component")
            groups[split].add(group)
    for first, second in combinations(groups, 2):
        if groups[first] & groups[second]:
            raise ValueError(f"package/repository identity leakage across {first}/{second} splits")
    return groups
