# RepoSeer CLI and Pipeline Reference

This is the detailed CLI and data-pipeline reference that previously formed the project README (sprint tasks T-010 to T-027).
For installation, the demo and an overview, see the [main README](../../README.md).

RepoSeer targets the probability that a **PyPI package** has confirmed maintenance abandonment in the next **12 calendar months** after `cutoff_at`. GitHub repositories supply observations; repository inactivity, archived status and LLM statements are candidate evidence, not labels or risk probabilities. The repository includes collection, normalization, feature construction, retrospective model experiments, specialist evidence analysis and CLI/API/UI orchestration. Live analysis can return reviewed known status, partial features or insufficient evidence. Predictive release still requires an eligible frozen model and validated feature coverage.

T-018 adds offline canonical normalization, observation-preserving deduplication and target-specific relevance. T-019 persists processed datasets; T-020 integrates bounded live collection, stored replay and data profiling. See [data normalization and T-019/T-020 handoff](../../docs/architecture/data_normalization.md).

## Tech Stack (Sprint 2)

- **Language & Runtime**: Python 3.12 managed via `uv`
- **Data Contracts**: Pydantic v2
- **Config Management**: `pydantic-settings` & PyYAML
- **HTTP Client**: HTTPX with shared bounded retry/backoff & rate limiting
- **Upstream Data**: GitHub REST API, PyPI, Google deps.dev, OSV
- **Web Extraction**: Trafilatura
- **Data Processing**: Polars
- **Storage Layer**:
  - Raw: JSONL (`data/raw/`)
  - Processed: Parquet (`data/processed/`)
  - Query / Analytics: Embedded DuckDB
- **CLI**: Typer + Rich
- **Code Quality & Testing**: Ruff, Pytest, respx

## Directory Layout

```text
reposeer/
├── pyproject.toml
├── uv.lock
├── .python-version
├── .env.example
├── configs/            # YAML runtime configurations
├── docs/               # Architecture, contracts, and ADRs
├── src/reposeer/
│   ├── cli/            # Typer CLI commands
│   ├── clients/        # Upstream API clients (GitHub, PyPI, etc.)
│   ├── collection/     # Shared HTTP, retry, rate limit, checkpoints
│   ├── collectors/     # Domain data collectors
│   ├── technology/     # Rule-based detector & alias canonicalization
│   ├── processing/     # Polars normalization, deduplication, filtering
│   ├── storage/        # JSONL, Parquet, and DuckDB layers
│   ├── profiling/      # Dataset quality & profiling reports
│   └── pipelines/      # Integrated collection pipelines
├── data/               # Raw, processed, features, and reports
├── scripts/            # Utility scripts
└── tests/              # Pytest unit and integration test suites
```

## Quick Start

### 1. Prerequisites & Environment Setup

RepoSeer uses `uv` for fast, reproducible dependency resolution:

```bash
# Create Python 3.12 virtual environment
uv venv --python 3.12

# Activate virtual environment
source .venv/bin/activate

# Install package in editable mode with development dependencies
uv sync --extra dev --frozen
```

### 2. Environment Variables

Copy the example `.env` file and set your GitHub token:

```bash
cp .env.example .env
# Edit .env and supply GITHUB_TOKEN
```

### 3. Running the CLI

```bash
# Display help
reposeer --help

# Collect current GitHub metadata (canonical raw -> processed Parquet)
uv run reposeer collect pallets/flask --source github
uv run reposeer collect --repos-file repositories.txt --source github

# Resolve technologies & generate external search terms (T-015)
reposeer detect-tech pallets/flask

# Fetch external candidates into canonical raw document observations (T-017)
uv run reposeer crawl-external --from-stored

# Offline vertical GitHub -> technology -> HN candidate -> canonical raw replay
uv run python scripts/smoke_test.py --offline

# Live smoke is explicitly opt-in; no HN hit reports external_unavailable
uv run python scripts/smoke_test.py pallets/flask --live
```

### 4. Running Tests & Quality Checks

```bash
uv sync --extra dev --frozen
uv run python scripts/export_contract.py --check
uv run python scripts/validate_examples.py
uv run ruff check src tests scripts
uv run pytest -q -m "not smoke"
```

### 5. Common Collector Utilities

GitHub and external collectors share HTTP timeout, retry/backoff, rate-limit
handling, optional TTL response caching, logging, and atomic run checkpoints.
See [Common collector utilities](../../docs/architecture/collector_utilities.md) for
configuration, shared-session usage, checkpoint semantics, and the offline smoke test.


## External crawling (T-017)

`crawl-external` consumes T-016 discovery JSONL, `ExternalCandidate` objects (Python),
or a single public URL. It fetches bounded HTML/native API bodies, extracts metadata
and text, and appends validated observations to `data/raw/external/documents.jsonl`.
Timeouts, redirect failures, empty content and parser errors remain explicit in
per-run manifests. Publication dates never prove historical content availability.
For discovery RawRecords, the fetch target is required `payload.candidate_url`; missing or
invalid URLs fail before fetching, with no fallback to the provider observation `source_url`.
Candidate groups join exact canonical URLs/candidate IDs and keep the first input as the
primary fetch target. One fetch attempt per group retains all compact `discovery_references`,
including raw/run/candidate IDs and query/job associations, without rewriting T-016 raw.
For an HN-discovered blog, capture `source=web` and `source_record_id=null`; HN identity stays
in `discovery_provider`, `discovery_source_item_id`, `discovery_source_url` and lineage. Genuine
native captures retain only their own verified native item ID; final redirects stay in `fetched_url`.

