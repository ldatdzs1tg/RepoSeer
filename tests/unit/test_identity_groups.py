import hashlib
import json

import pytest
from scripts.build_identity_groups import prepared_identity_groups

from reposeer.modeling.identity_groups import (
    IDENTITY_GROUP_COLUMN,
    IDENTITY_GROUPS_FILE,
    IdentityGroups,
    assert_identity_disjoint,
)


def mapping(package, repository):
    return {"package_id": f"pypi:{package}", "repo_group_id": f"github:repository:{repository}"}


def test_transitive_components_are_deterministic_and_label_independent():
    rows = [
        mapping("old-project", 1),
        mapping("old-project", 2),
        mapping("shared-package", 2),
        mapping("unrelated", 3),
    ]
    graph = IdentityGroups.from_rows(rows)
    linked = graph.group_for("pypi:old-project", "github:repository:1")
    assert graph.group_for("pypi:old-project", "github:repository:2") == linked
    assert graph.group_for("pypi:shared-package", "github:repository:2") == linked
    assert graph.group_for_package("pypi:unrelated") != linked
    assert graph.group_for_package("pypi:missing") is None
    assert graph.summary()["identity_groups"] == 2
    assert graph.summary()["packages_with_multiple_repositories"] == 1
    assert graph.summary()["repositories_with_multiple_packages"] == 1
    noisy = [{**row, "label": None, "cutoff_at": "irrelevant"} for row in reversed(rows + rows[:1])]
    assert IdentityGroups.from_rows(noisy).manifest_bytes() == graph.manifest_bytes()
    assert IdentityGroups.from_manifest(json.loads(graph.manifest_bytes())).sha256 == graph.sha256
    assert hashlib.sha256(graph.manifest_bytes()).hexdigest() == graph.sha256


def test_unverified_or_noncanonical_edges_are_rejected():
    graph = IdentityGroups.from_rows([mapping("a", 1), mapping("a", 2), mapping("b", 2)])
    with pytest.raises(ValueError, match="absent from identity graph"):
        graph.group_for("pypi:b", "github:repository:1")
    with pytest.raises(ValueError, match="canonical package"):
        IdentityGroups([("pypi:Not_Canonical", "github:repository:1")])
    with pytest.raises(ValueError, match="canonical repository"):
        IdentityGroups([("pypi:a", "owner/repo")])
    manifest = graph.manifest()
    manifest["edges"].reverse()
    with pytest.raises(ValueError, match="not canonical"):
        IdentityGroups.from_manifest(manifest)


def test_split_checks_reject_real_transitive_overlap_and_forged_group():
    graph = IdentityGroups.from_rows([mapping("a", 1), mapping("bridge", 1), mapping("bridge", 2), mapping("b", 2)])
    first, second = mapping("a", 1), mapping("b", 2)
    for row in (first, second):
        row[IDENTITY_GROUP_COLUMN] = graph.group_for(row["package_id"], row["repo_group_id"])
    with pytest.raises(ValueError, match="identity leakage"):
        assert_identity_disjoint({"train": [first], "test": [second]}, graph)
    with pytest.raises(ValueError, match="differs"):
        assert_identity_disjoint({"train": [{**first, IDENTITY_GROUP_COLUMN: "forged"}]}, graph)


def test_sample_preserves_checked_unlabeled_identity_bridges(tmp_path):
    universe = [mapping("a", 1), mapping("b", 2)]
    graph = IdentityGroups.from_rows([*universe, mapping("bridge", 1), mapping("bridge", 2)])
    path = tmp_path / IDENTITY_GROUPS_FILE
    path.write_bytes(graph.manifest_bytes())
    summary = {"identity_grouping": graph.summary()}
    hashes = {str(path.resolve()): graph.sha256}
    loaded = prepared_identity_groups(tmp_path, summary, universe, hashes)
    assert loaded.group_for_package("pypi:a") == loaded.group_for_package("pypi:b")
    with pytest.raises(ValueError, match="undeclared"):
        prepared_identity_groups(tmp_path, {}, universe, hashes)
    with pytest.raises(ValueError, match="unchecked"):
        prepared_identity_groups(tmp_path, summary, universe, {})
    incomplete = IdentityGroups.from_rows([mapping("a", 1)])
    path.write_bytes(incomplete.manifest_bytes())
    with pytest.raises(ValueError, match="omits universe mappings"):
        prepared_identity_groups(tmp_path, {"identity_grouping": incomplete.summary()}, universe,
            {str(path.resolve()): incomplete.sha256})
