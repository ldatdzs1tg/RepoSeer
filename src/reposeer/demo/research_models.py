"""Score retained research artifacts with the feature definitions used to fit them."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from math import isfinite
from pathlib import Path

import numpy as np
import polars as pl

from reposeer.analysis.application_inputs import AnalysisSession
from reposeer.collectors.package.release_census import CurrentReleaseCensus
from reposeer.features.release_inactivity import FEATURE_NAMES, SCHEMA_VERSION, compute_features
from reposeer.modeling.release_inactivity import (
    TARGET as SILENCE,
)
from reposeer.modeling.release_inactivity import (
    ReleaseInactivityModel,
    log_transform,
    raw_matrix,
    sigmoid,
)

WEAK = "weak_maintenance_cessation_from_publishing"
KEY = ["package_id", "cutoff_at"]
CORE = FEATURE_NAMES[:6]
HOURS = "archive_observed_hours_12m"
ACTIVITY = (
    HOURS,
    "archive_observed_events_12m",
    "archive_observed_push_events_12m",
    "archive_observed_commit_shas_12m",
    "archive_observed_push_actors_12m",
    "archive_observed_issue_opened_12m",
    "archive_observed_issue_closed_12m",
    "archive_observed_pr_opened_12m",
    "archive_observed_pr_merged_12m",
)
WEAK_VARIANTS = {
    "model_a_release": ("Release history", CORE, "Weak-label release models"),
    "release_cadence": ("Release cadence", FEATURE_NAMES, "Weak-label release models"),
    "matched_release": ("Matched release baseline", CORE, "GitHub Model B experiments"),
    "matched_release_coverage": (
        "Matched release + coverage",
        (*CORE, HOURS),
        "GitHub Model B experiments",
    ),
    "model_b_github_prototype": (
        "Model B GitHub prototype",
        (*CORE, *ACTIVITY),
        "GitHub Model B experiments",
    ),
}
KEY_WITH_REPO = [*KEY, "repo_group_id"]


def checked_bytes(path: Path, checksum: str) -> bytes:
    body = path.read_bytes()
    if sha256(body).hexdigest() != checksum:
        raise ValueError("research artifact checksum differs")
    return body


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def read_table(root: Path, name: str, columns: list[str]) -> tuple[pl.DataFrame, str]:
    checksum = read_json(root / "summary.json")["artifact_sha256"][name]
    frame = pl.read_parquet(BytesIO(checked_bytes(root / name, checksum)), columns=columns)
    return frame, checksum


class WeakPublishingModel:
    """Predict directly from the full-refit JSON or native XGBoost artifact."""

    def __init__(self, path: Path, checksum: str, columns: tuple[str, ...], algorithm: str):
        self.path = path
        self.artifact = json.loads(checked_bytes(path, checksum))
        self.columns = columns
        self.algorithm = algorithm
        self.booster = None
        artifact = self.artifact
        if (
            (artifact.get("format"), artifact.get("target"))
            != ("reposeer.weak-publishing-model.v1", WEAK)
            or artifact.get("release_eligible") is not False
            or artifact.get("predictor_columns") != list(columns)
            or artifact.get("kind") != algorithm
        ):
            raise ValueError("unexpected weak publishing model")

    def predict(self, values: dict) -> float:
        x = np.asarray([[values[name] for name in self.columns]], dtype=float)
        artifact = self.artifact
        if self.algorithm == "logistic":
            standardized = (
                np.where(np.isnan(x), artifact["impute"], x) - artifact["mean"]
            ) / artifact["scale"]
            return float(sigmoid(standardized @ artifact["coefficient"] + artifact["intercept"])[0])
        if self.booster is None:
            import xgboost as xgb

            filename = artifact["model_file"]
            if Path(filename).name != filename:
                raise ValueError("invalid research booster filename")
            body = checked_bytes(self.path.parent / filename, artifact["model_sha256"])
            booster = xgb.Booster(params={"nthread": 2})
            booster.load_model(bytearray(body))
            self.booster = booster
        return float(self.booster.inplace_predict(x)[0])


def current_release_features(
    session: AnalysisSession, run_dir: Path | None
) -> tuple[dict | None, str | None]:
    """Use the checked census retained by the current analysis run."""
    core = session.bundle.core
    snapshot = core.snapshot
    if run_dir is None:
        return None, None
    path = run_dir / "metadata" / "release_census.json"
    if not path.is_file():
        return None, None
    census = CurrentReleaseCensus.model_validate_json(path.read_bytes())
    if (
        census.coverage.status != "complete"
        or census.coverage not in snapshot.coverage
        or census.coverage.records_observed != len(census.releases)
        or census.cutoff_at != snapshot.cutoff_at
        or census.observed_at > snapshot.cutoff_at
        or not any(
            source.source_id in core.core_coverage_sources.get("releases", [])
            and source.source == "pypi_json"
            and source.raw_record_ids == [census.raw_record_id]
            and source.content_sha256 == census.payload_sha256
            and source.available_at == census.observed_at
            for source in core.sources
        )
        or any(
            row.package_id != snapshot.package_id
            or row.uploaded_at > census.observed_at
            or row.provenance.raw_record_ids != [census.raw_record_id]
            or row.provenance.available_at != census.observed_at
            for row in census.releases
        )
    ):
        return None, None
    versions = [
        {"version": row.version, "available_at": row.uploaded_at} for row in census.releases
    ]
    try:
        return compute_features(versions, snapshot.cutoff_at), census.payload_sha256
    except ValueError:
        return None, None


@dataclass(frozen=True)
class ResearchModel:
    id: str
    name: str
    group: str
    target: str
    algorithm: str
    columns: tuple[str, ...]
    predict: Callable[[dict], float]
    checksum: str
    fit_rows: int
    needs_archive: bool = False
    calibration: str = "uncalibrated"


class ResearchModelSuite:
    """Load the demo's local artifacts. Requests can only select packages and cutoffs."""

    def __init__(self, root: Path):
        self.models = []
        self.auxiliary_fits = {}
        self.release_rows = self.activity_rows = self.auxiliary_rows = None
        self.release_checksum = self.activity_checksum = self.auxiliary_checksum = None

        directory = root / "release-inactivity-broad-v1-checked"
        if (directory / "summary.json").is_file():
            summary = read_json(directory / "summary.json")
            if (summary["target"], summary["feature_schema"]) != (SILENCE, SCHEMA_VERSION):
                raise ValueError("unexpected archived release feature schema")
            self.release_rows, self.release_checksum = read_table(
                directory,
                "features.parquet",
                [*KEY, *FEATURE_NAMES],
            )

        directory = root / "activity-signals-v1"
        if (directory / "summary.json").is_file():
            if (
                read_json(directory / "summary.json")["schema"]
                != "d09-archive-observed-activity-v1"
            ):
                raise ValueError("unexpected GitHub Archive feature schema")
            data, self.activity_checksum = read_table(
                directory,
                "mapped-activity.parquet",
                [*KEY, "activity_repo_group_id", "activity_mapping_available_at", *ACTIVITY],
            )
            self.activity_rows = data.rename({"activity_repo_group_id": "repo_group_id"}).filter(
                (pl.col("activity_mapping_available_at") <= pl.col("cutoff_at"))
                & (pl.col(HOURS) > 0)
                & pl.all_horizontal(pl.col(*ACTIVITY).is_not_null())
            )

        directory = root / "publishing-silence-policy-v1"
        if (directory / "summary.json").is_file():
            summary = read_json(directory / "summary.json")
            name = "broad/xgboost.json"
            checksum = summary["artifact_sha256"][name]
            artifact = json.loads(checked_bytes(directory / name, checksum))
            model = ReleaseInactivityModel(artifact, (directory / name).parent)
            if artifact["deployed"] is not False or artifact["estimator"]["kind"] != "xgboost":
                raise ValueError("unexpected publishing-silence model")
            self.models.append(
                ResearchModel(
                    "publishing-silence-xgboost",
                    "Broad publishing-silence",
                    "Publishing silence",
                    SILENCE,
                    "XGBoost",
                    FEATURE_NAMES,
                    lambda row, frozen=model: float(frozen.predict_rows([row])[0]),
                    checksum,
                    summary["validation"]["broad"]["training"]["rows"],
                    calibration=artifact["calibration"]["status"],
                )
            )

        directory = root / "weak-outcome-models-v1"
        if (directory / "summary.json").is_file():
            summary = read_json(directory / "summary.json")
            if summary["target"] != WEAK or summary["release_eligible"] is not False:
                raise ValueError("unexpected weak publishing experiment")
            for variant, (name, columns, group) in WEAK_VARIANTS.items():
                for algorithm, label in (
                    ("logistic", "Logistic regression"),
                    ("xgboost", "XGBoost"),
                ):
                    key = f"{variant}_{algorithm}"
                    item = summary["full_refit_artifacts"][key]
                    if item["manifest"] != f"{key}.json":
                        raise ValueError("unexpected weak publishing model filename")
                    model = WeakPublishingModel(
                        directory / item["manifest"], item["sha256"], columns, algorithm
                    )
                    self.models.append(
                        ResearchModel(
                            key,
                            name,
                            group,
                            WEAK,
                            label,
                            columns,
                            model.predict,
                            item["sha256"],
                            item["fit_rows"],
                            needs_archive=variant.startswith(("matched_", "model_b_")),
                        )
                    )

        directory = root / "model-a-auxiliary-v25"
        if (directory / "summary.json").is_file():
            summary = read_json(directory / "summary.json")
            if (
                summary["schema"] != "model-a-auxiliary-release-proxy-temporal-v1"
                or summary["target_proxy"] != SILENCE
                or summary["retrospective_only"] is not True
            ):
                raise ValueError("unexpected auxiliary experiment")
            self.auxiliary_checksum = summary["artifact_sha256"]["proxy-fits.json"]
            self.auxiliary_fits = json.loads(
                checked_bytes(directory / "proxy-fits.json", self.auxiliary_checksum)
            )
            self.auxiliary_rows, _ = read_table(
                directory,
                "model-a-auxiliary-features.parquet",
                [*KEY_WITH_REPO, "release_inactivity_proxy_score"],
            )

    @staticmethod
    def lookup(frame, keys):
        if frame is None or None in keys.values():
            return None
        rows = frame.filter(
            pl.all_horizontal(pl.col(name) == value for name, value in keys.items())
        )
        return rows.row(0, named=True) if rows.height == 1 else None

    def auxiliary(self, values, keys):
        row = {
            "id": "auxiliary-release-proxy",
            "name": "Model A auxiliary release proxy",
            "group": "Publishing silence",
            "target": SILENCE,
            "algorithm": "Logistic regression",
            "model_sha256": self.auxiliary_checksum,
            "calibration": "uncalibrated",
        }
        fit = self.auxiliary_fits.get(keys["cutoff_at"])
        if not values:
            return {**row, "status": "unavailable", "reason": "release_history_unavailable"}
        matched = self.lookup(self.auxiliary_rows, keys)
        if (
            not fit
            or fit.get("status") != "fitted"
            or fit["max_horizon_end_at"] >= keys["cutoff_at"]
            or not matched
            or matched["release_inactivity_proxy_score"] is None
        ):
            return {**row, "status": "unavailable", "reason": "auxiliary_cutoff_unavailable"}
        raw = log_transform(raw_matrix([values]))
        missing = np.isnan(raw)
        matrix = np.where(missing, fit["impute"], raw)
        indicators = fit["missing_indicator_columns"]
        if indicators:
            matrix = np.column_stack((matrix, missing[:, indicators].astype(float)))
        score = float(
            sigmoid(((matrix - fit["mean"]) / fit["scale"]) @ fit["weights"] + fit["intercept"])[0]
        )
        if not isfinite(score) or not 0 <= score <= 1:
            raise ValueError("invalid auxiliary score")
        return {
            **row,
            "status": "scored",
            "score": score,
            "fit_rows": fit["rows"],
            "training_horizons_through_at": fit["max_horizon_end_at"],
        }

    def score(self, session: AnalysisSession, run_dir: Path | None = None) -> dict | None:
        report = session.report
        if (
            (not self.models and not self.auxiliary_fits)
            or report.result_status in {"already_abandoned", "scheduled_cessation"}
            or report.package_id == "pypi:synthetic-demo"
            or session.bundle is None
        ):
            return None
        snapshot = session.bundle.core.snapshot
        if (snapshot.package_id, snapshot.cutoff_at) != (report.package_id, report.cutoff_at):
            return None
        keys = {"package_id": snapshot.package_id, "cutoff_at": snapshot.cutoff_at}
        repository_keys = {**keys, "repo_group_id": snapshot.repo_group_id}
        releases = self.lookup(self.release_rows, keys)
        release_source = "archived_release_features" if releases is not None else None
        release_checksum = self.release_checksum if releases is not None else None
        if releases is None:
            releases, release_checksum = current_release_features(session, run_dir)
            if releases is not None:
                release_source = "current_pypi_inventory"
        activity = self.lookup(self.activity_rows, repository_keys)
        rows = []
        for model in self.models:
            row = {
                "id": model.id,
                "name": model.name,
                "group": model.group,
                "target": model.target,
                "algorithm": model.algorithm,
                "model_sha256": model.checksum,
                "fit_rows": model.fit_rows,
                "calibration": model.calibration,
            }
            if not releases:
                reason = "release_history_unavailable"
            elif model.target == WEAK and (
                (releases["active_release_months_12m"] or 0) < 2
                or (releases["release_count_6m"] or 0) < 1
            ):
                reason = "weak_training_cohort_ineligible"
            elif model.needs_archive and not activity:
                reason = "github_archive_coverage_unavailable"
            else:
                try:
                    values = releases | (activity or {})
                    score = model.predict(values)
                    if not isfinite(score) or not 0 <= score <= 1:
                        raise ValueError("invalid research score")
                    rows.append({**row, "status": "scored", "score": score})
                    continue
                except ImportError:
                    reason = "runtime_dependency_unavailable"
                except (OSError, ValueError, KeyError, TypeError):
                    reason = "model_score_unavailable"
            rows.append({**row, "status": "unavailable", "reason": reason})
        if self.auxiliary_fits:
            try:
                rows.append(self.auxiliary(releases, repository_keys))
            except (ValueError, KeyError, TypeError):
                rows.append(
                    {
                        "id": "auxiliary-release-proxy",
                        "name": "Model A auxiliary release proxy",
                        "group": "Publishing silence",
                        "target": SILENCE,
                        "algorithm": "Logistic regression",
                        "status": "unavailable",
                        "reason": "model_score_unavailable",
                    }
                )
        return {
            "analysis_run_id": report.analysis_run_id,
            **keys,
            "horizon_end_at": report.horizon_end_at,
            "release_eligible": False,
            "release_input": release_source,
            "release_source_sha256": release_checksum,
            "archive_source_sha256": self.activity_checksum if activity else None,
            "archive_observed_hours_12m": activity[HOURS] if activity else None,
            "models": rows,
        }
