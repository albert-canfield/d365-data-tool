"""Additive-increase / multiplicative-decrease concurrency limit for Dataverse requests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from d365tool.write.spec import MAX_CONCURRENCY


class AIMD:
    """Gate concurrent requests. +1 slot after `limit` consecutive successes; halve on throttle.

    Throttle signals from requests that started before the last decrease are ignored, so a
    burst of 429s from one window halves the limit once rather than collapsing it to 1.

    In adaptive mode the limit also stays at or under the parallelism the service last
    recommended (`set_hint`, from Dataverse's x-ms-dop-hint header).
    """

    def __init__(
        self,
        start: int = 4,
        minimum: int = 1,
        maximum: int = MAX_CONCURRENCY,
        adaptive: bool = True,
    ):
        self.minimum = max(1, minimum)
        self.maximum = max(self.minimum, min(maximum, MAX_CONCURRENCY))
        self.limit = max(self.minimum, min(start, self.maximum))
        self.adaptive = adaptive
        self.in_flight = 0
        self.peak = self.limit
        self.decreases = 0
        self.hint: int | None = None
        self.configured_max = self.maximum
        self._epoch = 0
        self._successes = 0
        self._cond = asyncio.Condition()

    @classmethod
    def from_option(cls, concurrency: str | int, ceiling: int | None = None) -> AIMD:
        """`ceiling`: the most requests at once in auto mode (default MAX_CONCURRENCY)."""
        if concurrency == "auto":
            return cls(maximum=ceiling or MAX_CONCURRENCY)
        n = int(concurrency)
        return cls(start=n, maximum=n, adaptive=False)

    def set_hint(self, hint: int) -> bool:
        """Cap the limit at the service's recommended parallelism (adaptive mode only).
        True when that changed the ceiling."""
        if not self.adaptive or hint < 1 or hint == self.hint:
            return False
        self.hint = hint
        ceiling = max(self.minimum, min(self.configured_max, hint))
        changed = ceiling != self.maximum
        self.maximum = ceiling
        self.limit = min(self.limit, ceiling)
        return changed

    @property
    def epoch(self) -> int:
        return self._epoch

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[int]:
        async with self._cond:
            await self._cond.wait_for(lambda: self.in_flight < self.limit)
            self.in_flight += 1
            epoch = self._epoch
        try:
            yield epoch
        finally:
            async with self._cond:
                self.in_flight -= 1
                self._cond.notify_all()

    def on_success(self) -> None:
        # Call inside `slot()`: leaving the slot wakes waiters, which then see the new limit.
        if not self.adaptive:
            return
        self._successes += 1
        if self._successes >= self.limit and self.limit < self.maximum:
            self._successes = 0
            self.limit += 1
            self.peak = max(self.peak, self.limit)

    def on_throttle(self, epoch: int | None = None) -> None:
        if not self.adaptive:
            return
        if epoch is not None and epoch < self._epoch:
            return
        self._epoch += 1
        self._successes = 0
        self.decreases += 1
        self.limit = max(self.minimum, self.limit // 2)
