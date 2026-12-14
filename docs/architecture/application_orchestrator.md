# Application orchestrator (T-027)

`reposeer.analysis.application.ApplicationOrchestrator.analyze_repository(identifier, **options)`
returns a validated T-021 `FinalReport`. `reposeer analyze-repository` exposes the same
boundary. The earlier `reposeer analyze --feature-package ... --model ...` command remains
available for callers that already have a CORE feature package.

## Python and UI interface

```python
from pathlib import Path
from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.application_inputs import StoredAnalysisBackend

backend = StoredAnalysisBackend.from_files([
    Path("examples/application/synthetic_bundle.json"),
])
orchestrator = ApplicationOrchestrator(
    backend,
    model_path=Path("examples/application/synthetic_model_a.json"),
    reports_dir=Path("data/reports/analysis"),
)
report = orchestrator.analyze_repository(
    "synthetic-demo",
    cutoff_at="2026-10-01T00:00:00.000Z",
    purpose="retrospective_analysis",
    mode_requested="ENHANCED",
    include_external_insights=True,
    include_dependency_impact=True,
)
payload = report.model_dump(mode="json")
```

Options are validated by `AnalyzeRequest`: PyPI name/ID or GitHub URL, optional
`package_name`, exact `cutoff_at`, `mode_requested`, `purpose`,
`include_external_insights`, `include_agents`, and `include_dependency_impact`.
The online interface accepts `current_inference` and `retrospective_analysis`;
prospective backtest records remain exclusive to D10. Future cutoffs are rejected.

The convenience `analyze_repository(identifier, model_path=..., data_dir=...)` reads
only `data_dir/analysis_inputs/*.json` and saves reports under `data_dir/reports/analysis/`.
Advanced callers construct `ApplicationOrchestrator` to inject independently trusted
ledger, verification, model and provider dependencies. Importing it creates no clients.

## Offline demo

```bash
uv sync --frozen --extra dev --extra functional
uv run --frozen reposeer analyze-repository synthetic-demo \
  --input-bundle examples/application/synthetic_bundle.json \
  --model examples/application/synthetic_model_a.json \
  --mode ENHANCED --purpose retrospective_analysis --insights --agents \
  --agent-replay examples/application/synthetic_agent_replay.json --impact \
  --output data/reports/application-demo.json
```

All inputs, source identities and model parameters in this example are synthetic.
The released flag is a test fixture, not an approval for a production estimator.
The zero-weight fixture produces probability `0.5`; this demonstrates contract wiring,
not measured predictive quality. No network request, training or live LLM call occurs.
The result uses CORE with `model_b_unavailable`, adds cited external and agent context,
and marks dependency impact unavailable. Agent findings remain report-only, including
the sample future end-of-support claim. The CLI prints only FinalReport JSON to stdout.

Repeat `--input-bundle` for multiple independently reviewed package/cutoff bundles.
A GitHub URL resolves only through the retained PyPI/GitHub mapping observations,
their exact observation identity/time and payload/body hashes in mapping lineage.
It is never resolved by equating the repository name with a PyPI name. If multiple
packages share a repository, pass `--package <name>`. If a specific cutoff has no
bundle, the result is no-score; the service does not substitute another cutoff.

Without `--output`, each result is saved atomically as
`data_dir/reports/analysis/<analysis_run_id>.json`. An explicit output is created
exclusively: an existing file is not replaced. Invalid configuration or an unresolved
GitHub package selection exits 2. A structured `failed` report exits 1; valid known-status,
predicted, fallback and insufficient-evidence reports exit 0. A package identity must
be established before a FinalReport can exist; `AnalysisInputError` carries safe
selection/input reason codes for that earlier boundary.

## Explicit live collection

```bash
uv run --frozen reposeer analyze-repository flask --live \
  --purpose current_inference --model /path/to/frozen-model-a.json \
  --data-dir data --insights
```

