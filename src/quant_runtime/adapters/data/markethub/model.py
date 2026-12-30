from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Any

from quant_runtime.artifacts import canonical_json, normalize_decimal

from .catalog import CanonicalInstrument, validate_stock_row


@dataclass(frozen=True, slots=True)
class PriceBand:
    status: str
    upper_limit: Decimal | None
    lower_limit: Decimal | None
    source: str
    source_evidence_sha256: str
    dataset_version: str

    def hash_record(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "upper_limit": normalize_decimal(self.upper_limit)
            if self.upper_limit is not None
            else None,
            "lower_limit": normalize_decimal(self.lower_limit)
            if self.lower_limit is not None
            else None,
            "source": self.source,
            "source_evidence_sha256": self.source_evidence_sha256,
            "dataset_version": self.dataset_version,
        }

    def validate(self, bar: Any) -> None:
        if self.source != "a_stock_data.tdx_md1" or not re.fullmatch(
            r"[0-9a-f]{64}", self.source_evidence_sha256
        ):
            raise ValueError(f"invalid price-band provenance: {bar.identity}")
        if self.status == "price_limits":
            if self.upper_limit is None or self.lower_limit is None:
                raise ValueError(f"limited band lacks prices: {bar.identity}")
            if (
                self.upper_limit <= self.lower_limit
                or self.lower_limit <= 0
                or self.upper_limit.as_tuple().exponent < -2
                or self.lower_limit.as_tuple().exponent < -2
            ):
                raise ValueError(f"invalid price-band ticks: {bar.identity}")
            if bar.low < self.lower_limit or bar.high > self.upper_limit:
                raise ValueError(f"OHLC outside published price band: {bar.identity}")
        elif (
            self.status != "no_price_limit"
            or self.upper_limit is not None
            or self.lower_limit is not None
        ):
            raise ValueError(f"invalid price band: {bar.identity}")


@dataclass(frozen=True, slots=True)
class CanonicalBar:
    trading_day: date
    instrument: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    amount: Decimal
    pre_close: Decimal
    is_suspended: bool
    is_st: bool
    adj_factor: Decimal | None = None
    price_band: PriceBand | None = None
    daily_is_st: bool | None = None

    @classmethod
    def from_markethub(
        cls,
        row: dict[str, Any],
        instrument_by_code: dict[str, CanonicalInstrument],
        *,
        dataset_version: str | None = None,
        require_adj_factor: bool = False,
    ) -> CanonicalBar:
        code = str(row.get("code", ""))
        try:
            instrument = instrument_by_code[code]
        except KeyError as exc:
            raise ValueError(f"bar has unknown code {code!r}") from exc
        validate_stock_row(row, code)
        suspended = bool(row.get("is_suspended", False))
        pre_close = _decimal(row.get("pre_close"))
        fallback = pre_close if suspended else None
        # The factor is attributed only when it was explicitly requested, so an
        # unadjusted snapshot never carries one and a requested one never zero-fills.
        adj_factor = None
        if require_adj_factor:
            raw_factor = row.get("adj_factor")
            if raw_factor is None:
                raise ValueError(f"back-adjusted row lacks an adjustment factor: {code!r}")
            adj_factor = _decimal(raw_factor)
        trade_day = date.fromisoformat(str(row["trade_time"]))
        price_band = _price_band(row, dataset_version, code, trade_day)
        daily_is_st_value = row.get("daily_is_st")
        if daily_is_st_value is not None and type(daily_is_st_value) is not bool:
            raise ValueError(f"daily_is_st must be a boolean for {code} on {trade_day}")
        row_is_st = row.get("is_st")
        if row_is_st is not None and type(row_is_st) is not bool:
            raise ValueError(f"is_st must be a boolean for {code} on {trade_day}")
        if (
            daily_is_st_value is not None
            and row_is_st is not None
            and daily_is_st_value != row_is_st
        ):
            raise ValueError(f"conflicting daily ST fields for {code} on {trade_day}")
        result = cls(
            trading_day=trade_day,
            instrument=instrument.instrument,
            open=_decimal(row.get("open"), fallback=fallback),
            high=_decimal(row.get("high"), fallback=fallback),
            low=_decimal(row.get("low"), fallback=fallback),
            close=_decimal(row.get("close"), fallback=fallback),
            volume=_decimal(row.get("volume"), fallback=Decimal(0) if suspended else None),
            amount=_decimal(row.get("amount"), fallback=Decimal(0) if suspended else None),
            pre_close=pre_close,
            is_suspended=suspended,
            is_st=(
                daily_is_st_value
                if daily_is_st_value is not None
                else row_is_st
                if row_is_st is not None
                else instrument.is_st
            ),
            adj_factor=adj_factor,
            price_band=price_band,
            daily_is_st=daily_is_st_value,
        )
        result.validate()
        return result

    @property
    def identity(self) -> tuple[date, str]:
        return self.trading_day, self.instrument

    def validate(self) -> None:
        values = (
            self.open,
            self.high,
            self.low,
            self.close,
            self.volume,
            self.amount,
            self.pre_close,
        )
        if any(not value.is_finite() for value in values):
            raise ValueError(f"non-finite daily row: {self.identity}")
        if self.adj_factor is not None and (
            not self.adj_factor.is_finite() or self.adj_factor <= 0
        ):
            raise ValueError(f"invalid adjustment factor: {self.identity}")
        if self.volume < 0 or self.amount < 0 or self.pre_close <= 0:
            raise ValueError(f"invalid volume, amount, or pre_close: {self.identity}")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ValueError(f"non-positive price: {self.identity}")
        if self.high < max(self.open, self.low, self.close):
            raise ValueError(f"high below OHLC member: {self.identity}")
        if self.low > min(self.open, self.high, self.close):
            raise ValueError(f"low above OHLC member: {self.identity}")
        if self.price_band is not None:
            self.price_band.validate(self)

    def hash_record(self) -> dict[str, Any]:
        result = {
            "amount": normalize_decimal(self.amount),
            "close": normalize_decimal(self.close),
            "high": normalize_decimal(self.high),
            "instrument": self.instrument,
            "is_st": self.is_st,
            "is_suspended": self.is_suspended,
            "low": normalize_decimal(self.low),
            "open": normalize_decimal(self.open),
            "pre_close": normalize_decimal(self.pre_close),
            "trading_day": self.trading_day.isoformat(),
            "volume": normalize_decimal(self.volume),
        }
        if self.adj_factor is not None:
            result["adj_factor"] = normalize_decimal(self.adj_factor)
        if self.daily_is_st is not None or self.price_band is not None:
            result["daily_is_st"] = self.daily_is_st
        if self.price_band is not None:
            result["price_band"] = self.price_band.hash_record()
        return result