The CLI scans JSONL incrementally and accepts more than 1,000 observations; `--max-candidates`
(1–1,000) bounds attempted groups, not input lines. Canonical requests contain only the current
batch. Counts distinguish input observations, unique groups and attempts. Grouping still uses
memory proportional to unique primaries and compact references, and scans the whole input to
retain later associations. Cursor offsets address the deterministic unique sequence and require
the same ordered, unchanged inputs; the offset is not a durable snapshot checkpoint.

Pass `--discovery-state PATH` (repeatable; Python: `discovery_state_paths=[path]`) only for
explicitly known T-016 states. Version, raw integrity, candidate IDs and query/job associations
are checked before use. Without them `discovery_lineage_complete=false`; stable run/raw/candidate
IDs support later projection joins. Complete means relative to the supplied projection snapshots,
not a globally exhaustive discovery history. No neighboring metadata files are loaded implicitly.
Native routing, URL safety, redirect and response-size limits remain enforced.
See [crawler contract, CLI and T-018 handoff](../../docs/architecture/external_crawler.md).

```bash
uv run reposeer crawl-external --candidates-file data/raw/external/discovery.jsonl
uv run python scripts/crawl_external_sample.py --data-dir /tmp/reposeer-t017-demo
```

## Automatic PyPI package discovery and sampling (T-020A)

Generate package targets without entering package names, using a streaming snapshot
of the official PyPI Simple Index and reproducible SHA-256 priority sampling:

```powershell
uv run reposeer discover-packages --source pypi-simple --count 1000 --seed 20261020 --batch-size 50 --data-dir data
```

Interactive terminals show progress on stderr (up to 4 refreshes/second).
Use `--no-progress` to disable it; CI/non-TTY stderr disables it automatically.
Download shows decoded bytes, speed and retry attempt without an unknown-total
percentage/ETA. Parsing percentages measure bytes read; SQLite uses a spinner,
and batch counts advance after durable verified writes. Progress preserves sampling
results and keeps the summary on stdout.

The summary prints the new sampling UUID, snapshot checksum, actual frame counts,
registry CSV, manifest and batch paths. Use one generated batch with T-020:

```powershell
uv run reposeer collect-dataset --targets-file "data/registry/runs/<sampling-UUID>/batches/batch_001.txt" --data-dir data --mode live
```

Sampling does not automatically collect packages. T-020 accepts at most 100 targets
per invocation; use batches rather than the aggregate targets.txt for larger samples.
Registry CSV starts with `name_valid_only/not_checked/not_started`; index presence
provides no verified repository mapping or maintenance/abandonment status.

Offline alternatives use the same sampler:

```powershell
uv run reposeer discover-packages --source snapshot --snapshot "data/registry/snapshots/<sha256>.html" --count 1000 --seed 20261020 --batch-size 50 --data-dir data
uv run reposeer discover-packages --source file --input-file packages.txt --count 3 --seed 42 --batch-size 2 --data-dir data
```

File input is UTF-8, one PyPI name or pypi: ID per line; blank/full-comment lines
are allowed. Optional `--exclude-file` explicitly excludes normalized names.
Snapshot replay verifies bytes and metadata and retains original retrieval time.
Defaults: seed 42, batch size 50, decoded index budget 256 MiB (max 512 MiB).
Count is 1-10,000; batch size 1-100. Current snapshots are not historical cohorts.
Outputs live under Git-ignored `data/registry/`. Use one writer per root and local
system TEMP for SQLite scratch, especially on Windows/Google Drive Stream.
See [sampling algorithm, provenance, outputs and limits](../../docs/architecture/package_discovery.md).

## Integrated collection and profiling (T-020)

`collect-dataset` orchestrates existing T-013?T-019 components. Create a UTF-8
`targets.txt` (blank lines and full-line comments are allowed):

~~~text
pypi:flask
pypi:requests
pypi:pydantic
~~~

~~~bash
uv run reposeer collect-dataset --targets-file targets.txt --data-dir data --mode live
uv run reposeer collect-dataset --targets-file targets.txt --data-dir data --mode stored
uv run reposeer profile --data-dir data
uv run python scripts/profile_dataset.py --data-dir data --output data/reports/data_quality/profile_report.json
~~~

Live mode fetches current PyPI evidence, verifies mappings through one GitHub
metadata/activity batch, detects technology from recorded metadata, discovers and
crawls only that discovery run's candidates, then processes and profiles. It does
not collect README/manifests or call an LLM implicitly. Use an isolated `--data-dir`
for experiments; existing observations are append-only. The default live adapters
share one owned HTTP session with cache under that root. Credentials come from
existing configuration, never targets or reports.

Defaults: `--groups all`, `--max-pages 2`, `--max-records 200`,
`--discovery-sources hackernews`, `--discovery-max-pages 1`,
`--discovery-max-records 30`, `--max-candidates 15`. Budgets retain the limits of
the underlying services; exhaustion means partial coverage, not completion.
`collect-dataset --help` lists all options. Exit codes are 0 for complete requested
scope, 1 for partial/failed execution, and 2 for invalid configuration before work.

Stored mode makes no network calls and writes no new raw data. It resolves targets
only from saved evidence, may run recorded technology detection, and replays all
eligible T-018 raw inputs under the root through T-019. Collection reports distinguish
requested targets from that whole-root processing and profiling scope. Replaying
inserts zero existing canonical observations; processing audit rows grow per run.
PyPI metadata and discovery candidates are not treated as fetched document inputs.

`--cutoff-at` is accepted only in stored mode for diagnostics. Current mapping and
freshness never establish historical validity or historical snapshots. Missing
PyPI/GitHub evidence stays unresolved/ambiguous; repository-only targets never become
packages through name similarity. Technology detection is distinct from the optional
D03 Functional Profiler. No features, labels, agents, training or inference run here.

Outputs (paths inside manifests are root-relative where portable references apply):

