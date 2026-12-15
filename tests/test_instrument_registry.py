"""Instrument definitions and the registry that holds them."""

import unittest
from datetime import timedelta
from decimal import Decimal

from packages.domain import (
    Instrument,
    InstrumentError,
    InstrumentRegistry,
    InstrumentType,
    Symbol,
    UnknownInstrumentError,
    Venue,
    spot_instrument,
)
from tests.support.trading import BTC, ETH, NOW, PAPER, PERP, D, make_registry


def perp(**overrides):
    values = dict(
        symbol=Symbol(PERP),
        venue=Venue(PAPER),
        instrument_type=InstrumentType.PERPETUAL,
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=D("0.5"),
        lot_size=D("1"),
        min_quantity=D("1"),
        contract_multiplier=D("0.001"),
        initial_margin_fraction=D("0.1"),
        maintenance_margin_fraction=D("0.05"),
    )
    values.update(overrides)
    return Instrument(**values)


class InstrumentEconomicsTests(unittest.TestCase):
    def test_spot_notional_is_quantity_times_price(self):
        btc = make_registry().get(BTC, PAPER)

        self.assertEqual(btc.notional(D("0.5"), D("30000")), D("15000.0"))
        self.assertEqual(btc.initial_margin(D("0.5"), D("30000")), D("15000.0"))

    def test_contract_multiplier_scales_notional(self):
        contract = perp()

        # 100 contracts of 0.001 BTC at 30000 are worth 3000, not 3 000 000.
        self.assertEqual(contract.notional(D("100"), D("30000")), D("3000.000"))
        self.assertEqual(contract.notional(D("-100"), D("30000")), D("-3000.000"))

    def test_derivative_ties_up_only_its_initial_margin(self):
        self.assertEqual(perp().initial_margin(D("100"), D("30000")), D("300.0000"))
        self.assertEqual(perp().initial_margin(D("-100"), D("30000")), D("300.0000"))


class VenueGridTests(unittest.TestCase):
    def setUp(self):
        self.btc = spot_instrument(
            BTC, PAPER, tick_size=D("0.5"), lot_size=D("0.001"), min_quantity=D("0.002"), max_quantity=D("10")
        )

    def test_price_must_sit_on_the_tick_grid(self):
        self.assertTrue(self.btc.is_valid_price(D("30000.5")))
        self.assertFalse(self.btc.is_valid_price(D("30000.25")))
        self.assertFalse(self.btc.is_valid_price(D("0")))

    def test_quantity_must_be_whole_lots_within_bounds(self):
        self.assertTrue(self.btc.is_valid_quantity(D("0.002")))
        self.assertTrue(self.btc.is_valid_quantity(D("10")))
        for bad in ("0.0025", "0.001", "10.001", "0", "-1"):
            with self.subTest(quantity=bad):
                self.assertFalse(self.btc.is_valid_quantity(D(bad)))

    def test_quantity_problems_name_every_broken_rule(self):
        problems = self.btc.quantity_problems(D("0.0015"))

        self.assertEqual(len(problems), 2)
        self.assertTrue(any("lot size" in problem for problem in problems))
        self.assertTrue(any("minimum" in problem for problem in problems))

    def test_rounding_never_increases_the_quantity(self):
        cases = {"0.0029": "0.002", "1.23456": "1.234", "0.0019": "0", "25": "10", "-3": "0", "0.002": "0.002"}
        for asked, expected in cases.items():
            with self.subTest(asked=asked):
                rounded = self.btc.round_quantity_down(D(asked))
                self.assertEqual(rounded, D(expected))
                self.assertLessEqual(rounded, max(D(asked), D("0")))
                if rounded > 0:
                    self.assertTrue(self.btc.is_valid_quantity(rounded))

    def test_price_rounds_down_to_a_tick(self):
        self.assertEqual(self.btc.round_price_down(D("30000.74")), D("30000.5"))