def _price_band(
    row: dict[str, Any], dataset_version: str | None, code: str, trading_day: date
) -> PriceBand | None:
    keys = (
        "price_band_status",
        "upper_limit",
        "lower_limit",
        "source",
        "source_evidence_sha256",
    )
    if not any(key in row for key in keys):
        return None
    if any(key not in row for key in keys):
        raise ValueError(f"incomplete price-band publication for {code} on {trading_day}")
    if not dataset_version:
        raise ValueError("price-band data requires the pinned dataset_version")
    row_version = row.get("price_band_dataset_version")
    if row_version is not None and str(row_version) != dataset_version:
        raise ValueError(f"price-band version mismatch for {code} on {trading_day}")
    status_value = row.get("price_band_status")
    upper_raw, lower_raw = row.get("upper_limit"), row.get("lower_limit")
    source_value, evidence_value = row.get("source"), row.get("source_evidence_sha256")
    if status_value is None:
        if any(value is not None for value in (upper_raw, lower_raw, source_value, evidence_value)):
            raise ValueError(f"partial missing price-band evidence for {code} on {trading_day}")
        return None
    status = str(status_value)
    source = str(source_value or "").strip()
    evidence = str(evidence_value or "")
    if source != "a_stock_data.tdx_md1":
        raise ValueError(f"unsupported price-band source {source!r} for {code} on {trading_day}")
    if not re.fullmatch(r"[0-9a-f]{64}", evidence):
        raise ValueError(f"invalid price-band source evidence sha256 for {code} on {trading_day}")
    if status == "no_price_limit":
        if upper_raw is not None or lower_raw is not None:
            raise ValueError(f"unlimited band has limit prices for {code} on {trading_day}")
        upper = lower = None
    elif status == "price_limits":
        if upper_raw is None or lower_raw is None:
            raise ValueError(f"limited band lacks prices for {code} on {trading_day}")
        upper, lower = _decimal(upper_raw), _decimal(lower_raw)
        if upper <= 0 or lower <= 0 or upper <= lower:
            raise ValueError(f"invalid price limits for {code} on {trading_day}")
        if upper.as_tuple().exponent < -2 or lower.as_tuple().exponent < -2:
            raise ValueError(
                f"price limits must have two decimal places for {code} on {trading_day}"
            )
    else:
        raise ValueError(f"unsupported price-band status {status!r}")
    return PriceBand(status, upper, lower, source, evidence, dataset_version)