`CollectionAnalysisBackend` calls the existing T-020 `CollectionPipeline`, followed by
T-022 `FeatureService.build_from_processed` with an explicit package/repository target.
It preserves their raw IDs, run manifests and processed tables. Workspaces are isolated
at `data_dir/analysis_runs/<analysis_run_id>/`; feature snapshots are persisted there,
and `metadata/analysis_bundle.json` retains the derived application input. This saved
bundle describes observations; it does not grant an independent historical review.

The adapter also persists `metadata/release_census.json`, derived from the same PyPI
response used for mapping, without another HTTP request. It retains the raw ID,
canonical payload SHA-256, policy version, issues, cutoff and observation time.
Each version contributes its earliest retained file upload; later wheels of an old
version do not become new releases. Yanked files still establish an upload occurrence.
Current yanked state, dependencies and repository attribution are not inferred for
historical releases.

For a complete, dated current inventory, the six release CORE features are:

| Feature | Meaning within the observed PyPI inventory |
| --- | --- |
| `package_age_days` | Whole days since the earliest retained version upload. |
| `releases_total` | Number of distinct dated version identifiers. |
| `days_since_latest_release` | Whole days since the most recent first upload of a version. |
| `release_count_3m`, `release_count_6m`, `release_count_12m` | Versions first uploaded in `(cutoff - N calendar months, cutoff]`. |

Age and total versions describe release history and maturity; recency and counts
over several windows can expose changes in release cadence. Their association with
cessation must be learned and evaluated on the declared training population. A
year without releases is not itself a confirmed cessation label.

