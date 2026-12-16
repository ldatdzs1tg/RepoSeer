# Release-inactivity model: features, training and interpretation

This model estimates whether a recently active PyPI package will publish **no new version during the following 12 months**. It is a separate experiment from the confirmed-maintenance-cessation model.

**Protocol update:** the original repository-only v1 experiment remains frozen
and is development evidence, not a valid independent final test: a migrated
package (`pypi:humanize`) appeared in both train and test. New preparation and
training require the connected-identity v2 protocol described below. For a new
untouched test, supply the earlier prepared datasets via `--prior-dataset`.
The original v1 training results and feature-analysis artifacts are unchanged.

- `1`: no new version during `(cutoff, cutoff + 12 months]`.
- `0`: at least one new version during that window.
- Unknown targets are excluded from fitting and evaluation.

The population requires a verified release during the preceding 12 months. This avoids building a classifier that mostly rediscovers packages already quiet at the cutoff. Inactivity in publishing can be appropriate for a stable package; these predictions do not establish abandonment or poor maintenance.

## Features actually used

All 14 features below are computed from distinct PyPI version identifiers whose first upload was available **at or before the cutoff**. Counts use calendar-month windows `(cutoff - N months, cutoff]`. A later wheel uploaded for an existing version does not count as a new version. Subsequently yanked versions still count if their historical upload is verified.

The possible contributions below are hypotheses about the target. The fitted coefficient and validation permutation reports show what the models actually learned; none of these associations establishes causation.

| Feature | Meaning and calculation | How it could contribute |
| --- | --- | --- |
| `package_age_days` | Whole days from the first release to cutoff; requires a complete lifetime release history matching the frozen registry's first upload. | Distinguishes new projects from established release cycles. Older projects can be stable or winding down, so direction is empirical. |
| `releases_total` | Total distinct versions available by cutoff; requires lifetime coverage. | A substantial release history may reflect a sustained publishing process. |
| `days_since_latest_release` | Whole days since the latest release available by cutoff. | Longer silence may indicate a higher chance of no release in the next year. |
| `release_count_3m` | New versions in the preceding 3 calendar months. | Measures very recent publishing activity. |
| `release_count_6m` | New versions in the preceding 6 calendar months. | Helps distinguish a short burst from sustained recent activity. |
| `release_count_12m` | New versions in the preceding 12 calendar months. | Supplies the annual publishing-rate baseline. |
| `release_count_previous_12m` | Versions in `(cutoff - 24 months, cutoff - 12 months]`. | Provides an earlier period against which to compare the past year. |
| `active_release_months_12m` | Number of distinct UTC months containing a release during the past year. | Publishing across many months may differ from publishing many versions in one burst. |
| `recent_release_share_3m` | `release_count_3m / release_count_12m`. The denominator is positive in this cohort. | Measures how much of the past year's publishing happened recently. Around one quarter would indicate roughly even quarterly counts; higher values can indicate acceleration. |
| `release_growth_log_ratio` | `log((release_count_12m + 1) / (release_count_previous_12m + 1))`. | Negative values indicate slowing counts; positive values indicate growth. Adding one handles zero counts. |
| `median_release_gap_days_24m` | Median time between consecutive first uploads in the past 24 months; requires at least two releases. | Distinguishes a normal long release cycle from an unusually long silence. |
| `release_gap_cv_24m` | Population standard deviation of those gaps divided by their mean; requires at least three releases and a positive mean gap. | Measures irregularity. Bursty and regular projects may have different future release patterns. |
| `recency_to_median_gap_ratio` | `days_since_latest_release / max(median_release_gap_days_24m, 1 day)`. | Measures how overdue publishing is relative to the package's own cadence. The one-day floor prevents division by zero for same-time release bursts. |
| `prerelease_fraction_12m` | Fraction of past-year versions parsed as prereleases, including development releases. Missing if any recent version cannot be parsed under PEP 440. | Experimental publishing can differ from stable publishing; the direction must be learned from data. |

For example, at a cutoff of **2024-12-31**, the 12-month count describes 2024 releases, while the target describes releases during 2025. No 2025 release contributes to the feature values.

## Coverage and missing values

The preparer checks the stored historical data and retained publisher responses. Lifetime age/count features require a complete matching lifetime census. Otherwise, matching version sets and first-upload milliseconds can certify a 24-month or 12-month feature window. An unverified 12-month window excludes the row. Missing lifetime or 24-month coverage leaves the corresponding features null; it does not turn them into zeros.

