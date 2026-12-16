from __future__ import annotations

import re
import unicodedata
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
BEIJING_EXCHANGES = frozenset(
    {"BJ", "BSE", "BJSE", "XBEI", "XBSE", "北交所", "北京证券交易所", "BEIJING"}
)
HONG_KONG_EXCHANGES = frozenset(
    {
        "HK",
        "HKEX",
        "HKSE",
        "SEHK",
        "XHKG",
        "港交所",
        "港股",
        "香港",
        "香港交易所",
        "香港聯交所",
        "香港联交所",
        "HKG",
        "HONGKONG",
    }
)
_LABEL_FIELDS = (
    "market",
    "listing_board",
    "board",
    "share_class",
    "security_type",
    "asset_type",
    "asset_class",
    "instrument_type",
)
_SH_A = ("600", "601", "603", "605", "688")
_SZ_A = ("000", "001", "002", "003", "300", "301", "302")


def is_beijing_code(code: str) -> bool:
    return (
        len(code) == 6 and code.isascii() and code.isdigit() and code.startswith(("4", "8", "920"))
    )


def stock_prefix(code: str) -> str:
    """Return the venue only for an ordinary mainland A-share code."""
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        raise ValueError(f"invalid stock code {code!r}")
    if is_beijing_code(code):
        raise ValueError(f"Beijing stock {code!r} is outside the SH/SZ universe")
    if code.startswith(_SH_A):
        return "SH"
    if code != "000000" and code.startswith(_SZ_A):
        return "SZ"
    raise ValueError(f"stock {code!r} is outside the ordinary SH/SZ A-share universe")


def excluded_stock_label(value: object) -> bool:
    label = unicodedata.normalize("NFKC", str(value)).upper()
    parts = set(re.split(r"[\W_]+", label))
    return bool(parts & (BEIJING_EXCHANGES | HONG_KONG_EXCHANGES)) or bool(
        re.search(
            r"(?:^|[^A-Z])(?:[BH][ _-]*(?:股|SHARES?|STOCKS?)|CDR)(?![A-Z])"
            r"|存托凭证|HONG[ _-]*KONG|[沪深](?:市)?[ _-]*B(?![A-Z])",
            label,
        )
    )


def _compact_label(value: object) -> str:
    return re.sub(r"[\s_-]", "", unicodedata.normalize("NFKC", str(value)).upper())


def declared_stock_region(value: object) -> str | None:
    label = _compact_label(value)
    if label in {
        "沪市A股",
        "上海A股",
        "沪A",
        "沪A股",
        "上交所A股",
        "沪市B股",
        "沪B股",
        "沪B",
        "沪市B",
    }:
        return "SH"
    if label in {
        "深市A股",
        "深圳A股",
        "深A",
        "深A股",
        "深交所A股",
        "深市B股",
        "深B股",
        "深B",
        "深市B",
    }:
        return "SZ"
    if label in {"北交所A股", "京市A股", "北证A股"}:
        return "BJ"
    if label == "沪深A股":
        return "SHSZ"
    return None


def _identity_venues(row: dict[str, Any], code: str, *, catalog: bool) -> set[str]:
    venues = {
        str(row[k]).strip().upper() for k in ("exchange", "stock_market", "venue") if k in row
    }
    market = str(row.get("market", "")).strip().upper()
    # In the catalog, market is usually a board label, but may name an exchange.
    if ("market" in row and not catalog and not declared_stock_region(market)) or market in (
        EXCHANGE_TO_PREFIX.keys() | HONG_KONG_EXCHANGES | BEIJING_EXCHANGES
    ):
        venues.add(market)
    for field in _LABEL_FIELDS:
        if (
            field in row
            and (region := declared_stock_region(row[field]))
            and (region != "SHSZ" or not code.startswith(_SH_A + _SZ_A))
        ):
            venues.add(region)
    for field in ("ts_code", "symbol", "instrument", "raw_code", "code"):
        value = str(row.get(field) or "").strip().upper()
        if not value or value == code:
            continue
        if value.startswith(code + "."):
            venues.add(value[len(code) + 1 :])
        elif value.endswith("." + code):
            venues.add(value[: -(len(code) + 1)])
        else:
            # The caller must not filter a conflicting row as a known non-target.
            venues.add("INVALID")
    return venues


def _validate_labels(row: dict[str, Any], code: str, *, catalog: bool = False) -> None:
    venues = _identity_venues(row, code, catalog=catalog)
    if any(EXCHANGE_TO_PREFIX.get(v) != stock_prefix(code) for v in venues):
        raise ValueError(f"stock {code!r} disagrees with declared market or symbol")
    for name in _LABEL_FIELDS:
        value = row.get(name, "")
        if not value:
            continue
        if excluded_stock_label(value) or (
            name == "share_class"
            and unicodedata.normalize("NFKC", str(value)).strip().upper() in {"B", "H"}
        ):
            raise ValueError(f"stock disagrees with {name} {value!r}")


def excluded_delivery(row: dict[str, Any], *, catalog: bool = False) -> bool:
    """Skip known non-target instruments only. Keep contradictions for validation."""
    code = str(row.get("code", ""))
    venues = _identity_venues(row, code, catalog=catalog)
    if not code.isascii() or not code.isdigit():
        return False
    if is_beijing_code(code):
        return venues <= BEIJING_EXCHANGES
    # A legacy row that claims an A-share class cannot silently disappear.
    for field in _LABEL_FIELDS:
        if field not in row:
            continue
        label = _compact_label(row[field])
        if label in {
            "沪A",
            "深A",
            "A",
            "A股",
            "ASHARE",
            "ASHARES",
            "ASTOCK",
            "沪市A股",
            "深市A股",
            "沪深A股",
            "普通A股",
        } or label.endswith("A股"):
            return False
    if 1 <= len(code) <= 5:
        return (
            bool(venues) or (not catalog and len(code) in (4, 5))
        ) and venues <= HONG_KONG_EXCHANGES
    if len(code) != 6:
        return False
    if code.startswith(("900", "689")):
        expected = "SH"
    elif code.startswith(("200", "201")):
        expected = "SZ"
    else:
        return False
    return all(EXCHANGE_TO_PREFIX.get(v) == expected for v in venues)


def validate_stock_id(instrument: str) -> None:
    prefix, _, code = instrument.partition(".")
    if prefix != stock_prefix(code):
        raise ValueError(f"stock instrument disagrees with its market: {instrument!r}")


def validate_stock_row(row: dict[str, Any], code: str) -> None:
    """Some feeds omit market columns. When present they must agree with the stock."""
    stock_prefix(code)
    _validate_labels(row, code)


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
        if prefix != stock_prefix(code):
            raise ValueError(f"stock {code!r} disagrees with exchange {exchange!r}")
        _validate_labels(row, code, catalog=True)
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
            or self.currency != "CNY"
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
