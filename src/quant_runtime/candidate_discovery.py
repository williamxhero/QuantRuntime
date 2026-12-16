"""Closed declarative Factor and Model discovery owned by Quant Runtime."""

from __future__ import annotations

import base64
import io
import math
import platform
import re
import sys
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import joblib
import pandas as pd
import qlib
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_squared_error, r2_score
from strategy_workspace import WorkspaceClient

from quant_runtime.adapters.data.markethub.catalog import (
    BEIJING_EXCHANGES,
    EXCHANGE_TO_PREFIX,
    HONG_KONG_EXCHANGES,
    declared_stock_region,
    excluded_stock_label,
    is_beijing_code,
    stock_prefix,
)
from quant_runtime.artifacts import canonical_json, sha256_bytes, sha256_value

CANDIDATE_DISCOVERY_LOCK_SHA256 = "7708d1ecc05e2a4bc6d4835b31b8eb518e81117f9bda5124dbc807ed1c49f77d"
REQUEST_SCHEMA = "quant-runtime.candidate-discovery-request.v1"
RESULT_SCHEMA = "quant-runtime.candidate-discovery-result.v1"
INPUT_CHECK_SCHEMA = "quant-runtime.candidate-discovery-input-check.v1"
RECORD_TYPE = "quant-runtime.candidate-discovery.v1"
MAX_EXPRESSION_DEPTH = 16
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_STOCK_SYMBOL = re.compile(
    r"(?:(?P<prefix>[A-Z\u4e00-\u9fff]+)[\s.:_/@-]*)?(?P<code>[0-9]{1,6})(?:\.0+)?"
    r"(?:[\s.:_/@-]*(?P<suffix>[A-Z\u4e00-\u9fff]+))?"
)
_STOCK_AFFIX = re.compile(
    r"^([A-Z\u4e00-\u9fff]+)(?=[0-9\s.:_/@-])|(?<=[0-9\s.:_/@-])([A-Z\u4e00-\u9fff]+)$"
)
_STOCK_CODE_TOKEN = re.compile(r"(?<![0-9])[0-9]{6}(?![0-9])")
_CSI_INDEX_CODE = re.compile(r"(?:000|399|93[0-9])[0-9]{3}|H[0-9]{5}")
_BEIJING_920_DISPLAY = re.compile(r"920[0-9]{3}(?:\.CN|\s+CH\s+EQUITY)")
_SCIENTIFIC_SYMBOL = re.compile(r"\+?[0-9]{1,16}(?:\.[0-9]{1,17})?E[+-]?[0-9]{1,2}")
_STOCK_VENUES = {
    **EXCHANGE_TO_PREFIX,
    **dict.fromkeys(
        BEIJING_EXCHANGES | {"BEIJING", "XBEI", "XBSE", "北交所", "北京证券交易所"}, "BJ"
    ),
    "上交所": "SH",
    "上海证券交易所": "SH",
    "深交所": "SZ",
    "深圳证券交易所": "SZ",
    "SS": "SH",
}
_MAINLAND_SYMBOL_MARKERS = {"CH", "CN"}
_OTHER_EQUITY_VENUES = HONG_KONG_EXCHANGES | {
    "HKG",
    "港股通",
    "香港",
    "香港交易所",
    "香港聯交所",
    "香港联交所",
    "美股",
    "US",
    "NASDAQ",
    "NYSE",
    "XNAS",
    "XNYS",
    "JP",
    "T",
    "XTKS",
    "B股",
    "H股",
    "沪市B股",
    "深市B股",
}
_INSTRUMENT_COLUMNS = {
    "code",
    "instrument",
    "instrument_code",
    "instrument_id",
    "security_code",
    "security_id",
    "stock_code",
    "stock_id",
    "symbol",
    "ticker",
    "ts_code",
    "wind_code",
    "证券代码",
    "股票代码",
}
_LIST_DATE_COLUMNS = {"list_date", "listed_date", "listing_date", "上市日期"}
_DELIST_DATE_COLUMNS = {"delist_date", "delisted_date", "delisting_date", "摘牌日期", "退市日期"}
_DASHED_DATE = re.compile(r"([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})(?=$|[Tt ])")
_COMPACT_DECIMAL_DATE = re.compile(r"([0-9]{8})\.0+")
_EXCHANGE_COLUMNS = {
    "exchange",
    "venue",
    "exchange_code",
    "exchange_id",
    "market_code",
    "market_id",
    "venue_id",
    "交易所",
}
_VENUE_COLUMNS = _EXCHANGE_COLUMNS | {
    "market",
    "stock_market",
    "trade_market",
    "市场",
}
_VENUE_SEPARATOR = re.compile(r"[\s,;/|+，；、]+")
_SHARE_CLASS_COLUMNS = {"share_class", "股份类别"}
_LISTING_BOARD_COLUMNS = {
    "board",
    "list_board",
    "listing_board",
    "market_board",
    "上市板块",
    "板块",
}
_INSTRUMENT_TYPE_COLUMNS = (
    _SHARE_CLASS_COLUMNS
    | _LISTING_BOARD_COLUMNS
    | {
        "asset_class",
        "asset_type",
        "instrument_type",
        "security_type",
        "证券类型",
    }
)
_TYPE_SEPARATOR = re.compile(r"[\s-]+")
_STOCK_TYPES = {
    "a_share",
    "a_stock",
    "cn_equity",
    "cn_stock",
    "equity",
    "stock",
    "a股",
    "沪深a股",
    "股票",
}
_OUTSIDE_STOCK_TYPES = {
    "b_share",
    "b_shares",
    "b_stock",
    "b股",
    "沪市b股",
    "深市b股",
    "hk_equity",
    "hk_stock",
    "h_share",
    "h_shares",
    "h_stock",
    "h股",
    "港股",
    "cdr",
    "depositary_receipt",
    "存托凭证",
    "preferred_stock",
    "优先股",
    "excluded_stock",
}
_INDEX_TYPES = {"cn_index", "equity_index", "index", "stock_index"}
_FUND_TYPES = {"etf", "fund", "lof"}
_DEBT_TYPES = {"bond", "convertible_bond"}
_NON_STOCK_TYPES = (
    _INDEX_TYPES | _FUND_TYPES | _DEBT_TYPES | {"cn_futures", "future", "futures", "option"}
)


class CandidateDiscoveryError(ValueError):
    """The strict discovery request or an owner fact violated its contract."""


class CandidateDiscoveryBeijingExcluded(CandidateDiscoveryError):
    def __init__(self) -> None:
        super().__init__("Beijing securities are outside the SH/SZ universe")


def check_candidate_discovery_input(value: Mapping[str, Any], content: bytes) -> dict[str, Any]:
    """Check caller-supplied CSV bytes against the pinned request, without Workspace access."""
    request = _request(value)
    data = _object(request, "data")
    task = _object(request, "task")
    frame = _read_frozen_frame(content, data, _object(request, "limits"))
    _check_calculation_inputs(frame, data, task)
    return {
        "schema": INPUT_CHECK_SCHEMA,
        "status": "accepted",
        "request_id": sha256_value(request),
        "input_artifact_sha256": data["artifact"]["sha256"],
    }


