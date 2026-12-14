"""Freeze an identity graph from source-checked D09 review inventories."""

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from scripts.run_d09_drive import file_digest
from tools.coordination._common import atomic_bytes

from reposeer.collection.persistence import write_json_atomic
from reposeer.modeling.identity_groups import IDENTITY_GROUPS_FILE, IdentityGroups


def merge_hashes(destination: dict[str, str], source: dict[str, str]) -> None:
    for path, expected in source.items():
        path = str(Path(path).resolve())
        if destination.setdefault(path, expected) != expected:
            raise ValueError(f"identity input manifests disagree on {path}")


def checked_review_identity_groups(
    review_dirs: Iterable[Path],
) -> tuple[IdentityGroups, dict[str, str]]:
    # Import lazily: the D09 review utilities also use the Model A split audit.
    from scripts.propose_d09_labels import checked_inputs, json_file

    graphs, sources = [], {}
    for directory in review_dirs:
        root = directory.resolve()
        mappings, _, hashes = checked_inputs(root)
        graphs.append(IdentityGroups.from_rows(mappings.values()))
        merge_hashes(sources, hashes)
        summary_path = root / "summary.json"
        metadata = [summary_path]
        for plan in json_file(summary_path)["plans"]:
            if plan.get("audit_dir"):
                audit = Path(plan["audit_dir"])
                metadata.extend(audit / name for name in ("summary.json", "input-manifest.json"))
        merge_hashes(sources, {str(path): file_digest(path) for path in metadata})
    return IdentityGroups().union(*graphs), sources


def prepared_identity_groups(
    data_dir: Path, summary: dict, universe: Iterable[dict], checked_files: dict[str, str],
) -> IdentityGroups:
    """Keep the full checked graph when a curated sample drops unlabeled rows."""
    observed = IdentityGroups.from_rows(universe)
    path = data_dir / IDENTITY_GROUPS_FILE
    declared = summary.get("identity_grouping")
    if declared is None:
        if path.exists():
            raise ValueError("undeclared identity grouping artifact")
        # Legacy prepared samples can be re-audited; they do not acquire a
        # broader identity scope until checked supplemental mappings are supplied.
        return observed
    expected = checked_files.get(str(path.resolve()))
    if expected is None or file_digest(path) != expected:
        raise ValueError("prepared identity grouping artifact changed or is unchecked")
    graph = IdentityGroups.from_manifest(json.loads(path.read_bytes()))
    if graph.summary() != declared or not graph.contains(observed):
        raise ValueError("prepared identity grouping differs from its summary or omits universe mappings")
    return graph


def run(review_dirs: list[Path], output: Path) -> dict:
    if output.exists():
        raise ValueError("choose a fresh identity output directory")
    graph, sources = checked_review_identity_groups(review_dirs)
    if not graph.edges:
        raise ValueError("no verified package/repository mappings")
    output.mkdir(parents=True)
    atomic_bytes(output / IDENTITY_GROUPS_FILE, graph.manifest_bytes(), immutable=True)
    write_json_atomic(output / "source-manifest.json", sources)
    summary = {
        **graph.summary(),
        "source_manifest_sha256": file_digest(output / "source-manifest.json"),
        "mapping_sources": len(sources),
    }
    write_json_atomic(output / "summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-dir", type=Path, action="append", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = run(args.review_dir, args.output_dir)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Identity grouping stopped: {error}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