Completeness applies to the **current retained inventory**, not a reconstruction of
deleted versions/files or the true first upload of a version whose first file was
deleted. These limitations reach FinalReport. Missing inventories remain unknown;
malformed or undated entries make release coverage incomplete and keep all six
values null. A genuinely empty inventory supplies zero counts, with age/recency
undefined. Observation availability begins at retrieval: this producer never
certifies an explicit earlier cutoff. The JSON `releases` key is deprecated by
[PyPI](https://docs.pypi.org/api/json/); if absent, the adapter returns missing
coverage rather than a false zero. An Index API fallback is not implemented here.

Live mapping first considers explicit Source/Repository/Code links in PyPI metadata.
If those labels are absent, a root GitHub Homepage or legacy `home_page` link may
propose a repository for independent verification. A matching native GitHub numeric
identity and retained provider observations are still required. Conflicting or
invalid evidence stays unresolved or ambiguous. When no mapping can be established
and only PyPI metadata exists, collection skips normalization with
`no_normalizable_inputs` rather than reporting an empty-input processing error.

Without an explicit cutoff, live acquisition fixes the cutoff after collection. An
explicit past cutoff remains unchanged. Mapping validity/availability starts at actual
observation time, and current repository-only mapping never becomes package-subdirectory
scope. The adapter does not promote list pagination, current GitHub activity or GitHub
Releases into complete historical package coverage or PyPI release history. The eight
activity CORE features remain null until suitable package scope and historical
availability are established. A run with
no usable historical CORE features returns no-score. Provider failures, unsupported
repositories and unresolved mappings have different structured outcomes.

Having six release values does not approve a model. Real scoring still requires a
released cessation Model A calibrated for the same inventory semantics and available
feature profile. A model requiring fourteen values can return
`outside_calibrated_feature_profile`; the independent release-inactivity model is
not substituted.

CORE without requested insights defers external providers. ENHANCED only acquires
external data automatically when a released Model B registration is present; remaining
compatibility checks run against the actual CORE package. Default acquisition budgets
are two GitHub pages/200 records, one discovery page/30 records and 12 crawl candidates,
using the existing bounded HTTP clients and source failure behavior.

## Status, model and evidence ordering

1. Resolve the package and reject invalid/ambiguous input before acquisition.
2. Consult the reviewed CORE official ledger and any injected `OfficialStatusProvider`.
   An as-of known cessation or future plan returns before collection/model loading.
3. Acquire/build CORE and repeat status evaluation before frozen Model A inference.
4. Run requested T-025 context and T-026 specialists independently of the CORE score.
   Consult the independent official ledger again before selecting a final prediction.
5. Use a registered, released, compatible Model B only with complete independently
   verified T-025 census/processing coverage. Otherwise retain CORE with a fallback reason.
6. Attach independently sourced D12 impact if requested, validate and persist FinalReport.

Known-status reports remove both prediction fields and clear model selection/fallback.
An unavailable official ledger fails closed rather than returning a score with an
unchecked status. Specialist claims never enter that ledger automatically.

## Configuring reviewed official status

Both `analyze-repository` and `demo-api` accept repeatable
`--official-outcomes /path/to/approved-outcomes.jsonl`. These are explicit D09
`OutcomeReview` decisions from the same format used by `prepare_d09_model_a`.
The application never scans collection outputs or label proposals for approvals.
Files are selected by the server operator; an HTTP request cannot choose a path.

```powershell
# A known-status result needs approved evidence, not a trained estimator or completed collection.
python -m reposeer.cli.app analyze-repository rocketchat-async --purpose current_inference --official-outcomes data/d09/model-a-minimum-v1/approved-outcomes-v1.jsonl

# Same reviewed status provider behind the standalone UI; enable collection for other inputs.
python -m reposeer.cli.app demo-api --live --official-outcomes data/d09/model-a-minimum-v1/approved-outcomes-v1.jsonl --data-dir E:/RepoSeer-D09/app
```

The provider verifies every retained source hash and each exact Unicode citation
against the same bytes. Relative `source_paths` resolve beside the approval file;
existing absolute paths remain supported. Approval files are bounded to 16 MiB
and reloaded at each official-status check. Invalid configuration is rejected at
startup; later missing or changed evidence fails the analysis without a score.
Checks perform no network requests and require no unfinished collection batches.

Official events must refer to independently reviewed direct-package evidence,
with known source availability and verification by the review time. A training
row's `cutoff_at` does not limit the event to that one training example: actual
announcement, availability, effective and revocation dates determine its as-of
status. Follow-up/negative decisions alone never assert a known maintenance status;
an unconfirmed past archive does not establish cessation.

Repeated cutoffs can reference one logical `ledger_revision`. The newest review
available for that analysis replaces older copies of that same revision; a
conflicting decision at the same review time is rejected. Keep older decisions
when appending a later revision so earlier cutoffs remain reproducible. To revoke
a decision, supply an updated review of the same logical revision with its
`revoked_at` and supporting retained evidence; a new unrelated revision does not
implicitly revoke other events. A provider update supersedes an embedded copy,
including during the final status recheck. Source/evidence identifiers bind the
approval-file and record hashes; the logical event revision remains readable.

Package-name inputs can return known status before collection/model loading. A
GitHub URL still requires its independently verified package/repository binding
before the application's known-status report. Known status can have `mapping=null`
when the package evidence already suffices and no live mapping was performed.
The UI renders the official notice, effective date and verification without a
numeric risk score; full identifiers remain available in Sources and JSON export.

`EnhancedModel` is an injected trusted registry interface with a frozen `ModelManifest`,
`release_eligible`, `compatible(core)` and `predict(core, external)`. There is no built-in
Model B training or fabricated enhanced estimator. Its returned manifest must equal
the registration; T-021 rechecks source coverage, query hashes, schema, timestamps and
E1/E2 lineage. E2 additionally requires trusted T-025 event/processing verification.
A successful ENHANCED report retains the original `core_prediction` separately.
Model A/B probabilities are never blended or adjusted by narrative insights.

The ledger, archive/census verifier, optional D06 receipt backend, calibrated Model B
registration and dependency corpus are deployment dependencies. No JSON boolean or
agent recommendation replaces them. The local bundle adapter consumes an upstream
reviewed `CoreFeaturePackage`; structural validation does not authenticate its history.

## Quick Analysis and research

`analyze_quick()` creates an internal session containing the validated report,
available CORE inputs and bounded research excerpts. Current collection reuses its
validated PyPI description or summary and verified GitHub repository description,
issue and PR titles and bodies, release names and bodies, and commit messages.
PyPI context can survive missing GitHub mapping or CORE features. The session
retains excerpts, source provenance and field offsets without the raw payloads.

Research pairs actionable gaps with text already supplied by Quick Analysis or a
reviewed bundle. Maintenance requires lifecycle or support text. Functional
research requires meaningful descriptions or technical discussions. Alternatives
requires explicit comparison, compatibility, replacement or migration context.
Each specialist receives up to three deduplicated, contiguous excerpts of up to
2,000 characters each. Empty specialists skip provider calls. A wholly empty
session also skips provider initialization.

Native observations carry actual retrieval time and mapped repository excerpts
keep repository scope. Post-cutoff observations are available for supplemental
research. Findings without exact T-021 lineage stay in D07 with field locators.
Research preserves the initial report, and enrichment suggestions are plans.
It performs no additional collection. The synchronous CLI and prepared replay
keep their existing entry points.

Model A still requires an approved artifact and compatible inference policy.
If the inputs pass their checks but no artifact is configured, the report uses
`insufficient_evidence` with `model_not_configured` and retains the available
features and source coverage. An explicitly configured unreadable artifact
remains a model-load failure.
The separately named 12-month release-inactivity outcome concerns PyPI versions.
Maintenance cessation uses a distinct target and release approval is independent.

## Specialist and impact handoff

Inject `agent_coordinator` or a lazy `agent_factory`. The CLI requires `--agents` plus
either `--agent-replay <file>` or `--agent-live` to select a provider. Live provider
configuration is documented in [the T-026 guide](../../src/reposeer/agents/README.md).
Missing configuration or provider failure records an optional-stage failure while
preserving valid CORE results. Provider clients created by the CLI are closed there.

An `AnalysisBundle` may carry prepared T-024 requests and exact `agent_sources`.
Otherwise relevant T-025 documents produce bounded research requests for the same three
specialists. Truncation/omission counters remain in the D07 input audit. Run identity
is assigned by the application, while specialist request IDs remain replayable.
Returned identities, original request/response pairs, source revisions, content hashes,
quotes and offsets are rechecked before projection to T-021 evidence. Research findings
need an exact source representation such as a retained document or bound D06 passage.
Field-level D07 findings retain their original locator when projection is unavailable.

All projected D07 findings use `report_only`. Processing assignments do not become a
verified unique-document census or a D08 denominator. FinalReport agent coverage keeps
historical validity unverified and eligible/processed document denominators null.
Independently validated T-025 E2 inputs remain a separate path to a registered Model B.

`impact_provider(package_id, cutoff)` returns `ImpactContext`, or a reviewed bundle may
supply an independent impact result and provenance. T-021 checks graph time, corpus
counts and source lineage. Missing/failed/invalid impact becomes `unavailable`, never
zero dependents, and cannot alter an abandonment prediction.

## Verification

```bash
uv run --frozen ruff check src tests scripts
uv run --frozen pytest -q tests/integration/test_app_orchestrator.py \
  tests/integration/test_app_collection_backend.py tests/integration/test_analyze_cli.py
```

Tests use explicit synthetic models, ledger/verifier doubles, recorded specialist
drafts and HTTPX MockTransport with the real collection/feature pipelines. They check
status precedence, historical mapping failure, model release/coverage gates, E1/E2
fallback and success, exact evidence lineage, provider failures, isolated workspaces,
immutable model/input artifacts, CLI behavior and report persistence. They do not claim
live API availability, production model quality or independent archive verification.
