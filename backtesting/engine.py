from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from market_data.interfaces import MarketDataEvent
from packages.domain import (
    Balance,
    CorrelationId,
    ExposureSnapshot,
    OHLCVCandle,
    OrderIntent,
    OrderStatus,
    OrderType,
    PnL,
    PortfolioSnapshot,
    RiskCheckRequest,
    RiskCheckResult,
    RiskDecision,
    Signal,
    SignalSide,
    TimeInForce,
)
from packages.domain.instruments import InstrumentRegistry, spot_instrument
from packages.domain.base import deterministic_id, require_aware_datetime, require_non_empty, require_non_negative
from paper_trading import PaperRuntimeConfig, PaperTradingError, PaperTradeResult, simulate_paper_trade
from paper_trading.account import PaperAccountState, apply_paper_trade_result, paper_account_portfolio_snapshot
from portfolio.valuation import value_portfolio
from risk.approval import ApprovalSigner, ApprovalVerifier
from risk.clock import ManualClock
from risk.gateway import GatewayPolicy, RiskGateway
from risk.evaluator import PriceReference, RiskEvaluation, RiskLimits, RiskRuntimeState, evaluate_risk
from strategies import Strategy, StrategyRuntimeContext


class BacktestError(ValueError):
    """Raised when a local backtest cannot proceed safely."""


@dataclass(frozen=True)
class BacktestConfig:
    backtest_id: str
    portfolio_id: str
    starting_cash: Decimal
    order_quantity: Decimal
    paper_runtime_enabled: bool = False
    live_trading_enabled: bool = False
    network_allowed: bool = False
    credentials_allowed: bool = False
    allow_order_intent_creation: bool = False
    allow_paper_fills: bool = False
    stale_price_after: timedelta = timedelta(minutes=5)
    base_currency: str = "USDT"
    fee_bps: Decimal = Decimal("0")
    slippage_bps: Decimal = Decimal("0")
    max_drawdown_fraction: Decimal = Decimal("0.5")
    allow_short: bool = False

    def __post_init__(self) -> None:
        require_non_empty(self.backtest_id, "backtest_id")
        require_non_empty(self.base_currency, "base_currency")
        require_non_negative(self.fee_bps, "fee_bps")
        require_non_negative(self.slippage_bps, "slippage_bps")
        require_non_empty(self.portfolio_id, "portfolio_id")
        require_non_negative(self.starting_cash, "starting_cash")
        if self.order_quantity <= Decimal("0"):
            raise BacktestError("order_quantity must be positive")
        if self.live_trading_enabled:
            raise BacktestError("live trading must remain disabled for backtests")
        if self.network_allowed:
            raise BacktestError("backtests must not allow network access")
        if self.credentials_allowed:
            raise BacktestError("backtests must not allow credentials")
        if self.allow_paper_fills and not self.paper_runtime_enabled:
            raise BacktestError("paper fills require paper_runtime_enabled")
        if self.stale_price_after.total_seconds() <= 0:
            raise BacktestError("stale_price_after must be positive")


@dataclass(frozen=True)
class BacktestMetrics:
    events_seen: int
    candles_seen: int
    signals_emitted: int
    order_intents_created: int
    risk_checks: int
    rejected_risk_checks: int
    review_risk_checks: int
    approved_risk_checks: int
    paper_orders: int
    paper_fills: int
    final_equity: Decimal
    total_pnl: Decimal
    max_drawdown: Decimal
    max_drawdown_fraction: Decimal = Decimal("0")
    fees_paid: Decimal = Decimal("0")
    unfilled_intents: int = 0


@dataclass(frozen=True)
class BacktestResult:
    backtest_id: str
    started_at: datetime
    finished_at: datetime
    metrics: BacktestMetrics
    signals: tuple[Signal, ...]
    order_intents: tuple[OrderIntent, ...]
    risk_results: tuple[RiskCheckResult, ...]
    paper_results: tuple[PaperTradeResult, ...]
    warnings: tuple[str, ...] = ()
    equity_curve: tuple[tuple[datetime, Decimal], ...] = ()
    runtime_mode: str = "local_research_only"
    live_trading_used: bool = False
    network_used: bool = False
    credentials_used: bool = False
    production_approved: bool = False

    def __post_init__(self) -> None:
        require_non_empty(self.backtest_id, "backtest_id")
        require_aware_datetime(self.started_at, "started_at")
        require_aware_datetime(self.finished_at, "finished_at")
        if self.runtime_mode != "local_research_only":
            raise BacktestError("backtest result must remain local_research_only")
        if self.live_trading_used or self.network_used or self.credentials_used or self.production_approved:
            raise BacktestError("backtest result cannot imply live, network, credential or production approval")


