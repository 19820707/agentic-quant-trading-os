"""Risk Gateway: stateful, fail-closed, and the only issuer of approvals."""

import inspect
import unittest
from datetime import timedelta

from packages.domain import OrderType, RiskDecision, SignalSide
from risk import RiskGatewayError, gateway as gateway_module
from tests.support.trading import BTC, ETH, NOW, D, make_fill, make_gateway, make_intent, make_limits, make_portfolio, make_price

LONG_ONE_BTC = (make_fill(SignalSide.BUY, "1", "30000"),)


def rules(decision) -> set[str]:
    return {violation.rule_id for violation in decision.result.violations}


class KillSwitchTests(unittest.TestCase):
    def test_gateway_starts_with_the_kill_switch_engaged(self):
        gateway, _, _ = make_gateway(kill_switch_engaged=True)

        decision = gateway.evaluate(make_intent(), portfolio=make_portfolio(), price_reference=make_price())

        self.assertTrue(gateway.kill_switch_engaged)
        self.assertEqual(decision.result.decision, RiskDecision.REJECT)
        self.assertIn("kill_switch", rules(decision))
        self.assertIsNone(decision.token)

    def test_release_needs_two_distinct_approvers(self):
        gateway, _, _ = make_gateway(kill_switch_engaged=True)

        for approvers in ((), ("ana",), ("ana", "ana"), ("ana", " "), ("ana", " ana ")):
            with self.subTest(approvers=approvers):
                with self.assertRaises(RiskGatewayError):
                    gateway.release_kill_switch(approvers)
                self.assertTrue(gateway.kill_switch_engaged)

        gateway.release_kill_switch(("ana", "rui"))
        self.assertFalse(gateway.kill_switch_engaged)

    def test_one_caller_can_engage_and_it_blocks_even_risk_reducing_orders(self):
        gateway, _, _ = make_gateway()
        gateway.engage_kill_switch("operator stop")

        decision = gateway.evaluate(
            make_intent(side=SignalSide.SELL),
            portfolio=make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"}),
            price_reference=make_price(),
        )

        self.assertIn("kill_switch", rules(decision))


class ApprovalPathTests(unittest.TestCase):
    def test_clean_order_is_approved_with_a_token_the_verifier_accepts(self):
        gateway, verifier, _ = make_gateway()
        intent = make_intent()

        decision = gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())

        self.assertTrue(decision.approved)
        self.assertEqual(decision.result.decision, RiskDecision.APPROVE)
        self.assertTrue(decision.result.approved_for_execution)
        self.assertEqual(decision.result.approved_quantity, D("1"))
        self.assertEqual(decision.result.approved_notional, D("30000"))
        self.assertEqual(decision.equity, D("100000"))
        verifier.consume(decision.token, intent)

    def test_rejection_carries_no_token_and_approves_nothing(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(quantity="2"), portfolio=make_portfolio(), price_reference=make_price()
        )

        self.assertFalse(decision.approved)
        self.assertIsNone(decision.token)
        self.assertFalse(decision.result.approved_for_execution)
        self.assertEqual(decision.result.approved_quantity, D("0"))
        self.assertIn("max_order_notional", rules(decision))

    def test_same_intent_is_not_approved_twice(self):
        gateway, _, _ = make_gateway()
        intent = make_intent()

        first = gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())
        second = gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())

        self.assertTrue(first.approved)
        self.assertIn("duplicate_order", rules(second))

    def test_a_rejected_intent_can_be_evaluated_again(self):
        gateway, _, clock = make_gateway()
        intent = make_intent()
        stale = make_price(observed_at=NOW - timedelta(minutes=5))

        self.assertIn("stale_price", rules(gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=stale)))
        self.assertTrue(gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price()).approved)

    def test_identical_runs_produce_identical_decisions_and_tokens(self):
        def run():
            gateway, _, _ = make_gateway()
            return [
                gateway.evaluate(make_intent(tag=tag), portfolio=make_portfolio(), price_reference=make_price())
                for tag in ("", ".b", ".c")
            ]

        self.assertEqual(run(), run())

    def test_gateway_never_reads_the_system_clock(self):
        source = inspect.getsource(gateway_module)

        self.assertNotIn("datetime.now", source)
        self.assertNotIn("time.time", source)