Cadence is also null when there are too few releases to calculate it. A true count of zero means a verified window contained no releases. These two cases have different meanings.

For model fitting, nonnegative count, duration and cadence features use `log1p(x)` to reduce the effect of extreme values. Fractions and the signed growth log ratio stay on their original scales. Median imputation and missing-value indicators are fitted only on training data. Logistic regression also uses training-fitted standardization. The frozen artifact stores all preprocessing values.

## Repository features reserved for later

The current collected GitHub notices are search evidence, not a complete historical activity census. The following potentially useful features are therefore **excluded from this baseline**, rather than represented as zeros:

| Candidate feature | Meaning | Possible contribution |
| --- | --- | --- |
| Commit counts over 3/6/12 months | Qualifying commits before cutoff. | Distinguish a package that is being developed without frequent publication from one with no observed development. |
| Contributor count over 12 months | Distinct qualifying human contributors. | A broader contributor base may support continuity, although scope and project size matter. |
| Issues opened over 12 months | New issues during a verified observation window. | May reflect usage, engagement or unresolved problems; direction is ambiguous. |
| Issues closed over 12 months | Issues closed during that window. | May indicate responsiveness, but bulk bot closures need separate treatment. |
| Pull requests opened over 12 months | New PRs during that window. | May indicate incoming contributions and ongoing work. |
| Pull requests merged over 12 months | Verified merges during that window. | May indicate completed development work. |

Using these features requires dated records, adequate coverage, bot treatment, and a defensible connection between repository activity and the package. Present-day stars, present-day archived status, current README text and current dependency counts are not historical predictors in this experiment.

## Frozen split protocol

Connected components of the bipartite graph of checked canonical package IDs
and repository IDs are assigned by a stable SHA256 hash and seed 42:
70% training, 15% validation, 15% test. A package migrating repositories,
packages sharing one repository, and indirect links all belong to the same
component. The graph uses all checked mappings before inspection of labels,
feature availability or temporal eligibility. Its edge manifest and hash
are frozen with the dataset. Assignment does not inspect labels.

If earlier prepared datasets are supplied, only their checked package and
repository identities are read; their historical edges extend the graph.
All components exposed in a previous train, validation or test are excluded
from the new test, including identities connected indirectly. Without this
input, disjointness applies only to the new dataset and does not establish
that its test has never been used before.

Each assigned identity group must also satisfy its chronological window:

| Split | Cutoffs | Outcome restriction |
| --- | --- | --- |
| Training | Before 2022 | The entire 12-month outcome must end before 2022. |
| Validation | 2022–2023 | The entire outcome must end before 2024. |
| Test | 2024 | The outcome is observed through the corresponding date in 2025. |

Training retains qualifying repeated cutoffs, with inverse connected-group-size
weights so one frequently observed identity does not dominate fitting.
Validation and test use one latest eligible cutoff per connected identity
group. If multiple packages share that cutoff, a package-name hash breaks
the tie. This selection happens before inspecting target values or feature
availability; unavailable selected cases are excluded without searching for
a more convenient target. The trainer recomputes the identities from the
frozen graph, rejects any split overlap or forged group assignment, verifies
the time windows, and requires the declared protocol before fitting.

This is why the training/evaluation row count is smaller than the total number of labels. `eligibility.jsonl` records the disposition of every input row. Repository assignment, time exclusions, repeated evaluation cutoffs, unknown targets and feature coverage are reported separately.

The source data were reconstructed and verified in 2026. This is **retrospective analysis**, not a simulation claiming that all verified labels were available to a model in 2021. Source agreement also cannot rule out omissions shared by both data providers.

## Models, calibration and comparison

The comparison includes training prevalence, a fixed 90-day-recency rule, recency-only logistic regression, full logistic regression, and optional XGBoost. The 90-day rule is a prediction baseline; it does not define the target labels.

The full logistic model uses L2 regularization with `C=1`, a maximum of 3,000 optimization iterations, and repository weights. It maximizes a **regularized, weighted Bernoulli likelihood**, rather than unpenalized MLE. There is no class reweighting in this nearly balanced experiment.

XGBoost uses shallow depth-3 trees, learning rate 0.05, a maximum of 500 trees, and 30-round early stopping. It can learn nonlinearities and interactions—for example, a given silence duration can mean different things for a weekly publisher and an annual publisher. Its benefit is measured against the same frozen data and evaluation protocol.

