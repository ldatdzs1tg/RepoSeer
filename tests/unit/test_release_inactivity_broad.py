import json
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from scripts import prepare_release_inactivity_broad as prepare
from scripts.collect_d09_batch import EXTENDED_CUTOFFS, WINDOW_END, distribution_query
from scripts.train_release_inactivity_broad import mixed_weights

from reposeer.contracts.identity import add_calendar_months
from reposeer.features.release_inactivity import compute_features
from reposeer.modeling import release_inactivity_broad as broad


def release(version, timestamp, digest="a" * 64):
    return {"version": version, "uploaded_at": timestamp, "available_at": broad.conservative_availability(timestamp), "sha256": digest}


def test_package_only_groups_and_url_guards_do_not_invent_verified_ids():
    graph = broad.BroadIdentityGroups(
        ["pypi:alpha", "pypi:beta", "pypi:gamma", "pypi:unmapped"],
        [("pypi:alpha", "github:repository:12"), ("pypi:gamma", "github:repository:12")],
        [("pypi:alpha", "https://github.com/example/source"), ("pypi:beta", "https://github.com/example/source")],
    )
    assert graph.group_for("pypi:alpha") == graph.group_for("pypi:beta") == graph.group_for("pypi:gamma")
    assert graph.group_for("pypi:unmapped") != graph.group_for("pypi:alpha")
    assert graph.repo_for("pypi:beta") is None
    assert graph.repo_for("pypi:unmapped") is None
    assert graph.repo_for("pypi:alpha") == "github:repository:12"
    assert broad.BroadIdentityGroups.from_manifest(graph.manifest()).summary() == graph.summary()


def test_calendar_uses_exclusive_archive_end_and_purges_development_horizon():
    test = broad.latest_safe_cutoff(WINDOW_END)
    dev = broad.development_cutoffs(EXTENDED_CUTOFFS, test)
    assert test == "2024-12-31T23:59:59.998Z"
    assert add_calendar_months(test, 12) < WINDOW_END
    assert dev[-1] == "2023-09-30T23:59:59.999Z"
    assert all(add_calendar_months(c, 12) < test for c in dev)


def test_group_assignment_is_deterministic_reserves_one_evaluation_package_and_excludes_prior():
    packages = [f"pypi:pkg-{i}" for i in range(100)]
    graph = broad.BroadIdentityGroups(packages, (), ())
    first, selection = broad.allocate_groups(graph, packages, packages, set(), set(), 42)
    other, other_selection = broad.allocate_groups(graph, reversed(packages), reversed(packages), set(), set(), 42)
    assert first == other and selection == other_selection
    assert set(first.values()) == set(broad.SPLITS)
    exposed = {g for g, s in first.items() if s != "train"}
    assigned, chosen = broad.allocate_groups(graph, packages, packages, set(), exposed, 42)
    assert not chosen
    assert set(assigned.values()) == {"train"}


def test_observed_label_uses_future_window_but_features_do_not():
    cutoff = "2022-09-30T23:59:59.999Z"
    before = [release("1.0", "2021-12-15T01:00:00.000Z"), release("1.1", "2022-06-01T00:00:00.000Z")]
    after = release("1.2", "2023-02-01T00:00:00.000Z")
    too_late = release("2.0", "2023-12-01T00:00:00.000Z")
    assert broad.active_at(before, cutoff)
    assert broad.observed_label(before + [too_late], cutoff) == 1
    assert broad.observed_label(before + [after, too_late], cutoff) == 0
    assert compute_features(before + [after, too_late], cutoff) == compute_features(before, cutoff)
    assert broad.boundary_uncertain(before + [release("x", cutoff)], cutoff)


def test_publisher_verification_distinguishes_agreement_unverified_and_conflict():
    cutoff = "2022-09-30T23:59:59.999Z"
    history = [release("1", "2022-06-01T12:00:00.000Z"), release("2", "2023-02-01T12:00:00.000Z")]
    publisher = {r["version"]: (r["uploaded_at"], r["uploaded_at"], {r["sha256"]}) for r in history}
    assert prepare.evidence_at(history, publisher, cutoff)[0] == broad.VERIFIED
    publisher["2"] = (history[1]["uploaded_at"], history[1]["uploaded_at"], {"b" * 64})
    assert prepare.evidence_at(history, publisher, cutoff)[0] == broad.OBSERVED
    assert prepare.evidence_at(history, None, cutoff)[0] == broad.OBSERVED
    del publisher["2"]
    assert prepare.evidence_at(history, publisher, cutoff)[0] is None