def run_event_driven_backtest(
    *,
    config: BacktestConfig,
    strategy: Strategy,
    events: tuple[MarketDataEvent, ...],
    risk_limits: RiskLimits,
    risk_runtime: RiskRuntimeState | None = None,
    started_at: datetime,
    correlation_id: CorrelationId,
    instruments: InstrumentRegistry | None = None,
) -> BacktestResult:
    """Run a deterministic local event-driven research backtest.

    Timing: a strategy sees a bar only once it is complete, and an order it
    asks for is risk-checked and filled at the *next* bar's open for that
    instrument. Filling at the close of the bar that produced the signal would
    trade on a price the strategy could not have acted on.

    Equity is cash plus positions at the latest close, so an open position is
    neither a loss nor invisible. With ``allow_paper_fills`` every order goes
    through the same ``RiskGateway`` and signed approval as paper trading, with
    the real simulated portfolio. Without it, risk is evaluated as advice only.

    The engine does not load external datasets, call brokers, call exchanges,
    approve live trading, train models, or read credentials.
    """

    require_aware_datetime(started_at, "started_at")
    candles = tuple(event for event in events if isinstance(event, OHLCVCandle))
    _require_chronological(candles)

    signals: list[Signal] = []
    intents: list[OrderIntent] = []
    risk_results: list[RiskCheckResult] = []
    paper_results: list[PaperTradeResult] = []
    warnings: list[str] = []
    equity_curve: list[tuple[datetime, Decimal]] = []
    pending: list[OrderIntent] = []
    marks: dict[tuple[str, str], Decimal] = {}
    previous_volume_notional: dict[tuple[str, str], Decimal] = {}
    fees_paid = Decimal("0")

    start = candles[0].timestamp if candles else started_at
    clock = ManualClock(start)
    account = PaperAccountState(
        portfolio_id=config.portfolio_id,
        cash_asset=config.base_currency,
        cash_balance=config.starting_cash,
        side_aware_fills=(),
        updated_at=start,
    )
    gateway: RiskGateway | None = None
    verifier: ApprovalVerifier | None = None
    if config.allow_paper_fills:
        registry = instruments if instruments is not None else _inferred_spot_instruments(candles)
        if instruments is None and candles:
            warnings.append("instruments_inferred_as_spot:no_tick_lot_or_minimum_checks")
        _require_spot_only(registry, candles)
        gateway, verifier = _local_gateway(config, risk_limits, clock, registry)
        if config.fee_bps == Decimal("0") and config.slippage_bps == Decimal("0"):
            warnings.append("zero_cost_model:results_ignore_fees_and_slippage")

    for index, event in enumerate(events):
        if not isinstance(event, OHLCVCandle):
            warnings.append(f"ignored_non_candle_event:{type(event).__name__}")
            continue

        clock.set(event.timestamp)
        key = (event.symbol.value, event.venue.value)

        # 1. Orders requested on earlier bars reach the market at this open.
        if gateway is not None and verifier is not None:
            marks[key] = event.open
            due = [intent for intent in pending if (intent.symbol.value, intent.venue.value) == key]
            pending = [intent for intent in pending if (intent.symbol.value, intent.venue.value) != key]
            for intent in due:
                reference = PriceReference(
                    symbol=event.symbol,
                    venue=event.venue,
                    price=event.open,
                    observed_at=event.timestamp,
                    # Volume of the bar just opening is not known yet.
                    liquidity_notional=previous_volume_notional.get(key, Decimal("0")),
                )
                decision = gateway.evaluate(
                    intent,
                    portfolio=paper_account_portfolio_snapshot(account, timestamp=event.timestamp, mark_prices=marks),
                    price_reference=reference,
                )
                risk_results.append(decision.result)
                if not decision.approved:
                    rule_ids = ",".join(violation.rule_id for violation in decision.result.violations)
                    warnings.append(f"risk_rejected:{intent.order_intent_id}:{rule_ids}")
                    continue
                try:
                    paper_result = simulate_paper_trade(
                        intent=intent,
                        risk_result=decision.result,
                        approval=decision.token,
                        verifier=verifier,
                        price_reference=reference,
                        config=PaperRuntimeConfig(
                            paper_runtime_enabled=True, fee_bps=config.fee_bps, slippage_bps=config.slippage_bps
                        ),
                        evaluated_at=event.timestamp,
                        correlation_id=correlation_id,
                    )
                    account = apply_paper_trade_result(account, paper_result)
                except PaperTradingError as exc:
                    gateway.release(intent.order_intent_id)
                    warnings.append(f"paper_fill_rejected:{intent.order_intent_id}:{exc}")
                    continue
                # Exposure now lives in the portfolio; this model has no resting orders.
                gateway.release(intent.order_intent_id)
                paper_results.append(paper_result)
                fees_paid += sum((fill.fee for fill in paper_result.fills), Decimal("0"))

        # 2. The bar completes and the strategy sees it.
        marks[key] = event.close
        previous_volume_notional[key] = event.close * event.volume
        output = strategy.on_market_data(
            event, StrategyRuntimeContext(correlation_id=correlation_id.value, generated_at=event.timestamp)
        )
        signals.extend(output.signals)

        for signal in output.signals:
            if signal.side is SignalSide.HOLD:
                continue
            if not config.allow_order_intent_creation:
                warnings.append(f"order_intent_creation_blocked:{signal.signal_id}")
                continue

            intent = OrderIntent.from_signal(
                signal,
                quantity=config.order_quantity,
                order_type=OrderType.MARKET,
                created_at=event.timestamp,
                time_in_force=TimeInForce.GTC,
            )
            intents.append(intent)

            if gateway is None:
                # Advisory only: no approval is possible on this path.
                risk_results.append(
                    _evaluate_intent_risk(
                        config=config,
                        intent=intent,
                        candle=event,
                        risk_limits=risk_limits,
                        risk_runtime=risk_runtime
                        or RiskRuntimeState(kill_switch_active=True, peak_equity=config.starting_cash),
                        cash=account.cash_balance,
                        evaluated_at=event.timestamp,
                        sequence=index,
                    )
                )
                warnings.append(f"paper_fill_blocked:{intent.order_intent_id}")
            else:
                pending.append(intent)

        # 3. Mark the portfolio to this bar's close.
        snapshot = paper_account_portfolio_snapshot(account, timestamp=event.timestamp, mark_prices=marks)
        equity_curve.append((event.timestamp, value_portfolio(snapshot, base_currency=config.base_currency).equity))

    for intent in pending:
        warnings.append(f"intent_unfilled_at_end:{intent.order_intent_id}")

    final_equity = equity_curve[-1][1] if equity_curve else config.starting_cash
    drawdown, drawdown_fraction = _max_drawdown((config.starting_cash,) + tuple(equity for _, equity in equity_curve))
    metrics = BacktestMetrics(
        events_seen=len(events),
        candles_seen=len(candles),
        signals_emitted=len(signals),
        order_intents_created=len(intents),
        risk_checks=len(risk_results),
        rejected_risk_checks=sum(1 for result in risk_results if result.decision is RiskDecision.REJECT),
        review_risk_checks=sum(1 for result in risk_results if result.decision is RiskDecision.REVIEW),
        approved_risk_checks=sum(1 for result in risk_results if result.decision is RiskDecision.APPROVE),
        paper_orders=sum(
            1 for result in paper_results if result.order.status in {OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED}
        ),
        paper_fills=sum(len(result.fills) for result in paper_results),
        final_equity=final_equity,
        total_pnl=final_equity - config.starting_cash,
        max_drawdown=drawdown,
        max_drawdown_fraction=drawdown_fraction,
        fees_paid=fees_paid,
        unfilled_intents=len(pending),
    )
    return BacktestResult(
        backtest_id=config.backtest_id,
        started_at=started_at,
        finished_at=_finished_at(started_at, events),
        metrics=metrics,
        signals=tuple(signals),
        order_intents=tuple(intents),
        risk_results=tuple(risk_results),
        paper_results=tuple(paper_results),
        warnings=tuple(warnings),
        equity_curve=tuple(equity_curve),
    )


