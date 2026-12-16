from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from .catalog import excluded_stock_label, validate_stock_id

# The daily-window contract serves raw OHLC plus an optional per-row cumulative
# factor, which is exactly hfq (raw x factor). It has no frozen base-date factor, so
# qfq cannot be served and must not silently degrade to raw prices.
DAILY_ADJUSTMENTS = ("none", "hfq")


def validate_adjustment(frequency: str, adjustment: str) -> None:
    """Refuse an adjustment label this frequency cannot honestly serve."""

    if adjustment == "":
        raise ValueError("snapshot adjustment must be an explicit label")
    if frequency == "1d" and adjustment not in DAILY_ADJUSTMENTS:
        raise ValueError(f"daily snapshots support adjustment 'none' or 'hfq' (got {adjustment!r})")


@dataclass(frozen=True, slots=True)
class PartialFuturesPublication:
    dataset_id: str
    dataset_version: str
    partial_completeness_revision: str
    generation_pin: str

    @classmethod
    def from_dict(cls, value: Any) -> PartialFuturesPublication:
        if not isinstance(value, dict) or set(value) != {
            "dataset_id",
            "dataset_version",
            "partial_completeness_revision",
            "generation_pin",
        }:
            raise ValueError("partial futures publication requires exactly four frozen identities")
        result = cls(**{key: str(item) for key, item in value.items()})
        if not all(
            (
                result.dataset_id,
                result.dataset_version,
                result.partial_completeness_revision,
                result.generation_pin,
            )
        ):
            raise ValueError("partial futures publication identities cannot be empty")
        return result

    def as_dict(self) -> dict[str, str]:
        return {
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "partial_completeness_revision": self.partial_completeness_revision,
            "generation_pin": self.generation_pin,
        }


