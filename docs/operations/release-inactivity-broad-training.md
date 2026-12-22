# Broad PyPI release-inactivity experiment (D09)

This experiment predicts **no new PyPI version in the next 12 months**, for a
package with at least one release in the preceding 12 months. It is not
Model A's confirmed maintenance-cessation target. No GitHub activity feature,
publisher notice or unreviewed cessation proposal is used as a label.

## Why expand beyond repository-mapped packages?

The release target only requires a complete, checked PyPI distribution history.
The D09 review captured 179 completed batches on 2026-12-13. The original
collector directories retain the cohort, distribution queries, responses and
mapping evidence. They can be used even when the review snapshot directories
are inaccessible; their bytes must match the audit's SHA-256 manifest.

The broad preparation revalidates the complete query membership and bounded
history for every shard, including paginated responses, and checks the
earliest observed release against the frozen registry. It never treats a
missing query or an incomplete shard as an inactive package.

| Input / output | Count |
|---|---:|
| Completed audited batches | 179 |
| Collected packages with checked histories | 44,747 |
| Distribution response rows | 608,742 |
| Verified package-cutoff mappings (grouping input only) | 44,909 |
| Eligible active development landmarks before group assignment | 164,451 |
| Selected landmarks before evidence checks | 147,448 |
| Known publisher disagreement (excluded) | 427 |
| Prepared supervised rows | 147,021 |

## Frozen evaluation protocol

- Use quarterly development cutoffs from 2019-03-31 to 2023-09-30.
  Every development outcome horizon ends before the future test cutoff.
- Validation uses 2023-09-30; the test uses
  2024-12-31T23:59:59.998Z. Its horizon is strictly inside the archive's
  exclusive observation end, 2025-12-31T23:59:59.999Z.
- All features are computed from pre-cutoff release data. Archive timestamps
  are conservatively shifted one millisecond for availability; ambiguous
  timestamp-boundary cases are withheld.
- Freeze connected groups of canonical PyPI packages, checked repository
  IDs, and shared observed explicit root GitHub URLs. URL edges are
  conservative split guards, not verified repository IDs. Unmapped packages
  without a known connection can be singletons.
- Allocate 20% of eligible, previously unexposed group hash buckets to each
  fixed evaluation date. Groups without an eligible landmark at their
  evaluation date, and previously exposed groups, may train. One package per
  evaluation group is chosen before checking its outcome or source agreement.
- All qualifying development cutoffs from training groups are retained.
  Inverse identity-group-size sample weights prevent long histories from
  dominating the fit simply because they yield more landmarks.
- Cross-source verified labels require agreement of the complete lookback and
  outcome version sets, first-upload timestamps and first artifact digests
  between the audited archive and the checked PyPI project response. Other
  checked archive labels are explicitly `archive_observed`. A known
  contradiction about cohort membership or whether any future release exists
  is excluded, not silently converted to a negative.
- Model selection, calibration, and threshold selection use verified
  validation labels only (with distinct tuning/calibration groups). Report
  the future verified test as the primary result; report archive-only test
  performance separately.

This is a **retrospective analysis**: publisher verification was obtained
later, the source-URL guard can use later evidence strictly for grouping, and
unobserved repository aliases cannot be certified disjoint. It is not a
prospective performance or Model A deployment claim.

## Reproduce preparation

Run from the repository root in PowerShell, using the existing virtualenv.
Use a fresh output directory each time; the commands below use the final
checked run's paths. The frozen implementation copies inside the dataset
retain their own checksums independently of later edits to the branch.

```powershell
& .\.venv\Scripts\python.exe -u -m scripts.prepare_release_inactivity_broad `
  --review-dir 'E:\RepoSeer-D09\all-members-review\20261213-203344-092' `
  --collector 'model-a-extra-101-218-v1=E:\RepoSeer-D09\dcfa0b61a3e7' `
  --collector 'model-a-team-v1=data\d09\drive-full-v1' `
  --collector 'model-a-team-v1=E:\RepoSeer-D09\finish-existing\model-a-team-v1' `
  --collector 'model-a-outside-team-v1=E:\RepoSeer-D09\outside-team-v1' `
  --prior-dataset 'E:\RepoSeer-D09\release-inactivity-training\dataset-v1' `
  --prior-dataset 'E:\RepoSeer-D09\release-inactivity-training\dataset-v2' `
  --output-dir 'data\d09\release-inactivity-broad-v1-checked'
```

For a **new** independent evaluation after this run, add the broad dataset
above as another `--prior-dataset` (alongside earlier datasets). This retains
previously exposed unmapped subjects, verified edges and URL guards. Replays
of the above frozen experiment use the same prior list and are not new
independent evaluations. If newly collected groups cannot support both
classes, stop rather than reusing a consumed holdout as independent.

## Fit and compare

```powershell
& .\.venv\Scripts\python.exe -u -m scripts.train_release_inactivity_broad `
  --data-dir 'data\d09\release-inactivity-broad-v1-checked' `
  --output-dir 'data\d09\release-inactivity-broad-run-v1-checked' `
  --observed-weight 0.5 --with-xgboost
```

The two regimes are compared on the same validation and test groups:

| Split | Cross-source verified | Archive-observed | Total |
|---|---:|---:|---:|
| Train | 24,884 | 117,354 | 142,238 |
| Validation | 437 | 1,895 | 2,332 |
| Test | 406 | 2,045 | 2,451 |

The train split contains 26,425 packages and 26,230 connected groups.
The mixed regime gives archive-observed examples a 0.5 evidence multiplier
in addition to inverse group-size weights; it does not assign them the same
supervisory confidence as verified windows.

### First frozen comparison

Both regimes selected XGBoost on verified validation. The mixed regime was
selected **before test evaluation**, with validation tuning log loss 0.5764
versus 0.5795 for verified-only. On 406 verified future cases:

| Metric | Verified only | Mixed |
|---|---:|---:|
| ROC-AUC | 0.8009 | 0.8056 |
| Average precision | 0.7837 | 0.7918 |
| F1 | 0.7495 | 0.7516 |
| Log loss | 0.5535 | 0.5506 |
| Accuracy | 0.7118 | 0.7069 |

The exploratory paired, class-stratified 2,000-resample bootstrap (seed 42)
for test ROC-AUC difference (mixed minus verified-only) is approximately
[-0.0040, 0.0135]. Thus extra examples are useful enough to retain for
experimentation, but the measured improvement is small and uncertain.

## Artifacts and remaining work

- `features.parquet`, `train.parquet`, `validation.parquet`, `test.parquet`:
  feature rows and evidence tiers.
- `summary.json`, `protocol.json`, `identity-groups.json`,
  `group-allocation.json`, `eligibility.parquet`, `batch-audit.json`,
  `source-manifest.json`: frozen checks, source lineage, allocation and
  exclusions.
- The model directory contains `frozen-selection.json`,
  `mixed/selected-model.json`, the corresponding XGBoost booster, and the
  verified-only baseline and comparison metrics in `summary.json`.
- The [published selected model](../../models/release-inactivity-broad-v1/)
  contains the frozen mixed-evidence XGBoost artifact and booster. Datasets
  and full run outputs are stored under gitignored `data/d09`.
  Source verification still requires the
  retained collector and publisher inputs (or their verified evidence archive).
- Treat additional official leads and publisher notices as **review
  candidates** for Model A, not automatically confirmed cessation outcomes.
  The broad release proxy can be explored as an auxiliary task, but cannot
  replace reviewed Model A outcomes.
