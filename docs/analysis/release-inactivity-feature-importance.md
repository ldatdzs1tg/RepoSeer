# Feature importance after training the release-inactivity model

The main finding is that **publishing volume, regularity and trend are the strongest feature family**. In the frozen logistic model, months with releases and lifetime version count have the largest measured reliance. Their information overlaps with other inputs, so no single feature should be described as indispensable.

The target is **no new PyPI version during the following 12 months**, among packages with a release in the preceding year. These findings describe that release-inactivity target, rather than confirmed maintenance cessation.

## What was measured

The original models, coefficients, selection and final-test results were kept frozen. Analysis used the original 1,546 training rows from 522 repositories and **122 validation tuning repositories**. A separate 116 validation repositories continued to supply probability calibration for the ablation refits. No final-test data were loaded or evaluated by this analysis.

Three complementary checks were used:

1. **Frozen-model permutation:** shuffle one input across validation repositories and measure the increase in log loss. This measures the current fitted model's reliance on that input. There were 200 shuffles per feature for both logistic regression and XGBoost.
2. **Drop and refit:** remove the feature and its matching missingness indicator, fit logistic regression again on the same training rows with the same repository weights, recalibrate using the separate calibration groups, then evaluate on the 122 validation cases. This allows other features to compensate.
3. **Dependency-aware removal:** also remove ratios derived from the feature. Removing the annual count, for example, removes the recent-release share and annual growth ratio. Otherwise those variables would retain information about the input supposedly removed.