~~~text
data/metadata/collection_runs/integration_<UUID>.json
data/reports/data_quality/collection_profile_<UUID>.json
data/reports/data_quality/data_profile_<UUID>.json
data/processed/<dataset>/<dataset>.parquet
~~~

The seven existing tables remain `repositories`, `github_activity`,
`github_activity_details`, `external_documents`, `external_relevance`,
`external_lineage` and `processing_audit`. Profiles include missing datasets as
`present=false` with null row counts, per-column missingness, duplicate-input
denominators, retrieval freshness, unknown availability, and relevance counts/rates.
Collection completeness, source coverage `not_verified` and historical validity
`unverified` remain separate. Unavailable external sources and partial child runs
remain visible; successful artifacts survive later failures.

Use the saved child IDs with existing start/resume/cursor commands, then stored
replay. T-020 does not add an integration resume engine or a transaction across
seven files. [Integration architecture, report sample and recovery semantics](../../docs/architecture/collection_integration.md).

~~~bash
uv run --frozen pytest -q tests/integration/test_collection_pipeline.py
uv run --frozen pytest -q -m "not smoke"
uv run --frozen ruff check src tests scripts
~~~

## Offline processed datasets (T-019)

T-019 replays saved canonical JSONL through the unchanged T-018 normalizer, then
writes explicit-schema Zstd Parquet and a processing manifest. It calls no API or
LLM and does not modify raw inputs. `StoragePaths(--data-dir)` controls all outputs.

~~~bash
uv run reposeer process --help
uv run reposeer process --data-dir data
uv run reposeer process --data-dir data --raw data/raw/github/repositories.jsonl --raw data/raw/external/documents.jsonl
uv run reposeer process --data-dir data --targets-file verified_targets.json --cutoff-at 2024-01-01T00:00:00.000Z
uv run python scripts/rebuild_processed.py --data-dir data
~~~

Default discovery uses existing GitHub repository/activity JSONL and external
documents, never external discovery candidates. Missing explicit files fail.
Optional targets must be a strict JSON array of upstream `VerifiedTargetContext`
objects; none are inferred. Without targets, documents persist without relevance.
An empty/no-eligible run fails; mixed accepted/rejected inputs are partial and the
CLI exits 1. Invalid arguments/target files exit 2 before processing starts.
Once a run starts, input/persistence failures exit 2 and record a failed manifest
when the destination is writable.

Seven datasets live at `<data-dir>/processed/<name>/<name>.parquet`:
`repositories`, `github_activity`, `github_activity_details`,
`external_documents`, `external_relevance`, `external_lineage`,
`processing_audit`. Optional empty datasets do not create schemaless files or erase
old rows. Nullable counters/availability remain null; observations and content
revisions are retained. Replay inserts zero existing observation rows; audit history
is separate per processing run. Conflicting keys/raw UUID fingerprints fail.

Manifests are `<data-dir>/metadata/collection_runs/processing_<UUID>.json`.
`processing_status=complete` means successful local processing, while
`source_coverage=not_verified` makes no completeness claim about upstream data.
Atomicity is per Parquet file, not a multi-file transaction; a failed run records
written/failed/pending datasets and can be replayed idempotently. Use one writer at a
time for a storage root. A cutoff only requests T-018 diagnostics, not historical proof.

Each dataset entry adds optional `content_sha256` (streamed SHA-256 of the physical
Parquet bytes) and `relative_path` (POSIX `processed/<dataset>/<dataset>.parquet`).
Resolve portable paths as `storage_root / Path(entry.relative_path)`; the existing
`path` remains compatibility/debug metadata for the original environment. Missing
optional files have a null hash and their expected relative path. Legacy manifests
without these fields remain readable and are never silently migrated.

A fingerprint describes bytes at that run, not an immutable snapshot: later
incremental writes change the current file while earlier manifests retain their
original hashes. Comparing an old hash with current bytes does not establish
corruption. Hash-read failure after a successful write fails the run, preserves the
valid file and its actual row counts, and permits idempotent replay. T-020 can use
these paths and fingerprints; they verify neither source coverage nor historical
validity. Full T-020 orchestration remains planned.

~~~python
from pathlib import Path
from reposeer.storage.query.duckdb import DuckDBQueryEngine

engine = DuckDBQueryEngine()
try:
    engine.register_parquet("repositories", Path("data/processed/repositories/repositories.parquet"))
    print(engine.execute_sql("SELECT repo_id, retrieved_at FROM repositories"))
finally:
    engine.close()
~~~

See [dataset grains, APIs and manifest semantics](../../docs/architecture/data_architecture.md).
T-020 receives processed paths/counts and manifests; full collection orchestration,
D09 features/labels, D10 training and D11 inference remain unimplemented.

## Data contract (T-011)

Canonical exchange contract `0.1.0` aligns with T-008 architecture v0.3. Models, identity helpers, strict record/pair validation and typed GitHub adapters live in `src/reposeer/contracts/`; `src/reposeer/schemas/` remains legacy/internal DTOs.

```python
from reposeer.contracts import RawRecord, GitHubRepository, validate_record
from reposeer.contracts.adapters import GitHubRepositoryContractCollector, GitHubRepositoryContractNormalizer
```

`RepositoryService.collect_and_store` now follows native GitHub JSON → validated RawRecord → append-only JSONL → validated GitHubRepository → flattened Parquet → DuckDB. It uses T-012 HTTP utilities and preserves injected session ownership. Unknown counts stay null; unavailable raw HTTP body hashes/status stay null. Current observations cannot become historical features. Raw persistence and fetch checkpoints are separate.

