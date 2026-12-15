from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from backtesting import BacktestConfig, BacktestError, run_event_driven_backtest
from packages.domain import (
    CorrelationId,
    Instrument,
    InstrumentRegistry,
    InstrumentType,
    spot_instrument,
    OHLCVCandle,
    RiskDecision,
    Signal,
    SignalMetadata,
    SignalSide,
    SignalStrength,
    StrategyId,
    StrategyVersion,
    Symbol,
    Venue,
)
from risk import RiskLimits, RiskRuntimeState
from strategies import MovingAverageCrossoverParameters, MovingAverageCrossoverStrategy, StrategyConfig
from strategies.base import StrategyOutput


NOW = datetime(2026, 5, 15, 12, 0, tzinfo=timezone.utc)
BTC = Symbol("BTC/USDT")
PAPER = Venue("paper")


def candle(index: int, close: str, volume: str = "1000") -> OHLCVCandle:
    price = Decimal(close)
    return OHLCVCandle(
        symbol=BTC,
        venue=PAPER,
        timestamp=NOW + timedelta(minutes=index),
        open=price,
        high=price + Decimal("1"),
        low=price - Decimal("1"),
        close=price,
        volume=Decimal(volume),
    )


def events() -> tuple[OHLCVCandle, ...]:
    return (
        candle(0, "100"),
        candle(1, "101"),
        candle(2, "104"),
        candle(3, "105"),
    )


def strategy() -> MovingAverageCrossoverStrategy:
    return MovingAverageCrossoverStrategy(
        StrategyConfig(
            strategy_id=StrategyId("bt.ma"),
            strategy_version=StrategyVersion("1.0.0"),
            symbol=BTC,
            venue=PAPER,
        ),
        MovingAverageCrossoverParameters(short_window=2, long_window=3),
    )


def config(**overrides: object) -> BacktestConfig:
    values = {
        "backtest_id": "bt_fixture",
        "portfolio_id": "portfolio_fixture",
        "starting_cash": Decimal("10000"),
        "order_quantity": Decimal("1"),
    }
    values.update(overrides)
    return BacktestConfig(**values)


def limits(**overrides: object) -> RiskLimits:
    values = {
        "max_order_notional": Decimal("1000"),
        "max_symbol_exposure": Decimal("5000"),
        "max_venue_exposure": Decimal("5000"),
        "max_gross_exposure": Decimal("10000"),
        "max_leverage": Decimal("2"),
        "max_daily_loss": Decimal("1000"),
        "max_drawdown": Decimal("2000"),
        "max_open_orders": 100,
        "max_orders_per_minute": 20,
        "stale_price_after": timedelta(minutes=5),
        "max_price_deviation_bps": Decimal("250"),
        "min_liquidity_notional": Decimal("1000"),
    }
    values.update(overrides)
    return RiskLimits(**values)


class BacktestingEngineTests(unittest.TestCase):
    def test_config_blocks_live_network_credentials_and_unsafe_paper_fill(self) -> None:
        for flag in ("live_trading_enabled", "network_allowed", "credentials_allowed"):
            with self.subTest(flag=flag):
                with self.assertRaises(BacktestError):
                    config(**{flag: True})

        with self.assertRaises(BacktestError):
            config(allow_paper_fills=True, paper_runtime_enabled=False)

    def test_backtest_generates_signals_but_blocks_order_intents_by_default(self) -> None:
        result = run_event_driven_backtest(
            config=config(),
            strategy=strategy(),
            events=events(),
            risk_limits=limits(),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
        )

        self.assertEqual(result.runtime_mode, "local_research_only")
        self.assertEqual(result.metrics.events_seen, 4)
        self.assertEqual(result.metrics.candles_seen, 4)
        self.assertEqual(result.metrics.signals_emitted, 2)
        self.assertEqual(result.metrics.order_intents_created, 0)
        self.assertEqual(result.metrics.risk_checks, 0)
        self.assertTrue(all(warning.startswith("order_intent_creation_blocked:") for warning in result.warnings))
        self.assertFalse(result.live_trading_used)
        self.assertFalse(result.network_used)
        self.assertFalse(result.credentials_used)

    def test_order_intent_research_path_runs_risk_but_remains_fail_closed(self) -> None:
        result = run_event_driven_backtest(
            config=config(allow_order_intent_creation=True),
            strategy=strategy(),
            events=events(),
            risk_limits=limits(),
            risk_runtime=RiskRuntimeState(kill_switch_active=True, peak_equity=Decimal("10000")),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
        )

        self.assertEqual(result.metrics.order_intents_created, 2)
        self.assertEqual(result.metrics.risk_checks, 2)
        self.assertEqual(result.metrics.rejected_risk_checks, 2)
        self.assertTrue(all(risk_result.decision is RiskDecision.REJECT for risk_result in result.risk_results))
        self.assertEqual(result.metrics.paper_fills, 0)

    def test_backtest_is_deterministic_for_same_inputs(self) -> None:
        first = run_event_driven_backtest(
            config=config(allow_order_intent_creation=True),
            strategy=strategy(),
            events=events(),
            risk_limits=limits(),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
        )
        second = run_event_driven_backtest(
            config=config(allow_order_intent_creation=True),
            strategy=strategy(),
            events=events(),
            risk_limits=limits(),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
        )

        self.assertEqual([signal.signal_id for signal in first.signals], [signal.signal_id for signal in second.signals])
        self.assertEqual(
            [intent.order_intent_id for intent in first.order_intents],
            [intent.order_intent_id for intent in second.order_intents],
        )
        self.assertEqual(first.metrics, second.metrics)


