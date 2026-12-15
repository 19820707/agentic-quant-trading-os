"""Regressions for defects found in the trading runtime audit.

Each test pins one defect: wrong equity, venue netting, future-dated prices in
the advisory evaluator, and approvals that were not bound to their order.
"""

import unittest
from datetime import timedelta

from packages.domain import CorrelationId, RiskCheckRequest, RiskCheckResult, RiskDecision, SignalSide
from paper_trading import PaperRuntimeConfig, PaperTradingError, simulate_paper_trade
from risk import RiskEvaluation, RiskEvaluationError, RiskRuntimeState, evaluate_risk
from risk.evaluator import _portfolio_equity
from tests.support.trading import BTC, ETH, NOW, D, make_fill, make_gateway, make_intent, make_limits, make_portfolio, make_price

LONG_ONE_BTC = (make_fill(SignalSide.BUY, "1", "30000"),)
CORRELATION = CorrelationId("corr_regression")
PAPER_CONFIG = PaperRuntimeConfig(paper_runtime_enabled=True)


def advisory(intent, portfolio, price, **limits):
    return evaluate_risk(
        RiskEvaluation(
            request=RiskCheckRequest(
                risk_check_request_id="req_1", order_intent=intent, portfolio_id="test-portfolio", requested_at=NOW
            ),
            portfolio=portfolio,
            limits=make_limits(**limits),
            runtime=RiskRuntimeState(kill_switch_active=False, peak_equity=D("100000")),
            price_reference=price,
            evaluated_at=NOW,
        )
    )


def rules(result) -> set[str]:
    return {violation.rule_id for violation in result.violations}


class AdvisoryEvaluatorRegressionTests(unittest.TestCase):
    def test_equity_includes_the_value_of_positions(self):
        portfolio = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"})

        self.assertEqual(_portfolio_equity(portfolio), D("100000"))

    def test_balances_in_different_assets_are_never_added_together(self):
        portfolio = make_portfolio(cash={"USDT": "1000", "BTC": "2"})

        with self.assertRaises(RiskEvaluationError):
            _portfolio_equity(portfolio)

    def test_leverage_uses_true_equity(self):
        portfolio = make_portfolio(cash={"USDT": "70000"}, fills=LONG_ONE_BTC, marks={BTC: "30000"})

        # Gross after the order: 30000 + 60000 = 90000 on equity 100000 = 0.9x.
        result = advisory(
            make_intent(symbol=ETH, quantity="20"),
            portfolio,
            make_price("3000", symbol=ETH),
            max_order_notional=D("70000"),
            max_venue_exposure=D("95000"),
            max_gross_exposure=D("95000"),
        )

        self.assertNotIn("max_leverage", rules(result))

    def test_venue_exposure_does_not_net_longs_against_shorts(self):
        portfolio = make_portfolio(
            cash={"USDT": "100000"},
            fills=(make_fill(SignalSide.BUY, "1", "30000"), make_fill(SignalSide.SELL, "10", "3000", symbol=ETH, n=1)),
            marks={BTC: "30000", ETH: "3000"},
        )

        self.assertEqual(portfolio.exposure.by_venue["paper"], D("60000"))
        result = advisory(make_intent(quantity="1"), portfolio, make_price(), max_venue_exposure=D("80000"))
        self.assertIn("max_venue_exposure", rules(result))

    def test_price_dated_after_the_evaluation_is_not_treated_as_fresh(self):
        result = advisory(make_intent(), make_portfolio(), make_price(observed_at=NOW + timedelta(minutes=1)))

        self.assertIn("stale_price", rules(result))

    def test_advisory_evaluator_still_never_approves(self):
        result = advisory(make_intent(quantity="0.1"), make_portfolio(), make_price())

        self.assertEqual(result.decision, RiskDecision.REVIEW)
        self.assertFalse(result.approved_for_execution)


class ApprovalBindingRegressionTests(unittest.TestCase):
    def setUp(self):
        self.gateway, self.verifier, self.clock = make_gateway()
        self.intent = make_intent(tag=".a")
        self.decision = self.gateway.evaluate(self.intent, portfolio=make_portfolio(), price_reference=make_price())

    def _simulate(self, intent, risk_result, approval):
        return simulate_paper_trade(
            intent=intent,
            risk_result=risk_result,
            approval=approval,
            verifier=self.verifier,
            price_reference=make_price(),
            config=PAPER_CONFIG,
            evaluated_at=self.clock.now(),
            correlation_id=CORRELATION,
        )

    def test_gateway_approval_executes_its_own_order(self):
        result = self._simulate(self.intent, self.decision.result, self.decision.token)

        self.assertEqual(len(result.fills), 1)

    def test_approval_for_one_order_cannot_execute_another(self):
        other = make_intent(tag=".b", quantity="1")

        with self.assertRaisesRegex(PaperTradingError, "does not belong"):
            self._simulate(other, self.decision.result, self.decision.token)

    def test_approval_cannot_be_used_twice(self):
        self._simulate(self.intent, self.decision.result, self.decision.token)

        with self.assertRaisesRegex(PaperTradingError, "already been used"):
            self._simulate(self.intent, self.decision.result, self.decision.token)

    def test_expired_approval_is_refused(self):
        self.clock.set(NOW + timedelta(seconds=10))

        with self.assertRaisesRegex(PaperTradingError, "expired"):
            self._simulate(self.intent, self.decision.result, self.decision.token)

    def test_hand_made_approve_result_without_a_token_is_refused(self):
        forged = RiskCheckResult(
            risk_check_result_id="forged",
            request_id="forged",
            decision=RiskDecision.APPROVE,
            checked_at=NOW,
            violations=(),
            approved_quantity=D("1"),
            approved_notional=D("30000"),
            approved_for_execution=True,
        )

        with self.assertRaisesRegex(PaperTradingError, "signed approval token"):
            self._simulate(self.intent, forged, None)

    def test_rejected_decision_has_nothing_to_execute(self):
        rejected = self.gateway.evaluate(
            make_intent(tag=".big", quantity="5"), portfolio=make_portfolio(), price_reference=make_price()
        )

        with self.assertRaises(PaperTradingError):
            self._simulate(make_intent(tag=".big", quantity="5"), rejected.result, rejected.token)


if __name__ == "__main__":
    unittest.main()