class CandidateDiscoveryService:
    def __init__(self, workspace: WorkspaceClient) -> None:
        self._workspace = workspace

    def execute(self, value: Mapping[str, Any]) -> dict[str, Any]:
        request = _request(value)
        request_id = sha256_value(request)
        task = _object(request, "task")
        candidate = _object(task, "candidate_revision")
        self._require_candidate(candidate)
        data = _object(request, "data")
        frame = self._read_frame(data, _object(request, "limits"))
        timestamps = _check_calculation_inputs(frame, data, task)
        if timestamps is not None:
            self._verify_bound_artifact(_object(task, "source_artifact"))
            return self._execute_model(request, request_id, task, candidate, frame, timestamps)
        values = _factor_values(frame, task)
        output = frame[
            [request["data"]["timestamp_column"], request["data"]["instrument_column"]]
        ].copy()
        output["value"] = values
        csv_bytes = output.to_csv(index=False, lineterminator="\n", float_format="%.12g").encode(
            "utf-8"
        )
        if len(csv_bytes) > request["limits"]["max_output_bytes"]:
            raise CandidateDiscoveryError("candidate discovery output exceeds the byte limit")
        finite = values.dropna()
        metrics: dict[str, int | float | None] = {
            "row_count": int(len(values)),
            "non_null_count": int(len(finite)),
            "mean": float(finite.mean()) if len(finite) else None,
        }
        label = request["data"]["label_column"]
        metrics["mean_rank_ic"] = (
            _mean_rank_ic(
                frame,
                values,
                str(request["data"]["timestamp_column"]),
                str(label),
            )
            if label
            else None
        )
        for metric in metrics.values():
            if isinstance(metric, float) and not math.isfinite(metric):
                raise CandidateDiscoveryError("candidate discovery produced a non-finite metric")
        observed_environment = {
            "backend_id": "qlib",
            "adapter_version": "candidate-discovery.v1",
            "engine_version": qlib.__version__,
            "dependency_lock_sha256": CANDIDATE_DISCOVERY_LOCK_SHA256,
        }
        manifest = {
            "schema": "quant-runtime.candidate-discovery-artifact-manifest.v1",
            "request_id": request_id,
            "task_kind": "factor",
            "candidate_revision": candidate,
            "input_artifact_sha256": request["data"]["artifact"]["sha256"],
            "output_sha256": sha256_bytes(csv_bytes),
            "metrics": metrics,
            "environment": observed_environment,
        }
        manifest_bytes = canonical_json(manifest) + b"\n"
        payload = {
            "schema": RECORD_TYPE,
            "status": "completed",
            "evidence_level": "discovery-only",
            "request_id": request_id,
            "task_kind": "factor",
            "candidate_revision": candidate,
            "data": request["data"],
            "environment": observed_environment,
            "metrics": metrics,
            "artifact_digests": [sha256_bytes(csv_bytes), sha256_bytes(manifest_bytes)],
        }
        record_id = sha256_value(payload)
        publication = {
            "record_id": record_id,
            "record_type": RECORD_TYPE,
            "payload": payload,
            "lineage": [
                {
                    "source_kind": candidate["record_type"],
                    "source_id": candidate["record_id"],
                    "relation": "evaluates-candidate",
                }
            ],
        }
        artifacts = (
            {
                "source": csv_bytes,
                "media_type": "text/csv",
                "record_schema": "quant-runtime.factor-values.v1",
                "logical_role": "candidate-discovery-output",
                "name": "factor-values.csv",
            },
            {
                "source": manifest_bytes,
                "media_type": "application/json",
                "record_schema": manifest["schema"],
                "logical_role": "candidate-discovery-manifest",
                "name": "discovery-manifest.json",
            },
        )
        try:
            current = self._workspace.get_record(record_id)
        except Exception as exc:
            if getattr(exc, "code", None) != "record_not_found" and not isinstance(exc, KeyError):
                raise
            current = self._workspace.publish_record(publication, artifacts=artifacts)
        if (
            current.get("record_id") != record_id
            or current.get("record_type") != RECORD_TYPE
            or current.get("payload") != payload
            or current.get("lineage") != publication["lineage"]
        ):
            raise CandidateDiscoveryError("candidate discovery publication identity conflict")
        published_artifacts = current.get("artifacts")
        if not isinstance(published_artifacts, list) or len(published_artifacts) != 2:
            raise CandidateDiscoveryError("candidate discovery artifacts are incomplete")
        expected = sorted(payload["artifact_digests"])
        observed = sorted(str(item.get("sha256", "")) for item in published_artifacts)
        if observed != expected:
            raise CandidateDiscoveryError("candidate discovery artifact identity mismatch")
        for artifact in published_artifacts:
            verification = self._workspace.verify_artifact(str(artifact["uri"]))
            if verification.get("sha256") != artifact["sha256"]:
                raise CandidateDiscoveryError("candidate discovery artifact verification failed")
        if self._workspace.get_record(record_id) != current:
            raise CandidateDiscoveryError("candidate discovery canonical readback mismatch")
        return {
            "schema": RESULT_SCHEMA,
            "status": "completed",
            "evidence_level": "discovery-only",
            "request_id": request_id,
            "task_kind": "factor",
            "backend_id": "qlib",
            "adapter_version": "candidate-discovery.v1",
            "engine_version": qlib.__version__,
            "metrics": metrics,
            "result": {"record_id": record_id, "record_type": RECORD_TYPE},
            "artifacts": published_artifacts,
        }

    def _execute_model(
        self,
        request: dict[str, Any],
        request_id: str,
        task: dict[str, Any],
        candidate: dict[str, Any],
        frame: pd.DataFrame,
        timestamps: pd.Series,
    ) -> dict[str, Any]:
        features: dict[str, pd.Series] = {}
        factor_refs: list[dict[str, Any]] = []
        for feature in task["features"]:
            factor = dict(feature["factor_revision"])
            self._require_candidate(factor)
            factor_refs.append(factor)
            features[str(feature["feature_name"])] = _factor_values(frame, feature["calculation"])
        design = pd.DataFrame(features)
        label_field = str(task["label"]["field"])
        design["__label__"] = pd.to_numeric(frame[label_field], errors="coerce")
        windows = task["windows"]
        masks = {
            name: (timestamps >= pd.Timestamp(window["start"], tz="UTC"))
            & (timestamps <= pd.Timestamp(window["end"], tz="UTC"))
            for name, window in windows.items()
        }
        complete = design.dropna()
        train_index = complete.index.intersection(design.index[masks["train"]])
        validation_index = complete.index.intersection(design.index[masks["validation"]])
        test_index = complete.index.intersection(design.index[masks["test"]])
        if len(train_index) < 2 or not len(validation_index) or not len(test_index):
            raise CandidateDiscoveryError("Model windows contain insufficient complete samples")
        feature_names = tuple(features)
        hyperparameters = task["estimator"]["hyperparameters"]
        estimator = Ridge(
            alpha=float(hyperparameters["alpha"]),
            fit_intercept=bool(hyperparameters["fit_intercept"]),
            solver="svd",
        )
        estimator.fit(design.loc[train_index, feature_names], design.loc[train_index, "__label__"])
        validation_predictions = estimator.predict(design.loc[validation_index, feature_names])
        test_predictions = estimator.predict(design.loc[test_index, feature_names])
        metrics = {
            "train_rows": int(len(train_index)),
            "validation_rows": int(len(validation_index)),
            "test_rows": int(len(test_index)),
            "validation_mse": float(
                mean_squared_error(
                    design.loc[validation_index, "__label__"], validation_predictions
                )
            ),
            "test_mse": float(
                mean_squared_error(design.loc[test_index, "__label__"], test_predictions)
            ),
            "test_r2": float(r2_score(design.loc[test_index, "__label__"], test_predictions)),
        }
        if any(isinstance(value, float) and not math.isfinite(value) for value in metrics.values()):
            raise CandidateDiscoveryError("Model discovery produced a non-finite metric")
        observed_environment = {
            "backend_id": "qlib",
            "adapter_version": "candidate-discovery.v1",
            "engine_version": qlib.__version__,
            "python_version": platform.python_version(),
            "platform": _runtime_platform(),
            "dependency_lock_sha256": CANDIDATE_DISCOVERY_LOCK_SHA256,
        }
        model_payload = {
            "schema": "quant-runtime.ridge-model.v1",
            "factor_revisions": factor_refs,
            "feature_names": list(feature_names),
            "data": request["data"],
            "label": task["label"],
            "windows": task["windows"],
            "fit_timestamp": task["fit_timestamp"],
            "estimator": task["estimator"],
            "seeds": task["seeds"],
            "training_environment": task["training_environment"],
            "runtime_environment": observed_environment,
            "coef": [float(value) for value in estimator.coef_],
            "intercept": float(estimator.intercept_),
        }
        model_buffer = io.BytesIO()
        joblib.dump(model_payload, model_buffer, compress=0, protocol=5)
        model_bytes = model_buffer.getvalue()
        prediction_rows = pd.DataFrame(
            {
                "row": [*validation_index, *test_index],
                "split": ["validation"] * len(validation_index) + ["test"] * len(test_index),
                "prediction": [*validation_predictions, *test_predictions],
            }
        )
        prediction_bytes = prediction_rows.to_csv(
            index=False, lineterminator="\n", float_format="%.12g"
        ).encode("utf-8")
        manifest = {
            "schema": "quant-runtime.candidate-discovery-artifact-manifest.v1",
            "request_id": request_id,
            "task_kind": "model",
            "candidate_revision": candidate,
            "factor_revisions": factor_refs,
            "input_artifact_sha256": request["data"]["artifact"]["sha256"],
            "model_sha256": sha256_bytes(model_bytes),
            "prediction_sha256": sha256_bytes(prediction_bytes),
            "metrics": metrics,
            "environment": observed_environment,
        }
        manifest_bytes = canonical_json(manifest) + b"\n"
        artifact_specs = (
            {
                "source": model_bytes,
                "media_type": "application/octet-stream",
                "record_schema": "quant-runtime.ridge-model.v1",
                "logical_role": "trained-model",
                "name": "model.joblib",
            },
            {
                "source": prediction_bytes,
                "media_type": "text/csv",
                "record_schema": "quant-runtime.model-predictions.v1",
                "logical_role": "candidate-discovery-output",
                "name": "predictions.csv",
            },
            {
                "source": manifest_bytes,
                "media_type": "application/json",
                "record_schema": manifest["schema"],
                "logical_role": "candidate-discovery-manifest",
                "name": "discovery-manifest.json",
            },
        )
        if (
            sum(len(item["source"]) for item in artifact_specs)
            > request["limits"]["max_output_bytes"]
        ):
            raise CandidateDiscoveryError("candidate discovery output exceeds the byte limit")
        payload = {
            "schema": RECORD_TYPE,
            "status": "completed",
            "evidence_level": "discovery-only",
            "request_id": request_id,
            "task_kind": "model",
            "candidate_revision": candidate,
            "factor_revisions": factor_refs,
            "data": request["data"],
            "label": task["label"],
            "windows": task["windows"],
            "fit_timestamp": task["fit_timestamp"],
            "estimator": task["estimator"],
            "seeds": task["seeds"],
            "training_environment": task["training_environment"],
            "environment": observed_environment,
            "metrics": metrics,
            "artifact_digests": sorted(sha256_bytes(item["source"]) for item in artifact_specs),
        }
        record_id = sha256_value(payload)
        lineage = [
            {
                "source_kind": item["record_type"],
                "source_id": item["record_id"],
                "relation": "evaluates-candidate" if item is candidate else "uses-factor-revision",
            }
            for item in [candidate, *factor_refs]
        ]
        publication = {
            "record_id": record_id,
            "record_type": RECORD_TYPE,
            "payload": payload,
            "lineage": lineage,
        }
        try:
            current = self._workspace.get_record(record_id)
        except Exception as exc:
            if getattr(exc, "code", None) != "record_not_found" and not isinstance(exc, KeyError):
                raise
            current = self._workspace.publish_record(publication, artifacts=artifact_specs)
        if (
            current.get("record_id") != record_id
            or current.get("record_type") != RECORD_TYPE
            or current.get("payload") != payload
            or current.get("lineage") != lineage
        ):
            raise CandidateDiscoveryError("candidate discovery publication identity conflict")
        published_artifacts = current.get("artifacts")
        if not isinstance(published_artifacts, list) or len(published_artifacts) != 3:
            raise CandidateDiscoveryError("candidate discovery artifacts are incomplete")
        if (
            sorted(str(item.get("sha256", "")) for item in published_artifacts)
            != payload["artifact_digests"]
        ):
            raise CandidateDiscoveryError("candidate discovery artifact identity mismatch")
        for artifact in published_artifacts:
            if (
                self._workspace.verify_artifact(str(artifact["uri"])).get("sha256")
                != artifact["sha256"]
            ):
                raise CandidateDiscoveryError("candidate discovery artifact verification failed")
        if self._workspace.get_record(record_id) != current:
            raise CandidateDiscoveryError("candidate discovery canonical readback mismatch")
        return {
            "schema": RESULT_SCHEMA,
            "status": "completed",
            "evidence_level": "discovery-only",
            "request_id": request_id,
            "task_kind": "model",
            "backend_id": "qlib",
            "adapter_version": "candidate-discovery.v1",
            "engine_version": qlib.__version__,
            "metrics": metrics,
            "result": {"record_id": record_id, "record_type": RECORD_TYPE},
            "artifacts": published_artifacts,
        }

    def _require_candidate(self, candidate: Mapping[str, Any]) -> None:
        current = self._workspace.get_record(str(candidate["record_id"]))
        if (
            current.get("record_id") != candidate["record_id"]
            or current.get("record_type") != candidate["record_type"]
        ):
            raise CandidateDiscoveryError("candidate owner reference mismatch")

    def _verify_bound_artifact(self, artifact: Mapping[str, Any]) -> None:
        verification = self._workspace.verify_artifact(str(artifact["uri"]))
        if verification.get("sha256") != artifact["sha256"]:
            raise CandidateDiscoveryError("Model source artifact verification failed")

    def _read_frame(self, data: Mapping[str, Any], limits: Mapping[str, Any]) -> pd.DataFrame:
        artifact = _object(data, "artifact")
        verification = self._workspace.verify_artifact(str(artifact["uri"]))
        if (
            verification.get("verified") is not True
            or verification.get("sha256") != artifact["sha256"]
        ):
            raise CandidateDiscoveryError("frozen data artifact verification failed")
        readback = self._workspace.read_artifact(str(artifact["uri"]))
        if (
            not isinstance(readback.get("artifact"), Mapping)
            or readback["artifact"].get("sha256") != artifact["sha256"]
        ):
            raise CandidateDiscoveryError("frozen data artifact readback mismatch")
        try:
            content = base64.b64decode(str(readback["content"]), validate=True)
        except Exception as exc:
            raise CandidateDiscoveryError("frozen market frame is invalid") from exc
        return _read_frozen_frame(content, data, limits)


