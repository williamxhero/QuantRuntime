from __future__ import annotations

from datetime import date
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quant_runtime.adapters.data.markethub.cache import _bar, _cache_payloads
from quant_runtime.adapters.data.markethub.catalog import CanonicalInstrument
from quant_runtime.adapters.data.markethub.model import CanonicalBar, CanonicalDataset


def _row() -> dict:
    return {
        "code": "600000",
        "trade_time": "2026-11-19",
        "open": Decimal("10.00"),
        "high": Decimal("10.50"),
        "low": Decimal("9.50"),
        "close": Decimal("10.00"),
        "volume": Decimal("100"),
        "amount": Decimal("1000"),
        "pre_close": Decimal("10.00"),
        "is_suspended": False,
        "price_band_status": "price_limits",
        "upper_limit": Decimal("11.00"),
        "lower_limit": Decimal("9.00"),
        "source": "a_stock_data.tdx_md1",
        "source_evidence_sha256": "a" * 64,
    }


def _instrument() -> CanonicalInstrument:
    return CanonicalInstrument.from_catalog({"code": "600000", "exchange": "SHSE"})


def test_inline_band_is_bound_into_canonical_bar_and_hash() -> None:
    item = _instrument()
    old_row = {
        key: value
        for key, value in _row().items()
        if key
        not in {
            "price_band_status",
            "upper_limit",
            "lower_limit",
            "source",
            "source_evidence_sha256",
        }
    }
    old_bar = CanonicalBar.from_markethub(old_row, {item.raw_code: item})
    bar = CanonicalBar.from_markethub(
        _row(), {item.raw_code: item}, dataset_version="bands-2026-11-19"
    )

    assert bar.is_st is False
    assert bar.daily_is_st is None
    assert bar.price_band is not None
    assert bar.price_band.status == "price_limits"
    assert bar.price_band.upper_limit == Decimal("11.00")
    assert "price_band" not in old_bar.hash_record()
    assert old_bar.is_st is False
    assert old_bar.daily_is_st is None


@pytest.mark.parametrize(
    "change",
    [
        {"source": "unknown"},
        {"source_evidence_sha256": "not-a-sha"},
        {"upper_limit": Decimal("11.001")},
        {"high": Decimal("11.01")},
    ],
)
def test_invalid_inline_band_is_rejected(change: dict) -> None:
    row = {**_row(), **change}
    with pytest.raises(ValueError):
        CanonicalBar.from_markethub(row, {"600000": _instrument()}, dataset_version="daily-v1")


def test_band_requires_dataset_version() -> None:
    with pytest.raises(ValueError, match="dataset_version"):
        CanonicalBar.from_markethub(_row(), {"600000": _instrument()})


def test_version_bound_all_null_band_remains_a_missing_fact() -> None:
    row = {
        **_row(),
        "price_band_status": None,
        "upper_limit": None,
        "lower_limit": None,
        "source": None,
        "source_evidence_sha256": None,
        "price_band_dataset_version": "daily-v1",
        "daily_is_st": True,
    }
    bar = CanonicalBar.from_markethub(
        row, {"600000": _instrument()}, dataset_version="daily-v1"
    )
    assert bar.price_band is None
    assert bar.daily_is_st is True


def test_partial_missing_band_evidence_is_rejected() -> None:
    row = {
        **_row(),
        "price_band_status": None,
        "upper_limit": None,
        "lower_limit": None,
        "source": "a_stock_data.tdx_md1",
        "source_evidence_sha256": None,
        "price_band_dataset_version": "daily-v1",
    }
    with pytest.raises(ValueError, match="partial missing"):
        CanonicalBar.from_markethub(
            row, {"600000": _instrument()}, dataset_version="daily-v1"
        )


def test_band_survives_canonical_cache_round_trip() -> None:
    item = _instrument()
    bar = CanonicalBar.from_markethub(_row(), {item.raw_code: item}, dataset_version="daily-v1")
    dataset = CanonicalDataset(
        data_version="market-v1",
        dataset_version="daily-v1",
        timezone="Asia/Shanghai",
        instruments=(item,),
        trading_days=(date(2026, 11, 19),),
        bars=(bar,),
    )
    parquet = pq.read_table(pa.BufferReader(_cache_payloads(dataset)["bars.parquet"]))
    restored = _bar(parquet.to_pylist()[0])

    assert restored.price_band == bar.price_band