def _require_chronological(candles: tuple[OHLCVCandle, ...]) -> None:
    """Out-of-order or repeated bars would let later data leak into earlier decisions."""

    previous: datetime | None = None
    seen: set[tuple[str, str, datetime]] = set()
    for candle in candles:
        if previous is not None and candle.timestamp < previous:
            raise BacktestError("candles must be in chronological order")
        key = (candle.symbol.value, candle.venue.value, candle.timestamp)
        if key in seen:
            raise BacktestError("duplicate candle for the same instrument and timestamp")
        seen.add(key)
        previous = candle.timestamp


INFERRED_STEP = Decimal("0.00000001")


def _inferred_spot_instruments(candles: tuple[OHLCVCandle, ...]) -> InstrumentRegistry:
    """Permissive spot definitions for a run that supplies none.

    The step is small enough to accept any ordinary price or quantity, so
    venue grid and minimum-size rules are effectively not applied. A run that
    should respect them passes a real registry.
    """

    keys = sorted({(candle.symbol.value, candle.venue.value) for candle in candles})
    return InstrumentRegistry(
        spot_instrument(symbol, venue, tick_size=INFERRED_STEP, lot_size=INFERRED_STEP) for symbol, venue in keys
    )


def _require_spot_only(registry: InstrumentRegistry, candles: tuple[OHLCVCandle, ...]) -> None:
    """The paper account settles every fill in full, which is only right for spot."""

    for symbol, venue in sorted({(candle.symbol.value, candle.venue.value) for candle in candles}):
        instrument = registry.find(symbol, venue)
        if instrument is not None and not instrument.is_spot:
            raise BacktestError(f"backtest fills support spot instruments only: {symbol}@{venue}")


