"""Instrument definitions: what one unit of an order actually is.

A symbol alone does not say how much an order is worth. One contract of a
future can stand for a fraction of a coin or for a hundred barrels; venues
accept prices only on a tick grid and quantities only in whole lots; a spot
purchase is paid in full while a derivative only posts margin. Treating every
instrument as ``quantity x price`` is right for spot and wrong for the rest.

An ``Instrument`` carries those facts and an ``InstrumentRegistry`` is the one
place they are looked up. A symbol that is not registered has no definition, so
nothing can be sized or approved for it.

Only linear instruments are modelled: notional = quantity x price x multiplier.
Inverse contracts (settled in the base asset) are not supported and must not be
registered as if they were linear.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from enum import Enum

from .base import (
    DomainModelError,
    SerializableModel,
    require_aware_datetime,
    require_decimal,
    require_non_empty,
    require_non_negative,
    require_positive,
)
from .market_data import Symbol, Venue


class InstrumentError(DomainModelError):
    """Raised when an instrument definition or a lookup is invalid."""


class UnknownInstrumentError(InstrumentError):
    """Raised when a symbol has no registered definition on a venue."""


class InstrumentType(str, Enum):
    SPOT = "SPOT"
    PERPETUAL = "PERPETUAL"
    FUTURE = "FUTURE"
    OPTION = "OPTION"


DATED_TYPES = frozenset({InstrumentType.FUTURE, InstrumentType.OPTION})


def _is_multiple(value: Decimal, step: Decimal) -> bool:
    return value % step == Decimal("0")


@dataclass(frozen=True)
class Instrument(SerializableModel):
    symbol: Symbol
    venue: Venue
    instrument_type: InstrumentType
    base_asset: str
    quote_asset: str
    tick_size: Decimal
    lot_size: Decimal
    min_quantity: Decimal
    contract_multiplier: Decimal = Decimal("1")
    min_notional: Decimal = Decimal("0")
    max_quantity: Decimal | None = None
    initial_margin_fraction: Decimal = Decimal("1")
    maintenance_margin_fraction: Decimal = Decimal("1")
    expires_at: datetime | None = None
    tradable: bool = True

    def __post_init__(self) -> None:
        require_non_empty(self.base_asset, "base_asset")
        require_non_empty(self.quote_asset, "quote_asset")
        require_positive(self.tick_size, "tick_size")
        require_positive(self.lot_size, "lot_size")
        require_positive(self.min_quantity, "min_quantity")
        require_positive(self.contract_multiplier, "contract_multiplier")
        require_non_negative(self.min_notional, "min_notional")
        if not _is_multiple(self.min_quantity, self.lot_size):
            raise InstrumentError("min_quantity must be a multiple of lot_size")
        if self.max_quantity is not None:
            require_positive(self.max_quantity, "max_quantity")
            if self.max_quantity < self.min_quantity:
                raise InstrumentError("max_quantity must not be below min_quantity")
            if not _is_multiple(self.max_quantity, self.lot_size):
                raise InstrumentError("max_quantity must be a multiple of lot_size")

        for name in ("initial_margin_fraction", "maintenance_margin_fraction"):
            fraction = require_decimal(getattr(self, name), name)
            if not (Decimal("0") < fraction <= Decimal("1")):
                raise InstrumentError(f"{name} must be in (0, 1]")
        if self.maintenance_margin_fraction > self.initial_margin_fraction:
            raise InstrumentError("maintenance margin must not exceed initial margin")

        if self.instrument_type is InstrumentType.SPOT:
            if self.contract_multiplier != Decimal("1"):
                raise InstrumentError("a spot instrument has a contract multiplier of 1")
            if self.initial_margin_fraction != Decimal("1") or self.maintenance_margin_fraction != Decimal("1"):
                raise InstrumentError("a spot instrument is paid in full: margin fractions must be 1")
            if self.expires_at is not None:
                raise InstrumentError("a spot instrument does not expire")
        if self.instrument_type in DATED_TYPES:
            if self.expires_at is None:
                raise InstrumentError(f"{self.instrument_type.value} instruments need expires_at")
        if self.expires_at is not None:
            require_aware_datetime(self.expires_at, "expires_at")
        if self.instrument_type is InstrumentType.PERPETUAL and self.expires_at is not None:
            raise InstrumentError("a perpetual instrument does not expire")

    # ------------------------------------------------------------- properties

    @property
    def key(self) -> tuple[str, str]:
        return (self.symbol.value, self.venue.value)

    @property
    def is_spot(self) -> bool:
        return self.instrument_type is InstrumentType.SPOT

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    # -------------------------------------------------------------- economics

    def notional(self, quantity: Decimal, price: Decimal) -> Decimal:
        """Value of ``quantity`` at ``price`` in the quote asset. Sign follows ``quantity``."""

        return quantity * price * self.contract_multiplier

    def initial_margin(self, quantity: Decimal, price: Decimal) -> Decimal:
        """Quote-asset funds that opening ``quantity`` at ``price`` ties up."""

        return abs(self.notional(quantity, price)) * self.initial_margin_fraction

    # ------------------------------------------------------------- venue grid

    def is_valid_price(self, price: Decimal) -> bool:
        return price > Decimal("0") and _is_multiple(price, self.tick_size)

    def is_valid_quantity(self, quantity: Decimal) -> bool:
        return not self.quantity_problems(quantity)

    def quantity_problems(self, quantity: Decimal) -> tuple[str, ...]:
        problems: list[str] = []
        if quantity <= Decimal("0"):
            return ("quantity must be positive",)
        if not _is_multiple(quantity, self.lot_size):
            problems.append(f"quantity is not a multiple of the lot size {self.lot_size}")
        if quantity < self.min_quantity:
            problems.append(f"quantity is below the minimum {self.min_quantity}")
        if self.max_quantity is not None and quantity > self.max_quantity:
            problems.append(f"quantity is above the maximum {self.max_quantity}")
        return tuple(problems)

    def round_quantity_down(self, quantity: Decimal) -> Decimal:
        """Largest tradable quantity not above ``quantity``; zero if none exists.

        Sizing rounds towards zero so that a rounded order is never larger than
        what was asked for or approved.
        """

        if quantity <= Decimal("0"):
            return Decimal("0")
        if self.max_quantity is not None and quantity > self.max_quantity:
            quantity = self.max_quantity
        lots = (quantity / self.lot_size).to_integral_value(rounding=ROUND_FLOOR)
        rounded = lots * self.lot_size
        return rounded if rounded >= self.min_quantity else Decimal("0")

    def round_price_down(self, price: Decimal) -> Decimal:
        ticks = (price / self.tick_size).to_integral_value(rounding=ROUND_FLOOR)
        return ticks * self.tick_size


def spot_instrument(
    symbol: str,
    venue: str,
    *,
    tick_size: Decimal,
    lot_size: Decimal,
    min_quantity: Decimal | None = None,
    min_notional: Decimal = Decimal("0"),
    max_quantity: Decimal | None = None,
) -> Instrument:
    """Spot instrument for a ``BASE/QUOTE`` symbol."""

    if symbol.count("/") != 1:
        raise InstrumentError("spot symbol must look like BASE/QUOTE")
    base, quote = (part.strip() for part in symbol.split("/"))
    return Instrument(
        symbol=Symbol(symbol),
        venue=Venue(venue),
        instrument_type=InstrumentType.SPOT,
        base_asset=base,
        quote_asset=quote,
        tick_size=tick_size,
        lot_size=lot_size,
        min_quantity=lot_size if min_quantity is None else min_quantity,
        min_notional=min_notional,
        max_quantity=max_quantity,
    )


class InstrumentRegistry:
    """Immutable set of instrument definitions, keyed by symbol and venue."""

    def __init__(self, instruments: Iterable[Instrument] = ()) -> None:
        registered: dict[tuple[str, str], Instrument] = {}
        for instrument in instruments:
            if instrument.key in registered:
                raise InstrumentError(f"duplicate instrument: {instrument.symbol.value}@{instrument.venue.value}")
            registered[instrument.key] = instrument
        self._instruments = dict(sorted(registered.items()))

    def find(self, symbol: str, venue: str) -> Instrument | None:
        return self._instruments.get((symbol, venue))

    def get(self, symbol: str, venue: str) -> Instrument:
        instrument = self.find(symbol, venue)
        if instrument is None:
            raise UnknownInstrumentError(f"no instrument registered for {symbol}@{venue}")
        return instrument

    def __contains__(self, key: object) -> bool:
        return key in self._instruments

    def __len__(self) -> int:
        return len(self._instruments)

    def __iter__(self) -> Iterator[Instrument]:
        return iter(self._instruments.values())

    def with_instruments(self, instruments: Iterable[Instrument]) -> "InstrumentRegistry":
        """A new registry with more definitions; an existing one is never replaced."""

        return InstrumentRegistry((*self, *instruments))

    def digest(self) -> str:
        """SHA-256 of every definition, to record which definitions a run used."""

        payload = json.dumps([instrument.to_dict() for instrument in self], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
