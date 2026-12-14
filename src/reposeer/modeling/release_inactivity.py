"""Explicit-target frozen predictor for the experimental release-inactivity model."""

import hashlib
import json
from pathlib import Path

import numpy as np

from reposeer.features.release_inactivity import FEATURE_NAMES, LOG_FEATURE_INDICES, SCHEMA_VERSION

TARGET = "no_new_pypi_version_12m"
FORMAT = "reposeer.release-inactivity.v1"


def raw_matrix(rows):
    return np.asarray([[np.nan if r[name] is None else r[name] for name in FEATURE_NAMES] for r in rows], dtype=float)


def log_transform(raw):
    matrix = np.asarray(raw, dtype=float).copy()
    if matrix.ndim != 2 or matrix.shape[1] != len(FEATURE_NAMES) or np.isinf(matrix).any():
        raise ValueError("invalid release-inactivity feature matrix")
    if np.any(matrix[:, LOG_FEATURE_INDICES] < 0):
        raise ValueError("nonnegative feature is negative")
    matrix[:, LOG_FEATURE_INDICES] = np.log1p(matrix[:, LOG_FEATURE_INDICES])
    return matrix


def sigmoid(values):
    x = np.asarray(values, dtype=float)
    return np.exp(-np.logaddexp(0, -x))


class ReleaseInactivityModel:
    """This predictor cannot be loaded as a confirmed-cessation Model A artifact."""

    def __init__(self, artifact, directory=None):
        if artifact.get("format") != FORMAT or artifact.get("target") != TARGET:
            raise ValueError("wrong prediction target or artifact format")
        if artifact.get("feature_schema") != SCHEMA_VERSION or artifact.get("features") != list(FEATURE_NAMES):
            raise ValueError("release-inactivity feature schema differs")
        self.artifact = artifact
        self.directory = Path(directory) if directory is not None else None
        self.booster = None

    @classmethod
    def load(cls, path):
        path = Path(path)
        return cls(json.loads(path.read_bytes()), path.parent)

    def transformed(self, raw):
        matrix = log_transform(raw)
        missing = np.isnan(matrix)
        p = self.artifact["preprocessing"]
        values = np.where(missing, np.asarray(p["impute"]), matrix)
        if p["missing_indicator_columns"]:
            values = np.column_stack((values, missing[:, p["missing_indicator_columns"]].astype(float)))
        return values

    def margin(self, raw):
        payload = self.artifact["estimator"]
        values = self.transformed(raw)
        kind = payload["kind"]
        if kind == "logistic":
            p = self.artifact["preprocessing"]
            scaled = (values - np.asarray(p["mean"])) / np.asarray(p["scale"])
            return scaled[:, payload["columns"]] @ np.asarray(payload["weights"]) + payload["intercept"]
        if kind == "constant":
            probability = np.clip(payload["probability"], 1e-9, 1 - 1e-9)
            return np.full(len(values), np.log(probability / (1 - probability)))
        if kind == "recency_rule":
            index = FEATURE_NAMES.index("days_since_latest_release")
            return np.where(np.expm1(values[:, index]) >= payload["threshold_days"], 20.0, -20.0)
        if kind != "xgboost" or self.directory is None:
            raise ValueError("unsupported release-inactivity estimator")
        if self.booster is None:
            import xgboost as xgb

            filename = payload["model_file"]
            if Path(filename).name != filename:
                raise ValueError("model filename must stay inside artifact directory")
            path = self.directory / filename
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != payload["model_sha256"]:
                    raise ValueError("XGBoost artifact checksum differs")
            self.booster = xgb.Booster()
            self.booster.load_model(path)
        import xgboost as xgb

        return self.booster.predict(xgb.DMatrix(values), output_margin=True)

    def predict_matrix(self, raw):
        calibration = self.artifact["calibration"]
        return sigmoid(calibration["slope"] * self.margin(raw) + calibration["intercept"])

    def predict_rows(self, rows):
        return self.predict_matrix(raw_matrix(rows))

    def predict(self, feature_row):
        probability = float(self.predict_rows([feature_row])[0])
        return {"target": TARGET, "release_inactivity_probability": probability,
            "prediction": int(probability >= self.artifact["threshold"]),
            "threshold": self.artifact["threshold"], "purpose": self.artifact["purpose"]}