def _read_frozen_frame(
    content: bytes, data: Mapping[str, Any], limits: Mapping[str, Any]
) -> pd.DataFrame:
    artifact = _object(data, "artifact")
    if len(content) != artifact["bytes"] or sha256_bytes(content) != artifact["sha256"]:
        raise CandidateDiscoveryError("frozen market frame differs from the pinned artifact")
    calendar = data["calendar"]
    calendar_markers = _venue_markers((calendar,))
    if "BJ" in _stock_venue_codes(calendar_markers):
        raise CandidateDiscoveryBeijingExcluded
    outside_calendar = (
        excluded_stock_label(calendar)
        or bool(calendar_markers & _OTHER_EQUITY_VENUES)
        or any(excluded_stock_label(marker) for marker in calendar_markers)
    )
    try:
        frame = pd.read_csv(io.BytesIO(content))
    except (ValueError, UnicodeError) as exc:
        raise CandidateDiscoveryError("frozen market frame is invalid") from exc
    if len(frame) > limits["max_rows"]:
        raise CandidateDiscoveryError("frozen market frame exceeds the row limit")
    instrument = str(data["instrument_column"])
    timestamp = str(data["timestamp_column"])
    required = {timestamp, instrument}
    if isinstance(data["label_column"], str):
        required.add(data["label_column"])
    if not required.issubset(frame.columns):
        raise CandidateDiscoveryError("frozen market frame lacks required columns")
    # pandas appends .1 and subsequent suffixes to duplicate CSV column names.
    scope_headers = {
        name: _TYPE_SEPARATOR.sub(
            "_",
            re.sub(r"(?:\.[0-9]+)+$", "", unicodedata.normalize("NFKC", name).strip().casefold()),
        )
        for name in frame.columns
    }
    primary_header = scope_headers.pop(instrument)
    scope_headers.pop(timestamp, None)
    alias_columns = [
        name
        for name, key in scope_headers.items()
        if key in _INSTRUMENT_COLUMNS or key == primary_header
    ]
    for name in alias_columns:
        del scope_headers[name]
    venue_columns = [name for name, key in scope_headers.items() if key in _VENUE_COLUMNS]
    type_columns = [name for name, key in scope_headers.items() if key in _INSTRUMENT_TYPE_COLUMNS]
    listed_columns = [name for name, key in scope_headers.items() if key in _LIST_DATE_COLUMNS]
    delisted_columns = [name for name, key in scope_headers.items() if key in _DELIST_DATE_COLUMNS]
    has_listing_bounds = bool(listed_columns or delisted_columns)
    columns = [instrument, *alias_columns, *venue_columns, *type_columns]
    if has_listing_bounds:
        columns.extend([*listed_columns, *delisted_columns, timestamp])
    first_venue = 1 + len(alias_columns)
    first_type = first_venue + len(venue_columns)
    first_listed = first_type + len(type_columns)
    first_delisted = first_listed + len(listed_columns)
    exchange_positions = [
        position
        for position, column in enumerate(venue_columns, start=first_venue)
        if scope_headers[column] in _EXCHANGE_COLUMNS
    ]
    listings: dict[tuple[str, str], _FrozenListingEvidence] = {}
    # Read the original symbols as strings; v1 computation and output still use the original frame.
    try:
        with pd.read_csv(
            io.BytesIO(content),
            dtype=dict.fromkeys(columns, str),
            keep_default_na=False,
            chunksize=65_536,
        ) as chunks:
            for chunk in chunks:
                for row in chunk[columns].drop_duplicates().itertuples(index=False, name=None):
                    types = {
                        _frozen_instrument_type(value, scope_headers[column])
                        for column, value in zip(
                            type_columns, row[first_type:first_listed], strict=True
                        )
                    }
                    exchanges = tuple(row[position] for position in exchange_positions)
                    stock = _validate_instrument_columns(
                        row[:first_venue],
                        row[first_venue:first_type],
                        types,
                        exchanges=exchanges,
                        outside_calendar=outside_calendar,
                    )
                    if stock is not None:
                        for value in row[first_venue:first_listed]:
                            if declared_stock_region(value) not in (None, "SHSZ", stock[0]):
                                raise CandidateDiscoveryError(
                                    "stock disagrees with declared region"
                                )
                    if stock is not None and has_listing_bounds:
                        evidence = listings.get(stock)
                        if evidence is None:
                            evidence = listings[stock] = _FrozenListingEvidence()
                        evidence.observe(
                            row[-1], row[first_listed:first_delisted], row[first_delisted:-1]
                        )
    except CandidateDiscoveryError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise CandidateDiscoveryError("frozen market frame is invalid") from exc
    for evidence in listings.values():
        evidence.validate()
    return frame


