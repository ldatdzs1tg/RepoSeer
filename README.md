# RepoSeer

RepoSeer estimates the probability that a **PyPI package's maintenance is officially confirmed as ended** within the 12 calendar months after an analysis date (the *cutoff*). GitHub and PyPI activity are treated as evidence, never as the label: a quiet repository is not an abandoned package until a maintainer or publisher says so.

RepoSeer is a student project for *Introduction to Data Science* at Hanoi University of Science and Technology (Group 01, semester 2026.1). The full method, dataset and evaluation are in the [project report](docs/report/main.tex).

## What you get

Each analysis returns exactly one result type:

| Result | Meaning |
| --- | --- |
| **Prediction** | Calibrated probability of confirmed cessation within 12 months, plus a `low` / `moderate` / `high` risk level. |
| **Known status** | Maintenance has already officially ended, or an end date has been announced (`already_abandoned`, `scheduled_cessation`). |
| **No score** | A prediction would not be trustworthy. A reason code says why (for example `model_not_configured`). |

**AI Insights (optional).** Three specialist LLM agents (maintenance and lifecycle, functional trend and adoption, alternatives and migration) read the collected sources. Every finding must carry a verbatim quote that is checked against those sources. Insights are report-only: they never change the score.


## Quick start

**Prerequisites:** Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv venv --python 3.12
uv sync --extra dev --frozen
cp .env.example .env          # then set GITHUB_TOKEN in .env
```

### 1. Start the API (terminal 1)

Offline demo with a synthetic prediction (no network, no API keys):

```bash
uv run --frozen reposeer demo-api \
  --input-bundle examples/application/synthetic_bundle.json \
  --model examples/application/synthetic_model_a.json \
  --agent-replay examples/application/synthetic_agent_replay.json \
  --mock-dir examples/analysis
```

In Windows PowerShell, end continued lines with a backtick (`` ` ``) instead of `\`, or put the command on one line.

Or the live demo, which collects current PyPI and GitHub data:

```bash
uv run --frozen --extra functional reposeer demo-api --live --agent-live --mock-dir examples/analysis
```

Live AI Insights need `REPOSEER_AGENT_PROVIDER`, `REPOSEER_AGENT_MODEL` and either `OPENROUTER_API_KEY` or `OPENAI_API_KEY` in `.env` (see [.env.example](.env.example)). LLM calls are made only when you click **Generate insights**.

**Using your own Model A file.** Add `--model path/to/model-a.json` to the live command. The file must be a `reposeer.model-a.logistic.v1` artifact; the server checks its release gates and calibrated feature range on every analysis and returns No score with a reason (for example `model_release_gates_not_met` or `outside_calibrated_feature_profile`) instead of an untrustworthy probability.

```bash
uv run --frozen --extra functional reposeer demo-api --live --agent-live --mock-dir examples/analysis --model path/to/model-a.json
```

### 2. Start the frontend (terminal 2)

```bash
uv run python -m http.server 5173 --bind 127.0.0.1 --directory frontend
```

Open <http://localhost:5173>. The frontend calls the API at `http://127.0.0.1:8765` (set in [frontend/config.js](frontend/config.js)).

### 3. Try it

- **Open cached example** replays a real historical case, `strawberry-django-plus` at cutoff 2022-12-31, including AI Insights, at no API cost.
- **Demo examples** shows one report for each result type (Prediction, Known status, No score).
- Or type a PyPI package name and click **Analyze**. A live analysis usually takes 30–90 seconds.

See [frontend/README.md](frontend/README.md) for every UI feature and option.

## How it works

```mermaid
flowchart LR
    UI["frontend/app.js<br/>browser UI"] -->|HTTP JSON| API["demo/api.py<br/>job server"]
    API --> ORCH["analysis/application.py<br/>ApplicationOrchestrator"]
    ORCH --> COL["analysis/collection_backend.py<br/>PyPI + GitHub collection,<br/>release census, 6 release features"]
    COL --> CORE["analysis/core.py<br/>analyze_core: data and model gates,<br/>Model A"]
    CORE --> REP["contracts/analysis.py<br/>FinalReport"]
    ORCH -.->|on request| AG["agents/<br/>3 specialist LLMs"]
    AG -.->|report-only| REP
    REP --> UI
```

All features are point-in-time: only data available at the cutoff is used. If coverage, mapping or model gates fail, the report is No score with a reason instead of a guess.

