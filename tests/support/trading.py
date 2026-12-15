"""Shared builders for trading runtime tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from packages.domain import (
    Instrument,
    InstrumentRegistry,
    InstrumentType,
    spot_instrument,
    OrderIntent,
    OrderType,
    PortfolioSnapshot,
    Signal,
    SignalMetadata,
    SignalSide,
    SignalStrength,
    StrategyId,
    StrategyVersion,
    Symbol,
    TimeInForce,
    Venue,
)
from portfolio.accounting import SideAwareFill, build_portfolio_snapshot, reduce_position_lots_from_side_aware_fills
from risk import ApprovalSigner, ApprovalVerifier, GatewayPolicy, ManualClock, RiskGateway
from risk.evaluator import PriceReference, RiskLimits

NOW = datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc)
KEY = bytes(range(32))
KEY_ID = "test-gateway-key"
BTC = "BTC/USDT"
ETH = "ETH/USDT"
PAPER = "paper"
PERP = "BTC/USDT:USDT"


def make_registry(*extra: Instrument) -> InstrumentRegistry:
    """Spot BTC, ETH and BTC/EUR plus a BTC perpetual, on the paper venue."""

    return InstrumentRegistry(
        (
            spot_instrument(BTC, PAPER, tick_size=Decimal("0.01"), lot_size=Decimal("0.001"), min_notional=Decimal("10")),
            spot_instrument(ETH, PAPER, tick_size=Decimal("0.01"), lot_size=Decimal("0.01"), min_notional=Decimal("10")),
            spot_instrument("BTC/EUR", PAPER, tick_size=Decimal("0.01"), lot_size=Decimal("0.001")),
            Instrument(
                symbol=Symbol(PERP),
                venue=Venue(PAPER),
                instrument_type=InstrumentType.PERPETUAL,
                base_asset="BTC",
                quote_asset="USDT",
                tick_size=Decimal("0.5"),
                lot_size=Decimal("1"),
                min_quantity=Decimal("1"),
                contract_multiplier=Decimal("0.001"),
                min_notional=Decimal("5"),
                max_quantity=Decimal("100000"),
                initial_margin_fraction=Decimal("0.1"),
                maintenance_margin_fraction=Decimal("0.05"),
            ),
            *extra,
        )
    )


def D(value: str) -> Decimal:
    return Decimal(value)


def make_intent(
    *,
    side: SignalSide = SignalSide.BUY,
    quantity: str = "1",
    symbol: str = BTC,
    venue: str = PAPER,
    order_type: OrderType = OrderType.MARKET,
    limit_price: str | None = None,
    created_at: datetime = NOW,
    tag: str = "",
) -> OrderIntent:
    signal = Signal.deterministic(
        strategy_id=StrategyId(f"test.strategy{tag}"),
        strategy_version=StrategyVersion("1.0.0"),
        symbol=Symbol(symbol),
        venue=Venue(venue),
        side=side,
        strength=SignalStrength(D("0.7")),
        generated_at=created_at,
        metadata=SignalMetadata(model_version="local.fixture", rationale="test fixture"),
    )
    return OrderIntent.from_signal(
        signal,
        quantity=D(quantity),
        order_type=order_type,
        created_at=created_at,
        time_in_force=TimeInForce.GTC,
        limit_price=None if limit_price is None else D(limit_price),
    )


def make_fill(side: SignalSide, quantity: str, price: str, *, symbol: str = BTC, venue: str = PAPER, n: int = 0) -> SideAwareFill:
    return SideAwareFill(
        fill_id=f"fill_{symbol}_{side.value}_{n}",
        order_id=f"order_{n}",
        symbol=Symbol(symbol),
        venue=Venue(venue),
        side=side,
        filled_at=NOW + timedelta(seconds=n),
        quantity=D(quantity),
        price=D(price),
    )


def make_portfolio(
    *,
    cash: dict[str, str] | None = None,
    fills: tuple[SideAwareFill, ...] = (),
    marks: dict[str, str] | None = None,
    venue: str = PAPER,
) -> PortfolioSnapshot:
    lots = tuple(lot for lot in reduce_position_lots_from_side_aware_fills(fills) if lot.quantity != 0)
    mark_prices = {(symbol, lot_venue): D(price) for symbol, price in (marks or {}).items() for lot_venue in {venue} | {f.venue.value for f in fills}}
    return build_portfolio_snapshot(
        portfolio_id="test-portfolio",
        timestamp=NOW,
        cash_balances={asset: D(amount) for asset, amount in (cash or {"USDT": "100000"}).items()},
        position_lots=lots,
        mark_prices=mark_prices,
    )


def make_price(price: str = "30000", *, symbol: str = BTC, venue: str = PAPER, observed_at: datetime = NOW, liquidity: str = "10000000") -> PriceReference:
    return PriceReference(
        symbol=Symbol(symbol),
        venue=Venue(venue),
        price=D(price),
        observed_at=observed_at,
        liquidity_notional=D(liquidity),
    )


def make_limits(**overrides: object) -> RiskLimits:
    values: dict[str, object] = {
        "max_order_notional": D("50000"),
        "max_symbol_exposure": D("60000"),
        "max_venue_exposure": D("80000"),
        "max_gross_exposure": D("90000"),
        "max_leverage": D("1"),
        "max_daily_loss": D("5000"),
        "max_drawdown": D("20000"),
        "max_open_orders": 5,
        "max_orders_per_minute": 10,
        "stale_price_after": timedelta(seconds=30),
        "max_price_deviation_bps": D("100"),
        "min_liquidity_notional": D("1000"),
    }
    values.update(overrides)
    return RiskLimits(**values)  # type: ignore[arg-type]


def make_gateway(
    *,
    clock: ManualClock | None = None,
    limits: RiskLimits | None = None,
    kill_switch_engaged: bool = False,
    instruments: InstrumentRegistry | None = None,
    **policy: object,
) -> tuple[RiskGateway, ApprovalVerifier, ManualClock]:
    clock = clock or ManualClock(NOW)
    policy_values: dict[str, object] = {"base_currency": "USDT", "max_drawdown_fraction": D("0.2")}
    policy_values.update(policy)
    gateway = RiskGateway(
        limits=limits or make_limits(),
        policy=GatewayPolicy(**policy_values),  # type: ignore[arg-type]
        instruments=instruments or make_registry(),
        signer=ApprovalSigner(key=KEY, key_id=KEY_ID),
        clock=clock,
        kill_switch_engaged=kill_switch_engaged,
    )
    return gateway, ApprovalVerifier(keys={KEY_ID: KEY}, clock=clock), clock


def approved_paper_trade(*, intent, risk_result, price_reference, config, evaluated_at, correlation_id, clock=None):
    """Simulate a paper trade with a freshly signed approval for ``intent``."""

    from paper_trading import simulate_paper_trade

    clock = clock or ManualClock(evaluated_at)
    signer = ApprovalSigner(key=KEY, key_id=KEY_ID)
    approval = signer.issue(
        intent=intent,
        approved_quantity=intent.quantity,
        approved_notional=intent.quantity * price_reference.price,
        issued_at=clock.now(),
        ttl=timedelta(seconds=5),
    )
    return simulate_paper_trade(
        intent=intent,
        risk_result=risk_result,
        approval=approval,
        verifier=ApprovalVerifier(keys={KEY_ID: KEY}, clock=clock),
        price_reference=price_reference,
        config=config,
        evaluated_at=evaluated_at,
        correlation_id=correlation_id,
    )