class PriceReferenceTests(unittest.TestCase):
    def test_stale_and_future_dated_prices_are_rejected(self):
        gateway, _, _ = make_gateway()
        cases = {
            "stale_price": make_price(observed_at=NOW - timedelta(seconds=31)),
            "future_price": make_price(observed_at=NOW + timedelta(seconds=2)),
        }
        for rule, price in cases.items():
            with self.subTest(rule=rule):
                decision = gateway.evaluate(make_intent(tag=rule), portfolio=make_portfolio(), price_reference=price)
                self.assertIn(rule, rules(decision))

    def test_price_for_another_symbol_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(), portfolio=make_portfolio(), price_reference=make_price("3000", symbol=ETH)
        )

        self.assertIn("reference_mismatch", rules(decision))

    def test_limit_price_far_from_the_reference_is_rejected(self):
        gateway, _, _ = make_gateway()
        intent = make_intent(order_type=OrderType.LIMIT, limit_price="31000")

        self.assertIn("price_band", rules(gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())))

    def test_thin_liquidity_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(make_intent(), portfolio=make_portfolio(), price_reference=make_price(liquidity="10"))

        self.assertIn("minimum_liquidity", rules(decision))


class ExposureTests(unittest.TestCase):
    def test_approved_orders_reserve_exposure_until_they_finish(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_symbol_exposure=D("60000")))
        portfolio = make_portfolio()

        first = gateway.evaluate(make_intent(tag=".a"), portfolio=portfolio, price_reference=make_price())
        second = gateway.evaluate(make_intent(tag=".b"), portfolio=portfolio, price_reference=make_price())
        third = gateway.evaluate(make_intent(tag=".c"), portfolio=portfolio, price_reference=make_price())

        self.assertTrue(first.approved and second.approved)
        self.assertIn("max_symbol_exposure", rules(third))
        self.assertEqual(len(gateway.open_reservations), 2)

    def test_cancelled_order_frees_its_reservation(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_symbol_exposure=D("30000")))
        portfolio = make_portfolio()
        first = make_intent(tag=".a")

        self.assertTrue(gateway.evaluate(first, portfolio=portfolio, price_reference=make_price()).approved)
        blocked = gateway.evaluate(make_intent(tag=".b"), portfolio=portfolio, price_reference=make_price())
        gateway.release(first.order_intent_id)
        allowed = gateway.evaluate(make_intent(tag=".c"), portfolio=portfolio, price_reference=make_price())

        self.assertIn("max_symbol_exposure", rules(blocked))
        self.assertTrue(allowed.approved)

    def test_partial_fill_shrinks_the_reservation(self):
        gateway, _, _ = make_gateway()
        intent = make_intent()
        gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())

        gateway.on_fill(intent.order_intent_id, remaining_quantity=D("0.25"))
        (reservation,) = gateway.open_reservations
        self.assertEqual(reservation.signed_quantity, D("0.25"))
        self.assertEqual(reservation.signed_notional, D("7500.00"))

        gateway.on_fill(intent.order_intent_id, remaining_quantity=D("0"))
        self.assertEqual(gateway.open_reservations, ())

    def test_unused_approval_releases_its_reservation_when_it_expires(self):
        gateway, _, clock = make_gateway()
        gateway.evaluate(make_intent(tag=".a"), portfolio=make_portfolio(), price_reference=make_price())

        clock.set(NOW + timedelta(seconds=6))
        gateway.evaluate(
            make_intent(tag=".b", created_at=clock.now()),
            portfolio=make_portfolio(),
            price_reference=make_price(observed_at=clock.now()),
        )

        self.assertEqual(len(gateway.open_reservations), 1)

    def test_working_order_keeps_its_reservation_after_the_token_expires(self):
        gateway, _, clock = make_gateway()
        intent = make_intent(tag=".a")
        gateway.evaluate(intent, portfolio=make_portfolio(), price_reference=make_price())
        gateway.mark_working(intent.order_intent_id)

        clock.set(NOW + timedelta(minutes=10))
        gateway.evaluate(
            make_intent(tag=".b", created_at=clock.now()),
            portfolio=make_portfolio(),
            price_reference=make_price(observed_at=clock.now()),
        )

        self.assertEqual(len(gateway.open_reservations), 2)

    def test_leverage_is_measured_against_true_equity(self):
        gateway, _, _ = make_gateway()
        portfolio = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"})

        decision = gateway.evaluate(
            make_intent(symbol=ETH, quantity="10"), portfolio=portfolio, price_reference=make_price("3000", symbol=ETH)
        )

        # Gross 60000 against equity 100000 is 0.6x. Measured against cash
        # alone it would wrongly look like 0.86x.
        self.assertTrue(decision.approved)
        self.assertEqual(decision.equity, D("100000"))

    def test_gross_and_venue_limits_count_longs_and_shorts_together(self):
        gateway, _, _ = make_gateway(allow_short=True, limits=make_limits(max_venue_exposure=D("50000")))
        portfolio = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"})

        decision = gateway.evaluate(
            make_intent(symbol=ETH, quantity="10", side=SignalSide.SELL),
            portfolio=portfolio,
            price_reference=make_price("3000", symbol=ETH),
        )

        self.assertIn("max_venue_exposure", rules(decision))

    def test_buy_without_enough_cash_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(), portfolio=make_portfolio(cash={"USDT": "20000"}), price_reference=make_price()
        )

        self.assertIn("insufficient_cash", rules(decision))

    def test_cash_already_promised_to_working_buys_is_not_spent_twice(self):
        gateway, _, _ = make_gateway()
        portfolio = make_portfolio(cash={"USDT": "50000"})

        first = gateway.evaluate(make_intent(tag=".a"), portfolio=portfolio, price_reference=make_price())
        second = gateway.evaluate(make_intent(tag=".b"), portfolio=portfolio, price_reference=make_price())

        self.assertTrue(first.approved)
        self.assertIn("insufficient_cash", rules(second))

    def test_short_selling_is_off_unless_the_policy_allows_it(self):
        blocked_gateway, _, _ = make_gateway()
        allowed_gateway, _, _ = make_gateway(allow_short=True)
        sell = make_intent(side=SignalSide.SELL)

        blocked = blocked_gateway.evaluate(sell, portfolio=make_portfolio(), price_reference=make_price())
        allowed = allowed_gateway.evaluate(sell, portfolio=make_portfolio(), price_reference=make_price())

        self.assertIn("short_not_allowed", rules(blocked))
        self.assertTrue(allowed.approved)

    def test_portfolio_that_cannot_be_valued_is_rejected(self):
        gateway, _, _ = make_gateway()

        decision = gateway.evaluate(
            make_intent(), portfolio=make_portfolio(cash={"USDT": "100000", "EUR": "5"}), price_reference=make_price()
        )

        self.assertIn("valuation", rules(decision))
        self.assertIsNone(decision.equity)