@dataclass(frozen=True, slots=True)
class CanonicalDataset:
    data_version: str
    dataset_version: str
    timezone: str
    instruments: tuple[CanonicalInstrument, ...]
    trading_days: tuple[date, ...]
    bars: tuple[CanonicalBar, ...]
    adjustment: str = "none"

    def validate(self) -> None:
        if not self.data_version or not self.dataset_version:
            raise ValueError("canonical dataset requires both version identities")
        if self.timezone != "Asia/Shanghai":
            raise ValueError(f"unexpected timezone {self.timezone!r}")
        for item in self.instruments:
            item.validate_identity()
        if not _strictly_increasing(item.instrument for item in self.instruments):
            raise ValueError("instruments are duplicated or out of canonical order")
        if not _strictly_increasing(iter(self.trading_days)):
            raise ValueError("trading days are duplicated or out of order")
        if not _strictly_increasing(item.identity for item in self.bars):
            raise ValueError("bars are duplicated or out of canonical order")
        instruments = {item.instrument: item for item in self.instruments}
        trading_days = set(self.trading_days)
        for bar in self.bars:
            bar.validate()
            item = instruments.get(bar.instrument)
            if item is None:
                raise ValueError("bar references an unknown instrument")
            if (item.list_date is not None and bar.trading_day < item.list_date) or (
                item.delist_date is not None and bar.trading_day >= item.delist_date
            ):
                raise ValueError(f"bar outside listing interval: {bar.identity}")
            if (
                bar.price_band is not None
                and bar.price_band.dataset_version != self.dataset_version
            ):
                raise ValueError(f"price band belongs to another dataset version: {bar.identity}")
        if any(item.trading_day not in trading_days for item in self.bars):
            raise ValueError("bar falls outside the canonical trading calendar")
        if self.adjustment == "none":
            if any(item.adj_factor is not None for item in self.bars):
                raise ValueError("unadjusted dataset carries an adjustment factor")
        elif self.adjustment == "hfq":
            if any(item.adj_factor is None for item in self.bars):
                raise ValueError("back-adjusted dataset is missing an adjustment factor")
        else:
            raise ValueError(f"unsupported daily adjustment {self.adjustment!r}")

    @property
    def reference_revision(self) -> str:
        revision = f"{self.data_version}:{self.dataset_version}"
        if self.adjustment != "none":
            revision += f";adjustment:{self.adjustment}"
        return revision

    @property
    def input_hash(self) -> str:
        self.validate()
        value = {
            "schema": "quant-runtime.canonical-daily.v1",
            # data_version is the live MarketHub-wide health token.  It may
            # advance for unrelated datasets while this published daily vector
            # remains immutable, so it is recorded in the manifest but is not
            # part of the canonical content identity.
            "dataset_id": "stock_daily_1d",
            "dataset_version": self.dataset_version,
            "timezone": self.timezone,
            "instruments": [item.hash_record() for item in self.instruments],
            "trading_days": [item.isoformat() for item in self.trading_days],
            "bars": [item.hash_record() for item in self.bars],
            **({"adjustment": self.adjustment} if self.adjustment != "none" else {}),
        }
        return sha256(canonical_json(value)).hexdigest()


def _decimal(value: Any, *, fallback: Decimal | None = None) -> Decimal:
    if value is None:
        if fallback is None:
            raise ValueError("required daily numeric value is null")
        return fallback
    result = value if isinstance(value, Decimal) else Decimal(str(value))
    if not result.is_finite():
        raise ValueError(f"non-finite daily numeric value {value!r}")
    return result


def _strictly_increasing(values: Iterable[Any]) -> bool:
    iterator = iter(values)
    try:
        previous = next(iterator)
    except StopIteration:
        return True
    for current in iterator:
        if current <= previous:
            return False
        previous = current
    return True