Larger positive loss increases mean greater predictive reliance or incremental value under that check. A negative value means the perturbation/refit improved this validation sample; it does not prove that a feature is harmful. These values are **not percentages** and cannot be added as independent contributions. Correlated features can substitute for each other, which complicates individual rankings. [Method guidance](https://scikit-learn.org/stable/modules/permutation_importance.html), [correlated-feature example](https://scikit-learn.org/stable/auto_examples/inspection/plot_permutation_importance_multicollinear.html).

The full-feature refit reproduced the stored model's validation probabilities to a maximum difference of **1.11e-16**, confirming that the ablation setup matched the original fit.

## Every feature: measured result and interpretation

The coefficient is the calibrated logistic coefficient for a one-standard-deviation change in the transformed feature. A positive sign points toward higher predicted inactivity within the fitted equation; algebraically linked inputs cannot actually be varied independently.

The removal column includes derived inputs where applicable. All individual dependency-aware removal intervals include zero, so the individual incremental-value estimates remain uncertain in this sample.

| Feature | Coefficient | Frozen LR shuffle: loss increase | Remove with dependents and refit | Interpretation |
| --- | ---: | ---: | ---: | --- |
| `active_release_months_12m` | -1.092 | +0.1903 | +0.0056 | Strongest current-model reliance. Publishing across more months is associated with lower inactivity. Much of its information can be recovered from release counts and history after refitting. |
| `releases_total` | -0.853 | +0.1271 | +0.0145 | Strong current-model reliance and the largest individual positive removal estimate. A substantial publishing history is associated with lower inactivity, but its unique benefit is still uncertain. |
| `release_count_previous_12m` | +0.751 | +0.0625 | -0.0062 | Supplies the earlier baseline against which current activity is compared. Its apparent importance is shared with the annual count and growth ratio, rather than a standalone claim that past activity causes future silence. |
| `release_growth_log_ratio` | +1.074 | +0.0539 | -0.0013 | Large frozen-model reliance but no demonstrated incremental benefit after refitting. It is exactly derived from the two annual log counts; its positive coefficient must not be read as evidence that growth causes inactivity. |
| `release_count_6m` | -0.428 | +0.0211 | +0.0031 | Moderate current reliance. Recent sustained publishing is associated with lower inactivity. Other windows and recency measurements contain similar information. |
| `release_count_3m` | -0.393 | +0.0145 | +0.0025 | Measures very recent activity. It overlaps strongly with days since the latest release and the three-month release share, so its unique added value is small. |
| `days_since_latest_release` | +0.370 | +0.0138 | -0.0062 | Longer silence increases the fitted score. Its information is partly duplicated by short-window counts and the overdue ratio. XGBoost relies on this feature more strongly than the logistic model does. |
| `recency_to_median_gap_ratio` | +0.253 | +0.0128 | -0.0040 | Relates the current silence to the package's typical cadence. The fitted direction is plausible, but there is little evidence of additional benefit over its source inputs in this run. |
| `package_age_days` | +0.475 | +0.0092 | -0.0016 | The model fitted a positive age association, but the permutation interval is wide and refitting without age slightly improves validation loss. Age has no clearly established incremental value here. |
| `release_gap_cv_24m` | +0.079 | +0.0032 | -0.0021 | Release irregularity contributes little in this run. It is missing for 24.3% of training rows because sparse histories cannot support the calculation, which limits the evidence. |
| `recent_release_share_3m` | +0.048 | +0.0016 | -0.0007 | Adds a relative view of recent activity, but is derived from counts already present. The effect is small and uncertain in both models. |
| `release_count_12m` | +0.004 | -0.0002 | -0.0044 | Almost no direct fitted effect in logistic regression. This does not make annual activity irrelevant: the count is represented elsewhere and is required to compute other features and cohort eligibility. |
| `median_release_gap_days_24m` | +0.114 | -0.0004 | -0.0003 | Little standalone logistic value, partly because the overdue ratio already contains it. XGBoost uses it more, consistent with cadence participating in nonlinear rules. |
| `prerelease_fraction_12m` | -0.059 | -0.0010 | -0.0013 | No clear predictive contribution in either model in this experiment. It is a reasonable candidate for a later reduced-feature comparison, rather than a proven universally irrelevant feature. |

## Which information remains useful when related features can compensate?

The frozen logistic validation log loss was **0.49195**.

| Family removed and model refitted | Loss increase | Conditional 95% interval | Reading |
| --- | ---: | --- | --- |
| Release counts, regularity and trend | +0.0562 | [+0.0127, +0.1042] | Clearest evidence of useful information as a family. Validation loss rises to about 0.5481. |
| Recency and release cadence | +0.0025 | [-0.0221, +0.0231] | Much of this information can be recovered from the remaining count/history features. |
| Package age | -0.0016 | [-0.0217, +0.0172] | No clear incremental value demonstrated. |
| Prerelease fraction | -0.0013 | [-0.0048, +0.0017] | No clear incremental value demonstrated. |

The fixed model is therefore strongly sensitive to particular inputs, while a newly fitted model often learns substitutes. These are different questions. The family-removal result supports retaining publishing-pattern information as a core part of the model.

## Why some fitted signs should not be interpreted literally

The following identity held to numerical precision on all **1,533 training rows** where the necessary values were observed:

```text
release_growth_log_ratio
    = log1p(release_count_12m)
      - log1p(release_count_previous_12m)
```

Maximum numerical discrepancy was **4.44e-16**. This adds no independent linear dimension to logistic regression. L2 regularization distributes coefficients among those representations, and shuffling one of them breaks the identity. The positive growth coefficient is consequently not an independently interpretable growth effect.

Other strong training overlaps included:

- Latest-release recency versus three-month release count: Spearman **-0.883**.
- Annual release count versus months with releases: **+0.813**.
- Lifetime version count versus annual release count: **+0.808**.
- Three-month versus six-month release counts: **+0.780**.

Correlations were calculated from the training-imputed transformed inputs. They describe this fitted design and do not establish causal relationships.

## Comparison with XGBoost

XGBoost's largest frozen-model shuffle effects were months with releases (**+0.0495**), latest-release recency (**+0.0368**), six-month count (**+0.0294**) and lifetime count (**+0.0230**). Median release gap (**+0.0141**) and annual release count (**+0.0089**) mattered more to that model than they did individually to logistic regression.

Previous-year count, growth ratio, age and prerelease fraction had little or negative individual shuffle effects in XGBoost on this validation subset. Its greater reliance on recency/cadence is consistent with using nonlinear combinations, but the importance values alone do not prove which interactions it learned. The ablation refits in this analysis were logistic-regression refits, not XGBoost refits.

## Missing-data inputs

Seven additional missingness indicators were fitted during training. Removing all seven and refitting changed validation log loss by **-0.0088**, with conditional interval **[-0.0215, +0.0011]**. They did not show a clear incremental benefit in this sample.

This is separate from preserving missing measurements honestly. Age/total count were unavailable for 1.6% of training rows; previous-year count/growth for 0.8%; median cadence/overdue ratio for 13.3%; cadence irregularity for 24.3%. A future indicator-free candidate should still retain nulls and training-fitted imputation; missing activity must not be recoded as observed zero activity.

## Practical implications for the next experiment

1. Retain publishing frequency and regularity information as the core feature family.
2. Test a simpler representation of annual history instead of all three algebraically linked annual-count/growth inputs. Preserve the underlying annual count for feature calculations and eligibility even if it is omitted as a direct model column.
3. Age, prerelease fraction, short-window share and cadence irregularity are reasonable first candidates for a predeclared reduced-feature experiment. Their small estimates do not justify calling them universally useless.
4. Test cadence/recency representations as a family. Avoid removing one merely because another derived input masks its contribution.
5. Evaluate any revised feature set with a new untouched holdout or a properly nested development procedure. This post-hoc analysis does not authorize selecting changes on the already reported final test.

These recommendations are future experiments. The original 14-feature model and its final-test scores were not changed.

## Limits and reproducibility

All reported intervals are conditional repository-bootstrap intervals on **122 validation tuning cases**, with 2,000 resamples. They do not include uncertainty from resampling the training process. These validation cases originally selected the model, so the analysis is exploratory and can be optimistic. Shuffle-to-shuffle variation is reported separately and is not a population confidence interval.

The analysis made 200 shuffles per feature/model, full-feature reproduction checks, 14 single-column ablations, dependency-aware ablations and four family removals. Model-file hashes were checked before and after the work. The machine-readable results, uncertainty intervals and charts are saved with the report.

Reproduce from a RepoSeer checkout with the training dependencies and optional `analysis` dependencies installed:

```powershell
$env:TEMP = 'E:\RepoSeer-Cache\temp'
$env:TMP = $env:TEMP
$env:MPLCONFIGDIR = 'E:\RepoSeer-Cache\matplotlib'
& .\.venv\Scripts\python.exe -m scripts.analyze_release_inactivity_features `
  --data-dir 'E:\RepoSeer-D09\release-inactivity-training\dataset-v2' `
  --model-dir 'E:\RepoSeer-D09\release-inactivity-training\run-v2' `
  --output-dir 'E:\RepoSeer-D09\release-inactivity-training\feature-analysis-new' `
  --plots
```