class LossLimitTests(unittest.TestCase):
    def _gateway_after_a_good_morning(self, **kwargs):
        gateway, verifier, clock = make_gateway(**kwargs)
        healthy = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"})
        gateway.evaluate(
            make_intent(symbol=ETH, quantity="0.1", tag=".warmup"),
            portfolio=healthy,
            price_reference=make_price("3000", symbol=ETH),
        )
        return gateway, clock

    def test_daily_loss_blocks_new_risk(self):
        gateway, _ = self._gateway_after_a_good_morning()
        losing = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "24000"})

        decision = gateway.evaluate(
            make_intent(symbol=ETH, quantity="0.1", tag=".more"),
            portfolio=losing,
            price_reference=make_price("3000", symbol=ETH),
        )

        self.assertIn("max_daily_loss", rules(decision))

    def test_order_that_only_reduces_a_position_passes_while_loss_limits_are_breached(self):
        gateway, _ = self._gateway_after_a_good_morning()
        losing = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "24000"})

        decision = gateway.evaluate(
            make_intent(side=SignalSide.SELL, quantity="1", tag=".exit"),
            portfolio=losing,
            price_reference=make_price("24000"),
        )

        self.assertTrue(decision.approved)
        self.assertTrue(decision.reduce_only)

    def test_selling_more_than_is_held_is_not_treated_as_reducing(self):
        gateway, _ = self._gateway_after_a_good_morning()
        losing = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "24000"})

        decision = gateway.evaluate(
            make_intent(side=SignalSide.SELL, quantity="1.5", tag=".flip"),
            portfolio=losing,
            price_reference=make_price("24000"),
        )

        self.assertFalse(decision.reduce_only)
        self.assertIn("short_not_allowed", rules(decision))
        self.assertIn("max_daily_loss", rules(decision))

    def test_drawdown_is_measured_as_a_fraction_of_the_high_water_mark(self):
        gateway, _ = self._gateway_after_a_good_morning(limits=make_limits(max_daily_loss=D("90000"), max_drawdown=D("90000")))
        crashed = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "5000"})

        decision = gateway.evaluate(
            make_intent(symbol=ETH, quantity="0.1", tag=".more"),
            portfolio=crashed,
            price_reference=make_price("3000", symbol=ETH),
        )

        self.assertEqual(gateway.high_water_mark, D("100000"))
        self.assertEqual(rules(decision), {"max_drawdown_fraction"})

    def test_daily_loss_baseline_resets_on_a_new_day(self):
        gateway, clock = self._gateway_after_a_good_morning(limits=make_limits(max_drawdown=D("90000")), max_drawdown_fraction=D("0.9"))
        losing = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "24000"})

        clock.set(NOW + timedelta(days=1))
        decision = gateway.evaluate(
            make_intent(symbol=ETH, quantity="0.1", tag=".next-day", created_at=clock.now()),
            portfolio=losing,
            price_reference=make_price("3000", symbol=ETH, observed_at=clock.now()),
        )

        self.assertTrue(decision.approved)