Generated artifacts: `docs/contracts/data_contract.schema.json`, `types.ts`, `schema_reference.md`. See [contract](../../docs/contracts/data_contract.md), [feature grain](../../docs/contracts/feature_grain.md), [raw](../../docs/contracts/raw_record.md) and [processed models](../../docs/contracts/processed_entities.md). `examples/contracts/*.json` contains 19 synthetic, cross-consistent fixtures; invalid examples are under `tests/fixtures/contracts/invalid/`.

Using Python 3.12 with the activated project virtualenv (on Windows: `.venv\Scripts\Activate.ps1`):

```bash
uv sync --extra dev --frozen
python scripts/export_contract.py
python scripts/export_contract.py --check
python scripts/validate_examples.py
python -m pytest -q tests/contracts tests/integration/test_github_contract_pipeline.py
python -m pytest -q -m "not smoke"
python -m pytest -q tests/unit/collection tests/integration/test_github_pipeline.py tests/integration/test_external_pipeline.py tests/integration/test_collector_utilities.py
python -m ruff check src/reposeer/contracts scripts/export_contract.py scripts/validate_examples.py tests/contracts tests/integration/test_github_contract_pipeline.py
```

The offline integration demo uses fake GitHub payloads and HTTPX MockTransport, replays JSONL without refetching, verifies nullable Parquet columns and queries them with DuckDB. Default verification needs no network/credentials; live `smoke` tests are optional. The repository CLI remains a local demo entrypoint. Other collectors, technology linking business logic, snapshot feature computation, broader package-first CLI, dependency/vulnerability and label pipelines are outside T-011. Stored legacy files are never silently migrated; see the explicit ID migration helper and dataset migration notes in the contract.


## GitHub repository batch collection (T-013)

Collect several current GitHub repository observations with the same service/client:

```bash
reposeer collect --repos-file repositories.txt --source github
# The existing single-repository command remains available:
reposeer collect pallets/flask
```

The UTF-8 input file contains one `owner/repo` or HTTPS GitHub repository URL per line:

```text
# Current repository metadata targets
pallets/flask
https://github.com/pydantic/pydantic
psf/requests
```

Blank lines and full-line comments are ignored; inline comments are not parsed.
Supply either a positional target or `--repos-file`, with 1 to 1,000 batch entries.
Both single and batch collection support only `--source github` (the default).
`pypi`, `external`, `all` and other sources exit 2 as unsupported before creating a client.
`collect-activity` is a separate supported command. `process` now runs offline T-019 persistence; `build-features` remains a stub; `FullPipeline` currently delegates only GitHub metadata.
URLs with credentials, ports, queries, fragments, clone suffixes or extra path segments
are rejected. Invalid entries are reported without echoing potentially sensitive input.

`RepositoryService.collect_many(targets)` returns an immutable `RepositoryBatchResult`
with per-target items and actual raw/processed write counts. It shares one UUID run ID
across single-subject canonical requests. Equivalent slugs/URLs/case variants are
fetched once; verified duplicate numeric repository IDs are stored once per batch.
A new run appends new observations rather than deduplicating history.

Raw observations append to `data/raw/github/repositories.jsonl`. Eligible canonical
repositories append to `data/processed/repositories/repositories.parquet` via one
Parquet read/write at the end of the batch. Paths use configured `StoragePaths`.
Single-repository and batch collection share public verification and eligibility
screening. Private/internal repositories, unverified public status and invalid native
visibility metadata are blocked before raw persistence. Public forks, templates and
mirrors retain raw audit evidence but are excluded from processed output; single-repo
collection raises `CollectionError` with the screening reasons. Archived repositories
remain eligible; stars, popularity and primary language are not exclusion criteria.
Raw remains append-only. **Metadata screening passed does not mean that
package-to-repository mapping has been verified.** No abandonment labels are assigned.

Parquet writes use a temporary file in the destination directory, close its handle,
write the complete file with `zstd`, then replace the destination with `os.replace`.
Temporary files are cleaned up on failure; the previous destination remains intact
if writing or replacement fails. Atomic replacement depends on filesystem support
and does not resolve concurrent writers or cloud synchronization conflicts, or provide
full transaction semantics.

`complete` means all entries are stored, excluded or duplicate (exit 0). `partial`
means failures alongside stored/excluded entries; `failed` means there were failures
without a stored/excluded entry (both exit 1). A normalization failure preserves raw;
a final Parquet write failure raises `CollectionError` and does not report success.
Existing incompatible Parquet schemas require explicit migration. Alias/rename history
is not verified: a conflicting provider name is rejected even when its ID is familiar.
These are current observations, with exact raw retrieval provenance, not historical
backfill. Current PyPI mapping is a separate pure resolver; historical snapshots remain planned.
Activity collection is implemented through the separate T-014 service/CLI below.

Run offline verification yourself in the existing Python 3.12 environment:

```bash
python -m pytest -q tests/integration/test_github_repository_batch.py tests/integration/test_github_contract_pipeline.py tests/contracts
python -m pytest -q -m "not smoke"
```

For manual live verification, create `repositories.txt` with public repositories you
intend to collect, configure `GITHUB_TOKEN` through the existing environment setup,
and run the batch command above. Check its summary, replay the raw JSONL using
`JsonlStorage.read_contract_records`, and inspect the projected Parquet with Polars
or DuckDB. Live collection writes new observations to the configured data directory.


## Technology resolution & search terms (T-015)

T-015 resolves curated technology concepts from supplied repository metadata (`GitHubRepository`,
legacy `RepositoryRecord`, dictionaries, or a recorded repository `RawRecord`), owner/repo strings,
README/description text, topics, Python manifests, explicit dependencies and pinned aliases/slugs or
`tech:<slug>` IDs. It performs no network requests, external search, LLM calls or storage writes.
An owner/repo string supplies a textual subject; it does not fetch current GitHub metadata.

