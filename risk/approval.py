"""Signed, single-use risk approvals bound to one order intent.

An approval that is only a flag (``decision == APPROVE``) can be reused for a
different order, for a larger quantity, or long after the risk picture changed.
An ``ApprovalToken`` closes those gaps:

- it carries a digest of the order intent's economic fields, so it authorises
  that order and no other;
- it expires, so a stale approval cannot be executed later;
- it is signed by the Risk Gateway, so nothing else can mint one;
- a verifier accepts each token once, so it cannot be replayed.

Signing is HMAC-SHA256 from the standard library. The verifier therefore shares
the key with the signer: a component able to verify could also sign. That is
acceptable while execution is a local paper simulator. Before any live path,
the signature should move to an asymmetric scheme so the execution engine holds
only a public key; that needs a reviewed cryptography dependency.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from packages.domain import OrderIntent
from packages.domain.base import deterministic_id, require_aware_datetime, require_non_empty, require_positive

from .clock import Clock

MIN_KEY_BYTES = 32
TOKEN_VERSION = 1


class ApprovalError(ValueError):
    """Raised when an approval token cannot be issued or must not be honoured."""


def _canonical(payload: Mapping[str, object]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def intent_digest(intent: OrderIntent) -> str:
    """SHA-256 over every field of the intent that changes what gets traded."""

    payload = {
        "order_intent_id": intent.order_intent_id,
        "signal_id": intent.signal_id,
        "strategy_id": intent.strategy_id.value,
        "symbol": intent.symbol.value,
        "venue": intent.venue.value,
        "side": intent.side.value,
        "order_type": intent.order_type.value,
        "quantity": str(intent.quantity),
        "limit_price": None if intent.limit_price is None else str(intent.limit_price),
        "time_in_force": intent.time_in_force.value,
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


@dataclass(frozen=True)
class ApprovalToken:
    approval_id: str
    order_intent_id: str
    intent_digest: str
    approved_quantity: Decimal
    approved_notional: Decimal
    issued_at: datetime
    expires_at: datetime
    sequence: int
    key_id: str
    signature: str
    version: int = TOKEN_VERSION

    def signing_payload(self) -> bytes:
        return _canonical(
            {
                "version": self.version,
                "approval_id": self.approval_id,
                "order_intent_id": self.order_intent_id,
                "intent_digest": self.intent_digest,
                "approved_quantity": str(self.approved_quantity),
                "approved_notional": str(self.approved_notional),
                "issued_at": self.issued_at.isoformat(),
                "expires_at": self.expires_at.isoformat(),
                "sequence": self.sequence,
                "key_id": self.key_id,
            }
        )


def _require_key(key: bytes) -> bytes:
    if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_KEY_BYTES:
        raise ApprovalError(f"signing key must be at least {MIN_KEY_BYTES} bytes")
    return bytes(key)


def _sign(key: bytes, payload: bytes) -> str:
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


class ApprovalSigner:
    """Issues approval tokens. Owned by the Risk Gateway and nothing else."""

    def __init__(self, *, key: bytes, key_id: str) -> None:
        self._key = _require_key(key)
        self.key_id = require_non_empty(key_id, "key_id")
        self._sequence = 0

    def issue(
        self,
        *,
        intent: OrderIntent,
        approved_quantity: Decimal,
        approved_notional: Decimal,
        issued_at: datetime,
        ttl: timedelta,
    ) -> ApprovalToken:
        require_positive(approved_quantity, "approved_quantity")
        require_positive(approved_notional, "approved_notional")
        issued_at = require_aware_datetime(issued_at, "issued_at")
        if ttl.total_seconds() <= 0:
            raise ApprovalError("approval ttl must be positive")
        if approved_quantity > intent.quantity:
            raise ApprovalError("approved quantity cannot exceed the intent quantity")

        self._sequence += 1
        unsigned = ApprovalToken(
            approval_id=deterministic_id("approval", self.key_id, intent.order_intent_id, self._sequence),
            order_intent_id=intent.order_intent_id,
            intent_digest=intent_digest(intent),
            approved_quantity=approved_quantity,
            approved_notional=approved_notional,
            issued_at=issued_at,
            expires_at=issued_at + ttl,
            sequence=self._sequence,
            key_id=self.key_id,
            signature="",
        )
        return ApprovalToken(**{**unsigned.__dict__, "signature": _sign(self._key, unsigned.signing_payload())})


class ApprovalVerifier:
    """Checks a token against the order it is presented with, and spends it."""

    def __init__(
        self,
        *,
        keys: Mapping[str, bytes],
        clock: Clock,
        max_clock_skew: timedelta = timedelta(seconds=1),
    ) -> None:
        if not keys:
            raise ApprovalError("verifier needs at least one key")
        self._keys = {require_non_empty(key_id, "key_id"): _require_key(key) for key_id, key in keys.items()}
        self._clock = clock
        if max_clock_skew.total_seconds() < 0:
            raise ApprovalError("max_clock_skew must not be negative")
        self._max_clock_skew = max_clock_skew
        self._spent: set[str] = set()

    def verify(self, token: ApprovalToken, intent: OrderIntent, *, quantity: Decimal | None = None) -> None:
        """Raise ``ApprovalError`` unless the token authorises this intent now."""

        if token.version != TOKEN_VERSION:
            raise ApprovalError("unsupported approval token version")
        key = self._keys.get(token.key_id)
        if key is None:
            raise ApprovalError("approval token was signed with an unknown key")
        if not hmac.compare_digest(_sign(key, token.signing_payload()), token.signature):
            raise ApprovalError("approval token signature is invalid")
        if token.order_intent_id != intent.order_intent_id or token.intent_digest != intent_digest(intent):
            raise ApprovalError("approval token does not belong to this order intent")

        now = self._clock.now()
        if token.issued_at - self._max_clock_skew > now:
            raise ApprovalError("approval token is dated in the future")
        if now >= token.expires_at:
            raise ApprovalError("approval token has expired")
        if token.approval_id in self._spent:
            raise ApprovalError("approval token has already been used")

        requested = intent.quantity if quantity is None else quantity
        if requested > token.approved_quantity:
            raise ApprovalError("requested quantity exceeds the approved quantity")

    def consume(self, token: ApprovalToken, intent: OrderIntent, *, quantity: Decimal | None = None) -> None:
        """Verify the token and mark it spent, so it cannot authorise a second order."""

        self.verify(token, intent, quantity=quantity)
        self._spent.add(token.approval_id)