class ThrottleTests(unittest.TestCase):
    def test_order_rate_limit_uses_the_gateways_own_count(self):
        gateway, _, clock = make_gateway(limits=make_limits(max_orders_per_minute=2, max_open_orders=50))
        portfolio = make_portfolio()

        def attempt(tag):
            return gateway.evaluate(
                make_intent(quantity="0.01", tag=tag, created_at=clock.now()),
                portfolio=portfolio,
                price_reference=make_price(observed_at=clock.now()),
            )

        self.assertTrue(attempt(".a").approved)
        self.assertTrue(attempt(".b").approved)
        self.assertIn("max_orders_per_minute", rules(attempt(".c")))

        clock.set(NOW + timedelta(seconds=61))
        self.assertTrue(attempt(".d").approved)

    def test_open_order_limit_counts_live_reservations(self):
        gateway, _, _ = make_gateway(limits=make_limits(max_open_orders=1))
        portfolio = make_portfolio()

        self.assertTrue(gateway.evaluate(make_intent(quantity="0.01", tag=".a"), portfolio=portfolio, price_reference=make_price()).approved)
        blocked = gateway.evaluate(make_intent(quantity="0.01", tag=".b"), portfolio=portfolio, price_reference=make_price())

        self.assertIn("max_open_orders", rules(blocked))


if __name__ == "__main__":
    unittest.main()