`DetectionResult.resolved_specs` contains curated `TechSpec` catalog identities, `primary_spec` is the
explicitly pinned or exact curated upstream concept, and `detected_signals` explains each match.
Signals contain `technology_id`, optional numeric `repo_id`, textual `repo_full_name`, source,
confidence, matched token/context, dependency scope, source URL and recorded raw IDs when present.
Observation source, retrieval time and availability are retained separately from signal source.
Relationships distinguish `implements`, runtime `depends_on`, `optional_dependency`,
`dev_dependency`, language/topics, pins and text `mentions`. README examples, badges and install
commands remain mentions; they do not establish package usage. Numeric IDs in dictionaries and
legacy DTOs remain unverified until a matching GitHub raw observation validates both the ID and
repository name. Validated canonical `GitHubRepository` inputs also establish verified identity.
Signals and `metadata["repo_id"]` use only that verified ID; `metadata["supplied_repo_id"]` separately
retains a syntactically valid caller ID without claiming verification. Exact curated owner/repo
mapping resolves an upstream concept without proving a numeric ID. Unrelated repositories named
`requests` or `flask` are not upstream matches.
PyPI distribution names use the shared identity normalization and curated package mappings;
unknown dependencies are diagnostics, not new technology concepts.

```python
from reposeer.technology import detect_technologies

result = detect_technologies(
    repo="pallets/flask",
    manifest_files={"requirements.txt": "Werkzeug>=3.0\nJinja2>=3.1.2\nclick>=8.1.3"},
    topics=["python", "web"],
    readme_content="# Flask\nA micro web framework written in Python.",
)
for spec in result.resolved_specs:
    print(f"tech:{spec.slug}", spec.name, spec.category)
for term in result.search_terms:
    print(term.priority, term.platform, term.intent, term.query)
assert result.entities == []  # No recorded observation was supplied.
```

Canonical output uses only `reposeer.contracts.TechnologyEntity`, T-011 version `0.1.0`.
`entities` and `primary_technology` contain only validated canonical output backed by recorded
observations or existing validated canonical provenance. Without it, entities are omitted with
explicit diagnostics, while specs/signals/search terms remain usable by T-016. The resolver never
invents `raw:<UUID>`, official URLs, retrieval times or availability times. Unknown `available_at`
stays null. Provenance establishes observation origin, not technology identity by itself.
`TechSpec.to_contract_entity()` requires a matching catalog or GitHub repository `raw_record`;
arbitrary provenance alone and direct document construction are rejected. Documentation must go
through detector checks binding exact recorded content, a recognized signal and a verified subject.
The existing `provenance`, `raw_record_id`, `source_url` and timestamp keywords remain accepted as
consistency checks against actual evidence. A catalog observation proves a concept, not arbitrary
repository links; only matching recorded curated upstream evidence supports `repo_ids`.
Catalog specs store collection fields as immutable tuples while accepting existing list-based construction.
The detector's optional `clock` is retained for compatibility and never supplies evidence time.

To normalize an existing persisted repository observation, pass the actual raw record:

```python
from pathlib import Path
from reposeer.storage.raw.jsonl import JsonlStorage
from reposeer.technology import detect_technologies

records = JsonlStorage().read_contract_records(Path("data/raw/github/repositories.jsonl"))
if records:
    result = detect_technologies(records[0])
    for entity in result.entities:
        print(entity.technology_id, entity.provenance.raw_record_ids)
```

`raw_records=` can additionally supply already-recorded evidence. A GitHub repository observation
supports only its exact payload metadata, not separately supplied README/manifests. For supplied
content, an existing `source_archive` or `project_docs` observation must have the same verified
`repo_id` and exact payload `readme_content`, `manifest_files` or `dependencies`; a supplied
`full_name` must agree. A `technology_catalog` observation identifies only its matching payload
`slug`, `id` or `technology_id` (canonical slug or `tech:<slug>`); identity fields and any
technology identity in `source_record_id` must agree. Existing canonical pinned entities preserve
their original provenance and links, as do valid historical canonical repository observations.
Callers are responsible for recording observations before passing them; this resolver does not
verify external storage persistence or build a raw writer. Canonical `repo_ids` are limited to
recorded curated upstream implementation evidence; dependencies and mentions remain structured
signals, without being converted into upstream identity links. A catalog-only observation does
not establish that a repository uses the technology.

Detection precedence is pins, exact curated upstream mapping, dependencies, topics, language,
then README heuristics. Stronger evidence determines confidence; all distinct signal meanings
remain visible. Results and queries have stable ordering and deduplication. Search priority 1
is verified repository-specific discovery, 2 primary technology, 3 its ecosystem and 4 secondary integration.
`SearchTermGenerator(max_terms_per_intent=2)` limits each `(intent, platform)` across the entire
call after priority sorting, rather than granting every dependency its own budget. Zero disables
queries. Secondary concepts get ecosystem/integration queries only. Queries use contextual
keywords without provider-specific Boolean operators or ambiguous aliases; ecosystem topics
already covered by the primary name/category are omitted case-insensitively, while useful phrases
such as `HTTP client` remain. With no primary,
verified subject-only queries have `SearchTerm.tech_slug=None`; curated names alone do not authorize exact repository queries. An unverified unknown subject
produces no invented canonical slug or repository queries. This nullable field is an explicit
resolver API refinement and does not change T-011.

CLI usage (local/manual input; no external retrieval):

```bash
reposeer detect-tech . --pinned tech:flask
reposeer detect-tech pallets/flask --readme README.md --requirements requirements.txt --topic python
reposeer detect-tech pydantic/pydantic --pyproject pyproject.toml --pinned tech:pydantic --json
```

