# Demo HTTP API

The replaceable `frontend/` client and Python backend run in separate processes.
The server in `reposeer.demo.api` invokes `ApplicationOrchestrator` (T-027) and
validates every returned T-021 FinalReport before exposing it. No frontend assets
are served by the API, and no backend implementation is imported by the UI.
See [frontend setup](../../frontend/README.md) for a runnable two-terminal example.

## HTTP contract, version 1

Base URL: `http://127.0.0.1:8765`. All response bodies are JSON. Requests to POST
endpoints must use `Content-Type: application/json`. Browser access requires the
exact server-configured origin (default `http://localhost:5173`).

| Method | Path | Response |
| --- | --- | --- |
| GET | `/api/health` | `200 {"status":"ok","api_version":"1"}` |
| GET | `/api/dependencies` | `200` with separate PyPI, GitHub and specialist-provider diagnostics |
| GET | `/api/scenarios` | `200 {"scenarios":[{"id":"core","label":"CORE prediction"},…]}`; empty when mocks disabled |
| POST | `/api/analyses` | `202 {"id":"<uuid>","status":"queued","source":"orchestrator"}` |
| POST | `/api/analyses/<uuid>/research` | `202` research job for a completed Quick Analysis |
| GET | `/api/analyses/<uuid>` | `200` job object or `404 {"error":"job_not_found"}` |
| OPTIONS | API paths | `204` preflight for the permitted origin; otherwise `403` |

Submit an orchestrator request:

```json
{
  "source": "orchestrator",
  "request": {
    "identifier": "synthetic-demo",
    "package_name": null,
    "cutoff_at": null,
    "mode_requested": "CORE",
    "purpose": "current_inference",
    "include_external_insights": false,
    "include_agents": false,
    "include_dependency_impact": false
  }
}
```

`request` follows `reposeer.analysis.application_inputs.AnalyzeRequest`: identifier
is required; the other fields above have defaults. Modes are CORE/ENHANCED;
purposes are current_inference/retrospective_analysis. UTC cutoffs use ISO 8601
with `Z`. PyPI names/IDs and verified GitHub URLs are accepted by the existing
input boundary. Unknown fields and coerced boolean strings are rejected.

For a synthetic report state, submit exactly:

```json
{"source":"mock","scenario":"scheduled"}
```

Use an ID returned by `/api/scenarios`: core, enhanced, fallback, abandoned,
scheduled or no-score. The mock directory is chosen by the server operator;
HTTP requests cannot choose file paths. Mock and orchestrator request fields
cannot be combined. Mock fixtures are validated at server startup.

Poll the returned job ID until `status` is complete or failed. Job objects always
include `id`, `status` and `source`. The worker transitions queued → running →
complete/failed; complete adds `report` containing an unchanged validated
FinalReport, and failed adds `error: "analysis_failed"`. Three allowlisted input
errors are exposed instead when actionable: `github_mapping_unresolved`,
`github_package_selection_required` and `cutoff_cannot_be_in_the_future`.
Other exceptions never expose provider responses, paths or secrets. An application-level no-score or a
FinalReport with `result_status: "failed"` is still a **complete job**: inspect the
report's result status separately from transport execution status.

The strict report union and examples are maintained in
[`docs/contracts/analysis_contract.schema.json`](../contracts/analysis_contract.schema.json)
and [`examples/analysis/`](../../examples/analysis/). A replacement frontend should
branch on `result_status`, not on truthiness of probability (zero is a valid
prediction). `prediction` is absent in official and no-score states. Read
`mode_used`, `enhanced_status` and `fallback_reason` separately. Preserve source
citations, UTC cutoff, applicability, coverage missingness, report-only exclusions
and independent dependency-impact scope. Synthetic data must remain labelled.

A completed Quick Analysis can provide `package`, `features`, `repository_url`,
and `timings` separately from its T-021 report. It can also include
`research_preview` with `routing`, `data_gaps`, `eligible_specialist_count` and
`provider_configured`. Routing exposes planned readiness, its reason and
selected source counts. The preview uses the retained session without provider
initialization, additional collection or artifact writes. If preparation fails,
the completed Quick job still returns its report. The provider flag reflects
server configuration. The final research response reflects actual execution.
Mock jobs have no preview.