def bar(index: int, open_: str, close: str, volume: str = "1000") -> OHLCVCandle:
    opened, closed = Decimal(open_), Decimal(close)
    return OHLCVCandle(
        symbol=BTC,
        venue=PAPER,
        timestamp=NOW + timedelta(minutes=index),
        open=opened,
        high=max(opened, closed) + Decimal("1"),
        low=min(opened, closed) - Decimal("1"),
        close=closed,
        volume=Decimal(volume),
    )


class ScriptedStrategy:
    """Emits a fixed side on chosen bar indexes, so the expected trades are known by hand."""

    def __init__(self, script: dict[int, SignalSide]) -> None:
        self._script = script
        self._bars_seen = 0
        self.closes_seen: list[Decimal] = []

    def on_market_data(self, event: OHLCVCandle, context) -> StrategyOutput:
        index = self._bars_seen
        self._bars_seen += 1
        self.closes_seen.append(event.close)
        side = self._script.get(index)
        if side is None:
            return StrategyOutput()
        return StrategyOutput(
            signals=(
                Signal.deterministic(
                    strategy_id=StrategyId("bt.scripted"),
                    strategy_version=StrategyVersion("1.0.0"),
                    symbol=event.symbol,
                    venue=event.venue,
                    side=side,
                    strength=SignalStrength(Decimal("1")),
                    generated_at=event.timestamp,
                    metadata=SignalMetadata(model_version="scripted", rationale=f"bar {index}"),
                ),
            )
        )


def run(strategy_, bars, **overrides):
    return run_event_driven_backtest(
        config=config(allow_order_intent_creation=True, allow_paper_fills=True, paper_runtime_enabled=True, **overrides),
        strategy=strategy_,
        events=tuple(bars),
        risk_limits=limits(),
        started_at=NOW,
        correlation_id=CorrelationId("corr_backtest"),
    )


ROUND_TRIP = (bar(0, "100", "100"), bar(1, "102", "110"), bar(2, "112", "120"), bar(3, "125", "130"), bar(4, "131", "131"))


