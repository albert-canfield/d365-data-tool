"""Things the user should hear about once, raised deep inside the store (a damaged file
moved aside, a store last used by a newer version).

Each notice has a key and is kept once per process. The web UI shows pending ones as a
toast on the next full page (`take()`); the command line prints them as they happen
(`subscribe()`).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Notice:
    key: str
    text: str
    level: str = "warn"  # info / warn / err, as the UI's toast kinds


# Key prefix of "a newer app version used this store": `newer-app:<version>:<store path>`.
NEWER_APP = "newer-app:"

_lock = threading.Lock()
_seen: set[str] = set()
_pending: list[Notice] = []
_listeners: list[Callable[[Notice], None]] = []


def add(key: str, text: str, level: str = "warn") -> bool:
    """Queue a notice; False when one with this key was already given in this process."""
    n = Notice(key, text, level)
    with _lock:
        if key in _seen:
            return False
        _seen.add(key)
        _pending.append(n)
        listeners = list(_listeners)
    for fn in listeners:
        try:
            fn(n)
        except Exception:  # a broken listener must not break the store
            pass
    return True


def pending() -> bool:
    return bool(_pending)


def take() -> list[Notice]:
    with _lock:
        out = list(_pending)
        _pending.clear()
    return out


def subscribe(fn: Callable[[Notice], None]) -> None:
    with _lock:
        if fn not in _listeners:
            _listeners.append(fn)


def unsubscribe(fn: Callable[[Notice], None]) -> None:
    with _lock:
        if fn in _listeners:
            _listeners.remove(fn)


def reset() -> None:
    """Forget everything (tests)."""
    with _lock:
        _seen.clear()
        _pending.clear()
        _listeners.clear()
