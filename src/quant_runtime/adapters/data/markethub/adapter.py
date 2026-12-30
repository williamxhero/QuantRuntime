from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from quant_runtime.adapters.data.markethub.catalog import CanonicalInstrument, validate_stock_row
from quant_runtime.adapters.data.markethub.client import MarketHubClient, MarketHubContractError
from quant_runtime.adapters.data.markethub.futures_model import CanonicalFuturesDataset
from quant_runtime.adapters.data.markethub.model import CanonicalBar, CanonicalDataset
from quant_runtime.artifacts import (
    canonical_json,
    read_json,
    sha256_bytes,
    sha256_value,
    write_json,
)
from quant_runtime.atomic import AtomicDirectory

from .cache import CacheUse, MarketHubCache
from .contract import SnapshotRequest, validate_snapshot_manifest
from .storage import AdapterStorage

ADAPTER_VERSION = "1.0.3"


def _snapshot_version_includes_price_band(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    pieces = value.split(".")
    if len(pieces) != 3 or any(not piece.isdigit() for piece in pieces):
        return False
    return tuple(int(piece) for piece in pieces) >= (1, 0, 3)


@dataclass(frozen=True, slots=True)
class SnapshotVerification:
    dataset: CanonicalDataset | CanonicalFuturesDataset
    catalog: tuple[dict[str, Any], ...]
    calendar: tuple[str, ...]
    coverage: tuple[dict[str, Any], ...]

    @property
    def manifest_value(self) -> dict[str, str]:
        return {
            "canonical_input_hash": self.dataset.input_hash,
            "data_version": self.dataset.data_version,
            "dataset_version": self.dataset.dataset_version,
            "catalog_hash": sha256_value(self.catalog),
            "calendar_hash": sha256_value(self.calendar),
            "coverage_hash": sha256_value(self.coverage),
        }


@dataclass(frozen=True, slots=True)
class ResolvedSnapshot:
    manifest: dict[str, Any]
    manifest_path: Path
    dataset: CanonicalDataset | CanonicalFuturesDataset | None

    @property
    def snapshot_id(self) -> str:
        return str(self.manifest["snapshot_id"])

    @property
    def mode(self) -> str:
        return str(self.manifest["mode"])

    @property
    def adjustment(self) -> str:
        """Which price series this snapshot serves.

        The frozen query carries the identity, and it is corroborated by the
        verified dataset and pinned in the snapshot revision; a frozen snapshot
        that declares nothing serves raw prices.
        """

        query = self.manifest.get("query")
        declared = query.get("adjustment") if isinstance(query, dict) else None
        declared_adjustment = str(declared or "none")
        if isinstance(self.dataset, CanonicalDataset):
            dataset_adjustment = self.dataset.adjustment
            if declared is not None and declared_adjustment != dataset_adjustment:
                raise MarketHubContractError(
                    "snapshot query adjustment differs from its verified canonical dataset"
                )
            return dataset_adjustment
        return declared_adjustment


ClientFactory = Callable[[SnapshotRequest], MarketHubClient]
ArtifactMaterializer = Callable[[str, Path], Path]


class MarketHubDataAdapter:
    name = "markethub"
    adapter_version = ADAPTER_VERSION

    def __init__(
        self,
        *,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._client_factory = client_factory or (lambda request: MarketHubClient(request.base_url))

    def resolve(self, request: SnapshotRequest, layout: AdapterStorage) -> ResolvedSnapshot:
        if request.snapshot_mode == "reference":
            return self._reference(request, layout)
        raise MarketHubContractError(
            "materialized snapshots must be published as Strategy Workspace ArtifactRefs"
        )

    def freeze_reference(
        self,
        request: SnapshotRequest,
        *,
        as_of: str,
        required_semantics: tuple[str, ...],
    ) -> dict[str, Any]:
        """Return an in-memory, verified reference without publishing any state."""

        snapshot, _ = self.freeze_reference_with_observation(
            request,
            as_of=as_of,
            required_semantics=required_semantics,
        )
        return snapshot

    def freeze_reference_with_observation(
        self,
        request: SnapshotRequest,
        *,
        as_of: str,
        required_semantics: tuple[str, ...],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Freeze a reference and expose only Runtime-owned canonical sample facts."""

        if request.snapshot_mode != "reference" or request.trust_policy != "verified_immutable":
            raise MarketHubContractError(
                "preflight requires a verified immutable MarketHub reference snapshot"
            )
        verification = self.read(request)

        semantics = {
            "field_availability": {
                "status": "verified",
                "reason": "MarketHub returned canonical fields for the exact request",
            },
            "point_in_time": {
                "status": "not_evaluated",
                "reason": (
                    "the published MarketHub contract does not expose historical field availability"
                ),
            },
            "time": {
                "status": "verified",
                "reason": "MarketHub calendar and ordered canonical bars were verified",
            },
            "provider_lineage": {
                "status": "not_evaluated",
                "reason": (
                    "the published MarketHub contract does not expose raw-field provider lineage"
                ),
            },
        }
        for name in required_semantics:
            if semantics[name]["status"] != "verified":
                raise MarketHubContractError(
                    f"required data semantic is not available: {name}={semantics[name]['status']}"
                )

        # The dataset carries its own adjustment identity, so no external version is
        # consulted: an hfq reference pins the same stock_daily_1d dataset version the
        # factor is stored in, and the per-row factors enter the canonical input hash.
        revision = verification.dataset.reference_revision

        source = self._source(request, revision)
        identity = {
            **request.identity_payload(),
            "source": source,
            "trust_policy": "verified_immutable",
            "as_of": as_of,
            "required_semantics": list(required_semantics),
            "data_semantics": semantics,
            "verification": verification.manifest_value,
        }
        snapshot = {
            "schema": "quant-research.market-snapshot-ref.v2",
            "snapshot_id": f"sha256:{sha256_value(identity)}",
            "mode": "reference",
            "trust_policy": "verified_immutable",
            "source": source,
            "query": identity["query"],
            "calendar": request.calendar,
            "contract_mapping": request.contract_mapping,
            "as_of": as_of,
            "required_semantics": list(required_semantics),
            "data_semantics": semantics,
            "verification": verification.manifest_value,
            "resolved_at": _now(),
        }
        counts = (
            verification.dataset.bar_counts
            if isinstance(verification.dataset, CanonicalFuturesDataset)
            else {
                instrument.instrument: sum(
                    bar.instrument == instrument.instrument for bar in verification.dataset.bars
                )
                for instrument in verification.dataset.instruments
            }
        )
        observation = {
            "schema": "quant-runtime.data-change-observation.v1",
            "status": "evaluated",
            "as_of": as_of,
            "sample_count": sum(counts.values()),
            "instrument_sample_counts": [
                {"instrument": instrument, "sample_count": count}
                for instrument, count in sorted(counts.items())
            ],
            "data_revision": revision,
            "data_version": verification.dataset.data_version,
            "dataset_version": verification.dataset.dataset_version,
            "catalog_hash": verification.manifest_value["catalog_hash"],
            "calendar_hash": verification.manifest_value["calendar_hash"],
            "coverage_hash": verification.manifest_value["coverage_hash"],
            "reason": "Runtime observed exact canonical MarketHub samples",
        }
        return snapshot, observation

    def open_snapshot(
        self,
        manifest: dict[str, Any],
        layout: AdapterStorage,
        *,
        materialize_artifact: ArtifactMaterializer | None = None,
    ) -> ResolvedSnapshot:
        """Open a frozen Workspace snapshot and verify its bytes or MarketHub revision."""
        validate_snapshot_manifest(manifest)
        target = layout.snapshots / str(manifest["snapshot_id"]).removeprefix("sha256:")
        target.mkdir(parents=True, exist_ok=True)
        manifest_path = write_json(target / "manifest.json", manifest).resolve()
        if manifest["mode"] == "reference":
            request = SnapshotRequest.from_manifest(manifest)
            expected_revision = manifest["source"].get("data_revision")
            if not isinstance(expected_revision, str) or not expected_revision:
                raise MarketHubContractError("reference snapshot lacks a frozen data revision")
            declared = manifest.get("verification")
            if request.partial_publication is not None:
                if not isinstance(declared, dict):
                    raise MarketHubContractError("partial reference snapshot lacks verification")
                dataset = self._client_factory(request).open_partial_futures_stream(
                    request.instruments,
                    request.start,
                    request.end,
                    series_type=str(request.contract_mapping),
                    publication=request.partial_publication,
                    verification=declared,
                    expected_revision=expected_revision,
                )
                if dataset.reference_revision != expected_revision:
                    raise MarketHubContractError(
                        "partial reference snapshot lineage drifted before read"
                    )
                return ResolvedSnapshot(manifest, manifest_path, dataset)
            verification = self.read(
                request,
                expected_revision=expected_revision,
                include_price_band=_snapshot_version_includes_price_band(
                    manifest.get("source", {}).get("adapter_version")
                ),
            )
            if declared is not None and not _verification_matches(
                declared, verification.manifest_value
            ):
                raise MarketHubContractError("reference snapshot verification drifted")
            return ResolvedSnapshot(manifest, manifest_path, verification.dataset)

        if materialize_artifact is None:
            raise MarketHubContractError(
                "materialized snapshot requires Workspace artifact materialization"
            )
        if manifest.get("query", {}).get("frequency") == "1m":
            raise MarketHubContractError(
                "materialized futures snapshots require a versioned futures partition contract; "
                "use a frozen MarketHub reference snapshot"
            )
        if manifest.get("query", {}).get("adjustment", "none") != "none":
            raise MarketHubContractError(
                "materialized daily snapshots cannot carry an adjustment identity; "
                "use a frozen MarketHub reference snapshot for back-adjusted data"
            )
        local_metadata = {
            name: _materialize_ref(
                manifest[name],
                target / "metadata" / f"{name}.json",
                target,
                materialize_artifact,
            )
            for name in ("catalog", "calendar", "coverage")
        }
        local_partitions = []
        for item in manifest["partitions"]:
            if not isinstance(item, dict) or not isinstance(item.get("artifact"), dict):
                raise MarketHubContractError("materialized partition lacks an artifact reference")
            local_partitions.append(
                {
                    **_materialize_ref(
                        item["artifact"],
                        target / "partitions" / str(item["month"]) / f"{item['kind']}.parquet",
                        target,
                        materialize_artifact,
                    ),
                    "month": item["month"],
                    "kind": item["kind"],
                    "rows": item["rows"],
                }
            )
        dataset = _load_materialized_dataset(
            target,
            source=manifest["source"],
            query=manifest["query"],
            catalog=local_metadata["catalog"],
            calendar=local_metadata["calendar"],
            partitions=local_partitions,
        )
        if dataset.input_hash != manifest["canonical_input_hash"]:
            raise MarketHubContractError("materialized snapshot canonical input hash mismatch")
        return ResolvedSnapshot(manifest, manifest_path, dataset)

    def cache(
        self,
        *,
        policy: str,
        snapshot: ResolvedSnapshot,
        layout: AdapterStorage,
        consumer: str,
        run_id: str,
        evidence_root: Path,
    ):
        if snapshot.dataset is None:
            raise ValueError("cache conversion requires a loaded snapshot dataset")
        if isinstance(snapshot.dataset, CanonicalFuturesDataset):
            if policy != "none":
                raise ValueError("futures snapshots currently require market_data.local_cache=none")
            return _no_cache(evidence_root, snapshot, consumer)
        if snapshot.dataset.adjustment != "none" and policy != "none":
            # The conversion cache file set has no factor column, so a cached
            # back-adjusted dataset could not reproduce its canonical input hash.
            raise ValueError("back-adjusted daily snapshots require market_data.local_cache=none")
        return MarketHubCache(layout).prepare(
            policy=policy,
            snapshot_id=snapshot.snapshot_id,
            dataset=snapshot.dataset,
            consumer=consumer,
            run_id=run_id,
            evidence_root=evidence_root,
        )

    def read(
        self,
        request: SnapshotRequest,
        *,
        expected_revision: str | None = None,
        include_price_band: bool = True,
    ) -> SnapshotVerification:
        client = self._client_factory(request)
        if request.frequency == "1m":
            if request.partial_publication is not None:
                dataset = client.fetch_partial_futures_dataset(
                    request.instruments,
                    request.start,
                    request.end,
                    series_type=str(request.contract_mapping),
                    publication=request.partial_publication,
                )
            else:
                include_contract_catalog = (
                    expected_revision is None or ";future_contract_reference:" in expected_revision
                )
                dataset = client.fetch_futures_dataset(
                    request.instruments,
                    request.start,
                    request.end,
                    series_type=str(request.contract_mapping),
                    include_contract_catalog=include_contract_catalog,
                )
        else:
            dataset = client.fetch_dataset(
                request.instruments,
                request.start,
                request.end,
                adjustment=request.adjustment,
                include_price_band=include_price_band,
            )
            if tuple(item.instrument for item in dataset.instruments) != request.instruments:
                raise MarketHubContractError("reference catalog differs from requested instruments")
        catalog = tuple(item.hash_record() for item in dataset.instruments)
        calendar = (
            tuple(item.isoformat() for item in dataset.trading_days)
            if isinstance(dataset, CanonicalDataset)
            else tuple(item.isoformat() for item in dataset.trading_dates)
        )
        bar_counts = (
            {instrument: 0 for instrument in request.instruments}
            if isinstance(dataset, CanonicalDataset)
            else dataset.bar_counts
        )
        if isinstance(dataset, CanonicalDataset):
            for bar in dataset.bars:
                bar_counts[bar.instrument] += 1
        coverage_instruments = (
            request.instruments
            if isinstance(dataset, CanonicalDataset)
            else tuple(item.instrument for item in dataset.instruments)
        )
        coverage = tuple(
            {
                "instrument": instrument,
                "actual_rows": bar_counts[instrument],
                "complete": bar_counts[instrument] > 0,
            }
            for instrument in coverage_instruments
        )
        if any(not item["complete"] for item in coverage):
            raise MarketHubContractError(f"snapshot coverage is incomplete: {coverage!r}")
        actual_revision = dataset.reference_revision
        if expected_revision is not None and not _reference_revision_matches(
            dataset, expected_revision
        ):
            raise MarketHubContractError(
                "MarketHub reference snapshot drifted before read: "
                f"{expected_revision!r} -> {actual_revision!r}"
            )
        return SnapshotVerification(dataset, catalog, calendar, coverage)

    def _reference(self, request: SnapshotRequest, layout: AdapterStorage) -> ResolvedSnapshot:
        verification = None
        if request.trust_policy == "verified_immutable":
            verification = self.read(request)

        if verification is not None:
            revision = verification.dataset.reference_revision
        else:
            revision = self._resolve_revision(request)

        source = self._source(request, revision)
        identity = {
            **request.identity_payload(),
            "source": source,
            "trust_policy": request.trust_policy,
        }
        snapshot_id = f"sha256:{sha256_value(identity)}"
        manifest = {
            "schema": "quant-research.market-snapshot-ref.v1",
            "snapshot_id": snapshot_id,
            "mode": "reference",
            "trust_policy": (
                "verified_immutable" if verification is not None else request.trust_policy
            ),
            "source": source,
            "query": identity["query"],
            "calendar": request.calendar,
            "contract_mapping": request.contract_mapping,
            "resolved_at": _now(),
        }
        if verification is not None:
            manifest["verification"] = verification.manifest_value
        validate_snapshot_manifest(manifest)
        path = self._publish_manifest(layout, snapshot_id, manifest)
        return ResolvedSnapshot(manifest, path, verification.dataset if verification else None)

    def _source(
        self,
        request: SnapshotRequest,
        revision: str,
    ) -> dict[str, Any]:
        # The published snapshot `source` object has a frozen five-field shape, so the
        # adjustment identity travels inside `data_revision` and the query instead of a
        # sixth key that would fail Workspace schema validation.
        return {
            "adapter": self.name,
            "adapter_version": self.adapter_version,
            "endpoint_contract": request.endpoint_contract,
            "base_url": request.base_url,
            "data_revision": revision,
            **(
                {"partial_publication": request.partial_publication.as_dict()}
                if request.partial_publication is not None
                else {}
            ),
        }

    def _resolve_revision(self, request: SnapshotRequest) -> str:
        if request.frequency == "1m" and request.partial_publication is not None:
            publication = request.partial_publication
            return (
                f"{publication.dataset_id}:{publication.dataset_version};"
                f"partial_completeness:{publication.partial_completeness_revision};"
                f"generation_pin:{publication.generation_pin}"
            )
        health = self._client_factory(request).open()
        if request.frequency == "1m":
            if not health.futures_1m_dataset_version:
                raise MarketHubContractError("MarketHub health lacks the 1m dataset version")
            if not health.futures_contract_dataset_version:
                raise MarketHubContractError(
                    "MarketHub health lacks the futures contract dataset version"
                )
            return (
                f"future_bar_1m:{health.futures_1m_dataset_version};"
                "future_contract_reference:"
                f"{health.futures_contract_dataset_version}"
            )
        dataset_version = health.daily_dataset_version
        if not dataset_version:
            raise MarketHubContractError(
                f"MarketHub health lacks the {request.frequency} dataset version"
            )
        # The factor is a column of stock_daily_1d, so that same dataset version pins
        # it; `adjustment` records which price series the reference actually serves.
        revision = f"{health.data_version}:{dataset_version}"
        if request.adjustment != "none":
            revision += f";adjustment:{request.adjustment}"
        return revision

    def _publish_manifest(
        self,
        layout: AdapterStorage,
        snapshot_id: str,
        manifest: dict[str, Any],
    ) -> Path:
        final = layout.snapshots / snapshot_id.removeprefix("sha256:")
        path = final / "manifest.json"
        if path.exists():
            existing = read_json(path)
            validate_snapshot_manifest(existing)
            if _identity_without_time(existing) != _identity_without_time(manifest):
                raise MarketHubContractError("snapshot identity collision")
            return path.resolve()
        with AtomicDirectory(layout.staging, final) as staging:
            write_json(staging.path / "manifest.json", manifest)
            return (staging.publish() / "manifest.json").resolve()


def _load_materialized_dataset(
    root: Path,
    *,
    source: dict[str, Any],
    query: dict[str, Any],
    catalog: dict[str, Any],
    calendar: dict[str, Any],
    partitions: list[dict[str, Any]],
) -> CanonicalDataset:
    catalog_rows = _read_verified_json_array(root, catalog)
    calendar_rows = _read_verified_json_array(root, calendar)
    instruments = tuple(_instrument_from_record(item) for item in catalog_rows)
    if tuple(item.instrument for item in instruments) != tuple(query["instruments"]):
        raise MarketHubContractError("materialized catalog differs from requested instruments")
    try:
        for item in instruments:
            item.validate_identity()
    except ValueError as exc:
        raise MarketHubContractError(f"invalid materialized catalog: {exc}") from exc
    instrument_by_code = {item.raw_code: item for item in instruments}
    requested_codes = set(instrument_by_code)
    start = date.fromisoformat(str(query["start"]))
    end = date.fromisoformat(str(query["end"]))
    bar_rows: list[dict[str, Any]] = []
    coverage_keys: set[tuple[str, str]] = set()
    for record in partitions:
        path = _verified_path(root, record)
        table = pq.read_table(path)
        if len(table) != int(record["rows"]):
            raise MarketHubContractError(f"materialized row count changed: {record['path']}")
        if record["kind"] == "coverage":
            for row in table.to_pylist():
                code = str(row.get("code", ""))
                if code not in requested_codes:
                    continue
                try:
                    validate_stock_row(row, code)
                except ValueError as exc:
                    raise MarketHubContractError(f"invalid materialized coverage: {exc}") from exc
                if (
                    row.get("complete") is not True
                    or int(row.get("missing_rows", -1)) != 0
                    or int(row.get("expected_rows", -1)) != int(row.get("actual_rows", -2))
                ):
                    raise MarketHubContractError(
                        f"materialized coverage is incomplete: {record['month']}/{code}"
                    )
                coverage_keys.add((str(record["month"]), code))
            continue
        for row in table.to_pylist():
            code = str(row.get("code", ""))
            trading_day = row.get("trade_date")
            if code not in requested_codes or not isinstance(trading_day, date):
                continue
            if start <= trading_day <= end:
                bar_rows.append({**row, "trade_time": trading_day.isoformat()})
    expected_coverage = {
        (month, code) for month in _months_from_query(query) for code in requested_codes
    }
    if coverage_keys != expected_coverage:
        raise MarketHubContractError(
            "materialized coverage does not contain every requested instrument-month"
        )
    try:
        revision = str(source.get("data_revision", ""))
        data_version, separator, dataset_version = revision.partition(":")
        if not separator:
            raise MarketHubContractError("materialized snapshot source revision is invalid")
        bars = tuple(
            sorted(
                (
                    CanonicalBar.from_markethub(
                        row, instrument_by_code, dataset_version=dataset_version
                    )
                    for row in bar_rows
                ),
                key=lambda item: item.identity,
            )
        )
    except (KeyError, ValueError) as exc:
        raise MarketHubContractError(f"invalid materialized daily bars: {exc}") from exc
    dataset = CanonicalDataset(
        data_version=data_version,
        dataset_version=dataset_version,
        timezone="Asia/Shanghai",
        instruments=instruments,
        trading_days=tuple(date.fromisoformat(str(item)) for item in calendar_rows),
        bars=bars,
    )
    try:
        dataset.validate()
    except ValueError as exc:
        raise MarketHubContractError(f"materialized dataset validation failed: {exc}") from exc
    return dataset


def _read_verified_json_array(root: Path, record: dict[str, Any]) -> list[Any]:
    path = _verified_path(root, record)
    try:
        value = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError) as exc:
        raise MarketHubContractError(f"materialized metadata is invalid: {path}") from exc
    if not isinstance(value, list):
        raise MarketHubContractError(f"materialized metadata must be an array: {path}")
    return value


def _verified_path(root: Path, record: dict[str, Any]) -> Path:
    path = (root / str(record["path"])).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise MarketHubContractError(
            f"materialized file escapes snapshot: {record['path']}"
        ) from exc
    payload = path.read_bytes()
    if len(payload) != int(record["content_bytes"]) or sha256_bytes(payload) != record["sha256"]:
        raise MarketHubContractError(f"materialized file integrity mismatch: {record['path']}")
    return path


def _instrument_from_record(value: Any) -> CanonicalInstrument:
    if not isinstance(value, dict):
        raise MarketHubContractError("materialized catalog item must be an object")
    try:
        validate_stock_row(value, str(value.get("raw_code", "")))
    except ValueError as exc:
        raise MarketHubContractError(f"invalid materialized catalog: {exc}") from exc
    return CanonicalInstrument(
        instrument=str(value["instrument"]),
        raw_code=str(value["raw_code"]),
        exchange=str(value["exchange"]),
        currency=str(value["currency"]),
        price_precision=int(value["price_precision"]),
        tick_size=Decimal(str(value["tick_size"])),
        lot_size=int(value["lot_size"]),
        list_date=date.fromisoformat(value["list_date"]) if value.get("list_date") else None,
        delist_date=(
            date.fromisoformat(value["delist_date"]) if value.get("delist_date") else None
        ),
        is_st=bool(value.get("is_st", False)),
    )


def _months_from_query(query: dict[str, Any]) -> tuple[str, ...]:
    start = date.fromisoformat(str(query["start"]))
    end = date.fromisoformat(str(query["end"]))
    year, month = start.year, start.month
    result = []
    while (year, month) <= (end.year, end.month):
        result.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return tuple(result)


def _materialize_ref(
    artifact: dict[str, Any],
    destination: Path,
    root: Path,
    materialize: ArtifactMaterializer,
) -> dict[str, Any]:
    required = {"uri", "sha256", "bytes"}
    if missing := required - artifact.keys():
        raise MarketHubContractError(f"materialized artifact ref lacks fields: {sorted(missing)}")
    path = materialize(str(artifact["uri"]), destination)
    payload = path.read_bytes()
    if sha256_bytes(payload) != artifact["sha256"]:
        raise MarketHubContractError(f"materialized artifact hash mismatch: {artifact['uri']}")
    if len(payload) != int(artifact["bytes"]):
        raise MarketHubContractError(f"materialized artifact byte mismatch: {artifact['uri']}")
    return {
        "path": path.resolve().relative_to(root.resolve()).as_posix(),
        "sha256": artifact["sha256"],
        "content_bytes": artifact["bytes"],
    }


def _reference_revision_matches(
    dataset: CanonicalDataset | CanonicalFuturesDataset,
    expected: str,
) -> bool:
    """Match a frozen reference on its immutable published vector.

    ``mhf`` is a MarketHub-wide health token and may advance for an unrelated
    publication.  A daily reference is stable when its ``stock_daily_1d``
    dataset version and adjustment series are unchanged.  Futures keep their
    stricter lineage identity.
    """

    actual = dataset.reference_revision
    if actual == expected:
        return True
    if not isinstance(dataset, CanonicalDataset):
        return False
    expected_base, separator, expected_adjustment = expected.partition(";adjustment:")
    actual_base, actual_separator, actual_adjustment = actual.partition(";adjustment:")
    if not separator:
        expected_adjustment = "none"
    if not actual_separator:
        actual_adjustment = "none"
    _, expected_version_separator, expected_dataset_version = expected_base.partition(":")
    _, actual_version_separator, actual_dataset_version = actual_base.partition(":")
    return (
        bool(expected_version_separator and actual_version_separator)
        and expected_dataset_version == actual_dataset_version == dataset.dataset_version
        and expected_adjustment == actual_adjustment == dataset.adjustment
    )


def _verification_matches(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Compare immutable vector evidence without pinning the live global token."""

    return all(
        expected.get(key) == actual.get(key)
        for key in (
            "canonical_input_hash",
            "dataset_version",
            "catalog_hash",
            "calendar_hash",
            "coverage_hash",
        )
    )


def _identity_without_time(value: dict[str, Any]) -> bytes:
    return canonical_json({key: item for key, item in value.items() if key != "resolved_at"})


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@contextmanager
def _no_cache(evidence_root: Path, snapshot: ResolvedSnapshot, consumer: str):
    evidence_path = write_json(
        evidence_root / "cache_conversion_manifest.json",
        {
            "schema": "quant-research.cache-conversion.v1",
            "policy": "none",
            "authoritative": False,
            "source_snapshot_id": snapshot.snapshot_id,
            "source_input_hash": snapshot.dataset.input_hash if snapshot.dataset else None,
            "consumer": consumer,
            "transform_version": None,
            "output": None,
            "retained": False,
        },
    )
    yield CacheUse("none", None, None, evidence_path)
