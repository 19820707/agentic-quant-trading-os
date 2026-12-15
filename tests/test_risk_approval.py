"""Approval tokens: bound to one order, signed, expiring and single-use."""

import dataclasses
import unittest
from datetime import timedelta
from decimal import Decimal

from packages.domain import OrderType, SignalSide
from risk import ApprovalError, ApprovalSigner, ApprovalVerifier, ManualClock, intent_digest
from tests.support.trading import ETH, KEY, KEY_ID, NOW, D, make_intent

TTL = timedelta(seconds=5)


class ApprovalTokenTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(NOW)
        self.signer = ApprovalSigner(key=KEY, key_id=KEY_ID)
        self.verifier = ApprovalVerifier(keys={KEY_ID: KEY}, clock=self.clock)
        self.intent = make_intent(quantity="2")
        self.approval = self._issue(self.intent)

    def _issue(self, intent, quantity=None):
        return self.signer.issue(
            intent=intent,
            approved_quantity=intent.quantity if quantity is None else D(quantity),
            approved_notional=D("60000"),
            issued_at=self.clock.now(),
            ttl=TTL,
        )

    def test_valid_token_is_accepted_once(self):
        self.verifier.consume(self.approval, self.intent)

        with self.assertRaisesRegex(ApprovalError, "already been used"):
            self.verifier.consume(self.approval, self.intent)

    def test_verify_alone_does_not_spend_the_token(self):
        self.verifier.verify(self.approval, self.intent)
        self.verifier.verify(self.approval, self.intent)
        self.verifier.consume(self.approval, self.intent)

    def test_token_does_not_authorise_a_different_order(self):
        others = {
            "other symbol": make_intent(quantity="2", symbol=ETH),
            "other side": make_intent(quantity="2", side=SignalSide.SELL),
            "larger quantity": make_intent(quantity="3"),
            "other type": make_intent(quantity="2", order_type=OrderType.LIMIT, limit_price="30000"),
            "other strategy": make_intent(quantity="2", tag=".b"),
        }
        for label, other in others.items():
            with self.subTest(case=label):
                with self.assertRaisesRegex(ApprovalError, "does not belong"):
                    self.verifier.verify(self.approval, other)

    def test_changing_one_field_of_the_same_intent_breaks_the_binding(self):
        tampered = dataclasses.replace(self.intent, quantity=D("200"))

        self.assertEqual(tampered.order_intent_id, self.intent.order_intent_id)
        self.assertNotEqual(intent_digest(tampered), intent_digest(self.intent))
        with self.assertRaisesRegex(ApprovalError, "does not belong"):
            self.verifier.verify(self.approval, tampered)

    def test_any_altered_token_field_invalidates_the_signature(self):
        changes = {
            "approved_quantity": D("999"),
            "approved_notional": D("1"),
            "expires_at": self.approval.expires_at + timedelta(days=1),
            "issued_at": self.approval.issued_at - timedelta(days=1),
            "order_intent_id": "intent_forged",
            "sequence": 99,
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                forged = dataclasses.replace(self.approval, **{field: value})
                with self.assertRaisesRegex(ApprovalError, "signature is invalid"):
                    self.verifier.verify(forged, self.intent)

    def test_token_signed_with_another_key_is_rejected(self):
        other = ApprovalSigner(key=bytes(reversed(KEY)), key_id=KEY_ID)
        forged = other.issue(
            intent=self.intent, approved_quantity=D("2"), approved_notional=D("60000"), issued_at=NOW, ttl=TTL
        )

        with self.assertRaisesRegex(ApprovalError, "signature is invalid"):
            self.verifier.verify(forged, self.intent)

    def test_unknown_key_id_is_rejected(self):
        other = ApprovalSigner(key=KEY, key_id="some-other-key")
        foreign = other.issue(
            intent=self.intent, approved_quantity=D("2"), approved_notional=D("60000"), issued_at=NOW, ttl=TTL
        )

        with self.assertRaisesRegex(ApprovalError, "unknown key"):
            self.verifier.verify(foreign, self.intent)

    def test_token_expires(self):
        self.clock.set(NOW + TTL - timedelta(milliseconds=1))
        self.verifier.verify(self.approval, self.intent)

        self.clock.set(NOW + TTL)
        with self.assertRaisesRegex(ApprovalError, "expired"):
            self.verifier.verify(self.approval, self.intent)

    def test_token_from_the_future_is_rejected(self):
        early_clock = ManualClock(NOW - timedelta(minutes=1))
        verifier = ApprovalVerifier(keys={KEY_ID: KEY}, clock=early_clock)

        with self.assertRaisesRegex(ApprovalError, "future"):
            verifier.verify(self.approval, self.intent)

    def test_quantity_above_the_approved_quantity_is_rejected(self):
        partial = self._issue(self.intent, quantity="1")

        self.verifier.verify(partial, self.intent, quantity=D("1"))
        with self.assertRaisesRegex(ApprovalError, "exceeds the approved quantity"):
            self.verifier.verify(partial, self.intent)

    def test_signer_refuses_unsafe_requests(self):
        with self.assertRaises(ApprovalError):
            self._issue(self.intent, quantity="3")
        with self.assertRaises(ApprovalError):
            self.signer.issue(
                intent=self.intent, approved_quantity=D("1"), approved_notional=D("1"), issued_at=NOW, ttl=timedelta(0)
            )
        with self.assertRaises(ValueError):
            self._issue(self.intent, quantity="0")

    def test_short_keys_are_refused(self):
        with self.assertRaises(ApprovalError):
            ApprovalSigner(key=b"too-short", key_id=KEY_ID)
        with self.assertRaises(ApprovalError):
            ApprovalVerifier(keys={KEY_ID: b"too-short"}, clock=self.clock)
        with self.assertRaises(ApprovalError):
            ApprovalVerifier(keys={}, clock=self.clock)

    def test_each_token_has_its_own_identity(self):
        second = self._issue(self.intent)

        self.assertNotEqual(second.approval_id, self.approval.approval_id)
        self.assertNotEqual(second.signature, self.approval.signature)
        self.assertIsInstance(second.approved_quantity, Decimal)


if __name__ == "__main__":
    unittest.main()
