import json
from types import SimpleNamespace

import httpx
import pytest
from scripts import d09_team as team
from scripts import expand_d09_cohort as expansion
from scripts import run_d09_drive as drive
from tools.coordination._common import atomic_bytes

from reposeer.collection.http.client import HTTPClient


def record(name, repository, status="candidate"):
    return {
        "package_id": f"pypi:{name}",
        "repo_full_name": repository,
        "screening_status": status,
        "source_url": f"https://pypi.org/pypi/{name}/json",
        "retrieved_at_utc": "2026-11-13T00:00:00.000Z",
        "info": {"name": name, "project_urls": {"Source": f"https://github.com/{repository}"}},
    }


def test_new_cohort_excludes_team_packages_repositories_and_duplicate_groups(tmp_path, monkeypatch):
    old = tmp_path / "old"
    targets = [
        {
            "package_id": "pypi:old",
            "repo_full_name": "Org/Reserved",
            "screening_status": "candidate",
        }
    ]
    atomic_bytes(
        old / "drive-targets.json",
        drive.canonical_json(
            {"targets": targets, "targets_sha256": drive.digest(drive.canonical_json(targets))}
        ),
    )
    inventory = tmp_path / "inventory"
    atomic_bytes(inventory / "inventory.json", b"{}")
    observed = []
    names = ["old", "new-same", "new-first", "new-alias", "new-unmapped", "new-second"]

    def query(http, root, name, sql):
        rows = [
            {"project": n, "names": [n], "first_upload_at": "2018-01-01 00:00:00"} for n in names
        ]
        body = drive.jsonl(rows)
        path = f"sources/{name}-{drive.digest(body)}.jsonl"
        atomic_bytes(root / path, body)
        atomic_bytes(
            root / "sources" / f"{name}.json",
            drive.canonical_json(
                {
                    "path": path,
                    "content_sha256": drive.digest(body),
                    "query_sha256": drive.digest(sql.encode()),
                }
            ),
        )
        return rows

    repos = {
        "new-same": "ORG/RESERVED",
        "new-first": "new/one",
        "new-alias": "NEW/ONE",
        "new-second": "new/two",
    }

    def scan(root, subject, http):
        observed.append(subject)
        n = subject[5:]
        return record(n, repos.get(n, ""), "unresolved" if n == "new-unmapped" else "candidate")

    monkeypatch.setattr(expansion, "query_rows", query)
    monkeypatch.setattr(expansion, "scan_package", scan)
    args = SimpleNamespace(
        output_dir=tmp_path / "expanded",
        exclude_run=[old],
        inventory_dir=inventory,
        max_packages=2,
        draw_count=6,
        workers=2,
    )
    result = expansion.build(args)
    assert result["packages"] == result["repositories"] == 2
    assert result["package_overlap"] == result["known_repository_overlap"] == 0
    assert "pypi:old" not in observed
    frozen, batches = team.frozen_inputs(args.output_dir)
    assert {r["package_id"] for r in frozen["targets"]} == {"pypi:new-first", "pypi:new-second"}
    assert len(batches) == 1
    original = (args.output_dir / "historical-registry.json").read_bytes()
    monkeypatch.setattr(
        expansion,
        "query_rows",
        lambda *a: pytest.fail("a frozen cohort must resume without a new draw"),
    )
    assert expansion.build(args) == result
    assert (args.output_dir / "historical-registry.json").read_bytes() == original
    client = tmp_path / "README.md"
    client.write_text("fixture")
    monkeypatch.setattr(team, "runtime_files", lambda: {"README.md": client})
    shared = tmp_path / "new-team"
    team.initialize(
        SimpleNamespace(
            shared_dir=shared,
            source_run=args.output_dir,
            inventory_dir=inventory,
            members=1,
            stop_after_batches=1,
        )
    )
    assert team.load_plan(shared)["assignments"] == {"1": [0]}


def test_screening_reuses_checked_evidence_and_rejects_tampering(tmp_path):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "info": {"name": "new", "project_urls": {"Source": "https://github.com/new/repo"}}
            },
        )

    with HTTPClient(transport=httpx.MockTransport(handler), max_retries=1) as http:
        first = expansion.scan_package(tmp_path, "pypi:new", http)
        assert first["screening_status"] == "candidate"
        assert expansion.scan_package(tmp_path, "pypi:new", http) == first
        assert len(calls) == 1
        checkpoint = next((tmp_path / "screening-cache").glob("*.json"))
        saved = json.loads(checkpoint.read_bytes())
        saved["record"]["repo_full_name"] = "someone/else"
        checkpoint.write_bytes(drive.canonical_json(saved))
        with pytest.raises(ValueError, match="checkpoint checksum"):
            expansion.scan_package(tmp_path, "pypi:new", http)


def test_screening_does_not_accept_a_different_package_identity(tmp_path):
    with HTTPClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "info": {
                        "name": "other",
                        "project_urls": {"Source": "https://github.com/new/repo"},
                    }
                },
            )
        ),
        max_retries=1,
    ) as http:
        result = expansion.scan_package(tmp_path, "pypi:new", http)
    assert result["screening_status"] == "unresolved"
    assert not expansion.eligible(result, set(), set(), set())


def test_exclusion_checksum_is_required(tmp_path):
    atomic_bytes(
        tmp_path / "drive-targets.json",
        drive.canonical_json({"targets": [], "targets_sha256": "changed"}),
    )
    with pytest.raises(ValueError, match="excluded team targets changed"):
        expansion.exclusions([tmp_path])


def test_freeze_rejects_a_package_not_matching_its_historical_source(tmp_path):
    source = b'{"project":"new","names":["new"],"first_upload_at":"2018-01-01 00:00:00"}\n'
    atomic_bytes(tmp_path / "sources/draw.jsonl", source)
    atomic_bytes(
        tmp_path / "sources/draw.json",
        drive.canonical_json(
            {"path": "sources/draw.jsonl", "content_sha256": drive.digest(source)}
        ),
    )
    changed = {
        "package_id": "pypi:new",
        "source_names": ["new"],
        "first_upload_at": "2019-01-01T00:00:00.000Z",
    }
    with pytest.raises(ValueError, match="differs from its historical source"):
        expansion.freeze(
            tmp_path,
            [(changed, record("new", "new/repo"), "draw")],
            [],
            {"package_ids": [], "known_repository_names": [], "source_targets_sha256": []},
            {},
            tmp_path,
        )
