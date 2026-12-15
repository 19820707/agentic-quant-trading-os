"""Portfolio valuation: equity is cash plus the market value of positions."""

import unittest
from decimal import Decimal

from packages.domain import SignalSide
from portfolio import PortfolioValuationError, value_portfolio
from tests.support.trading import BTC, ETH, D, make_fill, make_portfolio


class PortfolioValuationTests(unittest.TestCase):
    def test_buying_an_asset_does_not_change_equity(self):
        before = value_portfolio(make_portfolio(cash={"USDT": "100000"}), base_currency="USDT")
        after = value_portfolio(
            make_portfolio(cash={"USDT": "70000"}, fills=(make_fill(SignalSide.BUY, "1", "30000"),), marks={BTC: "30000"}),
            base_currency="USDT",
        )

        self.assertEqual(before.equity, D("100000"))
        self.assertEqual(after.equity, D("100000"))
        self.assertEqual(after.cash_value, D("70000"))
        self.assertEqual(after.positions_value, D("30000"))

    def test_equity_follows_the_mark_price(self):
        portfolio = make_portfolio(
            cash={"USDT": "70000"}, fills=(make_fill(SignalSide.BUY, "1", "30000"),), marks={BTC: "33000"}
        )

        self.assertEqual(value_portfolio(portfolio, base_currency="USDT").equity, D("103000"))

    def test_short_position_has_negative_value_and_gains_when_price_falls(self):
        portfolio = make_portfolio(
            cash={"USDT": "130000"}, fills=(make_fill(SignalSide.SELL, "1", "30000"),), marks={BTC: "27000"}
        )

        valuation = value_portfolio(portfolio, base_currency="USDT")

        self.assertEqual(valuation.symbol_exposure(BTC), D("-27000"))
        self.assertEqual(valuation.equity, D("103000"))
        self.assertEqual(valuation.gross_exposure, D("27000"))

    def test_long_and_short_on_one_venue_add_up_to_gross_venue_exposure(self):
        portfolio = make_portfolio(
            cash={"USDT": "100000"},
            fills=(make_fill(SignalSide.BUY, "1", "30000"), make_fill(SignalSide.SELL, "10", "3000", symbol=ETH, n=1)),
            marks={BTC: "30000", ETH: "3000"},
        )

        valuation = value_portfolio(portfolio, base_currency="USDT")

        self.assertEqual(valuation.venue_gross_exposure("paper"), D("60000"))
        self.assertEqual(valuation.gross_exposure, D("60000"))
        self.assertEqual(valuation.net_exposure, D("0"))

    def test_cash_in_another_currency_is_converted_not_added(self):
        portfolio = make_portfolio(cash={"USDT": "1000", "BTC": "2"})

        valuation = value_portfolio(portfolio, base_currency="USDT", fx_rates={"BTC": D("30000")})

        self.assertEqual(valuation.equity, D("61000"))
        self.assertEqual(valuation.cash("BTC"), D("2"))

    def test_missing_conversion_rate_fails_closed(self):
        portfolio = make_portfolio(cash={"USDT": "1000", "BTC": "2"})

        with self.assertRaises(PortfolioValuationError):
            value_portfolio(portfolio, base_currency="USDT")

    def test_invalid_conversion_rates_are_rejected(self):
        portfolio = make_portfolio(cash={"USDT": "1000", "BTC": "2"})

        for rate in (Decimal("0"), Decimal("-1"), Decimal("NaN"), 30000.0):
            with self.subTest(rate=rate):
                with self.assertRaises(PortfolioValuationError):
                    value_portfolio(portfolio, base_currency="USDT", fx_rates={"BTC": rate})

    def test_position_quoted_in_another_currency_is_converted(self):
        portfolio = make_portfolio(
            cash={"USDT": "0", "EUR": "1000"},
            fills=(make_fill(SignalSide.BUY, "1", "20000", symbol="BTC/EUR"),),
            marks={"BTC/EUR": "20000"},
        )

        valuation = value_portfolio(portfolio, base_currency="USDT", fx_rates={"EUR": D("1.1")})

        self.assertEqual(valuation.symbol_exposure("BTC/EUR"), D("22000.0"))
        self.assertEqual(valuation.equity, D("23100.0"))


if __name__ == "__main__":
    unittest.main()
