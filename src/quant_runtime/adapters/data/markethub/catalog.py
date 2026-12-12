from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from quant_runtime.artifacts import normalize_decimal

EXCHANGE_TO_PREFIX = {
    "SH": "SH",
    "SHSE": "SH",
    "SSE": "SH",
    "XSHG": "SH",
    "SZ": "SZ",
    "SZSE": "SZ",
    "XSHE": "SZ",
}
PREFIX_TO_EXCHANGE = {"SH": "SHSE", "SZ": "SZSE"}
BEIJING_EXCHANGES = frozenset({"BJ", "BSE", "BJSE"})


def is_beijing_code(code: str) -> bool:
    return (
        len(code) == 6 and code.isascii() and code.isdigit() and code.startswith(("4", "8", "920"))
    )


def stock_prefix(code: str) -> str:
    """Use the MarketHub stock-code convention, including pre-migration Beijing codes."""
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError(f"invalid stock code {code!r}")
    if is_beijing_code(code):
        raise ValueError(f"Beijing stock {code!r} is outside the SH/SZ universe")
    return "SH" if code.startswith(("5", "6", "9")) else "SZ"


def validate_stock_id(instrument: str) -> None:
    prefix, _, code = instrument.partition(".")
    if prefix != stock_prefix(code):
        raise ValueError(f"stock instrument disagrees with its market: {instrument!r}")


def validate_stock_row(row: dict[str, Any], code: str) -> None:
    """Some feeds omit market columns. When present they must agree with the stock."""
    prefix = stock_prefix(code)
    for field in ("market", "exchange"):
        if field in row:
            market = str(row[field]).upper()
            if EXCHANGE_TO_PREFIX.get(market, market) != prefix:
                raise ValueError(f"stock {code!r} disagrees with {field} {market!r}")


@dataclass(frozen=True, slots=True)
class CanonicalInstrument:
    instrument: str
    raw_code: str
    exchange: str
    currency: str
    price_precision: int
    tick_size: Decimal
    lot_size: int
    list_date: date | None
    delist_date: date | None
    is_st: bool = False

    @classmethod
    def from_catalog(cls, row: dict[str, Any]) -> CanonicalInstrument:
        code = str(row.get("code", ""))
        exchange = str(row.get("exchange", "")).strip().upper()
        try:
            prefix = EXCHANGE_TO_PREFIX[exchange]
        except KeyError as exc:
            raise ValueError(f"unsupported exchange {exchange!r}") from exc
        # In the catalog, "market" is a board label, not the exchange.
        if prefix != stock_prefix(code):
            raise ValueError(f"stock {code!r} disagrees with exchange {exchange!r}")
        return cls(
            instrument=f"{prefix}.{code}",
            raw_code=code,
            exchange=PREFIX_TO_EXCHANGE[prefix],
            currency="CNY",
            price_precision=2,
            tick_size=Decimal("0.01"),
            lot_size=100,
            list_date=_optional_date(row.get("list_date")),
            delist_date=_optional_date(row.get("delist_date")),
            is_st=bool(row.get("is_st", False)),
        )

    def validate_identity(self) -> None:
        prefix = stock_prefix(self.raw_code)
        if (
            self.instrument != f"{prefix}.{self.raw_code}"
            or self.exchange != PREFIX_TO_EXCHANGE[prefix]
        ):
            raise ValueError(f"inconsistent stock catalog identity: {self.instrument!r}")

    def hash_record(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "delist_date": self.delist_date.isoformat() if self.delist_date else None,
            "exchange": self.exchange,
            "instrument": self.instrument,
            "is_st": self.is_st,
            "list_date": self.list_date.isoformat() if self.list_date else None,
            "lot_size": self.lot_size,
            "price_precision": self.price_precision,
            "raw_code": self.raw_code,
            "tick_size": normalize_decimal(self.tick_size),
        }


def _optional_date(value: Any) -> date | None:
    if value is None or not str(value).strip():
        return None
    return date.fromisoformat(str(value))