The CLI preserves its existing options. Local directories auto-read supported README files,
`requirements.txt`, `pyproject.toml`, `setup.cfg` and `setup.py`; explicit file options override
local files. File errors are Typer errors, parser diagnostics and missing evidence are displayed,
and JSON includes input mode and `externally_retrieved=False`. JSON is a structured resolver
result; only its `entities` follow the canonical T-011 entity contract.

Python manifests use `packaging.Requirement` (the existing locked packaging distribution is now
a runtime dependency) for PEP 508 names, extras, markers and named URLs. URL fragments survive
comment stripping; named VCS `#egg=` references are supported. Pip options/includes/constraints
are never dependencies; referenced files are not read implicitly. `tomllib` handles PEP 621,
optional groups, Poetry groups and explicit Flit requirements. Build-system dependencies and
project names are excluded. Scopes distinguish runtime, optional and dev declarations. Invalid
TOML and unsupported forms produce diagnostics via `parse_manifests()`; compatibility name-list
parsers raise for parse/unsupported errors rather than silently returning an empty success.
`setup.cfg` is parsed statically and `setup.py` only accepts literal top-level setuptools arguments;
no project code is executed. Dynamic dependency calculation and full dependency resolution are
unsupported. README heuristics suppress common English words, negative/comparative and historical
mentions, but are not a semantic parser and can still miss context. Confidence is recognition
confidence, never abandonment probability, and README keywords do not change technology lifecycle.

**T-015 does not establish historical cutoff-safe technology usage merely by observing current
project files.** T-016 providers, T-017 crawling, T-018 normalization/storage pipelines, T-019
processed storage, live auto-fetch and historical reconstruction remain outside this resolver.

Manual verification in the existing Python 3.12 environment:

```bash
python -m pytest -q tests/unit/technology tests/integration/test_technology_detection.py
python -m pytest -q tests/contracts
python -m pytest -q -m "not smoke"
python -m ruff check src/reposeer/technology src/reposeer/cli/detect_tech.py tests/unit/technology tests/integration/test_technology_detection.py
reposeer detect-tech . --pinned tech:flask --json
```


## Implementation boundary (architecture v3)

| Task | Implemented | Limit / next step |
| --- | --- | --- |
| T-010 | Offline vertical metadata -> technology/query -> HN candidate -> canonical discovery JSONL replay, plus Parquet/DuckDB | Live is opt-in; a search hit is unverified, not full article evidence |
| T-011 | Canonical 0.1.0 models, validators, generated artifacts and examples | Legacy DTOs remain internal; no new label/feature contract |
| T-012 | Shared HTTP retries/rate limit/cache, ownership and run checkpoints | Fetch progress alone does not guarantee raw durability |
| T-013 | Single/batch GitHub metadata, screening, dedup, raw-first Parquet | Current observation; github is the only collect source |
| T-014 | Five activity groups, durable journal, batch start/resume, per-group coverage | Moving API pages cannot reconstruct history; errors/budgets retain partial coverage |
| T-015 | Deterministic stack resolver, aliases/dependency scopes and bounded queries; optional extractive Functional Profiler | Technology queries are not D04 same-function search; profile is not a risk or abandonment label |
| T-016 | HN/DEV.to/Stack Exchange discovery, query/job lineage and durable run resume | Candidates remain unverified; source pagination is not historical content proof |
| T-017 | Bounded HTML/native API crawling, metadata/text extraction, durable raw capture and batch manifest | Current observations; historical content availability and relevance remain unverified |

`package_id=pypi:<PEP503-name>`, `repo_id=github:repository:<numeric-id>`;
future ML grain is `(package_id, cutoff_at)` and `repo_group_id` groups packages sharing a repo.
`event_at`, `available_at` and retrieval time are distinct. Current GitHub activity keeps
`available_at=null`; event time before cutoff does not establish historical availability.
Unknown/missing/partial counts stay distinct from zero. Contributors are current aggregates,
PR state is observed at fetch, and GitHub releases are not PyPI releases. Archived repos remain
collectable. Future product states are `already_abandoned`, `scheduled_cessation`,
`status_unverified`; no label assignment is implemented here.

Smoke search hits go to `data/raw/external/discovery.jsonl`, with
`record_stage=discovery_candidate`, `discovery_status=unverified`, `content_status=not_fetched`
and `discovery_provider=hackernews`. They are not crawled Articles, verified relevance or E1/E2
features; the smoke does not write candidates to `data/raw/external/articles.jsonl`.

### External discovery (T-016)

```cmd
uv run reposeer discover-external pypi:flask --sources hackernews,devto --window-days 30 --max-pages 2
uv run reposeer discover-external pypi:flask --sources hackernews,devto --resume RUN_ID --max-pages 2
uv run reposeer discover-external --from-stored --resume RUN_ID --sources hackernews
uv run reposeer discover-external pallets/flask --sources hackernews,devto --include-technology-context --max-pages 2
```

`--max-pages` bounds each provider-query job on each invocation; `--max-records` bounds immutable raw
observations across the logical run (including distinct native metadata for the same candidate).
`records_emitted`/`records_observed` count those logical-run observations; `candidate_count` counts
unique projected candidates. Replaying existing observations does not append them again.
Resume uses saved job cursors, target, provider policy and window; changed plans/policies/windows are rejected. A bare API cursor is supported only for
one unambiguous job and cannot claim that a skipped prefix was observed. Legacy runs without
durable job state must start a new run rather than guess cursors. RSS/news remain unavailable stubs; unknown source names are errors.
A rolling lookback ending now is current discovery (five-minute request/start clock tolerance).
An explicit historical flag or genuinely past upper bound requires historical-window support.
Exhausting today's API pagination does not verify a historical corpus or historical content.

