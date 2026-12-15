"""Risk Gateway with instrument definitions: sizing, venue rules and margin."""

import unittest
from datetime import timedelta

from packages.domain import (
    Instrument,
    InstrumentRegistry,
    InstrumentType,
    OrderType,
    PortfolioSnapshot,
    Position,
    SignalSide,
    Symbol,
    Venue,
    spot_instrument,
)
from portfolio import PortfolioValuationError, value_portfolio
from tests.support.trading import (
    BTC,
    NOW,
    PAPER,
    PERP,
    D,
    make_fill,
    make_gateway,
    make_intent,
    make_limits,
    make_portfolio,
    make_price,
    make_registry,
)


def rules(decision) -> set[str]:
    return {violation.rule_id for violation in decision.result.violations}


def perp_price(price: str = "30000") -> object:
    return make_price(price, symbol=PERP)


def with_position(portfolio: PortfolioSnapshot, position: Position) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        portfolio_id=portfolio.portfolio_id,
        timestamp=portfolio.timestamp,
        balances=portfolio.balances,
        positions=portfolio.positions + (position,),
        exposure=portfolio.exposure,
        pnl=portfolio.pnl,
    )


def perp_position(quantity: str, entry: str, mark: str) -> Position:
    qty = D(quantity)
    return Position(
        symbol=Symbol(PERP),
        venue=Venue(PAPER),
        quantity=qty,
        average_entry_price=D(entry),
        unrealized_pnl=(D(mark) - D(entry)) * qty,
        realized_pnl=D("0"),
    )


class InstrumentRuleTests(unittest.TestCase):
    def test_symbol_without_a_definition_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(symbol="DOGE/USDT"), portfolio=make_portfolio(), price_reference=make_price("0.1", symbol="DOGE/USDT")
        )

        self.assertEqual(rules(decision), {"unknown_instrument"})

    def test_definition_on_another_venue_does_not_count(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(venue="other"), portfolio=make_portfolio(), price_reference=make_price(venue="other")
        )

        self.assertIn("unknown_instrument", rules(decision))

    def test_quantity_off_the_lot_grid_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(quantity="0.0015"), portfolio=make_portfolio(), price_reference=make_price()
        )

        self.assertIn("quantity_grid", rules(decision))

    def test_limit_price_off_the_tick_grid_is_rejected(self):
        gateway, _, _ = make_gateway()
        off_tick = make_intent(order_type=OrderType.LIMIT, limit_price="30000.005", tag=".off")
        on_tick = make_intent(order_type=OrderType.LIMIT, limit_price="30000.01", tag=".on")

        self.assertIn("price_tick", rules(gateway.evaluate(off_tick, portfolio=make_portfolio(), price_reference=make_price())))
        self.assertTrue(gateway.evaluate(on_tick, portfolio=make_portfolio(), price_reference=make_price()).approved)

    def test_order_below_the_venue_minimum_value_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(quantity="0.001"), portfolio=make_portfolio(), price_reference=make_price("5000")
        )

        self.assertIn("min_notional", rules(decision))

    def test_halted_and_expired_instruments_are_rejected(self):
        halted = spot_instrument("SOL/USDT", PAPER, tick_size=D("0.01"), lot_size=D("0.01"))
        halted = Instrument(**{**halted.__dict__, "tradable": False})
        future = Instrument(
            symbol=Symbol("BTC/USDT:USDT-260601"),
            venue=Venue(PAPER),
            instrument_type=InstrumentType.FUTURE,
            base_asset="BTC",
            quote_asset="USDT",
            tick_size=D("0.5"),
            lot_size=D("1"),
            min_quantity=D("1"),
            contract_multiplier=D("0.001"),
            initial_margin_fraction=D("0.1"),
            maintenance_margin_fraction=D("0.05"),
            expires_at=NOW - timedelta(days=1),
        )
        gateway, _, _ = make_gateway(instruments=make_registry(halted, future))

        halted_decision = gateway.evaluate(
            make_intent(symbol="SOL/USDT"), portfolio=make_portfolio(), price_reference=make_price("150", symbol="SOL/USDT")
        )
        expired_decision = gateway.evaluate(
            make_intent(symbol="BTC/USDT:USDT-260601", quantity="10"),
            portfolio=make_portfolio(),
            price_reference=make_price(symbol="BTC/USDT:USDT-260601"),
        )

        self.assertIn("instrument_not_tradable", rules(halted_decision))
        self.assertIn("instrument_expired", rules(expired_decision))