With frozen D09 research artifacts available, a completed Quick Analysis or
cached replay may return a supplemental `research_models` object. It carries
the report's run ID and cutoff, the checked release and GitHub Archive input
checksums, and per-model targets, scores or unavailability reasons. The
research outputs have `release_eligible: false` and persist separately in
`analysis_runs/<analysis-run-id>/research_models.json`. The FinalReport and
its approved-model selection continue to use the standard orchestrator.

When the operator supplies `--experimental-model <artifact>`, Quick Analysis may
include `experimental_model_a`, a supplemental research score from a frozen
unreleased CORE estimator with its checksum, dates, feature coverage and
limitations. It requires verified release coverage and observed informative
features. It is withheld for failed input checks, reviewed cessation or an
approved prediction. The score is persisted as `experimental_model_a.json`
under the analysis run and exported independently from the FinalReport.
Long provider cooldowns abort the interactive collection attempt instead of
occupying its worker until the rate limit resets.

`GET /api/health` reports local connectivity without probing upstream services.
It reports `prepared_demo_available` when the synthetic fixture is loaded and
`cached_replay` with the bundled real package's ID, cutoff and evidence observation
date. Submit `{"source":"replay","scenario":"strawberry-django-plus"}` to run that
fixed historical Quick Analysis. Its research child uses the same cached
session and prepared specialist findings. Replay jobs never use the live
collector or paid provider. Mock actions are listed by `GET /api/scenarios`.

`GET /api/dependencies` reports `collection_mode`, `pypi`, `github` and
`specialist_provider`. Live collection checks fixed public endpoints with a
short timeout and a 30-second cache. The status for the specialist provider is
configured-unverified until an actual live run supplies diagnostics. Refreshing
the status makes no specialist call.

To explicitly start research, submit JSON `{}` to
`POST /api/analyses/<quick-job-id>/research`. The response contains `id`,
`parent_id`, `source: "research"` and the job status. Poll the same GET endpoint
with the child ID. A completed research job includes a supplemental `research`
object with execution states, grounded insights, gaps, suggestions and sanitized
diagnostics. Its `routing` entries include the decision (`ready`,
`no_relevant_evidence` or `no_usable_text`), selected candidates and context size
per specialist. `sources` can include the native display URL, canonical provenance
URL, raw IDs, field offsets, scope and observation times. The API reports
`preparation_duration_ms` and records the versioned routing audit in the research
artifact. Research uses supplied text without additional collection.
The parent report is immutable. Repeated submissions reuse the same child while
the session is retained. Mock and unfinished jobs return `409`.

## Failure and execution boundaries

| HTTP code | Error |
| --- | --- |
| 403 | `origin_not_allowed` |
| 404 | `not_found` / `job_not_found` |
| 409 | `quick_analysis_required` |
| 413 | `body_limit_16KiB` |
| 415 | `application_json_required` |
| 422 | `invalid_submission` |
| 429 | `analysis_queue_full` |

Quick Analysis and research each have one worker and at most four active jobs.
The server retains up to 32 jobs. Eviction removes completed parent and child jobs
and their in-memory session together. Reports persist under
`--data-dir/reports/analysis` and validated research under
`--data-dir/analysis_runs/<analysis-run-id>/agent_result.json`. Polling every 600–1000 ms is sufficient. CORS uses
one explicit origin and rejects unapproved browser POSTs; the server binds only
127.0.0.1. This is a local development adapter without authentication, cancellation,
distributed job storage or a production deployment guarantee.

The browser cannot supply model/replay/official-outcome paths, credentials, data directories or
network execution policy. `--live` explicitly enables current collection;
`--agent-live` explicitly enables provider calls. Otherwise data is offline and
specialists need `--agent-replay`; optional-stage unavailability remains visible
in the report. A registered Model B, historical mapping proofs and a dependency
corpus are still separate deployment dependencies, as in T-027.

Supply reviewed official status with repeatable server-side
`--official-outcomes <approved-outcomes.jsonl>`. The application checks retained
source hashes, citation offsets, package scope and as-of dates before a known
status can replace model inference. Approvals reload on each status check, so a
reviewed revocation can supersede an earlier embedded revision. Collection leads
and automatic proposals are not approvals. See the
[reviewed-status setup](application_orchestrator.md#configuring-reviewed-official-status).
