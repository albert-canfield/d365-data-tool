"""SQLite functions that step SQL may call: SSIS expression functions SQLite lacks, the job
expression functions (`d365tool.jobs.exprfuncs`), decimal-safe rounding
(`d365tool.jobs.rounding`) and the helpers behind the data transforms
(`d365tool.jobs.datafuncs`, `d365tool.jobs.masking`).

The job runner registers these on every connection; the SSIS importer emits calls to them.
A connection made by `connect` also carries run information (`set_run_info`, read by the
audit_columns transform) and the masking keys of the running step.
"""

from __future__ import annotations

import getpass
import hashlib
import math
import re
import socket
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from d365tool.jobs import datafuncs as df
from d365tool.jobs import exprfuncs as ef
from d365tool.jobs import masking
from d365tool.jobs import rounding as rd


def _null_safe(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapped(*args: Any) -> Any:
        if any(a is None for a in args):
            return None
        return fn(*args)

    return wrapped


def findstring(s: str, sub: str, occurrence: int) -> int:
    """1-based position of the n-th occurrence of `sub` in `s`; 0 when absent (SSIS FINDSTRING)."""
    s, sub, n = str(s), str(sub), int(occurrence)
    if n < 1:
        return 0
    pos = -1
    for _ in range(n):
        pos = s.find(sub, pos + 1)
        if pos < 0:
            return 0
    return pos + 1


def token(s: str, delimiters: str, occurrence: int) -> str:
    """The n-th token of `s` split on any of `delimiters` (SSIS TOKEN)."""
    parts = [""]
    for ch in str(s):
        if ch in delimiters:
            parts.append("")
        else:
            parts[-1] += ch
    tokens = [p for p in parts if p]
    n = int(occurrence)
    return tokens[n - 1] if 1 <= n <= len(tokens) else ""


def tokencount(s: str, delimiters: str) -> int:
    count, inside = 0, False
    for ch in str(s):
        if ch in delimiters:
            inside = False
        elif not inside:
            count, inside = count + 1, True
    return count


def _ceiling(x: Any) -> int:
    return math.ceil(float(x))


def _floor(x: Any) -> int:
    return math.floor(float(x))


def _sign(x: Any) -> int:
    v = float(x)
    return (v > 0) - (v < 0)


def sample_key(seed: Any, rowid: Any) -> float:
    """A repeatable pseudo-random number in [0, 1) per (seed, row): the sample transform."""
    h = hashlib.blake2b(f"{int(seed)}:{int(rowid)}".encode(), digest_size=8).digest()
    return int.from_bytes(h, "big") / 2**64


_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def as_number(v: Any) -> Any:
    """Numeric-looking text as a number (other values unchanged), so a comparison with a
    number is numeric: text from files would otherwise sort after every number ('7' >= 10)."""
    if isinstance(v, str):
        t = v.strip()
        if _NUMBER.match(t):
            f = float(t)
            return int(f) if f.is_integer() and "e" not in t.lower() and "." not in t else f
    return v


FUNCTIONS: dict[str, tuple[int, Callable[..., Any]]] = {
    "ceiling": (1, _ceiling),
    "floor": (1, _floor),
    "sign": (1, _sign),
    "power": (2, lambda x, y: float(x) ** float(y)),
    "sqrt": (1, lambda x: math.sqrt(float(x))),
    "exp": (1, lambda x: math.exp(float(x))),
    "ln": (1, lambda x: math.log(float(x))),
    "log10": (1, lambda x: math.log10(float(x))),
    "findstring": (3, findstring),
    "replicate": (2, lambda s, n: str(s) * max(int(n), 0)),
    "reverse": (1, lambda s: str(s)[::-1]),
    "token": (3, token),
    "tokencount": (2, tokencount),
    "sample_key": (2, sample_key),
    "as_number": (1, as_number),
    # Job expression functions (NULL in, NULL out).
    "regex_match": (2, ef.regex_match),
    "regex_replace": (3, ef.regex_replace),
    "regex_extract": (-1, ef.regex_extract),
    "proper": (1, ef.proper),
    "pad_left": (-1, ef.pad_left),
    "pad_right": (-1, ef.pad_right),
    "format_number": (-1, ef.format_number),
    "format_date": (2, ef.format_date),
    "hash_text": (-1, ef.hash_text),
    "uuid5": (2, ef.uuid5),
    "json_value": (2, ef.json_value),
    "remove_accents": (1, ef.remove_accents),
    "tz_convert": (3, ef.tz_convert),
    "iso_week": (1, ef.iso_week),
    "quarter": (1, ef.quarter),
    "eomonth": (-1, ef.eomonth),
    "to_half_width": (1, ef.to_half_width),
    "to_full_width": (1, ef.to_full_width),
    "to_hiragana": (1, ef.to_hiragana),
    "to_katakana": (1, ef.to_katakana),
    "byte_reverse": (1, ef.byte_reverse),
    # Transform helpers.
    "is_email": (1, df.is_email),
    "is_phone": (1, df.is_phone),
    "is_uk_postcode": (1, df.is_uk_postcode),
    "is_vat": (1, df.is_vat),
    "regex_full": (2, df.regex_full),
    "mask_partial": (4, masking.partial),
}

# A helper's own error message: SQLite reports any exception raised in a Python function
# as "user-defined function raised exception", so the message is kept here for `error_text`.
_LAST_ERROR = threading.local()
_UDF_ERROR = "user-defined function raised exception"


def _reported(fn: Callable[..., Any]) -> Callable[..., Any]:
    def call(*args: Any) -> Any:
        try:
            return fn(*args)
        except ValueError as e:
            _LAST_ERROR.text = str(e)
            raise

    return call


def error_text(e: BaseException) -> str:
    """The message of an error running SQL, with a helper function's own message (e.g.
    "ROUND_UP: step must be a positive number ...") instead of SQLite's generic one."""
    msg = str(e)
    last = getattr(_LAST_ERROR, "text", None)
    _LAST_ERROR.text = None
    if last and _UDF_ERROR in msg:
        return last
    return msg


# Functions that see NULL arguments themselves.
NULL_AWARE: dict[str, tuple[int, Callable[..., Any]]] = {
    "isnumeric": (1, ef.isnumeric),
    "isdate": (1, ef.isdate),
    "greatest": (-1, ef.greatest),
    "least": (-1, ef.least),
    "same": (3, df.same),
    "key_text": (2, df.key_text),
    "fingerprint": (-1, df.fingerprint),
    "in_range": (3, df.in_range),
    "split_json": (4, df.split_json),
    "json_build": (-1, df.json_build),
    "xml_value": (3, df.xml_value),
}


class RunState:
    """Per-connection details the helpers read: run information and masking keys."""

    def __init__(self) -> None:
        self.run_info: dict[str, Any] = _default_run_info()
        self.mask_keys: dict[str, bytes] = {}


class JobConnection(sqlite3.Connection):
    """A connection for job SQL that carries its RunState."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.state = RunState()


# State of connections not made by `connect` (sqlite3.Connection takes no attributes).
_PLAIN: dict[int, RunState] = {}


def _default_run_info() -> dict[str, Any]:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name on some systems
        user = None
    return {
        "run_started": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        "user": user,
        "host": socket.gethostname(),
    }


def state_of(conn: sqlite3.Connection) -> RunState:
    if isinstance(conn, JobConnection):
        return conn.state
    return _PLAIN.setdefault(id(conn), RunState())


def set_run_info(conn: sqlite3.Connection, **info: Any) -> None:
    """Record run details for the audit_columns transform: run_id, run_started, job,
    profile, user, host, source_file (None values are ignored)."""
    state_of(conn).run_info.update({k: v for k, v in info.items() if v is not None})


def set_mask_key(conn: sqlite3.Connection, slot: str, key: bytes) -> None:
    state_of(conn).mask_keys[slot] = key


def connect(path: str = ":memory:") -> sqlite3.Connection:
    """A connection for job SQL: helpers registered, and a double-quoted name that isn't a
    column is an error instead of silently becoming a string literal."""
    conn = sqlite3.connect(path, factory=JobConnection)
    for flag in ("SQLITE_DBCONFIG_DQS_DML", "SQLITE_DBCONFIG_DQS_DDL"):
        try:
            conn.setconfig(getattr(sqlite3, flag), False)
        except (AttributeError, sqlite3.Error):
            pass
    register(conn)
    return conn


def register(conn: sqlite3.Connection) -> None:
    """Add the helper functions to a SQLite connection."""
    for name, (nargs, fn) in FUNCTIONS.items():
        conn.create_function(name, nargs, _null_safe(fn), deterministic=True)
    for name, (nargs, fn) in NULL_AWARE.items():
        conn.create_function(name, nargs, fn, deterministic=True)
    for name, (fn, low, high) in rd.SQL_FUNCTIONS.items():
        for n in range(low, high + 1):
            conn.create_function(name, n, _reported(_null_safe(fn)), deterministic=True)
    conn.create_function("clamp", 3, _reported(rd.clamp), deterministic=True)
    conn.create_function("dec_sub", 2, _null_safe(rd.dec_sub), deterministic=True)
    conn.create_function("new_guid", 0, ef.new_guid, deterministic=False)
    conn.create_aggregate("join_text", -1, df.JoinText)  # type: ignore[arg-type]
    if isinstance(conn, JobConnection):
        state = conn.state
    else:
        state = _PLAIN[id(conn)] = RunState()
    info, keys = state.run_info, state.mask_keys

    def run_info(key: Any) -> Any:
        return info.get(str(key))

    def keyed(fn: Callable[..., Any]) -> Callable[..., Any]:
        def call(slot: Any, value: Any, *args: Any) -> Any:
            if value is None:
                return None
            key = keys.get(str(slot))
            if key is None:
                raise ValueError(f"no masking key for step '{slot}'")
            return fn(key, value, *args)

        return _reported(call)

    conn.create_function("run_info", 1, run_info, deterministic=False)
    for name, fn in (
        ("mask_fake_name", masking.fake_name),
        ("mask_fake_email", masking.fake_email),
        ("mask_fake_phone", masking.fake_phone),
        ("mask_hash", masking.hash_value),
        ("mask_shift_date", masking.shift_date),
        ("mask_number", masking.random_number),
    ):
        conn.create_function(name, -1, keyed(fn), deterministic=True)
