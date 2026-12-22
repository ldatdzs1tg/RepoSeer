# RepoSeer frontend

This directory is a standalone, buildless HTML/CSS/JavaScript client. It has no
Python imports, model files, secrets, framework dependencies or shared filesystem
requirement with the backend. Replace or redesign this entire directory without
changing the application orchestrator. The public boundary is the
[HTTP API](../docs/architecture/demo_api.md) and T-021 FinalReport JSON.

From the repository root, start **two processes**:

```bash
# Terminal 1: backend, cached real-package replay + optional synthetic fixtures
uv run --frozen reposeer demo-api \
  --input-bundle examples/application/synthetic_bundle.json \
  --model examples/application/synthetic_model_a.json \
  --agent-replay examples/application/synthetic_agent_replay.json \
  --mock-dir examples/analysis
```

```bash
# Terminal 2: frontend; Python is only a static file server here
python3 -m http.server 5173 --bind 127.0.0.1 --directory frontend
```

Open **http://localhost:5173** (use this exact origin with the default backend
configuration). Windows users can use `python` instead of `python3`; the backend
command may be written on one line in PowerShell.

Enter a PyPI package and click **Analyze**. Open **Advanced options** for the
analysis mode, purpose, UTC cutoff, PyPI mapping, and dependency impact.
GitHub repository URLs require a verified package mapping.

**Cached package replay** runs Quick Analysis for `strawberry-django-plus` on a
bundled reviewed historical snapshot. Choose **Replay specialist review** to
see the three prepared findings and their retained publisher citations. The
report dates distinguish the historical cutoff from when the later publisher
evidence was captured. The flow uses no network collection or live specialist
calls, including when the API runs with `--live`. To open only the cached replay,
start the backend with `reposeer demo-api` and omit the synthetic fixture options.

**Demo examples** lists the additional synthetic reports offered by the connected server. The offline
command above also enables **Use synthetic-demo package**. Choose that preset,
then click **Analyze** to run the prepared synthetic Quick Analysis.

The Quick Analysis report shows package observations, prediction or the reason
it is unavailable, data quality, and specialist readiness. Choose **Run
AI-assisted Analysis** to review the evidence. The Quick report remains visible
while the separate job runs. Research shows outcomes, grounded quotes, scope,
observation dates, gaps, and limitations. Use **Reconnect to analysis** if
polling is interrupted.

For real prepared inputs, replace the input bundle and model options. For current
network collection, remove the input bundle option and add `--live`.
Live LLM requests additionally require server-side `--agent-live`, the functional
extra and provider configuration described in the orchestrator guide. The browser
submits a separate research job using the completed quick job ID.

**API connected** describes the local server. The service status row checks
PyPI and GitHub separately when live collection is enabled. These public
endpoint checks are cached for 30 seconds. Specialist status shows whether
live execution is configured and the last live result when available. **Refresh
status** never makes a paid specialist call.

Live collection can show the six PyPI release features before a model is selected.
Unsupported GitHub activity features stay unknown. With valid inputs and no
configured model, the report shows **No score available** with
`model_not_configured`; the package overview and available features remain visible.

To display existing independently reviewed package status while collection is still
running, add `--official-outcomes <approved-outcomes.jsonl>` to the backend command.
For example, `data/d09/model-a-minimum-v1/approved-outcomes-v1.jsonl` contains retained
reviews for `rocketchat-async`, `prototype-zne` and `rossum`. Type a reviewed package
name and choose **Current inference**. A valid known status shows the notice,
effective date and verification without loading a model or waiting for unfinished
batches. Other packages still follow the configured collection/model path; this
does not approve a prediction model. Repeat the option to include additional
reviewed files. Source files must remain accessible and match their recorded hashes.

Change the API address in [config.js](config.js). If you change the frontend
origin, start the backend with the corresponding `--origin http://localhost:PORT`.
CORS allows one exact origin. Do not add a trailing slash to `--origin`.
The demo API is a local development server, not an authenticated public service.

### Run the trained research models

From the repository root in PowerShell, start the API with the locally trained
artifact and reviewed status ledger. The experimental model option exposes the
separate research score for valid live or cached inputs.

If GitHub CLI is already authenticated, `$env:GITHUB_TOKEN = (gh auth token)`
supplies the current PowerShell process with its GitHub token for live
collection. This avoids the lower anonymous API quota. The cached replay works
without GitHub authentication.

```powershell
$model = 'data/d09/model-a-runs/model-a-v0.4.0-retrospective/model-a.json'
& .\.venv\Scripts\python.exe -B -m reposeer.cli.app demo-api --live `
  --model $model --experimental-model $model `
  --research-models-dir 'data/d09' `
  --official-outcomes 'data/d09/model-a-minimum-v1/approved-outcomes-v1.jsonl' `
  --data-dir 'E:\RepoSeer-D09\model-a-demo'
```

Start the static frontend in the second terminal as before. Replay
`strawberry-django-plus` or analyze a live package. The research panel reports
the model version, score on a 0–1 scale, available features and freeze date.
It has a separate JSON export. The normal FinalReport retains its official
status or no-score result until a compatible release-eligible model is available.
Missing required features, unresolved mapping and known cessation suppress the
research score. Live collection returns a source error or partial coverage if
an upstream retry would require a cooldown longer than 15 seconds. The cached
replay remains available during a provider outage.

The **Research model comparison** shows broad publishing-silence XGBoost,
the cutoff-specific Model A auxiliary release proxy, weak-label release models,
and the GitHub Model B experiments. The demo finds these artifacts in
`<data-dir>/d09` by default. Use `--research-models-dir` when storing analysis
runs elsewhere. XGBoost scores require the `boosting` extra.

Replay `strawberry-django-plus` to see all four model families together.
The release models use the exact checked historical release row or the current
PyPI inventory collected for that analysis. GitHub experiments require a
checked package, repository and cutoff match in the retained archive. The
auxiliary proxy requires a matching prepared evaluation case and cutoff fit.
Each unavailable input appears on the corresponding model row. Scores and
their targets are available in **Download model comparison JSON**.

Files to edit:

- `index.html`: layout, form controls and accessible tab structure.
- `styles.css`: typography, colors, responsive layout and components.
- `app.js`: API adapter and FinalReport rendering; untrusted text uses DOM text
  nodes, and citation links allow HTTP(S) only.
- `config.js`: backend URL.

Session history retains up to eight reports in memory. Selecting a previous
report restores its overview, readiness, and available research. If its research
job is still pending, the page resumes polling the same job ID. The server can
expire a job while its report is still visible in history. Reloading clears UI
history.

**Inspect JSON**, **Copy JSON**, and **Download JSON** use the original
FinalReport. **Download research JSON** exports the supplemental API result,
including citation provenance. Reports and research data are kept out of browser
persistent storage.
