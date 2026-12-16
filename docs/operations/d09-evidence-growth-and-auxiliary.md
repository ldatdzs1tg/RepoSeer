# D09 evidence growth, activity signals and auxiliary Model A experiment

## Scope and completed results

These are retrospective experiments, not prospective accuracy claims or
deployment approval. The frozen release-inactivity experiment and the original
Model A sample are unchanged. All new data outputs are local, gitignored
under `data/d09`.

The two objectives remain separate:

- **Release inactivity:** no new PyPI version in the next 12 months.
- **Model A:** independently verified maintenance cessation in the next 12
  months, versus sufficiently verified continued maintenance.

### Activity signal coverage

`activity-signals-v1` reconstructs lower-bound observed push activity, distinct
observed commit SHAs, observed push actors, issue open/close and PR open/merge
events from original GH Archive bodies anchored in the D09 mapping audit. It
uses the original archive object's publication time, not just event time.
Additionally, retained repository-name monthly queries are checksum-checked,
with a whole-calendar-month lag, and kept distinct from event-level evidence.

| Result | Count |
|---|---:|
| Checked archive bodies | 15,080 |
| Distinct public events | 34,093 |
| Checked monthly query receipts | 821 |
| Repositories | 6,362 |
| Verified mapping landmarks with observed signals | 44,909 |
| Broad dataset rows with signals | 20,973 |
| Broad train rows with signals | 20,183 |

No missing, unqueried repository is turned into zero. A zero for an observed
event type within a retained sample means only zero *observed* events of that
type. Push actors are not a complete human contributor census. The sum of
reported distinct push sizes is not a unique repository commit census.
The strict CORE activity fields remain unavailable until full as-of coverage
is established.

`activity-aggregate-collection-v1` contains a checkpointed plan for wider
repo-ID public event queries: 42,547 distinct repository-cutoffs and 859 query
batches. The executor validates the table schema first and applies an explicit
event archive file-time lag. The live preflight was blocked by local HTTP
proxy configuration (the HTTP client lacked its optional SOCKS transport);
no live aggregate response was claimed.

### Publisher verification expansion

The existing 147,021-row cohort and original splits remain frozen.
`publisher-verification-v1` checks existing publisher-project responses
and official per-version artifacts:

| Evidence | Additional labels | Total after review |
|---|---:|---:|
| Complete cross-source window agreement | 50 | 25,777 |
| Official new-version presence verified | 1,236 | 1,236 |
| Archive observed only | — | 120,008 |

The additional verification affects 439 packages. Presence requires matching
first-upload artifacts within both lookback and outcome windows and proves
label 0 only. It does not prove absence or maintenance cessation. There are
25,851 remaining observed-package identities with no official project pointer.
The optional live fetch was attempted once, stopped on a connectivity/client
failure, and preserved all 199 unattempted queries in the requested bounded
batch. A new fetch uses the resumable cache; it does not overwrite the original
experiment.

### Experimental activity ablation

`release-activity-experiment-v1` fits XGBoost on the same development cohorts
with and without archive activity variables. Model selection/calibration uses
separate verified validation tuning/calibration groups. The already consumed
future holdout is not scored again.

| Validation tuning cohort | Release-only ROC-AUC | Release + activity ROC-AUC |
|---|---:|---:|
| All eligible training/verified validation cases | 0.7626 | 0.7622 |
| Mapped observed cohort only | 0.7904 | 0.8035 |

Mapped-cohort validation log loss falls from 0.5528 to 0.5441. The all-cohort
result does not improve, suggesting coverage and feature quality are more
important than indiscriminately adding a partially observed signal.

### Independently reviewed Model A outcomes

The combined evidence triage processes all 88,099 original GitHub leads and
3,505 publisher notices. In the conservative v2 triage, 1,692 distinct
candidate evidence items became 752 target review packets. Fifty packets had
checked full sources. The 18,421 package-release negative suggestions stay in
a follow-up queue, not the verified negative class.

Three dated **formal publisher terminal releases** were independently reviewed
against retained original artifacts, previous official descriptions, release
censuses and mapping evidence. The reviewed publication is the formal
confirmed cessation event; no earlier silent end date is invented:

| Package | Cutoff | Formal event publication (UTC) | Split |
|---|---|---|---|
| django-transaction-hooks | 2019-12-31 | 2020-03-15 23:57:11.556 | train |
| module-wrapper | 2022-03-31 | 2022-04-04 13:25:44.290 | validation |
| gandi-2-terraform | 2024-03-31 | 2025-02-01 09:55:05.933 | test |