`source_url` identifies the provider item/observation endpoint. T-017 must fetch
`payload.candidate_url` (also retained as `payload.url`), not infer an article fetch from that
source URL. `http_status`, `raw_body_sha256`, `available_at` and canonical candidate subject IDs
remain null; search targets, native item fields, match heuristics and query associations stay
in payload/manifest metadata. Exact links are discovery hints, not verified relevance.

Raw observations are immutable. Rediscovery of identical native metadata reuses the original
observation without changing its raw ID, first-query payload or timestamps. Different native
metadata can produce a new observation with a new ID; this does not assert a native revision.
Only the derived candidate projection merges query associations and best match metadata.

The fsynced `metadata/collection_runs/discovery_state_<run_id>.json` (state format 1) stores
immutable `records`, mutable `candidate_projections` and per-job cursors atomically before the
RunManager checkpoint advances. Projections reference their `raw_record_ids` and query/job IDs;
they are also exposed through `result.discovery_manifest["candidate_projections"]`, with a
`candidate_projection_path` pointing to durable state. T-017 can use these aggregates separately
from immutable raw observations. The raw discovery JSONL is append-only under one writer:
existing identical IDs are skipped, conflicting contents for an ID raise an integrity error,
and records from every run are preserved. Resume appends missing durable observations once,
including after an interrupted publication/acknowledgement, without refetching completed pages.
Legacy unversioned mutable-raw states are rejected; start a new run rather than migrate them.

For recorded GitHub inputs, scope saves the exact upstream raw ID, source/type, repository
identity and a fingerprint of the validated input snapshot. `--from-stored --resume` selects
that exact record even when newer observations of the same repo exist. Identical duplicate
lines are harmless; missing originals, conflicting IDs or changed contents fail without
switching input. Manual-target runs continue to resume with their explicit target.
`planned_query_set_hash` identifies terms, `actual_query_set_hash` identifies attempted resolved
provider/query/window/filter jobs, and `execution_policy_hash` binds all resolved jobs for resume.

D04 expands functions only from a matching, grounded D03 backend output with verified package
scope. Historical expansion also requires the same D03 `cutoff_at` and source fingerprints.
Without technology opt-in, missing/ineligible profiles produce direct-only queries with
diagnostics. Unverified alternatives never produce alternatives/migration queries. Direct discovery remains the default.
`--include-technology-context` optionally reuses T-015 `generate()` with resolved catalog
concepts, without repository identity expansion or GitHub API calls. Technology-level results
are broad context, not verified package- or repository-specific evidence. Their terms,
query associations and jobs carry `context_level=technology_level` and the technology slug;
keywords alone cannot produce exact-URL matches. No recognized concepts means direct queries
plus `technology_context_unavailable`, with no guessed technology. A plain manual target does
not fetch GitHub metadata to detect its stack. Mode is bound to the saved execution scope;
repeat the flag on resume of an enriched run. Conflicting modes are rejected, including when
no additional technology queries were generated. Added queries change planned/actual hashes.
Canonical request/result validation uses an observation-scope adapter because T-011's generic
subject/as-of pair rules describe verified evidence; discovery independently validates target
lineage and publication-window filtering without inventing subject matches or availability.

### Durable activity start/resume

```bash
uv run reposeer collect-activity start --repos-file repositories.txt --groups commits,issues,pull_requests,contributors,releases --max-pages 5 --max-records 500
# Use the run ID printed by start:
uv run reposeer collect-activity resume --run-id <run-id>
```

Raw pages are synced before the durable checkpoint advances. Pending journals replay on resume
without duplicate raw IDs or source records within a logical run. Exhausted budgets do not mean
complete pagination. Prior HTTP/native errors remain in coverage after recovery.

### Current package mapping (minimal D01 safety)

`PackageRepositoryResolver.resolve_current(package_name, pypi_metadata, github_repository)`
performs no network calls. Supply PyPI JSON (including `info.name` and `info.project_urls`) and
an already fetched canonical GitHubRepository or native provider payload with validated numeric
`id` and `full_name`. Only exact root GitHub URLs under Source/Repository/Code can verify a
current association; conflicting URLs are ambiguous and Home alone is insufficient.
Results keep `scope_quality=repo_only` and `historical_validity=unverified`; monorepo package
subdirectories and historical mappings are not inferred. Legacy URL-only `map_package` raises
`unverified_mapping_requires_source_evidence`.

### Optional Functional Profiler (bounded D03 extension)

Technology Resolver identifies stack relationships. Functional Profiler describes documented
user problems, capabilities and use cases. It is called explicitly in Python; `detect-tech`
and CORE never call an LLM or require its key.

```bash
uv sync --extra dev --extra functional --frozen
# Configure both OPENAI_API_KEY and REPOSEER_FUNCTIONAL_MODEL explicitly for live profiling.
# No model is selected automatically; absence returns typed unavailable.
```

```python
from reposeer.technology.functional_profile import FunctionalSource
from reposeer.technology.functional_profiler import FunctionalProfiler

# sources: caller-recorded FunctionalSource objects, not fetched implicitly here.
# verified mapping and repository identity must already be established by the caller.
result = FunctionalProfiler().build_profile(
    package_id="pypi:demo", repo_id="github:repository:900000001",
    package_scope=None, sources=sources, cutoff_at=None,
)
```

Each source needs its concrete revision, source URL/path, retrieval time, text and scope,
plus explicit availability/proof fields. Supported official inputs are README/docs/quickstart/
example prose at exact GitHub blob/raw revision URLs bound to a canonical repository identity,
or versioned PyPI JSON `info.description` for the target package. Moving HEAD/main and arbitrary
websites are rejected. Custom documentation domains and source-code inference are unsupported.
Target-package GitHub scope requires matching `package_scope`/path boundaries plus an injected
trusted backend `PackageScopeVerifier` binding package ID, repo ID and document revision/path.
A caller-provided `scope_evidence_ref` string does not verify scope. Without accepted evidence,
repository docs stay `repo_only`; verified package docs receive precedence after all gates pass.
Versioned PyPI description URL/name/version/path matching identifies package-specific metadata,
not independent content authenticity.