def _validate_instrument_columns(
    symbols: tuple[str, ...],
    declared_venues: tuple[str, ...],
    instrument_types: set[str],
    *,
    exchanges: tuple[str, ...],
    outside_calendar: bool,
) -> tuple[str, str] | None:
    primary = _validate_stock_scope(
        symbols[0],
        declared_venues,
        instrument_types,
        exchanges=exchanges,
        outside_calendar=outside_calendar,
    )
    for symbol in symbols[1:]:
        if not symbol.strip():
            continue
        # A bare code matching the main identifier can use its explicit namespace.
        if (
            primary is not None
            and primary[2] == unicodedata.normalize("NFKC", symbol).strip().upper()
        ):
            continue
        alias = _validate_stock_scope(
            symbol,
            declared_venues,
            instrument_types,
            exchanges=exchanges,
            outside_calendar=outside_calendar,
        )
        if primary != alias:
            raise CandidateDiscoveryError("stock instrument identifiers disagree")
    return (primary[1], primary[2]) if primary is not None and primary[0] == "stock" else None


@dataclass
class _FrozenListingEvidence:
    listed: date | None = None
    delisted: date | None = None
    first_day: date | None = None
    last_day: date | None = None
    invalid_timestamp: str | None = None

    def observe(
        self, timestamp: str, listed_values: tuple[str, ...], delisted_values: tuple[str, ...]
    ) -> None:
        self.listed = _frozen_listing_boundary(listed_values, field="list_date", known=self.listed)
        self.delisted = _frozen_listing_boundary(
            delisted_values, field="delist_date", known=self.delisted
        )
        try:
            day = _frozen_market_day(timestamp, field="timestamp")
        except CandidateDiscoveryError as exc:
            # A later row can supply a bound. Unbounded securities keep the original behavior.
            if self.invalid_timestamp is None:
                self.invalid_timestamp = str(exc)
            return
        self.first_day = day if self.first_day is None else min(self.first_day, day)
        self.last_day = day if self.last_day is None else max(self.last_day, day)

    def validate(self) -> None:
        if self.listed is None and self.delisted is None:
            return
        if self.invalid_timestamp is not None:
            raise CandidateDiscoveryError(self.invalid_timestamp)
        if self.listed is not None and self.first_day is not None and self.first_day < self.listed:
            raise CandidateDiscoveryError(
                f"stock observation {self.first_day} is before its listing date"
            )
        if (
            self.delisted is not None
            and self.last_day is not None
            and self.last_day >= self.delisted
        ):
            raise CandidateDiscoveryError(
                f"stock observation {self.last_day} is on or after its delisting date"
            )


def _frozen_listing_boundary(
    values: tuple[str, ...], *, field: str, known: date | None
) -> date | None:
    dates = {_frozen_market_day(value, field=field) for value in values if value.strip()}
    if known is not None:
        dates.add(known)
    if len(dates) > 1:
        raise CandidateDiscoveryError(f"stock instrument has conflicting {field} values")
    return next(iter(dates), None)


