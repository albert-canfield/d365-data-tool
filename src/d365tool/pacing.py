"""Connection pacing (`config.Pacing`): parallel requests, batch sizes, a requests-per-minute
cap and retry limits, set once on an environment or data connection.

Precedence, field by field: what the job sets explicitly (a destination's `batch_size` /
`concurrency`, a source's `concurrency`, a step's `retries`, the job's `resilience:`) wins;
then the connection's `pacing:`; then the built-in default. Fields a kind doesn't use are
listed in `PACING_FIELDS` (the forms show only those).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from d365tool.config import PACING_FIELDS, ConfigError, Pacing, load_data_connections

__all__ = [
    "AUTO_START",
    "PACING_FIELDS",
    "RateLimiter",
    "connection_pacing",
    "describe",
    "explicit",
    "outage_delays",
    "paced_concurrency",
    "paced_write_options",
]

# Automatic parallelism starts with this many requests at once (write.aimd).
AUTO_START = 4
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def explicit(obj: Any, field: str) -> bool:
    """Whether a job model sets `field` itself (rather than leaving the default)."""
    return field in (getattr(obj, "model_fields_set", None) or ())


def connection_pacing(name: str | None) -> Pacing | None:
    """The `pacing` of the named data connection (None when `name` isn't one)."""
    ref = str(name or "").strip()
    if not ref or not _NAME.match(ref):
        return None
    try:
        dc = load_data_connections().get(ref)
    except ConfigError:
        return None
    return dc.pacing if dc is not None else None


def outage_delays(outage_wait: float) -> list[float]:
    """The waits between outage retries (15 s, doubling up to 2 min) within `outage_wait`."""
    out: list[float] = []
    total, step = 0.0, 15.0
    while total + step <= outage_wait:
        out.append(step)
        total += step
        step = min(step * 2, 120.0)
    if outage_wait - total >= 1.0:
        out.append(round(outage_wait - total, 3))
    return out


class RateLimiter:
    """At most `per_minute` requests a minute, evenly spaced, for every request that goes
    through it (from any task or thread). Each caller reserves the next free slot and then
    sleeps until it comes."""

    def __init__(self, per_minute: int, *, clock: Callable[[], float] = time.monotonic):
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.per_minute = per_minute
        self.interval = 60.0 / per_minute
        self._clock = clock
        self._next: float | None = None
        self._lock = threading.Lock()
        self.waits = 0
        self.waited = 0.0

    def reserve(self) -> float:
        """Seconds to wait before sending (the slot is taken now)."""
        with self._lock:
            now = self._clock()
            start = now if self._next is None else max(now, self._next)
            self._next = start + self.interval
            delay = start - now
            if delay > 0:
                self.waits += 1
                self.waited += delay
            return delay

    async def wait(self, sleep: Callable[[float], Awaitable[None]]) -> None:
        delay = self.reserve()
        if delay > 0:
            await sleep(delay)


_shared: dict[tuple[str, int], RateLimiter] = {}
_shared_lock = threading.Lock()


def shared_limiter(key: str, per_minute: int) -> RateLimiter:
    """One limiter per key (a data connection's name) for the whole process, so every
    request to that connection shares the cap."""
    with _shared_lock:
        lim = _shared.get((key, per_minute))
        if lim is None:
            lim = _shared[(key, per_minute)] = RateLimiter(per_minute)
        return lim


def paced_write_options(options: Any, pacing: Pacing | None) -> Any:
    """Dataverse write options (`write.spec.WriteOptions`) with the connection's pacing
    filling what the job left unset: `batch_size`, `concurrency` (fixed when adaptive is
    off) and `max_concurrency`, the ceiling of automatic concurrency."""
    if pacing is None:
        return options
    update: dict[str, Any] = {}
    if pacing.batch_size is not None and not explicit(options, "batch_size"):
        update["batch_size"] = pacing.batch_size
    concurrency = options.concurrency
    if not explicit(options, "concurrency") and pacing.adaptive is False:
        concurrency = update["concurrency"] = pacing.max_parallel or AUTO_START
    if (
        concurrency == "auto"
        and pacing.max_parallel is not None
        and not explicit(options, "max_concurrency")
    ):
        update["max_concurrency"] = pacing.max_parallel
    return options.model_copy(update=update) if update else options


def paced_batch_size(obj: Any, pacing: Pacing | None, most: int | None = None) -> int:
    """A destination's batch size: its own when explicit, else the connection's (at most
    `most`, the target's limit), else its default."""
    n = int(obj.batch_size)
    if explicit(obj, "batch_size") or pacing is None or pacing.batch_size is None:
        return n
    return min(pacing.batch_size, most) if most else pacing.batch_size


def paced_concurrency(obj: Any, pacing: Pacing | None, field: str = "concurrency") -> int:
    """A source's fixed parallelism (audit details, file downloads): its own setting when
    explicit, else its default capped at the connection's `max_parallel`."""
    n = int(getattr(obj, field))
    if explicit(obj, field) or pacing is None or pacing.max_parallel is None:
        return n
    return max(1, min(n, pacing.max_parallel))


def describe(
    *,
    concurrency: str | int | None = None,
    max_concurrency: int | None = None,
    batch_size: int | None = None,
    requests_per_minute: int | None = None,
    dop_hint: int | None = None,
) -> str:
    """One line for logs: 'pace: auto from 4 up to 8 parallel, batches of 200, at most 600
    requests a minute'."""
    from d365tool.write.spec import MAX_CONCURRENCY

    parts: list[str] = []
    if concurrency == "auto":
        top = max_concurrency or MAX_CONCURRENCY
        if dop_hint:
            top = min(top, dop_hint)
        parts.append(f"auto from {min(AUTO_START, top)} up to {top} parallel")
    elif concurrency is not None:
        parts.append(f"{concurrency} parallel (fixed)")
    if batch_size is not None:
        parts.append(f"batches of {batch_size}")
    if requests_per_minute:
        parts.append(f"at most {requests_per_minute} requests a minute")
    if dop_hint:
        parts.append(f"service recommends {dop_hint} parallel")
    return "pace: " + (", ".join(parts) if parts else "default")
