"""Clocks for deterministic components.

Risk decisions and approvals depend on time: price staleness, approval expiry,
order-rate windows, the trading day. A component that reads the wall clock
directly cannot be replayed. Components take a ``Clock`` instead, so production
can supply the system clock while tests and backtests supply a clock they
control.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from packages.domain.base import require_aware_datetime


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Current time as a timezone-aware UTC datetime."""


class SystemClock:
    """Wall clock. The only place the runtime is allowed to read system time."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class ManualClock:
    """Clock advanced explicitly by a test or by a backtest's event loop."""

    def __init__(self, start: datetime) -> None:
        self._now = require_aware_datetime(start, "start")

    def now(self) -> datetime:
        return self._now

    def set(self, moment: datetime) -> None:
        moment = require_aware_datetime(moment, "moment")
        if moment < self._now:
            raise ValueError("manual clock cannot move backwards")
        self._now = moment
