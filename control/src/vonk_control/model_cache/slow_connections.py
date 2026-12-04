"""Judge one download's connections by their own byte rate.

A CDN connection can stay alive at a trickle (a degraded edge path) while a
fresh connection to the same object is fast. Timeouts fire only on zero
bytes, so the reader asks this window instead: a whole window under the floor
means "close it and resume on a fresh connection". A reopen that does not help
doubles the window up to the ceiling and a healthy window resets it, which
bounds churn without an attempt count; the bytes keep moving either way.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

SLOW_WINDOW_SECONDS = 30.0
SLOW_WINDOW_CEILING_SECONDS = 480.0
SLOW_FLOOR_BYTES_PER_SECOND = 1024 * 1024


class SlowConnectionWindow:
    """One transfer's judge across its connections (not thread-safe)."""

    def __init__(self, clock: Callable[[], float], label: str) -> None:
        self._clock = clock
        self._label = label
        self._window = SLOW_WINDOW_SECONDS
        self._started: float | None = None
        self._bytes = 0

    def opened(self) -> None:
        """A fresh connection: its window starts at its first byte."""
        self._started = None
        self._bytes = 0

    def slow(self, size: int, offset: int) -> bool:
        """Record `size` bytes; True when this connection should be replaced."""
        now = self._clock()
        if self._started is None:
            self._started = now  # connection setup never counts against it
            return False
        self._bytes += size
        elapsed = now - self._started
        if elapsed < self._window:
            return False
        rate = self._bytes / elapsed
        self._started, self._bytes = now, 0
        if rate >= SLOW_FLOOR_BYTES_PER_SECOND:
            self._window = SLOW_WINDOW_SECONDS
            return False
        _LOGGER.info(
            "model download reopened slow connection: %s at %.0f KB/s over %.0f s; "
            "resuming at byte %d",
            self._label,
            rate / 1e3,
            elapsed,
            offset,
        )
        self._window = min(2 * self._window, SLOW_WINDOW_CEILING_SECONDS)
        return True
