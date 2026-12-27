from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from nautilus_trader.backtest.models import FeeModel
from nautilus_trader.model.currencies import CNY
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.objects import Money

from quant_runtime.adapters.data.markethub.model import CanonicalDataset
from quant_runtime.package import SignalSeriesUnavailable

CENT = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class FeeSpec:
    commission_rate: Decimal
    minimum_commission_cny: Decimal
    sell_stamp_duty_rate: Decimal
    currency_precision: int
    rounding_mode: str
    rounding_scope: str

    def validate(self) -> None:
        if self.currency_precision != 2:
            raise ValueError("formal fees require CNY cent precision")
        if self.rounding_mode != "half_away_from_zero" or self.rounding_scope != "per_fill":
            raise ValueError("formal fees require per-fill half-away-from-zero rounding")
        values = (
            self.commission_rate,
            self.minimum_commission_cny,
            self.sell_stamp_duty_rate,
        )
        if any(not value.is_finite() for value in values):
            raise ValueError("fee rates and minimum commission must be finite")
        if min(values) < 0:
            raise ValueError("fee rates and minimum commission must be non-negative")


@dataclass(frozen=True, slots=True)
class RuleState:
    limit_up: bool = False
    limit_down: bool = False
    suspended: bool = False
    has_bar: bool = True
    before_listing: bool = False
    after_delisting: bool = False


def calculate_fee(notional: Decimal, side: OrderSide, spec: FeeSpec) -> Decimal:
    commission = max(spec.minimum_commission_cny, notional * spec.commission_rate)
    if side == OrderSide.SELL:
        commission += notional * spec.sell_stamp_duty_rate
    return commission.quantize(CENT, rounding=ROUND_HALF_UP)


class AShareFeeModel(FeeModel):
    def __init__(self, spec: FeeSpec) -> None:
        super().__init__()
        self._spec = spec

    def get_commission(self, order, fill_qty, fill_px, instrument) -> Money:
        notional = fill_qty.as_decimal() * fill_px.as_decimal()
        return Money(calculate_fee(notional, order.side, self._spec), CNY)


class AShareRuleBook:
    """Execution rules on raw prices, plus the back-adjusted signal series.

    Execution reads only the raw bars.  ``signal_close`` is the one seam that
    serves the back-adjusted series, and it refuses rather than silently serving
    raw prices when the dataset cannot honestly carry that series.
    """

    def __init__(self, dataset: CanonicalDataset) -> None:
        self._adjustment = dataset.adjustment
        self._instruments = {item.instrument: item for item in dataset.instruments}
        self._bars = {item.identity: item for item in dataset.bars}

    @property
    def adjustment(self) -> str:
        """The price series this rule book's dataset carries."""

        return self._adjustment

    def signal_close(self, trading_day: date, instrument: str) -> Decimal:
        """Return the back-adjusted close for one instrument/day.

        ``hfq`` prices are the raw price scaled by the day's adjustment factor, so
        the series stays continuous across an ex-rights event while execution keeps
        filling at the raw price carried by the same bar.
        """

        if self._adjustment != "hfq":
            raise SignalSeriesUnavailable(
                f"dataset adjustment is {self._adjustment!r}; no back-adjusted signal series"
            )
        bar = self._bars.get((trading_day, instrument))
        if bar is None:
            raise SignalSeriesUnavailable(f"no daily bar for {trading_day} {instrument}")
        if bar.adj_factor is None:
            raise SignalSeriesUnavailable(
                f"back-adjusted bar lacks an adjustment factor: {trading_day} {instrument}"
            )
        return (bar.close * bar.adj_factor).quantize(
            self._instruments[instrument].tick_size, rounding=ROUND_HALF_UP
        )

    def state_for(
        self,
        trading_day: date,
        instrument: str,
        *,
        at_open: bool,
    ) -> RuleState:
        security = self._instruments[instrument]
        bar = self._bars.get((trading_day, instrument))
        if bar is None:
            return RuleState(
                has_bar=False,
                before_listing=security.list_date is not None and trading_day < security.list_date,
                after_delisting=(
                    security.delist_date is not None and trading_day >= security.delist_date
                ),
            )
        if bar.is_suspended:
            return RuleState(has_bar=True, suspended=True)
        band = getattr(bar, "price_band", None)
        if band is None:
            raise PriceBandUnavailable(
                f"daily price band is unavailable: {trading_day} {instrument}"
            )
        if band.status == "no_price_limit":
            return RuleState(has_bar=True)
        if band.status != "price_limits" or band.upper_limit is None or band.lower_limit is None:
            raise PriceBandUnavailable(f"daily price band is invalid: {trading_day} {instrument}")
        observed = bar.open if at_open else bar.close
        return RuleState(
            has_bar=True,
            limit_up=observed >= band.upper_limit,
            limit_down=observed <= band.lower_limit,
        )


class PriceBandUnavailable(RuntimeError):
    """The frozen daily row does not provide an execution-safe price band."""