def receipt_fixture(*, query=None, paginated=False):
    shard = Path("shard-0000")
    name = "distributions-page-000" if paginated else "distributions"
    raw = (json.dumps({"name": "alpha", "version": "1", "uploaded_at": "2022-05-01 12:00:00.000",
                       "sha256": "a" * 64, "project_urls": [], "requires_python": ""}) + "\n").encode()
    digest = prepare.sha(raw)
    path = f"sources/{name}-{digest}.jsonl"
    query = query or distribution_query({"alpha"}, page=paginated)
    meta = {"path": path, "content_sha256": digest, "query": query,
            "query_sha256": prepare.sha(query.encode()), "retrieved_at": "2026-12-01T00:00:00.000Z"}
    return shard, {shard / "sources" / f"{name}.json": json.dumps(meta).encode(), shard / path: raw}


def test_distribution_receipt_checks_exact_query_and_checksum():
    shard, bodies = receipt_fixture()
    names, rows, at, hashes = prepare.checked_distributions(shard, bodies)
    assert names == {"alpha"}
    assert rows[0]["uploaded_at"] == "2022-05-01T12:00:00.000Z"
    assert at == "2026-12-01T00:00:00.000Z"
    assert len(hashes) == 1
    shard, bodies = receipt_fixture(query=distribution_query({"alpha"}).replace("GROUP BY name, version", "GROUP BY name"))
    with pytest.raises(ValueError, match="differs"):
        prepare.checked_distributions(shard, bodies)
    shard, bodies = receipt_fixture()
    raw = next(p for p in bodies if p.suffix == ".jsonl")
    bodies[raw] += b"\n"
    with pytest.raises(ValueError, match="missing or changed"):
        prepare.checked_distributions(shard, bodies)


def test_distribution_pagination_requires_terminal_short_page(monkeypatch):
    shard, bodies = receipt_fixture(paginated=True)
    assert len(prepare.checked_distributions(shard, bodies)[1]) == 1
    monkeypatch.setattr(prepare, "RESULT_PAGE_SIZE", 1)
    with pytest.raises(ValueError, match="not exhausted"):
        prepare.checked_distributions(shard, bodies)


def test_mixed_evidence_weights_limit_repeated_groups_and_downweight_observed():
    rows = [
        {"identity_group_id": "a", "label_evidence": broad.VERIFIED},
        {"identity_group_id": "a", "label_evidence": broad.VERIFIED},
        {"identity_group_id": "b", "label_evidence": broad.VERIFIED},
        {"identity_group_id": "c", "label_evidence": broad.OBSERVED},
    ]
    weights = mixed_weights(rows, 0.5)
    assert np.isclose(weights.mean(), 1.0)
    assert np.isclose(weights[0] + weights[1], weights[2])
    assert np.isclose(weights[3], weights[2] / 2)
    with pytest.raises(ValueError):
        mixed_weights(rows, 0)


def test_prior_broad_dataset_exposes_unmapped_packages_and_url_guards(tmp_path):
    graph = broad.BroadIdentityGroups(
        ["pypi:old", "pypi:alias"], (),
        [("pypi:old", "https://github.com/example/source"), ("pypi:alias", "https://github.com/example/source")],
    )
    path = tmp_path / "identity-groups.json"
    path.write_bytes(broad.canonical(graph.manifest()))
    hashes = {"identity-groups.json": prepare.sha(path.read_bytes())}
    for split in broad.SPLITS:
        frame = pl.DataFrame(
            {"package_id": ["pypi:old"], "repo_group_id": [None], "identity_group_id": [graph.group_for("pypi:old")]},
            schema_overrides={"repo_group_id": pl.String},
        )
        if split != "train":
            frame = frame.head(0)
        path = tmp_path / f"{split}.parquet"
        frame.write_parquet(path)
        hashes[path.name] = prepare.sha(path.read_bytes())
    (tmp_path / "summary.json").write_bytes(broad.canonical({
        "target": broad.TARGET, "identity_grouping": graph.summary(), "artifact_sha256": hashes,
    }))
    packages, edges, urls, exposed = prepare.prior_identities([tmp_path], {})
    assert packages == {"pypi:old", "pypi:alias"}
    assert not edges and exposed == {"pypi:old"}
    assert urls == set(graph.urls)
    newer = broad.BroadIdentityGroups(packages | {"pypi:new"}, edges, urls | {("pypi:new", "https://github.com/example/source")})
    assert newer.group_for("pypi:new") == newer.group_for("pypi:old")
