from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from quant_runtime.adapters.data.markethub.catalog import CanonicalInstrument
from quant_runtime.adapters.data.markethub.model import CanonicalBar


def _instrument() -> CanonicalInstrument:
    return CanonicalInstrument.from_catalog({"code": "600000", "exchange": "SHSE"})


def _row() -> dict[str, object]:
    return {
        "code": "600000",
        "trade_time": date(2026, 11, 19).isoformat(),
        "open": Decimal("10.00"),
        "high": Decimal("10.50"),
        "low": Decimal("9.50"),
        "close": Decimal("10.00"),
        "volume": Decimal("100"),
        "amount": Decimal("1000"),
        "pre_close": Decimal("10.00"),
        "is_suspended": False,
    }


def test_all_null_versioned_price_band_is_retained_as_a_data_gap() -> None:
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
    bar = CanonicalBar.from_markethub(row, {"600000": _instrument()}, dataset_version="daily-v1")

    assert bar.price_band is None
    assert bar.daily_is_st is True


def test_partial_missing_price_band_evidence_is_rejected() -> None:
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
        CanonicalBar.from_markethub(row, {"600000": _instrument()}, dataset_version="daily-v1")