class DerivativeTests(unittest.TestCase):
    def test_notional_uses_the_contract_multiplier(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(symbol=PERP, quantity="100"), portfolio=make_portfolio(), price_reference=perp_price()
        )

        # 100 contracts x 0.001 BTC x 30000 = 3000. Without the multiplier this
        # would read as 3 000 000 and be rejected.
        self.assertTrue(decision.approved)
        self.assertEqual(decision.result.approved_notional, D("3000.000"))

    def test_order_limit_applies_to_the_true_notional(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(symbol=PERP, quantity="2000"), portfolio=make_portfolio(), price_reference=perp_price()
        )

        self.assertIn("max_order_notional", rules(decision))

    def test_derivative_needs_only_its_margin_in_cash(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_leverage=D("10")))
        thin = make_portfolio(cash={"USDT": "5000"})

        # 1000 contracts = 30000 notional, 10% margin = 3000, and 5000 is held.
        decision = gateway.evaluate(make_intent(symbol=PERP, quantity="1000"), portfolio=thin, price_reference=perp_price())

        self.assertTrue(decision.approved)
        (reservation,) = gateway.open_reservations
        self.assertEqual(reservation.reserved_cash, D("3000.0000"))

    def test_derivative_without_enough_margin_is_rejected(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_leverage=D("100")))
        thin = make_portfolio(cash={"USDT": "2000"})

        decision = gateway.evaluate(make_intent(symbol=PERP, quantity="1000"), portfolio=thin, price_reference=perp_price())

        self.assertIn("insufficient_cash", rules(decision))

    def test_margin_already_promised_is_not_reused(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_leverage=D("100"), max_symbol_exposure=D("90000")))
        portfolio = make_portfolio(cash={"USDT": "5000"})

        first = gateway.evaluate(make_intent(symbol=PERP, quantity="1000", tag=".a"), portfolio=portfolio, price_reference=perp_price())
        second = gateway.evaluate(make_intent(symbol=PERP, quantity="1000", tag=".b"), portfolio=portfolio, price_reference=perp_price())

        self.assertTrue(first.approved)
        self.assertIn("insufficient_cash", rules(second))

    def test_shorting_a_derivative_is_not_a_spot_short_sale(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(symbol=PERP, quantity="100", side=SignalSide.SELL), portfolio=make_portfolio(), price_reference=perp_price()
        )

        self.assertTrue(decision.approved)
        self.assertNotIn("short_not_allowed", rules(decision))

    def test_leverage_limit_still_binds_on_margin_products(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_leverage=D("0.25")))

        decision = gateway.evaluate(
            make_intent(symbol=PERP, quantity="1000"), portfolio=make_portfolio(), price_reference=perp_price()
        )

        self.assertIn("max_leverage", rules(decision))

    def test_reducing_a_derivative_position_is_reduce_only(self):
        gateway, _, _ = make_gateway()
        portfolio = with_position(make_portfolio(), perp_position("1000", "30000", "30000"))

        decision = gateway.evaluate(
            make_intent(symbol=PERP, quantity="400", side=SignalSide.SELL), portfolio=portfolio, price_reference=perp_price()
        )

        self.assertTrue(decision.approved)
        self.assertTrue(decision.reduce_only)


class DerivativeValuationTests(unittest.TestCase):
    def test_derivative_adds_profit_to_equity_not_its_whole_notional(self):
        portfolio = with_position(make_portfolio(cash={"USDT": "10000"}), perp_position("1000", "30000", "31000"))

        valuation = value_portfolio(portfolio, base_currency="USDT", instruments=make_registry())

        # 1000 contracts x 0.001 BTC: exposure 31000, profit 1000.
        self.assertEqual(valuation.symbol_exposure(PERP), D("31000.000"))
        self.assertEqual(valuation.equity, D("11000.000"))

    def test_short_derivative_loses_when_the_price_rises(self):
        portfolio = with_position(make_portfolio(cash={"USDT": "10000"}), perp_position("-1000", "30000", "31000"))

        valuation = value_portfolio(portfolio, base_currency="USDT", instruments=make_registry())

        self.assertEqual(valuation.symbol_exposure(PERP), D("-31000.000"))
        self.assertEqual(valuation.equity, D("9000.000"))

    def test_spot_and_derivative_positions_are_valued_together(self):
        spot = make_portfolio(cash={"USDT": "70000"}, fills=(make_fill(SignalSide.BUY, "1", "30000"),), marks={BTC: "30000"})
        portfolio = with_position(spot, perp_position("-1000", "30000", "29000"))

        valuation = value_portfolio(portfolio, base_currency="USDT", instruments=make_registry())

        self.assertEqual(valuation.equity, D("101000.000"))
        self.assertEqual(valuation.gross_exposure, D("59000.000"))
        self.assertEqual(valuation.venue_gross_exposure(PAPER), D("59000.000"))

    def test_position_in_an_unregistered_instrument_cannot_be_valued(self):
        portfolio = with_position(make_portfolio(), perp_position("10", "30000", "30000"))

        with self.assertRaises(PortfolioValuationError):
            value_portfolio(portfolio, base_currency="USDT", instruments=InstrumentRegistry())

    def test_gateway_rejects_when_a_held_position_has_no_definition(self):
        gateway, _, _ = make_gateway(instruments=InstrumentRegistry((make_registry().get(BTC, PAPER),)))
        portfolio = with_position(make_portfolio(), perp_position("10", "30000", "30000"))

        decision = gateway.evaluate(make_intent(), portfolio=portfolio, price_reference=make_price())

        self.assertIn("valuation", rules(decision))


if __name__ == "__main__":
    unittest.main()