def _frozen_market_day(value: str, *, field: str) -> date:
    normalized = unicodedata.normalize("NFKC", value).strip()
    if match := _COMPACT_DECIMAL_DATE.fullmatch(normalized):
        normalized = match[1]
    elif match := _DASHED_DATE.match(normalized):
        normalized = (
            f"{match[1]}-{int(match[2]):02d}-{int(match[3]):02d}{normalized[match.end() :]}"
        )
    try:
        parsed = datetime.fromisoformat(normalized)
        return (parsed if parsed.tzinfo is None else parsed.astimezone(_SHANGHAI)).date()
    except (ValueError, OverflowError) as exc:
        raise CandidateDiscoveryError(f"stock instrument has invalid {field} {value!r}") from exc


def _frozen_instrument_type(value: str, header: str) -> str:
    if excluded_stock_label(value):
        return "excluded_stock"
    if header in _LISTING_BOARD_COLUMNS:
        return ""
    kind = _TYPE_SEPARATOR.sub("_", unicodedata.normalize("NFKC", value).strip().casefold())
    if header in _SHARE_CLASS_COLUMNS and kind in {"a", "b", "h"}:
        return f"{kind}_share"
    # A broad asset class can accompany a more specific non-stock instrument type.
    return "equity_asset_class" if header == "asset_class" and kind == "equity" else kind


def _validate_stock_scope(
    symbol: str,
    declared_venues: tuple[str, ...],
    instrument_types: set[str],
    *,
    exchanges: tuple[str, ...],
    outside_calendar: bool,
) -> tuple[str, str, str] | None:
    normalized = unicodedata.normalize("NFKC", symbol).strip().upper()
    non_stock_declared = bool(instrument_types & _NON_STOCK_TYPES)
    stock_declared = bool(instrument_types & _STOCK_TYPES) or (
        "equity_asset_class" in instrument_types and not non_stock_declared
    )
    index_declared = bool(instrument_types & _INDEX_TYPES)
    if _is_beijing_920_display(normalized):
        raise CandidateDiscoveryBeijingExcluded
    equity_suffix = bool(re.search(r"\s+EQUITY$", normalized))
    if equity_suffix:
        normalized = normalized.rsplit(maxsplit=1)[0]
    match = _STOCK_SYMBOL.fullmatch(normalized)
    code = match["code"] if match is not None else None
    if match is not None:
        markers = {marker for marker in (match["prefix"], match["suffix"]) if marker is not None}
    else:
        # Keep explicit venue evidence even when the code cannot be parsed.
        markers = {prefix or suffix for prefix, suffix in _STOCK_AFFIX.findall(normalized)}
    declared_markers = _venue_markers(declared_venues)
    venues = _stock_venue_codes(markers | declared_markers)
    if "BJ" in venues or (code is not None and is_beijing_code(code)):
        raise CandidateDiscoveryBeijingExcluded

    if len(venues) > 1:
        raise CandidateDiscoveryError("stock instrument disagrees with its market")
    if (
        instrument_types & _OUTSIDE_STOCK_TYPES
        or (stock_declared and non_stock_declared)
        or (index_declared and instrument_types & (_NON_STOCK_TYPES - _INDEX_TYPES))
    ):
        raise CandidateDiscoveryError("stock instrument has an excluded or conflicting asset type")

    outside_venue = (markers | declared_markers) & _OTHER_EQUITY_VENUES or any(
        excluded_stock_label(value) for value in declared_venues
    )
    if outside_venue and (
        not index_declared or code is not None or stock_declared or equity_suffix or venues
    ):
        raise CandidateDiscoveryError("stock instrument belongs to an excluded equity market")
    if outside_calendar and not index_declared:
        raise CandidateDiscoveryError("stock instrument belongs to an excluded equity market")

    if match is not None and "CSI" in (markers | declared_markers):
        index_code = match["code"]
        index_markers = markers
        if match["prefix"] == "H":
            index_code = f"H{index_code}"
            index_markers = markers - {"H"}
        if (
            not index_declared
            or outside_calendar
            or _CSI_INDEX_CODE.fullmatch(index_code) is None
            or index_markers.difference(_MAINLAND_SYMBOL_MARKERS, {"CSI"})
            or _venue_markers(exchanges).difference(_MAINLAND_SYMBOL_MARKERS, {"CSI"})
            or venues
        ):
            raise CandidateDiscoveryError("reference index lacks an unambiguous CSI identity")
        return "index", "CSI", index_code

    numeric_symbol = (
        _STOCK_CODE_TOKEN.search(normalized) is not None
        or _SCIENTIFIC_SYMBOL.fullmatch(normalized) is not None
        or (code is not None and not markers)
    )
    if not (stock_declared or equity_suffix or numeric_symbol or (venues and code is not None)):
        if venues and not non_stock_declared:
            raise CandidateDiscoveryError("stock instrument lacks an unambiguous SH/SZ identity")
        return None

    if outside_calendar:
        raise CandidateDiscoveryError("stock instrument belongs to an excluded equity market")
    if (
        code is None
        or len(code) != 6
        or markers.difference(_STOCK_VENUES, _MAINLAND_SYMBOL_MARKERS)
        or _venue_markers(exchanges).difference(_STOCK_VENUES, _MAINLAND_SYMBOL_MARKERS)
    ):
        raise CandidateDiscoveryError("stock instrument lacks an unambiguous SH/SZ identity")
    if code == "000000" or code.startswith(("200", "201", "689", "900")):
        raise CandidateDiscoveryError(
            "stock instrument is outside the ordinary SH/SZ A-share universe"
        )

    # SSE index codes such as 000001.SH overlap Shenzhen stock codes.
    if not stock_declared:
        index_market = (
            {"SH"} if code.startswith("000") else {"SZ"} if code.startswith("399") else set()
        )
        if index_market and (
            (index_declared and (not venues or venues == index_market))
            or (not non_stock_declared and venues == index_market)
        ):
            return "index", next(iter(index_market)), code
        if instrument_types & _FUND_TYPES:
            fund_market = (
                {"SH"}
                if code.startswith("5")
                else {"SZ"}
                if code.startswith(("15", "16", "18"))
                else set()
            )
            if fund_market and (not venues or venues == fund_market):
                return "fund", next(iter(fund_market)), code
        if instrument_types & _DEBT_TYPES and code.startswith(("01", "10", "11", "12", "13")):
            return "debt", "", code
    if non_stock_declared:
        raise CandidateDiscoveryError("stock instrument disagrees with its declared asset type")
    try:
        market = stock_prefix(code)
    except ValueError as exc:
        raise CandidateDiscoveryError(
            "stock instrument is outside the ordinary SH/SZ A-share universe"
        ) from exc
    if venues and venues != {market}:
        raise CandidateDiscoveryError("stock instrument disagrees with its market")
    return "stock", market, code


def _is_beijing_920_display(symbol: str) -> bool:
    if _BEIJING_920_DISPLAY.fullmatch(symbol):
        return True
    if _SCIENTIFIC_SYMBOL.fullmatch(symbol) is None:
        return False
    # Compare exact integral codes without rounding or replacing the original symbol.
    value = Decimal(symbol)
    return 920_000 <= value < 921_000 and value == value.to_integral_value()


def _stock_venue_codes(markers: set[str]) -> set[str]:
    return {_STOCK_VENUES[marker] for marker in markers if marker in _STOCK_VENUES}


def _venue_markers(values: tuple[str, ...]) -> set[str]:
    return {
        marker
        for value in values
        for marker in _VENUE_SEPARATOR.split(unicodedata.normalize("NFKC", value).strip().upper())
        if marker
    }