class InstrumentDefinitionTests(unittest.TestCase):
    def test_spot_cannot_carry_derivative_terms(self):
        for overrides in (
            {"contract_multiplier": D("10")},
            {"initial_margin_fraction": D("0.5"), "maintenance_margin_fraction": D("0.5")},
            {"expires_at": NOW},
        ):
            with self.subTest(overrides=overrides):
                spot_terms = {
                    "instrument_type": InstrumentType.SPOT,
                    "contract_multiplier": D("1"),
                    "initial_margin_fraction": D("1"),
                    "maintenance_margin_fraction": D("1"),
                }
                perp(**spot_terms)
                with self.assertRaises(InstrumentError):
                    perp(**{**spot_terms, **overrides})

    def test_dated_instruments_need_an_expiry_and_perpetuals_must_not_have_one(self):
        with self.assertRaises(InstrumentError):
            perp(instrument_type=InstrumentType.FUTURE)
        with self.assertRaises(InstrumentError):
            perp(expires_at=NOW)
        future = perp(instrument_type=InstrumentType.FUTURE, expires_at=NOW + timedelta(days=30))
        self.assertFalse(future.is_expired(NOW))
        self.assertTrue(future.is_expired(NOW + timedelta(days=30)))

    def test_invalid_numbers_are_refused(self):
        bad = (
            {"tick_size": D("0")},
            {"lot_size": D("-1")},
            {"contract_multiplier": D("0")},
            {"min_quantity": D("1.5")},
            {"max_quantity": D("0.5")},
            {"min_notional": D("-1")},
            {"initial_margin_fraction": D("0")},
            {"initial_margin_fraction": D("1.5")},
            {"maintenance_margin_fraction": D("0.2")},
            {"tick_size": 0.5},
            {"lot_size": Decimal("NaN")},
        )
        for overrides in bad:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    perp(**overrides)

    def test_spot_helper_reads_base_and_quote_from_the_symbol(self):
        eth = spot_instrument(ETH, PAPER, tick_size=D("0.01"), lot_size=D("0.01"))

        self.assertEqual((eth.base_asset, eth.quote_asset), ("ETH", "USDT"))
        self.assertEqual(eth.min_quantity, D("0.01"))
        with self.assertRaises(InstrumentError):
            spot_instrument("BTCUSDT", PAPER, tick_size=D("0.01"), lot_size=D("0.01"))


class RegistryTests(unittest.TestCase):
    def test_lookup_is_by_symbol_and_venue(self):
        registry = make_registry()

        self.assertEqual(registry.get(BTC, PAPER).base_asset, "BTC")
        self.assertIsNone(registry.find(BTC, "another-venue"))
        self.assertIn((PERP, PAPER), registry)
        self.assertEqual(len(registry), 4)
        with self.assertRaises(UnknownInstrumentError):
            registry.get("DOGE/USDT", PAPER)

    def test_duplicate_definitions_are_refused(self):
        with self.assertRaises(InstrumentError):
            InstrumentRegistry((perp(), perp()))
        with self.assertRaises(InstrumentError):
            make_registry().with_instruments((perp(tick_size=D("1")),))

    def test_adding_instruments_returns_a_new_registry(self):
        original = InstrumentRegistry((perp(),))
        extended = original.with_instruments((spot_instrument(BTC, PAPER, tick_size=D("0.01"), lot_size=D("0.001")),))

        self.assertEqual((len(original), len(extended)), (1, 2))

    def test_digest_identifies_the_definitions_whatever_their_order(self):
        btc = spot_instrument(BTC, PAPER, tick_size=D("0.01"), lot_size=D("0.001"))
        forward = InstrumentRegistry((btc, perp()))
        backward = InstrumentRegistry((perp(), btc))
        changed = InstrumentRegistry((btc, perp(contract_multiplier=D("0.01"))))

        self.assertEqual(forward.digest(), backward.digest())
        self.assertNotEqual(forward.digest(), changed.digest())
        self.assertEqual(len(forward.digest()), 64)


if __name__ == "__main__":
    unittest.main()