def _local_gateway(
    config: BacktestConfig, risk_limits: RiskLimits, clock: ManualClock, registry: InstrumentRegistry
) -> tuple[RiskGateway, ApprovalVerifier]:
    # A research run signs its own approvals with a key derived from its id.
    # The key is not a secret: it only keeps the approval path identical to
    # paper trading and the run reproducible.
    key = hashlib.sha256(f"local-backtest-approval-key|{config.backtest_id}".encode("utf-8")).digest()
    key_id = f"backtest:{config.backtest_id}"
    gateway = RiskGateway(
        limits=risk_limits,
        policy=GatewayPolicy(
            base_currency=config.base_currency,
            max_drawdown_fraction=config.max_drawdown_fraction,
            allow_short=config.allow_short,
        ),
        instruments=registry,
        signer=ApprovalSigner(key=key, key_id=key_id),
        clock=clock,
        kill_switch_engaged=False,
    )
    return gateway, ApprovalVerifier(keys={key_id: key}, clock=clock)


def _evaluate_intent_risk(

    *,
    config: BacktestConfig,
    intent: OrderIntent,
    candle: OHLCVCandle,
    risk_limits: RiskLimits,
    risk_runtime: RiskRuntimeState,
    cash: Decimal,
    evaluated_at: datetime,
    sequence: int,
) -> RiskCheckResult:
    request = RiskCheckRequest(
        risk_check_request_id=deterministic_id("bt_risk_request", config.backtest_id, intent.order_intent_id, sequence),
        order_intent=intent,
        portfolio_id=config.portfolio_id,
        requested_at=evaluated_at,
    )
    portfolio = PortfolioSnapshot(
        portfolio_id=config.portfolio_id,
        timestamp=evaluated_at,
        balances=(Balance(asset="USDT", total=cash, available=cash, locked=Decimal("0")),),
        positions=(),
        exposure=ExposureSnapshot(gross_exposure=Decimal("0"), net_exposure=Decimal("0"), by_symbol={}, by_venue={}),
        pnl=PnL(realized=Decimal("0"), unrealized=Decimal("0"), fees=Decimal("0")),
    )
    return evaluate_risk(
        RiskEvaluation(
            request=request,
            portfolio=portfolio,
            limits=risk_limits,
            runtime=risk_runtime,
            price_reference=_price_reference_from_candle(candle),
            evaluated_at=evaluated_at,
        )
    )


def _price_reference_from_candle(candle: OHLCVCandle) -> PriceReference:
    return PriceReference(
        symbol=candle.symbol,
        venue=candle.venue,
        price=candle.close,
        observed_at=candle.timestamp,
        liquidity_notional=candle.close * candle.volume,
    )


def _finished_at(started_at: datetime, events: tuple[MarketDataEvent, ...]) -> datetime:
    candle_times = [event.timestamp for event in events if isinstance(event, OHLCVCandle)]
    return max(candle_times) if candle_times else started_at


def _max_drawdown(equity_curve: tuple[Decimal, ...]) -> tuple[Decimal, Decimal]:
    """Largest peak-to-trough fall, in currency and as a fraction of the peak."""

    if not equity_curve:
        return Decimal("0"), Decimal("0")
    peak = equity_curve[0]
    worst = Decimal("0")
    worst_fraction = Decimal("0")
    for equity in equity_curve:
        if equity > peak:
            peak = equity
        drawdown = peak - equity
        if drawdown > worst:
            worst = drawdown
        if peak > Decimal("0") and drawdown / peak > worst_fraction:
            worst_fraction = drawdown / peak
    return worst, worst_fraction