@dataclass(frozen=True, slots=True)
class SnapshotRequest:
    adapter: str
    snapshot_mode: str
    trust_policy: str
    local_cache: str
    endpoint_contract: str
    base_url: str
    instruments: tuple[str, ...]
    start: date
    end: date
    frequency: str
    adjustment: str
    calendar: str
    contract_mapping: str | None
    partial_publication: PartialFuturesPublication | None = None

    def __post_init__(self) -> None:
        # Types not caught elsewhere still cannot produce a mislabelled price series.
        validate_adjustment(self.frequency, self.adjustment)
        if self.frequency == "1d":
            if excluded_stock_label(self.calendar):
                raise ValueError("invalid A-share calendar")
            for instrument in self.instruments:
                validate_stock_id(instrument)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> SnapshotRequest:
        query = value.get("query")
        if not isinstance(query, dict):
            raise ValueError("data.query must be an object")
        request = cls(
            adapter=str(value.get("adapter", "markethub")),
            snapshot_mode=str(value.get("snapshot_mode", "reference")),
            trust_policy=str(value.get("trust_policy", "assumed_immutable")),
            local_cache=str(value.get("local_cache", "none")),
            endpoint_contract=str(value.get("endpoint_contract", "v2")),
            base_url=str(value.get("base_url", "http://yosef-server:8803")).rstrip("/"),
            instruments=tuple(str(item) for item in query.get("instruments", [])),
            start=date.fromisoformat(str(query.get("start", ""))),
            end=date.fromisoformat(str(query.get("end", ""))),
            frequency=str(query.get("frequency", "1d")),
            adjustment=str(query.get("adjustment") or "none"),
            calendar=str(query.get("calendar", "cn-equity-v1")),
            contract_mapping=(
                str(query["contract_mapping"]) if query.get("contract_mapping") else None
            ),
            partial_publication=(
                PartialFuturesPublication.from_dict(value["partial_publication"])
                if value.get("partial_publication") is not None
                else None
            ),
        )
        request.validate()
        return request

    def validate(self) -> None:
        if self.adapter != "markethub":
            raise ValueError("MarketHub is the only production data adapter")
        if self.snapshot_mode not in {"reference", "materialized"}:
            raise ValueError("snapshot_mode must be reference or materialized")
        if self.trust_policy not in {"assumed_immutable", "verified_immutable", "mutable"}:
            raise ValueError("invalid trust_policy")
        if self.local_cache not in {"none", "ephemeral", "persistent"}:
            raise ValueError("invalid local_cache")
        validate_adjustment(self.frequency, self.adjustment)
        if self.start > self.end or not self.instruments:
            raise ValueError("snapshot query requires instruments and an ordered date range")
        if len(self.instruments) != len(set(self.instruments)):
            raise ValueError("snapshot instruments must be unique")
        if self.frequency == "1d":
            if self.instruments != tuple(sorted(self.instruments)):
                raise ValueError("daily snapshot instruments must be canonical-order sorted")
            if self.contract_mapping is not None:
                raise ValueError("daily snapshots do not accept a futures contract mapping")
        elif self.frequency == "1m":
            if self.contract_mapping not in {
                "back_adjusted_continuous",
                "main_continuous",
            }:
                raise ValueError("futures 1m snapshot requires a supported contract_mapping")
            if (
                self.contract_mapping == "back_adjusted_continuous"
                and self.adjustment != "back_adjusted"
            ):
                raise ValueError(
                    "back-adjusted futures snapshots require adjustment='back_adjusted'"
                )
            if (
                self.partial_publication is not None
                and self.endpoint_contract != "futures-1m-partial-v1"
            ):
                raise ValueError(
                    "partial futures snapshots require endpoint_contract='futures-1m-partial-v1'"
                )
        else:
            raise ValueError(f"unsupported MarketHub frequency {self.frequency!r}")
        if self.snapshot_mode == "materialized" and self.trust_policy == "mutable":
            raise ValueError("materialized snapshots cannot be mutable")

    def identity_payload(self) -> dict[str, Any]:
        return {
            "schema": "strategy-workspace.market-snapshot-request.v1",
            "source": {
                "adapter": self.adapter,
                "endpoint_contract": self.endpoint_contract,
                "base_url": self.base_url,
                **(
                    {"partial_publication": self.partial_publication.as_dict()}
                    if self.partial_publication is not None
                    else {}
                ),
            },
            "query": {
                "instruments": list(self.instruments),
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
                "frequency": self.frequency,
                "adjustment": self.adjustment,
            },
            "calendar": self.calendar,
            "contract_mapping": self.contract_mapping,
        }

    @classmethod
    def from_manifest(cls, value: dict[str, Any]) -> SnapshotRequest:
        source = value.get("source")
        query = value.get("query")
        if not isinstance(source, dict) or not isinstance(query, dict):
            raise ValueError("snapshot manifest lacks source or query")
        return cls.from_dict(
            {
                "adapter": source.get("adapter"),
                "snapshot_mode": value.get("mode"),
                "trust_policy": value.get("trust_policy", "verified_immutable"),
                "local_cache": "none",
                "endpoint_contract": source.get("endpoint_contract"),
                "base_url": source.get("base_url"),
                "partial_publication": source.get("partial_publication"),
                "query": {
                    **query,
                    "calendar": value.get("calendar", "cn-equity-v1"),
                    "contract_mapping": value.get("contract_mapping"),
                },
            }
        )


def validate_snapshot_manifest(value: dict[str, Any]) -> None:
    mode = value.get("mode")
    if mode not in {"reference", "materialized"}:
        raise ValueError("snapshot manifest mode must be reference or materialized")
    snapshot_id = value.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id.startswith("sha256:"):
        raise ValueError("snapshot manifest requires a sha256 identity")
    if not isinstance(value.get("source"), dict) or not isinstance(value.get("query"), dict):
        raise ValueError("snapshot manifest requires source and query objects")
    if value["query"].get("frequency", "1d") != "1m":
        if excluded_stock_label(value.get("calendar")) or excluded_stock_label(
            value["query"].get("calendar")
        ):
            raise ValueError("invalid A-share calendar")
        instruments = value["query"].get("instruments")
        if not isinstance(instruments, list) or not instruments:
            raise ValueError("daily snapshot manifest requires instruments")
        for instrument in instruments:
            if not isinstance(instrument, str):
                raise ValueError("invalid daily snapshot instrument")
            validate_stock_id(instrument)
