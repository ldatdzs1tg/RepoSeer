# RepoSeer frontend

This directory is a standalone, buildless HTML/CSS/JavaScript client. It has no
Python imports, model files, secrets, framework dependencies or shared filesystem
requirement with the backend. Replace or redesign this entire directory without
changing the application orchestrator. The public boundary is the
[HTTP API](../docs/architecture/demo_api.md) and T-021 FinalReport JSON.

From the repository root, start the live backend and frontend in separate terminals.

```powershell
uv run --frozen --extra functional reposeer demo-api --live --agent-live
python -m http.server 5173 --bind 127.0.0.1 --directory frontend
```

Configure `GITHUB_TOKEN` for GitHub collection and set `REPOSEER_AGENT_PROVIDER`,
`REPOSEER_AGENT_MODEL` and the provider API key described in [../.env.example](../.env.example)
for live AI Insights. Keep credentials on the backend.

For the offline demo, use this backend command with the same frontend server.
Its reports and predictions use synthetic inputs.


```bash
# Terminal 1: backend, offline synthetic pipeline + six report-state fixtures
uv run --frozen reposeer demo-api \
  --input-bundle examples/application/synthetic_bundle.json \
  --model examples/application/synthetic_model_a.json \
  --agent-replay examples/application/synthetic_agent_replay.json \
  --mock-dir examples/analysis
```

Open **http://localhost:5173** with the default backend configuration.
On systems where Python 3 is installed as `python3`, use that command for the static server.

Enter a PyPI package and click **Analyze**. Open **Analysis settings** for the
analysis mode, purpose, UTC cutoff, PyPI mapping, and dependency impact.
GitHub repository URLs require a verified package mapping.

**Demo examples** lists the reports offered by the connected server, relabelled by
result type (Prediction, Known status, No score). It stays available after a
report is open. The offline command above also enables **Use synthetic-demo
package**. Choose that preset, then click **Analyze** to run the prepared
synthetic Quick Analysis.

When `/api/health` reports `prediction_model_configured: false`, a notice explains
that live analyses return **No score**. When it reports a `cached_replay`, the
notice offers **Open cached example**, which submits
`{"source":"replay","scenario":"<id>"}` and renders the fixed historical report
(with replayed AI Insights) like a live one.

While a new analysis runs, the previous report stays visible but dimmed and inert.
When it finishes, "Report ready" is announced to screen readers and focus moves to
the report heading.

The report opens on **Overview**, which starts with a result card: **Prediction**
(probability and risk level), **Known status** (an official notice) or **No score**
(with a plain-language reason). Raw reason codes and model identifiers are kept
under **Technical details** in **Sources & details**. **Activity** shows PyPI releases and collected
GitHub repository records when they are available for the report's analysis date.
Coverage details show partial inventories and unknown values. **Maintenance**
shows observed activity, AI findings, model estimates and independently
verified notices when each is available. **Sources & details** holds provenance
and the original report export.

Open **AI Insights** and choose **Generate insights** to start a separate job.
You can explore the rest of the report while it runs. Findings include supporting
quotes, scope and historical qualifications. Use **Reconnect to analysis** if
polling is interrupted.

The analysis date is in UTC. Historical reports use observations whose
availability can be established for the selected date. When release coverage
is eligible, live collection can show six verified PyPI release measurements.
Package information and descriptive charts remain available when a
maintenance prediction cannot be produced.

Add `--model "<approved-maintenance-model.json>"` to the live command to load an
approved maintenance-cessation model. Its supported feature profile and input
ranges must match the available measurements. A release-inactivity target or
the synthetic demo model cannot provide a real-package maintenance prediction.

Add `--official-outcomes "<approved-outcomes.jsonl>"` to load independently
reviewed outcomes. The retained evidence files must be accessible and match
their recorded hashes. Applicable verified notices can appear before collection
finishes. Repeat the option to load additional approved files.

Change the API address in [config.js](config.js). If you change the frontend
origin, start the backend with the corresponding `--origin http://localhost:PORT`.
CORS allows one exact origin. Do not add a trailing slash to `--origin`.
The demo API is a local development server, not an authenticated public service.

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