def _check_calculation_inputs(
    frame: pd.DataFrame, data: Mapping[str, Any], task: Mapping[str, Any]
) -> pd.Series | None:
    if task["kind"] == "factor":
        calculations = [task]
        required = set()
    else:
        calculations = [feature["calculation"] for feature in task["features"]]
        required = {task["label"]["field"]}
    required.update(
        item["column"] for calculation in calculations for item in calculation["inputs"]
    )
    missing = required.difference(frame.columns)
    if missing:
        raise CandidateDiscoveryError(
            f"frozen market frame lacks calculation columns: {sorted(missing)}"
        )
    if task["kind"] == "model":
        try:
            timestamps = pd.to_datetime(
                frame[str(data["timestamp_column"])], utc=True, errors="raise"
            )
        except ValueError as exc:
            raise CandidateDiscoveryError("model discovery requires valid timestamps") from exc
        if timestamps.isna().any():
            raise CandidateDiscoveryError("model discovery requires valid timestamps")
        return timestamps
    return None


def _request(value: Mapping[str, Any]) -> dict[str, Any]:
    request = dict(value)
    _keys(request, {"schema", "task", "data", "environment", "limits"}, "request")
    if request["schema"] != REQUEST_SCHEMA:
        raise CandidateDiscoveryError("candidate discovery request schema is invalid")
    task = _object(request, "task")
    if task.get("kind") == "factor":
        _validate_factor_task(task)
    elif task.get("kind") == "model":
        _validate_model_task(task)
    else:
        raise CandidateDiscoveryError("candidate discovery task kind is invalid")
    data = _object(request, "data")
    _keys(
        data,
        {
            "artifact",
            "format",
            "timestamp_column",
            "instrument_column",
            "label_column",
            "calendar",
            "frequency",
            "adjustment",
            "as_of",
            "point_in_time",
        },
        "data",
    )
    if data["format"] != "market-frame.csv.v1" or data["point_in_time"] is not True:
        raise CandidateDiscoveryError("candidate discovery requires PIT-valid frozen CSV data")
    for name in ("timestamp_column", "instrument_column", "calendar", "as_of"):
        _bounded(data[name], f"data {name}")
    if data["label_column"] is not None:
        _bounded(data["label_column"], "data label column")
    if data["frequency"] not in {"1d", "1m"} or data["adjustment"] not in {
        "none",
        "forward",
        "backward",
    }:
        raise CandidateDiscoveryError("data semantics are unsupported")
    artifact = _object(data, "artifact")
    _validate_artifact(artifact, "data artifact")
    if artifact["media_type"] != "text/csv" or artifact["record_schema"] != "market-frame.csv.v1":
        raise CandidateDiscoveryError("frozen data artifact type is unsupported")
    environment = _object(request, "environment")
    _keys(
        environment,
        {"backend_id", "adapter_version", "dependency_lock_sha256"},
        "environment",
    )
    if (
        environment["backend_id"] != "qlib"
        or environment["adapter_version"] != "candidate-discovery.v1"
        or environment["dependency_lock_sha256"] != CANDIDATE_DISCOVERY_LOCK_SHA256
    ):
        raise CandidateDiscoveryError("candidate discovery environment drifted")
    limits = _object(request, "limits")
    _keys(limits, {"max_rows", "max_output_bytes"}, "limits")
    for name, maximum in (("max_rows", 10_000_000), ("max_output_bytes", 100_000_000)):
        if not isinstance(limits[name], int) or not 1 <= limits[name] <= maximum:
            raise CandidateDiscoveryError("candidate discovery limits are invalid")
    return request


def _validate_artifact(artifact: Mapping[str, Any], label: str) -> None:
    _keys(
        artifact,
        {
            "schema",
            "uri",
            "sha256",
            "bytes",
            "media_type",
            "record_schema",
            "logical_role",
            "name",
        },
        label,
    )
    digest = _sha(artifact["sha256"], label)
    if (
        artifact["schema"] != "quant-research.artifact-ref.v1"
        or artifact["uri"] != f"workspace-artifact://sha256/{digest}"
        or not isinstance(artifact["bytes"], int)
        or artifact["bytes"] < 1
    ):
        raise CandidateDiscoveryError(f"{label} is invalid")
    for name in ("media_type", "logical_role", "name"):
        _bounded(artifact[name], f"{label} {name}")
    if artifact["record_schema"] is not None:
        _bounded(artifact["record_schema"], f"{label} record schema")


def _validate_factor_task(task: Mapping[str, Any]) -> None:
    _keys(
        task,
        {
            "kind",
            "candidate_revision",
            "expression",
            "inputs",
            "output",
            "warm_up",
            "missing_values",
        },
        "Factor task",
    )
    if task["kind"] != "factor":
        raise CandidateDiscoveryError("candidate discovery task kind is invalid")
    candidate = _object(task, "candidate_revision")
    _keys(candidate, {"record_id", "record_type", "semantic_id"}, "candidate")
    _sha(candidate["record_id"], "candidate record")
    _sha(candidate["semantic_id"], "candidate semantic")
    if candidate["record_type"] != "apex-research.factor-candidate.v1":
        raise CandidateDiscoveryError("Factor task candidate type is invalid")
    inputs = task["inputs"]
    if not isinstance(inputs, list) or not inputs or len(inputs) > 64:
        raise CandidateDiscoveryError("Factor inputs are invalid")
    names: set[str] = set()
    for item in inputs:
        if not isinstance(item, Mapping):
            raise CandidateDiscoveryError("Factor input must be an object")
        current = dict(item)
        _keys(
            current,
            {
                "name",
                "field_id",
                "capability",
                "column",
                "frequency",
                "adjustment",
                "as_of",
                "lag_bars",
                "unit",
                "null_policy",
                "required_semantics",
            },
            "Factor input",
        )
        name = _bounded(current["name"], "Factor input name")
        field_id = _bounded(current["field_id"], "Factor field identity")
        _bounded(current["capability"], "Factor capability")
        column = _bounded(current["column"], "Factor input column")
        if name in names or field_id.startswith("__") or column.startswith("__"):
            raise CandidateDiscoveryError("Factor input names must be unique and safe")
        names.add(name)
        if current["frequency"] not in {"1d", "1m"}:
            raise CandidateDiscoveryError("Factor input frequency is unsupported")
        if current["adjustment"] not in {"none", "forward", "backward"}:
            raise CandidateDiscoveryError("Factor adjustment is unsupported")
        if current["as_of"] not in {"decision_time", "prior_close"}:
            raise CandidateDiscoveryError("Factor as-of policy is unsupported")
        if not isinstance(current["lag_bars"], int) or not 0 <= current["lag_bars"] <= 10_000:
            raise CandidateDiscoveryError("Factor lag is invalid")
        if current["null_policy"] not in {"reject", "allow"}:
            raise CandidateDiscoveryError("Factor null policy is unsupported")
        _validate_required_semantics(current["required_semantics"])
    _validate_expression(task["expression"], names, 0)
    output = _object(task, "output")
    _keys(output, {"dtype", "unit"}, "Factor output")
    if output["dtype"] != "float64" or not _bounded(output["unit"], "Factor output unit"):
        raise CandidateDiscoveryError("Factor output contract is unsupported")
    warm_up = _object(task, "warm_up")
    _keys(warm_up, {"periods", "behavior"}, "Factor warm-up")
    if not isinstance(warm_up["periods"], int) or not 0 <= warm_up["periods"] <= 100_000:
        raise CandidateDiscoveryError("Factor warm-up is invalid")
    if warm_up["behavior"] not in {"emit_null", "reject"}:
        raise CandidateDiscoveryError("Factor warm-up behavior is unsupported")
    if task["missing_values"] not in {"propagate", "reject"}:
        raise CandidateDiscoveryError("Factor missing-value policy is unsupported")


