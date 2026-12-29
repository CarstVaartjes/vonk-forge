"""Bounded fan-out for independent per-item Controller reads.

One item's failure or timeout is its own outcome; it never aborts or blocks the
other items. Concurrency is capped at ``limit`` and an optional ``deadline``
stops new items from starting once the supplied clock reaches it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FanoutOutcome[T]:
    """What one fan-out item produced: a value, an error or a timeout."""

    value: T | None = None
    error: BaseException | None = None
    timed_out: bool = False

    @property
    def exception(self) -> BaseException | None:
        """Alias for :attr:`error` when an item raised instead of returning."""

        return self.error

    @property
    def ok(self) -> bool:
        """Whether the item returned normally with a value."""

        return self.error is None and not self.timed_out


def fanout[T, R](
    items: Iterable[T],
    fn: Callable[[T], R],
    *,
    limit: int,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[FanoutOutcome[R]]:
    """Apply ``fn`` to every item with bounded concurrency, preserving order.

    Each item runs in a copy of the caller's context so ContextVar-scoped read
    observations (deadlines, memos) remain visible to the item. At the deadline
    the helper stops starting new items, cancels what it can and reports every
    item without a completed outcome as timed out.
    """

    if type(limit) is not int or limit < 1:
        raise ValueError("fanout limit must be a positive integer")
    values = list(items)
    if not values:
        return []

    def expired() -> bool:
        return deadline is not None and clock() >= deadline

    if len(values) == 1:
        if expired():
            return [FanoutOutcome(timed_out=True)]
        try:
            return [FanoutOutcome(value=fn(values[0]))]
        except Exception as error:  # noqa: BLE001 -- the item's failure is its outcome
            return [FanoutOutcome(error=error)]

    outcomes: list[FanoutOutcome[R] | None] = [None] * len(values)
    in_flight: dict[Future[R], int] = {}
    next_index = 0
    executor = ThreadPoolExecutor(
        max_workers=min(limit, len(values)), thread_name_prefix="vonk-fanout"
    )

    def submit(index: int) -> None:
        context = copy_context()
        future = executor.submit(context.run, fn, values[index])
        in_flight[future] = index

    def collect(done: Iterable[Future[R]]) -> None:
        for future in done:
            index = in_flight.pop(future)
            if future.cancelled():
                outcomes[index] = FanoutOutcome(timed_out=True)
                continue
            error = future.exception()
            outcomes[index] = (
                FanoutOutcome(error=error)
                if error is not None
                else FanoutOutcome(value=future.result())
            )

    try:
        while next_index < len(values) and len(in_flight) < limit and not expired():
            submit(next_index)
            next_index += 1

        while in_flight:
            done = [future for future in in_flight if future.done()]
            if not done:
                if expired():
                    break
                timeout = None if deadline is None else max(0.0, deadline - clock())
                wait(tuple(in_flight), timeout=timeout, return_when=FIRST_COMPLETED)
                done = [future for future in in_flight if future.done()]
                if not done:
                    if expired():
                        break
                    continue
            collect(done)
            while next_index < len(values) and len(in_flight) < limit and not expired():
                submit(next_index)
                next_index += 1
            if expired():
                break
    finally:
        abandoned = bool(in_flight)
        if abandoned:
            for future in in_flight:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
        else:
            executor.shutdown(wait=True)

    return [
        outcome if outcome is not None else FanoutOutcome(timed_out=True)
        for outcome in outcomes
    ]