class BacktestExecutionTests(unittest.TestCase):
    def test_order_fills_at_the_next_bars_open_not_at_the_signal_bars_close(self) -> None:
        result = run(ScriptedStrategy({0: SignalSide.BUY}), ROUND_TRIP)

        (paper_result,) = result.paper_results
        (fill,) = paper_result.fills
        self.assertEqual(fill.price, Decimal("102"))
        self.assertEqual(fill.filled_at, NOW + timedelta(minutes=1))
        self.assertNotEqual(fill.price, ROUND_TRIP[0].close)

    def test_round_trip_profit_and_equity_curve_match_a_hand_calculation(self) -> None:
        # Buy 1 at bar 1 open (102), sell 1 at bar 3 open (125): profit 23.
        result = run(ScriptedStrategy({0: SignalSide.BUY, 2: SignalSide.SELL}), ROUND_TRIP)

        self.assertEqual(result.metrics.paper_fills, 2)
        self.assertEqual(result.metrics.approved_risk_checks, 2)
        self.assertEqual(result.metrics.total_pnl, Decimal("23"))
        self.assertEqual(result.metrics.final_equity, Decimal("10023"))
        self.assertEqual(
            [equity for _, equity in result.equity_curve],
            [Decimal("10000"), Decimal("10008"), Decimal("10018"), Decimal("10023"), Decimal("10023")],
        )
        self.assertEqual(result.metrics.max_drawdown, Decimal("0"))

    def test_open_position_is_marked_to_market_instead_of_counted_as_a_loss(self) -> None:
        result = run(ScriptedStrategy({0: SignalSide.BUY}), ROUND_TRIP)

        # Cash fell by 102, but the position is worth 131 at the last close.
        self.assertEqual(result.metrics.final_equity, Decimal("10029"))
        self.assertEqual(result.metrics.total_pnl, Decimal("29"))

    def test_falling_market_shows_up_as_drawdown(self) -> None:
        falling = (bar(0, "100", "100"), bar(1, "100", "90"), bar(2, "90", "80"), bar(3, "80", "95"))

        result = run(ScriptedStrategy({0: SignalSide.BUY}), falling)

        self.assertEqual(result.metrics.max_drawdown, Decimal("20"))
        self.assertEqual(result.metrics.max_drawdown_fraction, Decimal("20") / Decimal("10000"))
        self.assertEqual(result.metrics.final_equity, Decimal("9995"))

    def test_fees_and_slippage_reduce_the_result(self) -> None:
        free = run(ScriptedStrategy({0: SignalSide.BUY, 2: SignalSide.SELL}), ROUND_TRIP)
        costly = run(
            ScriptedStrategy({0: SignalSide.BUY, 2: SignalSide.SELL}),
            ROUND_TRIP,
            fee_bps=Decimal("10"),
            slippage_bps=Decimal("100"),
        )

        # Buy at 102 * 1.01 = 103.02, sell at 125 * 0.99 = 123.75; fees 0.1% of each.
        expected_fees = (Decimal("103.02") + Decimal("123.75")) * Decimal("0.001")
        self.assertEqual(costly.metrics.fees_paid, expected_fees)
        self.assertEqual(costly.metrics.total_pnl, Decimal("123.75") - Decimal("103.02") - expected_fees)
        self.assertLess(costly.metrics.total_pnl, free.metrics.total_pnl)
        self.assertIn("zero_cost_model:results_ignore_fees_and_slippage", free.warnings)
        self.assertNotIn("zero_cost_model:results_ignore_fees_and_slippage", costly.warnings)

    def test_strategy_only_sees_bars_up_to_the_one_just_completed(self) -> None:
        strategy_ = ScriptedStrategy({})
        seen_at_each_step: list[int] = []
        original = strategy_.on_market_data

        def spy(event, context):
            output = original(event, context)
            seen_at_each_step.append(len(strategy_.closes_seen))
            return output

        strategy_.on_market_data = spy
        run(strategy_, ROUND_TRIP)

        self.assertEqual(seen_at_each_step, [1, 2, 3, 4, 5])

    def test_risk_limits_bind_on_the_real_simulated_portfolio(self) -> None:
        # Symbol exposure limit is 5000 and each order is 100 units at about 100.
        many_buys = ScriptedStrategy({index: SignalSide.BUY for index in range(8)})
        flat = tuple(bar(index, "100", "100") for index in range(10))

        result = run_event_driven_backtest(
            config=config(
                allow_order_intent_creation=True,
                allow_paper_fills=True,
                paper_runtime_enabled=True,
                order_quantity=Decimal("10"),
                starting_cash=Decimal("100000"),
            ),
            strategy=many_buys,
            events=flat,
            risk_limits=limits(),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
        )

        self.assertEqual(result.metrics.paper_fills, 5)
        self.assertEqual(result.metrics.rejected_risk_checks, 3)
        self.assertTrue(any("max_symbol_exposure" in warning for warning in result.warnings))

    def test_sell_without_a_position_is_rejected_unless_shorting_is_allowed(self) -> None:
        blocked = run(ScriptedStrategy({0: SignalSide.SELL}), ROUND_TRIP)
        allowed = run(ScriptedStrategy({0: SignalSide.SELL}), ROUND_TRIP, allow_short=True)

        self.assertEqual(blocked.metrics.paper_fills, 0)
        self.assertTrue(any("short_not_allowed" in warning for warning in blocked.warnings))
        self.assertEqual(allowed.metrics.paper_fills, 1)
        # Short 1 at 102, marked at 131: a loss of 29.
        self.assertEqual(allowed.metrics.total_pnl, Decimal("-29"))

    def test_signal_on_the_last_bar_is_reported_as_unfilled(self) -> None:
        result = run(ScriptedStrategy({4: SignalSide.BUY}), ROUND_TRIP)

        self.assertEqual(result.metrics.paper_fills, 0)
        self.assertEqual(result.metrics.unfilled_intents, 1)
        self.assertTrue(any(warning.startswith("intent_unfilled_at_end:") for warning in result.warnings))

    def test_out_of_order_or_duplicate_bars_are_refused(self) -> None:
        with self.assertRaises(BacktestError):
            run(ScriptedStrategy({}), (ROUND_TRIP[1], ROUND_TRIP[0]))
        with self.assertRaises(BacktestError):
            run(ScriptedStrategy({}), (ROUND_TRIP[0], ROUND_TRIP[0]))

    def test_full_run_with_fills_is_reproducible(self) -> None:
        def once():
            return run(ScriptedStrategy({0: SignalSide.BUY, 2: SignalSide.SELL}), ROUND_TRIP, fee_bps=Decimal("10"))

        first, second = once(), once()

        self.assertEqual(first.metrics, second.metrics)
        self.assertEqual(first.equity_curve, second.equity_curve)
        self.assertEqual(first.risk_results, second.risk_results)
        self.assertEqual(first.paper_results, second.paper_results)

    def test_moving_average_strategy_now_trades_end_to_end(self) -> None:
        result = run(strategy(), events() + (candle(4, "106"),))

        self.assertGreaterEqual(result.metrics.paper_fills, 1)
        self.assertEqual(result.metrics.review_risk_checks, 0)