def _validate_model_task(task: Mapping[str, Any]) -> None:
    _keys(
        task,
        {
            "kind",
            "candidate_revision",
            "features",
            "label",
            "windows",
            "fit_timestamp",
            "estimator",
            "seeds",
            "training_environment",
            "source_artifact",
        },
        "Model task",
    )
    candidate = _object(task, "candidate_revision")
    _keys(candidate, {"record_id", "record_type", "semantic_id"}, "candidate")
    _sha(candidate["record_id"], "candidate record")
    _sha(candidate["semantic_id"], "candidate semantic")
    if candidate["record_type"] != "apex-research.model-candidate.v1":
        raise CandidateDiscoveryError("Model task candidate type is invalid")
    features = task["features"]
    if not isinstance(features, list) or not features or len(features) > 256:
        raise CandidateDiscoveryError("Model features are invalid")
    names: set[str] = set()
    factors: set[str] = set()
    for item in features:
        if not isinstance(item, Mapping):
            raise CandidateDiscoveryError("Model feature must be an object")
        feature = dict(item)
        _keys(feature, {"feature_name", "factor_revision", "calculation"}, "Model feature")
        name = _bounded(feature["feature_name"], "Model feature name")
        factor = _object(feature, "factor_revision")
        _keys(factor, {"record_id", "record_type", "semantic_id"}, "Factor revision")
        _sha(factor["record_id"], "Factor revision")
        _sha(factor["semantic_id"], "Factor semantic")
        if factor["record_type"] != "apex-research.factor-candidate.v1":
            raise CandidateDiscoveryError("Model feature Factor type is invalid")
        if name in names or factor["record_id"] in factors:
            raise CandidateDiscoveryError("Model features must be unique and canonical")
        names.add(name)
        factors.add(str(factor["record_id"]))
        calculation = _object(feature, "calculation")
        _validate_factor_calculation(calculation)
    label = _object(task, "label")
    _keys(
        label,
        {"registry", "field", "kind", "horizon", "frequency", "unit"},
        "Model label",
    )
    _bounded(label["field"], "Model label field")
    if (
        label["registry"] != "apex-research.label-registry.v1"
        or label["kind"] not in {"forward_return", "forward_excess_return", "direction"}
        or not isinstance(label["horizon"], int)
        or not 1 <= label["horizon"] <= 10_000
        or label["frequency"] not in {"1d", "1m"}
        or not _bounded(label["unit"], "Model label unit")
    ):
        raise CandidateDiscoveryError("Model label is unsupported")
    windows = _object(task, "windows")
    _keys(windows, {"train", "validation", "test"}, "Model windows")
    normalized_windows: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for name in ("train", "validation", "test"):
        window = _object(windows, name)
        _keys(window, {"start", "end"}, f"Model {name} window")
        try:
            start = pd.Timestamp(_bounded(window["start"], "window start"), tz="UTC")
            end = pd.Timestamp(_bounded(window["end"], "window end"), tz="UTC")
        except Exception as exc:
            raise CandidateDiscoveryError("Model window timestamp is invalid") from exc
        if start > end:
            raise CandidateDiscoveryError("Model window is reversed")
        normalized_windows.append((start, end))
    if not (
        normalized_windows[0][1] < normalized_windows[1][0]
        and normalized_windows[1][1] < normalized_windows[2][0]
    ):
        raise CandidateDiscoveryError("Model windows overlap or leak")
    fit = _object(task, "fit_timestamp")
    _keys(fit, {"policy", "timestamp"}, "Model fit policy")
    if fit["policy"] != "after_training_window":
        raise CandidateDiscoveryError("Model fit policy is unsupported")
    try:
        fit_timestamp = pd.Timestamp(_bounded(fit["timestamp"], "fit timestamp"))
        if fit_timestamp.tzinfo is None:
            raise ValueError
        fit_timestamp = fit_timestamp.tz_convert("UTC")
    except Exception as exc:
        raise CandidateDiscoveryError("Model fit timestamp is invalid") from exc
    if not normalized_windows[0][1] < fit_timestamp <= normalized_windows[1][0]:
        raise CandidateDiscoveryError("Model fit timestamp leaks validation data")
    estimator = _object(task, "estimator")
    _keys(estimator, {"registry", "kind", "hyperparameters"}, "Model estimator")
    if (
        estimator["registry"] != "apex-research.estimator-registry.v1"
        or estimator["kind"] != "ridge"
    ):
        raise CandidateDiscoveryError("Model estimator is unsupported")
    hyperparameters = _object(estimator, "hyperparameters")
    _keys(hyperparameters, {"alpha", "fit_intercept"}, "Ridge hyperparameters")
    if _finite_number(hyperparameters["alpha"], "Ridge alpha") < 0 or not isinstance(
        hyperparameters["fit_intercept"], bool
    ):
        raise CandidateDiscoveryError("Ridge hyperparameters are invalid")
    seeds = task["seeds"]
    if not isinstance(seeds, list) or not seeds or len(seeds) > 64:
        raise CandidateDiscoveryError("Model seeds are invalid")
    previous: tuple[str, int] | None = None
    for item in seeds:
        if not isinstance(item, Mapping):
            raise CandidateDiscoveryError("Model seed must be an object")
        seed = dict(item)
        _keys(seed, {"purpose", "value"}, "Model seed")
        if seed["purpose"] not in {
            "estimator",
            "data_split",
            "feature_selection",
        } or not isinstance(seed["value"], int):
            raise CandidateDiscoveryError("Model seed is invalid")
        current = (str(seed["purpose"]), int(seed["value"]))
        if previous is not None and current <= previous:
            raise CandidateDiscoveryError("Model seeds must be unique and canonical")
        previous = current
    environment = _object(task, "training_environment")
    _keys(
        environment,
        {
            "runtime",
            "runtime_version",
            "platform",
            "dependency_lock_sha256",
            "container_image_sha256",
        },
        "training environment",
    )
    if (
        environment["runtime"] != "cpython"
        or environment["runtime_version"] != platform.python_version()
        or environment["platform"] != _runtime_platform()
        or environment["dependency_lock_sha256"] != CANDIDATE_DISCOVERY_LOCK_SHA256
        or environment["container_image_sha256"] is not None
    ):
        raise CandidateDiscoveryError("Model training environment drifted")
    _validate_artifact(_object(task, "source_artifact"), "Model source artifact")


def _runtime_platform() -> str:
    machine = platform.machine().lower()
    if machine in {"amd64", "x86_64"}:
        architecture = "x86_64"
    elif machine in {"arm64", "aarch64"}:
        architecture = "aarch64"
    else:
        raise CandidateDiscoveryError("Model training platform is unsupported")
    if sys.platform == "win32":
        operating_system = "windows"
    elif sys.platform.startswith("linux"):
        operating_system = "linux"
    else:
        raise CandidateDiscoveryError("Model training platform is unsupported")
    return f"{operating_system}-{architecture}"