Historical mode first validates every input's source metadata, declared availability at/before
cutoff and archive/provider basis, then requires an injected trusted `HistoricalSourceVerifier`
to independently bind identity, revision, exact bytes and availability to an evidence manifest.
Missing/rejected verification returns `historical_revision_unverified` without calling an LLM.
Metadata strings containing a revision/hash or resembling an archive URL, commit timestamps and
fetch time cannot substitute for verification. Verifier objects are trusted backend dependencies,
not request fields; no production archival verifier or mapping-history verifier is implemented.

Passages remove badges/navigation/code and retain original offsets/hash. LLM output is strict
Pydantic structured data; claims must quote supplied prose exactly and cite existing spans.
Unsupported claims are removed; unsupported primary function returns unavailable. This conservative
extractive implementation does not validate arbitrary paraphrases. Alternative candidates remain
unverified. Fake LLMs cover all gates offline. The optional official OpenAI Responses adapter uses
explicit model configuration, `store=False`, finite timeout, SDK retries disabled and at most one
validation retry. Refusal, incomplete output and request errors return unavailable. Deterministic
cache keys include identity, scope, source versions/hashes, temporal policy, model and profiler
version and verified evidence fingerprints; raw self-declared proof references are not verified
fingerprints. There is no new profile cache persistence layer. A `verified` profile means its
claims are grounded in accepted text; current metadata alone does not authenticate Internet history.

T-025 supplies external context, T-026 supplies the three-specialist runtime, and T-027
now integrates reviewed CORE features/frozen inference with optional evidence and
validated FinalReports. Historical mapping/archive verification, calibrated optional
Model B registration and a D12 dependency corpus remain explicit deployment dependencies.
See the [application orchestrator guide](../../docs/architecture/application_orchestrator.md)
and [v3 pipeline](../../docs/architecture/pipeline.md).

## Distributed collection coordination

Three standalone tools in `tools/coordination/` provide coordinator queue dispatch,
DB-free screening/crawlers, and verified immutable ingestion. PostgreSQL credentials
stay on one coordinator; workers exchange assignment/READY bundles through rclone.
See [setup, PowerShell commands, recovery and deployment limits](../../docs/operations/distributed_collection.md).
Production migrations, worker activation and scheduling remain explicit operator steps.

## External context analysis (T-025)

Offline `reposeer.analysis.external.analyze_external_context` returns T-021 cited
context and coverage plus nullable E1 source/query/window counts and verified E2
agent-event counts. It uses exact T-018 Article/relevance revisions. Current crawler
observations do not prove historical availability or complete source coverage;
missing proofs stay report-only/null. No LLM, collection, labels or model scoring
runs implicitly. See [interfaces, trust boundaries and examples](../../docs/architecture/external_context.md).

```powershell
uv run --frozen python -m scripts.analyze_external_context --input examples/external_context/current_capture_request.json
```

## Application analysis (T-027)

`reposeer analyze-repository` accepts a PyPI name/ID or a GitHub URL with verified
package mapping. It returns one T-021 FinalReport, prioritizes official known status,
runs frozen CORE inference and optional T-025/T-026 evidence, and records explicit
no-score or ENHANCED fallback outcomes. Dependency impact is independent of risk.

Run the synthetic offline example without API credentials:

```bash
uv run --frozen reposeer analyze-repository synthetic-demo \
  --input-bundle examples/application/synthetic_bundle.json \
  --model examples/application/synthetic_model_a.json \
  --mode ENHANCED --insights --agents \
  --agent-replay examples/application/synthetic_agent_replay.json \
  --output data/reports/application-demo.json
```

This fixture demonstrates wiring, not predictive quality. Live collection requires
`--live`; live LLM calls require `--agents --agent-live`. Current observations without
historical proof return no-score. The existing prepared-feature `analyze` command
remains available. See [Python/UI integration, live collection, trust boundaries and
failure behavior](../../docs/architecture/application_orchestrator.md).

## Quick Analysis and AI-assisted Analysis

Click **Analyze** for a bounded package overview, available features and a valid
score or no-score reason. Quick Analysis runs without LLM credentials. **AI-assisted
Analysis** starts a second job that reuses source text from the same analysis.
Specialist panels show grounded findings, data gaps and proposed investigations.
The workflow uses one package at a time and needs no local dataset.

The [offline demo](../../frontend/README.md) uses a synthetic bundle, model and replay.
Run `uv run --frozen --extra functional reposeer demo-api --live --agent-live` with operator provider
configuration for live collection and optional AI. Add `--model` only for an
approved compatible artifact. A release-inactivity artifact targets lack of PyPI
releases. Model A targets confirmed maintenance cessation. These outputs require
separate inference policies and release approval.

The [frozen release-inactivity model](../../models/release-inactivity-broad-v1/)
includes the XGBoost booster, verified test metrics, and an offline inference example.

The standalone [`frontend/`](../../frontend/README.md) runs separately from
`reposeer demo-api`. It communicates only through HTTP, so its layout or framework
can be replaced without changing the orchestrator. It supports package/GitHub
input, job progress, six labelled synthetic report states, real T-027 analysis,
explicit no-score/CORE fallback, evidence citations, cutoff/coverage and separate
dependency impact. See the [two-terminal run guide](../../frontend/README.md) and
[API contract for frontend developers](../../docs/architecture/demo_api.md).