class BacktestInstrumentTests(unittest.TestCase):
    def _run(self, registry, **overrides):
        return run_event_driven_backtest(
            config=config(allow_order_intent_creation=True, allow_paper_fills=True, paper_runtime_enabled=True, **overrides),
            strategy=ScriptedStrategy({0: SignalSide.BUY}),
            events=ROUND_TRIP,
            risk_limits=limits(),
            started_at=NOW,
            correlation_id=CorrelationId("corr_backtest"),
            instruments=registry,
        )

    def test_run_without_definitions_says_venue_rules_were_not_applied(self) -> None:
        result = run(ScriptedStrategy({0: SignalSide.BUY}), ROUND_TRIP)

        self.assertIn("instruments_inferred_as_spot:no_tick_lot_or_minimum_checks", result.warnings)
        self.assertEqual(result.metrics.paper_fills, 1)

    def test_supplied_definitions_are_enforced(self) -> None:
        whole_units = InstrumentRegistry((spot_instrument("BTC/USDT", "paper", tick_size=Decimal("1"), lot_size=Decimal("1")),))

        allowed = self._run(whole_units, order_quantity=Decimal("2"))
        blocked = self._run(whole_units, order_quantity=Decimal("1.5"))

        self.assertEqual(allowed.metrics.paper_fills, 1)
        self.assertNotIn("instruments_inferred_as_spot:no_tick_lot_or_minimum_checks", allowed.warnings)
        self.assertEqual(blocked.metrics.paper_fills, 0)
        self.assertTrue(any("quantity_grid" in warning for warning in blocked.warnings))

    def test_symbol_missing_from_the_supplied_definitions_does_not_trade(self) -> None:
        other = InstrumentRegistry((spot_instrument("ETH/USDT", "paper", tick_size=Decimal("1"), lot_size=Decimal("1")),))

        result = self._run(other)

        self.assertEqual(result.metrics.paper_fills, 0)
        self.assertTrue(any("unknown_instrument" in warning for warning in result.warnings))

    def test_non_spot_instruments_are_refused_because_the_account_settles_in_full(self) -> None:
        perpetual = InstrumentRegistry(
            (
                Instrument(
                    symbol=BTC,
                    venue=PAPER,
                    instrument_type=InstrumentType.PERPETUAL,
                    base_asset="BTC",
                    quote_asset="USDT",
                    tick_size=Decimal("1"),
                    lot_size=Decimal("1"),
                    min_quantity=Decimal("1"),
                    initial_margin_fraction=Decimal("0.1"),
                    maintenance_margin_fraction=Decimal("0.05"),
                ),
            )
        )

        with self.assertRaises(BacktestError):
            self._run(perpetual)


if __name__ == "__main__":
    unittest.main()
