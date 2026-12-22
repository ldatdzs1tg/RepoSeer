# Model A independent evaluation and demo

The frozen 300-package evaluation queue uses the 2025-09-30 cutoff and
2026-09-30 outcome horizon. Model A v0.4.0 was already fitted on the separately
reviewed `sample-v25`. Keep that candidate frozen while completing the queue.
The holdout is a historical, independently sampled evaluation. Population-level
calibration and prospective performance remain open release requirements.

The latest checked audit is `E:\RepoSeer-D09\model-a-holdout-audit-v4`.
It revalidates the queue and sampling sources, original archive query scope,
publisher response digests, connected development identities, historical
mapping proofs, and any supplied outcome reviews. It contains 253 verified
release censuses, 9 verified mappings and 9 prepared cutoff snapshots. One
source-reviewed maintained outcome passed the existing label policy. The other
299 cases still need outcome review. No holdout score has been opened.

## Continue the same mapping plan

The original audit's 130 mapping candidates are in frozen sample order. Batch 1
has completed its first four archive downloads. Run later batches with the
same plan and batch size, or repeat a batch to reuse its retained sources and
increase its archive-download budget. Output is stored on E:.

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:TEMP = 'E:\RepoSeer-Cache\temp'
$env:TMP = $env:TEMP
$base = 'E:\RepoSeer-D09'
$batchRoot = "$base\model-a-holdout-mapping-batches-v1"
& $py -B -u -m scripts.verify_model_a_holdout_mappings `
  --audit-dir "$base\model-a-holdout-audit-v1" `
  --inventory-dir 'data/d09/archive-inventory-2018-2025' `
  --output-dir $batchRoot --batch 2 --batch-size 15 --max-downloads 4 --workers 4
```

The plan has nine batches. Increase `--batch` to continue through the plan. A
mapping failure or archive-download limit is recorded in the batch's
`mapping-results.json`. Repeating the same command reuses the retained proofs.

## Refresh the audited review queue

The following command includes the initial 14-case retry and every completed
mapping batch. Add additional independently approved outcome files via repeated
`--outcome-reviews` options. Use a new audit directory for each checkpoint.

```powershell
$audit = "$base\model-a-holdout-audit-$(Get-Date -Format yyyyMMdd-HHmmssfff)"
$auditArgs = @('--holdout-dir','data/d09/model-a-independent-holdout-v1',
  '--development-dir','data/d09/model-a-minimum-v1/sample-v25',
  '--registry','data/d09/drive-full-v1/historical-registry.json',
  '--inventory-dir','data/d09/archive-inventory-2018-2025',
  '--model','data/d09/model-a-runs/model-a-v0.4.0-retrospective/model-a.json',
  '--mapping-results',"$base\model-a-holdout-mapping-retry-v1\mapping-results.json",
  '--outcome-reviews',"$base\model-a-holdout-negative-review-v1\approved-outcomes.jsonl",
  '--output-dir',$audit)
foreach ($file in Get-ChildItem -Path "$batchRoot\batch-*\mapping-results.json") {
  $auditArgs += @('--mapping-results',$file.FullName)
}
& $py -B -u -m scripts.audit_model_a_holdout @auditArgs
```

`review-queue.jsonl` retains exactly 300 rows and reasons for unresolved cases.
`core-feature-inputs.jsonl` holds the prepared cutoff features without evaluating
the model. `notice-targets.jsonl` contains checked mappings eligible for outcome
source review. Scan these with the existing notice collector and authenticated
GitHub CLI, then verify the retained sources and prepare explicit `OutcomeReview`
records under the existing cessation policy.

```powershell
& $py -B -u -m scripts.discover_d09_repo_notices `
  --targets "$audit\notice-targets.jsonl" `
  --output-dir "$base\model-a-holdout-notices-v1" `
  --use-gh --max-targets 300 --max-documents 4 --max-revisions 8 `
  --max-history-pages 4 --workers 3
```

An archive date, keyword hit or absent release alone is insufficient. Confirm
package scope and effective date for a positive label. Negative follow-up needs
the checked outcome census, real maintenance evidence and a reviewed official
source search spanning the horizon. Extend capped source scans before claiming
coverage. Use the same retained source records for later approval verification.

## Check readiness before opening scores

```powershell
& $py -B -m scripts.evaluate_model_a_holdout `
  --audit-dir $audit `
  --model 'data/d09/model-a-runs/model-a-v0.4.0-retrospective/model-a.json' `
  --output-dir "$base\model-a-holdout-evaluation-$(Get-Date -Format yyyyMMdd-HHmmssfff)"
```

The readiness command selects one case per connected identity component in the
original sample order, before filtering on label availability. It reports class
counts and unresolved coverage. It does not open any scores. After the review
decisions are frozen and both classes are available, `--evaluate` rechecks the
retained source hashes, recomputes the reviewed labels and evaluates the pinned
model on the labeled subset. Report coverage and treat those metrics as
retrospective. Calibration and classifier changes need development data or a
new independent evaluation protocol. The command does not approve a release.

The current MVP can demonstrate the frozen estimator with the server's
`--experimental-model` option, described in [the frontend guide](../../frontend/README.md).
The official prediction continues to use the release-eligible `--model` path.
