import copy
import json
import zipfile
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest
from scripts import train_release_inactivity as train
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from reposeer.features.release_inactivity import FEATURE_NAMES, SCHEMA_VERSION
from reposeer.modeling.release_inactivity import (
    FORMAT,
    TARGET,
    ReleaseInactivityModel,
    log_transform,
)


def test_frozen_logistic_replays_imputation_scaling_and_missing_indicators(tmp_path):
    rng = np.random.default_rng(42)
    raw = rng.uniform(0, 10, (80, len(FEATURE_NAMES)))
    raw[::4, 10] = np.nan
    raw[:, FEATURE_NAMES.index("release_growth_log_ratio")] -= 5
    y = (raw[:, 2] > 5).astype(int)
    imputer = SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True)
    filled = imputer.fit_transform(log_transform(raw))
    scaler = StandardScaler().fit(filled)
    classifier = LogisticRegression().fit(scaler.transform(filled), y)
    artifact = {"format": FORMAT, "target": TARGET, "feature_schema": SCHEMA_VERSION, "features": list(FEATURE_NAMES),
        "preprocessing": {"impute": imputer.statistics_.tolist(), "missing_indicator_columns": imputer.indicator_.features_.tolist(), "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist()},
        "estimator": {"kind": "logistic", "columns": list(range(filled.shape[1])), "weights": classifier.coef_[0].tolist(), "intercept": float(classifier.intercept_[0])},
        "calibration": {"slope": 1.0, "intercept": 0.0}, "threshold": 0.5, "purpose": "retrospective_analysis"}
    path = tmp_path / "model.json"
    path.write_text(json.dumps(artifact), encoding="utf-8")
    actual = ReleaseInactivityModel.load(path).predict_matrix(raw)
    assert np.allclose(actual, classifier.predict_proba(scaler.transform(filled))[:, 1], atol=1e-12)
    wrong = copy.deepcopy(artifact)
    wrong["target"] = "maintenance_cessation"
    with pytest.raises(ValueError, match="wrong prediction target"):
        ReleaseInactivityModel(wrong)


def test_invalid_input_is_rejected_and_signed_growth_is_preserved():
    raw = np.ones((1, len(FEATURE_NAMES)))
    growth = FEATURE_NAMES.index("release_growth_log_ratio")
    raw[:, growth] = -2
    assert log_transform(raw)[0, growth] == -2
    raw[:, 0] = -1
    with pytest.raises(ValueError, match="negative"):
        log_transform(raw)


def test_repository_weighting_and_validation_roles_do_not_use_labels():
    rows = [{"repo_group_id": "a", "label": i % 2} for i in range(4)] + [{"repo_group_id": "b", "label": 1}]
    weights = train.repository_weights(rows)
    assert np.isclose(weights[:4].sum(), weights[4:].sum())
    assert train.calibration_role("github:repository:42", 42) == train.calibration_role("github:repository:42", 42)


def test_split_audit_rejects_repository_leakage_and_overlapping_outcomes():
    sets = {}
    for split, c, h in (("train", "2020-12-31T23:59:59.999Z", "2021-12-31T23:59:59.999Z"),
        ("validation", "2022-12-31T23:59:59.999Z", "2023-12-31T23:59:59.999Z"),
        ("test", "2024-12-31T23:59:59.999Z", "2025-12-31T23:59:59.999Z")):
        sets[split] = [{"repo_group_id": f"{split}:{i}", "label": i % 2, "target": TARGET, "split": split,
            "cutoff_at": c, "horizon_end_at": h} for i in range(40)]
    protocol = {"temporal_windows": {"validation_start_at": "2022-01-01T00:00:00.000Z", "test_start_at": "2024-01-01T00:00:00.000Z", "test_end_at": "2025-01-01T00:00:00.000Z"}}
    train.validate_splits(sets, protocol)
    bad = copy.deepcopy(sets)
    bad["test"][0]["repo_group_id"] = sets["train"][0]["repo_group_id"]
    with pytest.raises(ValueError, match="repository leakage"):
        train.validate_splits(bad, protocol)
    bad = copy.deepcopy(sets)
    bad["train"][0]["horizon_end_at"] = "2022-03-31T23:59:59.999Z"
    with pytest.raises(ValueError, match="overlaps validation"):
        train.validate_splits(bad, protocol)


def test_full_training_round_trip_keeps_booster_and_metadata_separate(tmp_path):
    pytest.importorskip("xgboost")
    data = tmp_path / "data"
    data.mkdir()
    counts = {}
    for offset, split, c, h in ((1000, "train", "2020-12-31T23:59:59.999Z", "2021-12-31T23:59:59.999Z"),
        (2000, "validation", "2022-12-31T23:59:59.999Z", "2023-12-31T23:59:59.999Z"),
        (3000, "test", "2024-12-31T23:59:59.999Z", "2025-12-31T23:59:59.999Z")):
        rows = []
        for i in range(100):
            values = {name: float(1 + (i % 7)) for name in FEATURE_NAMES}
            values["days_since_latest_release"] = 60.0 if i % 2 == 0 else 200.0
            rows.append({**values, "package_id": f"pypi:p{offset + i}", "repo_group_id": f"github:repository:{offset + i}",
                "cutoff_at": c, "horizon_end_at": h, "target": TARGET, "split": split, "label": i % 2})
        pl.DataFrame(rows).write_parquet(data / f"{split}.parquet")
        counts[split] = {"rows": 100, "repo_groups": 100, "labels": {"0": 50, "1": 50}}
    protocol = {"temporal_windows": {"validation_start_at": "2022-01-01T00:00:00.000Z", "test_start_at": "2024-01-01T00:00:00.000Z", "test_end_at": "2025-01-01T00:00:00.000Z"}}
    (data / "protocol.json").write_text(json.dumps(protocol), encoding="utf-8")
    (data / "source-manifest.json").write_text("{}", encoding="utf-8")
    summary = {"target": TARGET, "feature_schema": SCHEMA_VERSION, "splits": counts,
        "artifact_sha256": {p.name: train.drive.file_digest(p) for p in data.iterdir()}}
    (data / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    output = tmp_path / "run"
    result = train.run(SimpleNamespace(data_dir=data, output_dir=output, seed=42, with_xgboost=True))
    assert result["status"] == "trained" and result["deployed"] is False
    assert (output / "selection-freeze.json").is_file()
    assert (output / "xgboost-booster.json").is_file()
    artifact = json.loads((output / "xgboost.json").read_bytes())
    assert artifact["format"] == FORMAT
    assert artifact["estimator"]["model_file"] == "xgboost-booster.json"
    sample = json.loads((output / "sample-features.json").read_bytes())
    assert 0 <= ReleaseInactivityModel.load(output / "selected-model.json").predict(sample)["release_inactivity_probability"] <= 1


def test_portable_source_checks_do_not_require_coordinator_drive_paths(tmp_path):
    body = b"retained source revision"
    sha = train.hashlib.sha256(body).hexdigest()
    archive = tmp_path / "source-evidence.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("sha256/" + sha, body)
    train.verify_source_manifest({"Z:/unavailable/coordinator/source.json": sha}, archive)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("sha256/" + sha, b"changed")
    with pytest.raises(ValueError, match="checksum differs"):
        train.verify_source_manifest({"Z:/unavailable/coordinator/source.json": sha}, archive)