Validation identity groups are split again by a fixed hash into tuning and calibration subsets. Only tuning groups control early stopping, model selection and the alert threshold. The separate calibration groups fit sigmoid probability calibration. Selection minimizes calibrated tuning log loss. The chosen estimator and threshold are written to `selection-freeze.json` before final-test predictions are evaluated.

The report includes average precision (AP), ROC AUC, Brier score, log loss, accuracy, precision, recall and F1. Higher AP/AUC are better; lower Brier/log loss are better. The test report includes bootstrap intervals sampled at connected identity-group level because test has one case per group. Comparisons against all predeclared baselines are reported, but final-test results do not choose the winner.

## Reading a feature's contribution

`feature-contributions.json` reports full-logistic coefficients before and after sigmoid calibration, plus odds ratios for a one-standard-deviation change on the transformed scale. Positive coefficients increase predicted release-inactivity odds, holding the other inputs fixed. A log-transformed feature's coefficient does not represent a one-unit change in the original count or day scale.

The same file reports validation permutation importance for the selected model: the increase in log loss after shuffling a feature, averaged over ten repeats. Larger increases indicate more predictive information in that validation set. A negative or small value can occur through noise or redundancy. Counts, shares and growth features are correlated, so individual coefficients or permutation values should not be treated as independent causal effects.

In particular, the growth log ratio is exactly the difference of the two log-transformed annual counts before standardization. It adds no independent linear dimension to logistic regression, although it gives the tree model a directly available trend variable. Its individual coefficient can look counterintuitive because these inputs cannot vary independently. Read the count/trend family together; shuffling one derived feature can create combinations that never occur naturally.

A subsequent [feature-by-feature analysis](../analysis/release-inactivity-feature-importance.md) compares frozen-model reliance with removal-and-retraining results, dependency-aware removals, grouped effects, missing-data inputs and XGBoost. The original trained model and final-test evaluation remain frozen.

## Reproduce the experiment

From the RepoSeer checkout, install the declared optional dependencies and keep caches on E: when space on C: is limited:

```powershell
$env:TEMP = 'E:\RepoSeer-Cache\temp'
$env:TMP = $env:TEMP
$env:UV_CACHE_DIR = 'E:\RepoSeer-Cache\uv'
$env:UV_LINK_MODE = 'copy'
uv pip install --python '.venv\Scripts\python.exe' -e '.[boosting]'

$review = (Get-Content 'E:\RepoSeer-D09\all-members-review\CURRENT.json' -Raw | ConvertFrom-Json).output_dir
& .\.venv\Scripts\python.exe -m scripts.prepare_release_inactivity `
  --review-dir $review `
  --labels-dir "$review\release-inactivity-v2" `
  --prior-dataset 'E:\RepoSeer-D09\release-inactivity-training\dataset-v1' `
  --prior-dataset 'E:\RepoSeer-D09\release-inactivity-training\dataset-v2' `
  --output-dir 'E:\RepoSeer-D09\release-inactivity-training\dataset-v3'

& .\.venv\Scripts\python.exe -m scripts.train_release_inactivity `
  --data-dir 'E:\RepoSeer-D09\release-inactivity-training\dataset-v3' `
  --output-dir 'E:\RepoSeer-D09\release-inactivity-training\run-v3' `
  --with-xgboost
```

Use fresh output directories. The prepared data, identity graph, protocol and source hashes are checked before training. The current trainer rejects legacy v1 split datasets rather than silently reusing their evaluation. See the [identity split protocol](identity-split-protocol.md) for the audit and provenance rules. Frozen model artifacts have their own release-inactivity format and target identifier; they are not drop-in cessation Model A artifacts. No model is automatically deployed.

The shared prepared dataset includes a `source-evidence.zip` containing each retained input revision under its SHA256. The trainer detects that archive automatically, allowing another teammate to verify and fit from the prepared Parquet files without recreating the coordinator's E: or D: paths. `--source-archive` can specify another location explicitly. The artifact package includes the numerical library versions used for this run.

Method references: [scikit-learn logistic regression](https://scikit-learn.org/stable/modules/generated/sklearn.linear_model.LogisticRegression.html), [training-only preprocessing and leakage precautions](https://scikit-learn.org/stable/common_pitfalls.html), and [XGBoost's estimator and early-stopping interface](https://xgboost.readthedocs.io/en/stable/python/sklearn_estimator.html).