def _validate_factor_calculation(calculation: Mapping[str, Any]) -> None:
    # The calculation contract is the Factor task minus its owner reference.
    _keys(
        calculation,
        {"expression", "inputs", "output", "warm_up", "missing_values"},
        "Factor calculation",
    )
    names: set[str] = set()
    inputs = calculation["inputs"]
    if not isinstance(inputs, list) or not inputs or len(inputs) > 64:
        raise CandidateDiscoveryError("Factor inputs are invalid")
    for item in inputs:
        if not isinstance(item, Mapping):
            raise CandidateDiscoveryError("Factor input must be an object")
        current = dict(item)
        _keys(
            current,
            {
                "name",
                "field_id",
                "capability",
                "column",
                "frequency",
                "adjustment",
                "as_of",
                "lag_bars",
                "unit",
                "null_policy",
                "required_semantics",
            },
            "Factor input",
        )
        name = _bounded(current["name"], "Factor input name")
        _bounded(current["field_id"], "Factor field identity")
        _bounded(current["capability"], "Factor capability")
        _bounded(current["column"], "Factor input column")
        if name in names:
            raise CandidateDiscoveryError("Factor input names must be unique")
        names.add(name)
        if (
            current["frequency"] not in {"1d", "1m"}
            or current["adjustment"] not in {"none", "forward", "backward"}
            or current["as_of"] not in {"decision_time", "prior_close"}
            or not isinstance(current["lag_bars"], int)
            or not 0 <= current["lag_bars"] <= 10_000
            or current["null_policy"] not in {"reject", "allow"}
        ):
            raise CandidateDiscoveryError("Factor input semantics are unsupported")
        _validate_required_semantics(current["required_semantics"])
    _validate_expression(calculation["expression"], names, 0)
    output = _object(calculation, "output")
    _keys(output, {"dtype", "unit"}, "Factor output")
    if output["dtype"] != "float64":
        raise CandidateDiscoveryError("Factor output dtype is unsupported")
    _bounded(output["unit"], "Factor output unit")
    warm_up = _object(calculation, "warm_up")
    _keys(warm_up, {"periods", "behavior"}, "Factor warm-up")
    if (
        not isinstance(warm_up["periods"], int)
        or not 0 <= warm_up["periods"] <= 100_000
        or warm_up["behavior"] not in {"emit_null", "reject"}
        or calculation["missing_values"] not in {"propagate", "reject"}
    ):
        raise CandidateDiscoveryError("Factor calculation missing-data semantics are unsupported")


def _factor_values(frame: pd.DataFrame, task: Mapping[str, Any]) -> pd.Series:
    sources: dict[str, pd.Series] = {}
    for item in task["inputs"]:
        field = str(item["column"])
        if field not in frame.columns:
            raise CandidateDiscoveryError(f"frozen market frame lacks Factor field {field!r}")
        values = pd.to_numeric(frame[field], errors="coerce")
        lag = int(item["lag_bars"])
        sources[str(item["name"])] = values.shift(lag) if lag else values
        if item["null_policy"] == "reject" and sources[str(item["name"])].isna().any():
            raise CandidateDiscoveryError("Factor input contains forbidden null values")
    result = _evaluate_expression(task["expression"], sources)
    warm_up = int(task["warm_up"]["periods"])
    if warm_up:
        result.iloc[:warm_up] = float("nan")
    if task["missing_values"] == "reject" and result.isna().any():
        raise CandidateDiscoveryError("Factor output contains forbidden missing values")
    finite = result.dropna().map(math.isfinite)
    if not bool(finite.all()):
        raise CandidateDiscoveryError("Factor output contains non-finite values")
    return result.astype(float)


def _validate_required_semantics(value: object) -> None:
    if not isinstance(value, list) or len(value) > 16:
        raise CandidateDiscoveryError("Factor required semantics are invalid")
    dimensions: list[str] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise CandidateDiscoveryError("Factor required semantic must be an object")
        current = dict(item)
        _keys(current, {"dimension", "required"}, "Factor required semantic")
        dimension = _bounded(current["dimension"], "Factor semantic dimension")
        if dimension not in {
            "field_availability",
            "point_in_time",
            "time",
            "provider_lineage",
        } or not isinstance(current["required"], bool):
            raise CandidateDiscoveryError("Factor required semantic is unsupported")
        dimensions.append(dimension)
    if dimensions != sorted(set(dimensions)):
        raise CandidateDiscoveryError("Factor required semantics must be unique and canonical")


def _validate_expression(value: object, names: set[str], depth: int) -> None:
    if depth > MAX_EXPRESSION_DEPTH or not isinstance(value, Mapping):
        raise CandidateDiscoveryError("Factor expression is invalid or too deep")
    node = dict(value)
    kind = node.get("kind")
    if kind == "field":
        _keys(node, {"kind", "name"}, "field expression")
        if node["name"] not in names:
            raise CandidateDiscoveryError("Factor expression references an unknown input")
    elif kind == "constant":
        _keys(node, {"kind", "value"}, "constant expression")
        _finite_number(node["value"], "Factor constant")
    elif kind in {"add", "subtract", "multiply", "divide"}:
        _keys(node, {"kind", "left", "right"}, "binary expression")
        _validate_expression(node["left"], names, depth + 1)
        _validate_expression(node["right"], names, depth + 1)
    elif kind == "negate":
        _keys(node, {"kind", "operand"}, "unary expression")
        _validate_expression(node["operand"], names, depth + 1)
    else:
        raise CandidateDiscoveryError("Factor expression operator is unsupported")


def _evaluate_expression(value: Mapping[str, Any], sources: Mapping[str, pd.Series]) -> pd.Series:
    kind = value["kind"]
    if kind == "field":
        return sources[str(value["name"])].copy()
    if kind == "constant":
        template = next(iter(sources.values()))
        return pd.Series(float(value["value"]), index=template.index)
    if kind == "negate":
        return -_evaluate_expression(value["operand"], sources)
    left = _evaluate_expression(value["left"], sources)
    right = _evaluate_expression(value["right"], sources)
    if kind == "add":
        return left + right
    if kind == "subtract":
        return left - right
    if kind == "multiply":
        return left * right
    denominator = right.replace(0, float("nan"))
    return left / denominator


def _mean_rank_ic(
    frame: pd.DataFrame, values: pd.Series, timestamp_column: str, label_column: str
) -> float | None:
    if label_column not in frame.columns:
        raise CandidateDiscoveryError("frozen market frame lacks the declared label")
    sample = pd.DataFrame(
        {
            "timestamp": frame[timestamp_column],
            "factor": values,
            "label": pd.to_numeric(frame[label_column], errors="coerce"),
        }
    )
    correlations = sample.groupby("timestamp", sort=True).apply(
        lambda group: group["factor"].corr(group["label"], method="spearman"),
        include_groups=False,
    )
    finite = correlations.dropna()
    return float(finite.mean()) if len(finite) else None


def _object(value: Mapping[str, Any], key: str) -> dict[str, Any]:
    current = value.get(key)
    if not isinstance(current, Mapping):
        raise CandidateDiscoveryError(f"candidate discovery {key} must be an object")
    return dict(current)


def _keys(value: Mapping[str, Any], expected: set[str], label: str) -> None:
    if set(value) != expected:
        raise CandidateDiscoveryError(f"candidate discovery {label} fields are invalid")


def _sha(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise CandidateDiscoveryError(f"{label} identity is invalid")
    return value


def _bounded(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise CandidateDiscoveryError(f"{label} is invalid")
    return value


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise CandidateDiscoveryError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise CandidateDiscoveryError(f"{label} must be finite")
    return result


__all__ = [
    "CANDIDATE_DISCOVERY_LOCK_SHA256",
    "CandidateDiscoveryError",
    "CandidateDiscoveryService",
]
