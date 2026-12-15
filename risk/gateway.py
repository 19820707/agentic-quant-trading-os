"""Deterministic Risk Gateway: the stateful pre-trade authority.

``evaluate_risk`` in ``evaluator.py`` is a pure function that trusts whatever
the caller passes in: the kill switch, the order counters, the daily loss, the
peak equity and even the time. A caller that passes flattering numbers gets a
flattering answer, and that function can never approve.

The gateway owns that state instead. It reads time from its own clock, values
the portfolio itself, remembers the orders it has approved and not yet seen
closed, tracks the high-water mark and the day's starting equity, and decides.
An approval comes with a signed, single-use, expiring token bound to the order.

It does not submit orders, talk to venues, or hold venue credentials.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from packages.domain import (
    OrderIntent,
    OrderType,
    PortfolioSnapshot,
    RiskCheckResult,
    RiskDecision,
    RiskViolation,
    SignalSide,
)
from packages.domain.base import deterministic_id, require_non_empty
from packages.domain.instruments import Instrument, InstrumentRegistry
from portfolio.valuation import (
    PortfolioValuation,
    PortfolioValuationError,
    conversion_rate,
    value_portfolio,
)

from .approval import ApprovalSigner, ApprovalToken
from .clock import Clock
from .evaluator import PriceReference, RiskLimits

ORDER_RATE_WINDOW = timedelta(minutes=1)
MIN_KILL_SWITCH_RELEASE_APPROVERS = 2


class RiskGatewayError(ValueError):
    """Raised when the gateway is configured or driven in an unsafe way."""


@dataclass(frozen=True)
class GatewayPolicy:
    """Rules the gateway applies on top of the numeric limits."""

    base_currency: str
    max_drawdown_fraction: Decimal
    approval_ttl: timedelta = timedelta(seconds=5)
    max_future_price_skew: timedelta = timedelta(seconds=1)
    allow_short: bool = False
    allow_negative_cash: bool = False

    def __post_init__(self) -> None:
        require_non_empty(self.base_currency, "base_currency")
        if not isinstance(self.max_drawdown_fraction, Decimal) or not (
            Decimal("0") < self.max_drawdown_fraction <= Decimal("1")
        ):
            raise RiskGatewayError("max_drawdown_fraction must be a Decimal in (0, 1]")
        if self.approval_ttl.total_seconds() <= 0:
            raise RiskGatewayError("approval_ttl must be positive")
        if self.max_future_price_skew.total_seconds() < 0:
            raise RiskGatewayError("max_future_price_skew must not be negative")


@dataclass(frozen=True)
class Reservation:
    """Exposure set aside for an approved order that has not finished yet."""

    order_intent_id: str
    symbol: str
    venue: str
    quote_asset: str
    signed_quantity: Decimal
    signed_notional: Decimal
    reserved_cash: Decimal
    expires_at: datetime
    working: bool = False


@dataclass(frozen=True)
class GatewayDecision:
    result: RiskCheckResult
    token: ApprovalToken | None
    reduce_only: bool
    equity: Decimal | None
    checks_run: tuple[str, ...]

    @property
    def approved(self) -> bool:
        return self.result.decision is RiskDecision.APPROVE and self.token is not None


class RiskGateway:
    """Stateful, fail-closed pre-trade risk authority."""

    def __init__(
        self,
        *,
        limits: RiskLimits,
        policy: GatewayPolicy,
        instruments: InstrumentRegistry,
        signer: ApprovalSigner,
        clock: Clock,
        kill_switch_engaged: bool = True,
    ) -> None:
        self._limits = limits
        self._policy = policy
        self._instruments = instruments
        self._signer = signer
        self._clock = clock
        self._lock = threading.Lock()
        self._kill_switch_engaged = kill_switch_engaged
        self._kill_switch_reason = "engaged at start" if kill_switch_engaged else ""
        self._reservations: dict[str, Reservation] = {}
        self._approval_times: deque[datetime] = deque()
        self._seen_intents: set[str] = set()
        self._high_water_mark: Decimal | None = None
        self._day: date | None = None
        self._day_start_equity: Decimal | None = None
        self._evaluations = 0

    # ------------------------------------------------------------------ state

    @property
    def kill_switch_engaged(self) -> bool:
        return self._kill_switch_engaged

    @property
    def high_water_mark(self) -> Decimal | None:
        return self._high_water_mark

    @property
    def open_reservations(self) -> tuple[Reservation, ...]:
        return tuple(self._reservations.values())

    def engage_kill_switch(self, reason: str) -> None:
        """Any single caller may stop trading."""

        with self._lock:
            self._kill_switch_engaged = True
            self._kill_switch_reason = require_non_empty(reason, "reason")

    def release_kill_switch(self, approvers: Collection[str]) -> None:
        """Resuming trading takes two distinct people."""

        distinct = {approver.strip() for approver in approvers if isinstance(approver, str) and approver.strip()}
        if len(distinct) < MIN_KILL_SWITCH_RELEASE_APPROVERS:
            raise RiskGatewayError(
                f"releasing the kill switch needs {MIN_KILL_SWITCH_RELEASE_APPROVERS} distinct approvers"
            )
        with self._lock:
            self._kill_switch_engaged = False
            self._kill_switch_reason = ""

    def mark_working(self, order_intent_id: str) -> None:
        """The order was sent: keep its exposure reserved after the token expires."""

        with self._lock:
            reservation = self._reservations.get(order_intent_id)
            if reservation is None:
                raise RiskGatewayError("no reservation for this order intent")
            self._reservations[order_intent_id] = Reservation(**{**reservation.__dict__, "working": True})

    def on_fill(self, order_intent_id: str, *, remaining_quantity: Decimal) -> None:
        """Shrink or drop a reservation as fills move exposure into the portfolio."""

        if remaining_quantity < Decimal("0"):
            raise RiskGatewayError("remaining_quantity must not be negative")
        with self._lock:
            reservation = self._reservations.get(order_intent_id)
            if reservation is None:
                return
            original = abs(reservation.signed_quantity)
            if remaining_quantity == Decimal("0") or original == Decimal("0"):
                del self._reservations[order_intent_id]
                return
            if remaining_quantity > original:
                raise RiskGatewayError("remaining quantity exceeds the reserved quantity")
            fraction = remaining_quantity / original
            self._reservations[order_intent_id] = Reservation(
                **{
                    **reservation.__dict__,
                    "signed_quantity": reservation.signed_quantity * fraction,
                    "signed_notional": reservation.signed_notional * fraction,
                    "reserved_cash": reservation.reserved_cash * fraction,
                }
            )

    def release(self, order_intent_id: str) -> None:
        """The order ended without (further) fills: cancelled, expired or rejected."""

        with self._lock:
            self._reservations.pop(order_intent_id, None)

    # --------------------------------------------------------------- decision

    def evaluate(
        self,
        intent: OrderIntent,
        *,
        portfolio: PortfolioSnapshot,
        price_reference: PriceReference,
        fx_rates: Mapping[str, Decimal] | None = None,
    ) -> GatewayDecision:
        with self._lock:
            return self._evaluate(intent, portfolio, price_reference, fx_rates)

    def _evaluate(
        self,
        intent: OrderIntent,
        portfolio: PortfolioSnapshot,
        price_reference: PriceReference,
        fx_rates: Mapping[str, Decimal] | None,
    ) -> GatewayDecision:
        now = self._clock.now()
        self._evaluations += 1
        self._expire_idle_reservations(now)
        self._trim_rate_window(now)

        violations: list[RiskViolation] = []
        checks: list[str] = []

        def check(rule_id: str, failed: bool, message: str) -> None:
            checks.append(rule_id)
            if failed:
                violations.append(RiskViolation(rule_id=rule_id, message=message, severity="blocking"))

        check("kill_switch", self._kill_switch_engaged, "kill switch is engaged")
        check("duplicate_order", intent.order_intent_id in self._seen_intents, "order intent was already evaluated")
        check(
            "side",
            intent.side not in (SignalSide.BUY, SignalSide.SELL),
            "only BUY and SELL order intents can be evaluated",
        )
        check(
            "reference_mismatch",
            intent.symbol != price_reference.symbol or intent.venue != price_reference.venue,
            "price reference does not match the order intent",
        )
        check(
            "limit_price",
            intent.order_type is OrderType.LIMIT and intent.limit_price is None,
            "limit order has no limit price",
        )

        age = now - price_reference.observed_at
        check("stale_price", age > self._limits.stale_price_after, "price reference is stale")
        check("future_price", -age > self._policy.max_future_price_skew, "price reference is dated in the future")

        symbol = intent.symbol.value
        venue = intent.venue.value
        instrument = self._instruments.find(symbol, venue)
        check("unknown_instrument", instrument is None, "no instrument is registered for this symbol and venue")

        valuation: PortfolioValuation | None
        try:
            valuation = value_portfolio(
                portfolio,
                base_currency=self._policy.base_currency,
                fx_rates=fx_rates,
                instruments=self._instruments,
            )
        except PortfolioValuationError as exc:
            valuation = None
            check("valuation", True, f"portfolio cannot be valued: {exc}")

        reduce_only = False
        notional = Decimal("0")
        signed_quantity = Decimal("0")
        signed_notional = Decimal("0")
        reserved_cash = Decimal("0")
        quote = ""

        blocking = {"side", "reference_mismatch", "limit_price", "unknown_instrument"}
        if instrument is not None and valuation is not None and not violations_include(violations, blocking):
            quote = instrument.quote_asset
            try:
                rate = conversion_rate(quote, self._policy.base_currency, fx_rates)
            except PortfolioValuationError as exc:
                rate = None
                check("valuation", True, f"order cannot be valued: {exc}")

            if rate is not None:
                price = intent.limit_price if intent.limit_price is not None else price_reference.price
                direction = Decimal("1") if intent.side is SignalSide.BUY else Decimal("-1")
                quote_notional = instrument.notional(intent.quantity, price)
                notional = quote_notional * rate
                signed_quantity = direction * intent.quantity
                signed_notional = direction * notional

                self._check_instrument(check, intent, instrument, now, quote_notional)
                self._update_equity_marks(now, valuation.equity)
                reduce_only, reserved_cash = self._evaluate_exposure(
                    check=check,
                    intent=intent,
                    instrument=instrument,
                    valuation=valuation,
                    price_reference=price_reference,
                    symbol=symbol,
                    venue=venue,
                    quote=quote,
                    notional=notional,
                    quote_notional=quote_notional,
                    signed_quantity=signed_quantity,
                    signed_notional=signed_notional,
                )

        check(
            "max_open_orders",
            len(self._reservations) >= self._limits.max_open_orders,
            "open order count is at or above limit",
        )
        check(
            "max_orders_per_minute",
            len(self._approval_times) >= self._limits.max_orders_per_minute,
            "order rate is at or above limit",
        )

        approved = not violations
        decision = RiskDecision.APPROVE if approved else RiskDecision.REJECT
        result = RiskCheckResult(
            risk_check_result_id=deterministic_id(
                "risk_result", "gateway", intent.order_intent_id, now.isoformat(), self._evaluations, decision.value
            ),
            request_id=deterministic_id("risk_request", "gateway", intent.order_intent_id, self._evaluations),
            decision=decision,
            checked_at=now,
            violations=tuple(violations),
            approved_quantity=intent.quantity if approved else Decimal("0"),
            approved_notional=notional if approved else Decimal("0"),
            approved_for_execution=approved,
        )

        approval: ApprovalToken | None = None
        if approved:
            approval = self._signer.issue(
                intent=intent,
                approved_quantity=intent.quantity,
                approved_notional=notional,
                issued_at=now,
                ttl=self._policy.approval_ttl,
            )
            self._seen_intents.add(intent.order_intent_id)
            self._approval_times.append(now)
            self._reservations[intent.order_intent_id] = Reservation(
                order_intent_id=intent.order_intent_id,
                symbol=symbol,
                venue=venue,
                quote_asset=quote,
                signed_quantity=signed_quantity,
                signed_notional=signed_notional,
                reserved_cash=reserved_cash,
                expires_at=approval.expires_at,
            )

        return GatewayDecision(
            result=result,
            token=approval,
            reduce_only=reduce_only,
            equity=None if valuation is None else valuation.equity,
            checks_run=tuple(checks),
        )

    def _evaluate_exposure(
        self,
        *,
        check,
        intent: OrderIntent,
        instrument: Instrument,
        valuation: PortfolioValuation,
        price_reference: PriceReference,
        symbol: str,
        venue: str,
        quote: str,
        notional: Decimal,
        quote_notional: Decimal,
        signed_quantity: Decimal,
        signed_notional: Decimal,
    ) -> tuple[bool, Decimal]:
        limits = self._limits
        zero = Decimal("0")

        reserved_symbol_notional = sum(
            (item.signed_notional for item in self._reservations.values() if item.symbol == symbol), zero
        )
        reserved_symbol_quantity = sum(
            (item.signed_quantity for item in self._reservations.values() if item.symbol == symbol), zero
        )
        reserved_venue_gross = sum(
            (abs(item.signed_notional) for item in self._reservations.values() if item.venue == venue), zero
        )
        reserved_gross = sum((abs(item.signed_notional) for item in self._reservations.values()), zero)

        current_quantity = valuation.symbol_quantity(symbol) + reserved_symbol_quantity
        projected_quantity = current_quantity + signed_quantity
        current_exposure = valuation.symbol_exposure(symbol) + reserved_symbol_notional
        projected_exposure = current_exposure + signed_notional

        # An order that only shrinks an existing position cannot add risk. It
        # must stay possible when loss limits are breached, or the limits would
        # trap the portfolio in the very position that is losing money.
        reduce_only = (
            current_quantity != zero
            and (current_quantity > zero) != (signed_quantity > zero)
            and abs(signed_quantity) <= abs(current_quantity)
        )

        check("max_order_notional", notional > limits.max_order_notional, "order notional exceeds configured limit")
        if intent.limit_price is not None:
            deviation_bps = abs(intent.limit_price - price_reference.price) / price_reference.price * Decimal("10000")
            check(
                "price_band",
                deviation_bps > limits.max_price_deviation_bps,
                "limit price deviates too far from reference price",
            )
        check(
            "minimum_liquidity",
            price_reference.liquidity_notional < limits.min_liquidity_notional,
            "available reference liquidity is below minimum",
        )

        if reduce_only:
            return True, zero

        # Selling a spot asset that is not held is a short sale. A derivative
        # has no such notion: a negative position is simply a short contract.
        check(
            "short_not_allowed",
            instrument.is_spot and not self._policy.allow_short and projected_quantity < zero,
            "order would open a short position",
        )

        # Cash the order ties up in the quote asset: the full price of a spot
        # purchase, or the initial margin of a derivative order.
        if instrument.is_spot:
            required_cash = quote_notional if intent.side is SignalSide.BUY else zero
        else:
            required_cash = abs(quote_notional) * instrument.initial_margin_fraction
        if required_cash > zero and not self._policy.allow_negative_cash:
            already_reserved = sum(
                (item.reserved_cash for item in self._reservations.values() if item.quote_asset == quote), zero
            )
            check(
                "insufficient_cash",
                valuation.cash(quote) - already_reserved < required_cash,
                f"not enough {quote} for this order",
            )

        exposure_added = abs(projected_exposure) - abs(current_exposure)
        projected_venue_gross = valuation.venue_gross_exposure(venue) + reserved_venue_gross + exposure_added
        projected_gross = valuation.gross_exposure + reserved_gross + exposure_added

        check(
            "max_symbol_exposure",
            abs(projected_exposure) > limits.max_symbol_exposure,
            "projected symbol exposure exceeds limit",
        )
        check(
            "max_venue_exposure",
            projected_venue_gross > limits.max_venue_exposure,
            "projected venue exposure exceeds limit",
        )
        check(
            "max_gross_exposure",
            projected_gross > limits.max_gross_exposure,
            "projected gross exposure exceeds limit",
        )
        if valuation.equity <= zero:
            check("max_leverage", True, "portfolio equity must be positive to add exposure")
        else:
            check(
                "max_leverage",
                projected_gross / valuation.equity > limits.max_leverage,
                "projected leverage exceeds limit",
            )

        day_start = self._day_start_equity if self._day_start_equity is not None else valuation.equity
        check("max_daily_loss", day_start - valuation.equity > limits.max_daily_loss, "daily loss exceeds limit")

        peak = self._high_water_mark if self._high_water_mark is not None else valuation.equity
        drawdown = peak - valuation.equity
        check("max_drawdown", drawdown > limits.max_drawdown, "drawdown exceeds limit")
        check(
            "max_drawdown_fraction",
            peak > zero and drawdown / peak > self._policy.max_drawdown_fraction,
            "drawdown from the high-water mark exceeds the allowed fraction",
        )
        return False, required_cash

    def _check_instrument(self, check, intent: OrderIntent, instrument: Instrument, now: datetime, quote_notional: Decimal) -> None:
        check("instrument_not_tradable", not instrument.tradable, "instrument is not open for trading")
        check("instrument_expired", instrument.is_expired(now), "instrument has expired")
        problems = instrument.quantity_problems(intent.quantity)
        check("quantity_grid", bool(problems), "; ".join(problems) or "quantity is not tradable")
        if intent.limit_price is not None:
            check(
                "price_tick",
                not instrument.is_valid_price(intent.limit_price),
                f"limit price is not a multiple of the tick size {instrument.tick_size}",
            )
        check(
            "min_notional",
            quote_notional < instrument.min_notional,
            f"order value is below the venue minimum {instrument.min_notional}",
        )

    # ---------------------------------------------------------------- helpers

    def _update_equity_marks(self, now: datetime, equity: Decimal) -> None:
        today = now.date()
        if self._day != today:
            self._day = today
            self._day_start_equity = equity
        if self._high_water_mark is None or equity > self._high_water_mark:
            self._high_water_mark = equity

    def _expire_idle_reservations(self, now: datetime) -> None:
        expired = [
            intent_id
            for intent_id, reservation in self._reservations.items()
            if not reservation.working and now >= reservation.expires_at
        ]
        for intent_id in expired:
            del self._reservations[intent_id]

    def _trim_rate_window(self, now: datetime) -> None:
        while self._approval_times and now - self._approval_times[0] >= ORDER_RATE_WINDOW:
            self._approval_times.popleft()


def violations_include(violations: list[RiskViolation], rule_ids: set[str]) -> bool:
    return any(violation.rule_id in rule_ids for violation in violations)