Each approval passed `OutcomeReview`, retained-byte citation checks, the
strict `ReviewedD09Target` contract, release census checks and offline label
construction. The published package sources corroborate the cases:
[django-transaction-hooks](https://pypi.org/project/django-transaction-hooks/0.3/),
[module-wrapper](https://pypi.org/project/module-wrapper/0.3.2/),
[gandi-2-terraform](https://pypi.org/project/gandi-2-terraform/).
The [gandi repository](https://github.com/marcaurele/gandi-2-terraform) also
corroborates the archive calendar date. The reviewer was the current assistant
examining the official sources, not an automatic LLM labeling rule.
A supplementary web observation is never represented as a byte-for-byte
retained historical API response.

`model-a-minimum-v1/sample-v11` combines these reviewed examples with the
previous 81 strict examples using a frozen connected repository/package graph.
All 84 rows remain in independent groups.

| Split | Negative | Positive | Rows | Missing to 20/class |
|---|---:|---:|---:|---:|
| Train | 20 | 8 | 28 | 12 positive |
| Validation | 20 | 11 | 31 | 9 positive |
| Test | 16 | 9 | 25 | 4 negative, 11 positive |
| Total | 56 | 28 | 84 | **36** |

This is still `blocked_minimum_sample`. In particular, release presence, keyword
absence, silent projects and renamed-package transitions do not independently
certify a negative. The reviewed cases for gistrun and midiphone lacked a
release in the horizon, and neuro-all's mapped repository/README changed to
apolo-all; absence of a clear package-scope resolution is not a negative
approval.

### Release proxy as an auxiliary predictor

`model-a-auxiliary-v2` excludes **all 84** Model A connected identity
components (including known source-URL guards) from proxy fitting. It also
requires every proxy training horizon to end strictly before the scored
Model A cutoff. Earlier quarterly checked lifetime histories recover 47,613
pre-2019 archive-observed landmarks; the pool contains 189,187 rows and 13
time-specific proxy fits. The proxy is deliberately uncalibrated and not a
cessation probability. There are 74/84 applicable proxy scores, and 66/84
rows with observed activity. Non-recently-active or unavailable inputs stay
null.

On the **31-case development validation set** (11 positives), the fixed
regularized logistic pilot reports:

| Features | ROC-AUC | Average precision | Log loss |
|---|---:|---:|---:|
| Strict CORE | 0.6545 | 0.5141 | 0.6215 |
| CORE + release proxy | 0.6182 | 0.5776 | 0.6192 |
| CORE + proxy + observed activity | 0.7545 | 0.7240 | 0.5301 |

This small case-selected validation comparison does not establish generalization.
No test outcome metrics are computed; no Model A or enhanced model is deployed.
The proxy by itself does not improve ROC-AUC in this pilot.

## Reproduce the data workflow

From the repo root, use the existing virtual environment. Choose a **fresh**
output directory for any new dataset experiment, retaining the original
outputs and checksums. The collector paths refer to the original source
directories and not a relocated copy of the frozen review.

```powershell
$review = 'E:\RepoSeer-D09\all-members-review\20261213-203344-092'
$collectors = @(
  '--collector', 'model-a-extra-101-218-v1=E:\RepoSeer-D09\dcfa0b61a3e7',
  '--collector', 'model-a-team-v1=data\d09\drive-full-v1',
  '--collector', 'model-a-team-v1=E:\RepoSeer-D09\finish-existing\model-a-team-v1',
  '--collector', 'model-a-outside-team-v1=E:\RepoSeer-D09\outside-team-v1'
)
$py = '.\.venv\Scripts\python.exe'
$broad = 'data\d09\release-inactivity-broad-v1-checked'
& $py -m scripts.prepare_d09_activity_signals --review-dir $review @collectors --broad-dataset $broad --output-dir 'data\d09\activity-signals-next'
& $py -m scripts.collect_d09_activity_aggregates --activity-dir 'data\d09\activity-signals-v1' --output-dir 'data\d09\activity-aggregate-collection-v1' --execute --max-queries 10
& $py -m scripts.expand_release_publisher_verification --review-dir $review @collectors --data-dir $broad `
    --project-cache-root 'E:\RepoSeer-D09\release-inactivity-cache' `
    --project-cache-root 'data\d09\model-a-retrospective-v1' `
    --project-cache-root 'data\d09\model-a-minimum-v1\next-positive-prep-v1' `
    --fetch-cache 'data\d09\release-publisher-expansion-cache' --fetch-limit 200 --workers 4 `
    --output-dir 'data\d09\publisher-verification-next'
& $py -m scripts.build_model_a_auxiliary --broad-dataset $broad `
    --model-a-dir 'data\d09\model-a-minimum-v1\sample-v11' `
    --publisher-review 'data\d09\publisher-verification-v1' `
    --activity-dir 'data\d09\activity-signals-v1' --output-dir 'data\d09\model-a-auxiliary-next'
```

Live queries use the existing bounded HTTP receipt machinery. Configure the
network/optional SOCKS transport in the normal local environment if needed;
do not bypass the environment's proxy or TLS policy. The collector resumes
checked query checkpoints. PyPI project responses cache by package, so a
failed/budgeted batch can be resumed without repeating complete responses.

Use the three reviewed directories as inputs to `build_model_a_sample` when
assembling a future sample; the original case-specific decisions and source
checks are in their respective `outcome-approval.jsonl` and manifests.

## LLM capabilities: two distinct lanes

1. The existing S3/T-026 AI-assisted report runs Maintenance & Lifecycle,
   Functional Trend & Demand, and Alternatives & Migration specialists.
   Quick Analysis remains LLM-free. Its live CLI uses
   `reposeer analyze-repository ... --agents --agent-live`; the frontend also
   provides AI-assisted Analysis. These explain evidence and gaps, not gold
   labels or Model A probabilities.
2. `scripts.triage_d09_evidence` and `scripts.review_d09_evidence_llm` build and
   validate separate D09 outcome-review packets. Live reviewers select numbered
   source spans. The runner copies their exact text and offsets from the packet,
   then checks scope, authority and effective-date evidence. Offline ingest
   accepts supplied drafts with exact quotations.
   Shared-repository assertions require exact package scope. Pinned
   documents, original publisher descriptions and original GitHub event
   bodies have explicit source checks. Mirror snippets alone cannot prove a
   gold outcome. **The LLM never creates an approved ledger event.**

The completed source-review run supplied 50 genuine assistant assessments
of packets containing checked primary text using the offline ingest mode.
All 50 validated; 49 cited a checked full source, and one abstained.
There were 18 direct cessation leads, one future plan, 22 not-cessation
findings, two continued-maintenance findings, six ambiguous cases and one
insufficient-evidence case. This selected sample is not an unbiased labeler
accuracy estimate. The three formal outcome approvals above are separately
reviewed source-checked records, not automatic LLM outputs.

For live D09 review, the existing `.env` configuration uses
`REPOSEER_AGENT_PROVIDER=openrouter` or `openai`, an explicit
`REPOSEER_AGENT_MODEL` supporting structured output, and the corresponding
`OPENROUTER_API_KEY` or `OPENAI_API_KEY`. Keep keys local and uncommitted.

```powershell
$prior = 'data/d09/cessation-llm-smoke-20261215-122021'
$stamp = Get-Date -Format yyyyMMdd-HHmmss
& $py -m scripts.review_d09_evidence_llm --packet-dir data/d09/cessation-review-packets-v3 `
  --mode check --full-sources-only --max-calls 10 --resume-from $prior `
  --output-dir "data/d09/cessation-llm-plan-$stamp"
& $py -m scripts.review_d09_evidence_llm --packet-dir data/d09/cessation-review-packets-v3 `
  --mode live --full-sources-only --max-calls 10 --resume-from $prior `
  --output-dir "data/d09/cessation-llm-batch-$stamp"
```

`check` writes `planned-packets.jsonl` without calling the provider. Pass each
completed live run with `--resume-from` to skip its validated assessments.
The runner checks the packet snapshot, prompt version and assessment checksum.
Packets with failed calls remain eligible for the next batch.

To process the remaining full-source packets in a single job, run this from the
RepoSeer directory in a PowerShell session with access to the configured API:

```powershell
& .\.venv\Scripts\python.exe -m scripts.review_d09_evidence_llm `
  --packet-dir data/d09/cessation-review-packets-v3 `
  --mode live --all-pending --full-sources-only --resume `
  --resume-from data/d09/cessation-llm-smoke-20261215-122021 `
  --resume-from data/d09/cessation-llm-batch-20261215-123502 `
  --resume-from data/d09/cessation-llm-retry-20261215-150626 `
  --output-dir data/d09/cessation-llm-bulk-full-v1
```

This selection covers the 39 pending full-source packets in snapshot v3 after
the 11 previous live assessments. For excerpt-based triage as well, use the same
prior runs, omit `--full-sources-only`, and choose a different output directory.
That selection includes 741 pending packets. Live mode may make one paid
provider request per pending packet during the invocation.

The live job writes a checkpoint immediately after each validated packet.
Rerun the same command to resume after interruption or a connection, credit, or
rate-limit failure. Successful packets are reused and unresolved packets are
eligible for retry. In `summary.json`, `newly_validated_assessments` measures
progress on the latest invocation and `remaining_packets` counts eligible
packets still awaiting a valid assessment. Exit status 2 means the run has
unresolved planned packets. A Ctrl+C interruption exits with status 130.

If the command reports `provider_connection_error` and a public HTTPS probe
from that shell gives `WinError 10013`, run the same command from a PowerShell
session with HTTPS access to the configured provider, or from a connected
runner with the same packet snapshot and checkpoint files.

The explicitly bounded live run must be configured by the operator. Every
quote is checked against the packet. When a live draft proposes a date that
fails the check, the runner retains the grounded assessment and records the
date as unknown with its validation reason. Review candidates retain
`strict_training_eligible=false`. No local filesystem paths, previous
review labels, or model predictions are sent as prompts.