**Offline data and training path.** `collect` writes raw JSONL, `process` normalizes it into Parquet, and features are built cutoff-safe. Labels come from `pipelines/maintenance.py` and the D09 review scripts. Data is split by time and identity group: training cutoffs before 2022, validation 2022 to 2023, test 2024, with horizon purging, and linked package and repository groups never cross splits (`scripts/audit_model_a_splits.py`). `scripts/train_model_a.py` fits `log1p` → median imputation with missing indicators → standardization → class-balanced logistic regression, then Platt calibration, and saves a JSON artifact in format `reposeer.model-a.logistic.v1`.

## Repository layout

| Path | Contents |
| --- | --- |
| `frontend/` | Buildless HTML/CSS/JS client; talks to the API over HTTP only |
| `src/reposeer/cli/` | `reposeer` command-line entry points (Typer) |
| `src/reposeer/demo/` | Local HTTP API, job queue, cached replay case |
| `src/reposeer/analysis/` | Orchestrator, live collection backend, CORE scoring gates |
| `src/reposeer/agents/` | Specialist LLM agents, prompts, providers, replay |
| `src/reposeer/contracts/` | Pydantic data contracts, including `FinalReport` |
| `src/reposeer/features/` | Cutoff-safe feature builders |
| `src/reposeer/modeling/` | Model A and release-inactivity inference, identity groups |
| `src/reposeer/pipelines/` | Collection, processing, feature and labeling pipelines |
| `src/reposeer/collection/`, `collectors/`, `clients/` | HTTP retry and rate limits, domain collectors, API clients |
| `src/reposeer/storage/` | JSONL, Parquet and DuckDB layers |
| `src/reposeer/services/` | Point-in-time feature snapshots, repository and activity collection services |
| `scripts/` | Dataset building, D09 labeling, training and audit scripts |
| `models/` | Committed supplementary release-inactivity model |
| `examples/` | Synthetic inputs, models and example reports |
| `configs/` | YAML runtime configuration |
| `tests/` | Unit, integration and contract tests |
| `docs/` | Report, architecture, contracts and operations guides |

## CLI commands

Run `uv run --frozen reposeer --help` for the full list.

| Command | Purpose |
| --- | --- |
| `demo-api` | Serve the local API used by the frontend |
| `analyze-repository` | Analyze one PyPI package (or verified GitHub URL) and write a FinalReport |
| `analyze` | Score a prepared cutoff feature package with a Model A artifact |
| `collect` | Collect current GitHub repository metadata |
| `collect-activity` | Collect GitHub activity with durable start/resume |
| `collect-dataset` | Run bounded collection, processing and profiling for a targets file |
| `discover-packages` | Sample PyPI package names into reproducible target batches |
| `discover-external` | Find external articles and discussions about a target |
| `crawl-external` | Fetch and extract external candidate content |
| `detect-tech` | Detect technologies and generate search terms |
| `process` | Replay raw JSONL offline into processed Parquet |
| `profile` | Profile processed datasets |
| `build-features` | Build feature tables |

Options, defaults and data-pipeline details: [docs/operations/cli-reference.md](docs/operations/cli-reference.md).

## Development

```bash
uv run --frozen pytest -q -m "not smoke"          # offline tests
uv run --frozen ruff check src tests scripts       # lint
uv run --frozen python scripts/export_contract.py --check
uv run --frozen python scripts/validate_examples.py
```

These match the CI workflow in `.github/workflows/regression.yml`. Tests marked `smoke` call live services and are opt-in.

Optional extras in `pyproject.toml`:

| Extra | Adds |
| --- | --- |
| `functional` | OpenAI SDK for live specialist agents |
| `training` | scikit-learn for Model A training |
| `boosting` | scikit-learn and XGBoost for the release-inactivity model |
| `analysis` | matplotlib for analysis figures |
| `dev` | pytest, respx, ruff, ipykernel |

## Documentation

| Topic | Link |
| --- | --- |
| Full project report | [docs/report/main.tex](docs/report/main.tex) |
| Pipeline architecture | [docs/architecture/pipeline.md](docs/architecture/pipeline.md) |
| Demo HTTP API | [docs/architecture/demo_api.md](docs/architecture/demo_api.md) |
| Frontend guide | [frontend/README.md](frontend/README.md) |
| Identity-group split protocol | [docs/operations/identity-split-protocol.md](docs/operations/identity-split-protocol.md) |
| Release-inactivity training | [docs/operations/release-inactivity-broad-training.md](docs/operations/release-inactivity-broad-training.md) |
| CLI and pipeline reference | [docs/operations/cli-reference.md](docs/operations/cli-reference.md) |

## License

MIT. See [LICENSE](LICENSE). Team members and contributions are listed in the report appendix.
