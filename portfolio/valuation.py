"""Portfolio valuation in one base currency.

Equity is what the portfolio would be worth if every position were closed at
its mark: cash plus the market value of the positions. Cash alone is not
equity, and neither is cash plus profit, because buying an asset moves value
from cash into the position without changing what the portfolio is worth.

The valuation is derived from the positions themselves, not from any exposure
figures carried on the snapshot, so a snapshot cannot report one thing and be
valued as another.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from packages.domain import PortfolioSnapshot, Position
from packages.domain.instruments import InstrumentRegistry
from packages.domain.base import require_non_empty


class PortfolioValuationError(ValueError):
    """Raised when a portfolio cannot be valued without guessing."""


@dataclass(frozen=True)
class PortfolioValuation:
    base_currency: str
    cash_value: Decimal
    positions_value: Decimal
    equity: Decimal
    gross_exposure: Decimal
    net_exposure: Decimal
    exposure_by_symbol: Mapping[str, Decimal]
    gross_exposure_by_venue: Mapping[str, Decimal]
    quantity_by_symbol: Mapping[str, Decimal]
    cash_by_asset: Mapping[str, Decimal]

    def symbol_exposure(self, symbol: str) -> Decimal:
        return self.exposure_by_symbol.get(symbol, Decimal("0"))

    def venue_gross_exposure(self, venue: str) -> Decimal:
        return self.gross_exposure_by_venue.get(venue, Decimal("0"))

    def symbol_quantity(self, symbol: str) -> Decimal:
        return self.quantity_by_symbol.get(symbol, Decimal("0"))

    def cash(self, asset: str) -> Decimal:
        return self.cash_by_asset.get(asset, Decimal("0"))


def quote_asset(symbol: str, base_currency: str) -> str:
    """Asset a symbol is priced in: ``BTC/USDT`` is priced in ``USDT``."""

    if "/" not in symbol:
        return base_currency
    quote = symbol.rsplit("/", 1)[1].split(":", 1)[0].strip()
    if not quote:
        raise PortfolioValuationError(f"symbol has no quote asset: {symbol}")
    return quote


def conversion_rate(asset: str, base_currency: str, fx_rates: Mapping[str, Decimal] | None) -> Decimal:
    """Units of base currency per unit of ``asset``. Missing rates are an error."""

    if asset == base_currency:
        return Decimal("1")
    rate = (fx_rates or {}).get(asset)
    if rate is None:
        raise PortfolioValuationError(f"missing conversion rate from {asset} to {base_currency}")
    if not isinstance(rate, Decimal) or not rate.is_finite() or rate <= Decimal("0"):
        raise PortfolioValuationError(f"conversion rate for {asset} must be a positive finite Decimal")
    return rate


def position_market_value(position: Position) -> Decimal:
    """Signed market value in the position's quote asset.

    ``unrealized = (mark - entry) * quantity``, so ``quantity * mark`` equals
    ``quantity * entry + unrealized``. A short position has a negative value.
    """

    return position.quantity * position.average_entry_price + position.unrealized_pnl


def value_portfolio(
    snapshot: PortfolioSnapshot,
    *,
    base_currency: str,
    fx_rates: Mapping[str, Decimal] | None = None,
    instruments: InstrumentRegistry | None = None,
) -> PortfolioValuation:
    """Value a snapshot in ``base_currency``, failing closed on a missing rate.

    With ``instruments``, every position must have a registered definition.
    Exposure is scaled by the contract multiplier. A spot position is an asset
    that was paid for, so its whole market value counts towards equity; a
    derivative position was not paid for, so only its unrealised profit or loss
    does. Without ``instruments`` every position is treated as spot.
    """

    require_non_empty(base_currency, "base_currency")

    cash_by_asset: dict[str, Decimal] = {}
    cash_value = Decimal("0")
    for balance in snapshot.balances:
        cash_by_asset[balance.asset] = cash_by_asset.get(balance.asset, Decimal("0")) + balance.total
        cash_value += balance.total * conversion_rate(balance.asset, base_currency, fx_rates)

    exposure_by_symbol: dict[str, Decimal] = {}
    gross_by_venue: dict[str, Decimal] = {}
    quantity_by_symbol: dict[str, Decimal] = {}
    equity_contribution = Decimal("0")
    for position in snapshot.positions:
        symbol = position.symbol.value
        multiplier = Decimal("1")
        quote = quote_asset(symbol, base_currency)
        is_spot = True
        if instruments is not None:
            instrument = instruments.find(symbol, position.venue.value)
            if instrument is None:
                raise PortfolioValuationError(f"position in an unregistered instrument: {symbol}@{position.venue.value}")
            multiplier = instrument.contract_multiplier
            quote = instrument.quote_asset
            is_spot = instrument.is_spot
        rate = conversion_rate(quote, base_currency, fx_rates)
        value = position_market_value(position) * multiplier * rate
        equity_contribution += value if is_spot else position.unrealized_pnl * multiplier * rate
        exposure_by_symbol[symbol] = exposure_by_symbol.get(symbol, Decimal("0")) + value
        quantity_by_symbol[symbol] = quantity_by_symbol.get(symbol, Decimal("0")) + position.quantity
        venue = position.venue.value
        # Gross per venue: a long and a short on the same venue are both at
        # risk there, so they add up instead of cancelling out.
        gross_by_venue[venue] = gross_by_venue.get(venue, Decimal("0")) + abs(value)

    net_exposure = sum(exposure_by_symbol.values(), Decimal("0"))
    return PortfolioValuation(
        base_currency=base_currency,
        cash_value=cash_value,
        positions_value=equity_contribution,
        equity=cash_value + equity_contribution,
        gross_exposure=sum((abs(value) for value in exposure_by_symbol.values()), Decimal("0")),
        net_exposure=net_exposure,
        exposure_by_symbol=dict(sorted(exposure_by_symbol.items())),
        gross_exposure_by_venue=dict(sorted(gross_by_venue.items())),
        quantity_by_symbol=dict(sorted(quantity_by_symbol.items())),
        cash_by_asset=dict(sorted(cash_by_asset.items())),
    )
