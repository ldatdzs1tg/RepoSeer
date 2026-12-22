# Broad Release Inactivity Model

XGBoost estimates the probability of **no new PyPI version in the next 12 calendar months** for packages with a release in the preceding year. The frozen model is for retrospective release-inactivity analysis. Confirmed maintenance-cessation scoring requires an approved Model A artifact.

`selected-model.json` contains the feature schema, preprocessing, sigmoid calibration, and threshold. `xgboost-booster.json` contains the fitted trees. Keep the files together so `ReleaseInactivityModel` can verify the booster checksum.

## Frozen evaluation

The mixed-evidence run used 142,238 training rows, including 24,884 cross-source verified rows. Verified tuning data selected XGBoost before the held-out test. The separate verified calibration subset fit the probability calibration.

| Verified held-out test | Result |
| --- | ---: |
| Rows | 406 |
| ROC-AUC | 0.805619 |
| Average precision | 0.791777 |
| Log loss | 0.550572 |
| F1 at threshold 0.30 | 0.751566 |

The evaluation is retrospective. See the [D09 training protocol](../../docs/operations/release-inactivity-broad-training.md) for split construction, evidence checks, baselines, and limitations.

## Run inference

Install the `boosting` extra with `uv sync --extra boosting --frozen`. Run this example from the repository root with `uv run --extra boosting --frozen python`.

```python
from reposeer.features.release_inactivity import compute_features
from reposeer.modeling.release_inactivity import ReleaseInactivityModel

model = ReleaseInactivityModel.load(
    "models/release-inactivity-broad-v1/selected-model.json"
)
features = compute_features(
    [
        {"version": "1.0.0", "available_at": "2023-12-02T12:00:00.000Z"},
        {"version": "1.1.0", "available_at": "2024-11-18T12:00:00.000Z"},
    ],
    "2024-12-31T23:59:59.998Z",
)
print(model.predict(features))
```

Use a checked release census for real inputs. This example uses synthetic version dates with complete lifetime and 24-month coverage.
