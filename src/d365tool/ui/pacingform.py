"""The "Throttling and retries" group of the environment and data connection forms: which
fields a connection kind shows (`config.PACING_FIELDS`), their help, and reading them back."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from d365tool.config import (
    PACING_FIELDS,
    PACING_MAX_BATCH,
    PACING_MAX_PARALLEL,
    PACING_MAX_RETRIES,
    Pacing,
)

PREFIX = "pacing_"
PROFILE_KINDS = ("dataverse", "fo", "bc")


@dataclass(frozen=True)
class PacingField:
    key: str
    label: str
    kind: str  # int, seconds, mode
    low: float
    high: float | None
    # What an empty field means, per kind ("*": any other kind).
    empty: dict[str, str]

    @property
    def name(self) -> str:
        return PREFIX + self.key

    def help(self, kind: str | None = None) -> str:
        if kind is None:
            return self.empty["*"]
        return self.empty.get(kind) or self.empty["*"]

    def kinds(self) -> list[str]:
        return [k for k, fields in PACING_FIELDS.items() if self.key in fields]


FIELDS: tuple[PacingField, ...] = (
    PacingField(
        "max_parallel",
        "Most requests at once",
        "int",
        1,
        PACING_MAX_PARALLEL,
        {
            "*": "Empty: automatic. Starts at 4 at a time, slows down when Dynamics says it's "
            f"busy, up to {PACING_MAX_PARALLEL}.",
        },
    ),
    PacingField(
        "adaptive",
        "Parallel requests",
        "mode",
        0,
        None,
        {"*": "Empty: automatic. Fixed always sends the number above (4 when it's empty)."},
    ),
    PacingField(
        "batch_size",
        "Rows per write batch",
        "int",
        1,
        PACING_MAX_BATCH,
        {
            "*": "Empty: 100 for Dataverse, 50 for F&O and Business Central, 1,000 for "
            "databases. A job's own batch size wins.",
            "dataverse": "Empty: 100. A job's own batch size wins.",
            "fo": "Empty: 50 (at most 100 per batch). A job's own batch size wins.",
            "bc": "Empty: 50 (at most 100 per batch). A job's own batch size wins.",
            "sqlserver": "Empty: 1,000 rows per insert. A job's own batch size wins.",
            "postgres": "Empty: 1,000 rows per insert. A job's own batch size wins.",
            "mysql": "Empty: 1,000 rows per insert. A job's own batch size wins.",
            "oracle": "Empty: 1,000 rows per insert. A job's own batch size wins.",
        },
    ),
    PacingField(
        "requests_per_minute",
        "Requests per minute (cap)",
        "int",
        1,
        None,
        {"*": "Empty: no cap. Requests wait their turn so no more than this go out a minute."},
    ),
    PacingField(
        "max_retries",
        "Retries after an error",
        "int",
        0,
        PACING_MAX_RETRIES,
        {
            "*": "Empty: 5. Server errors (5xx), timeouts and dropped connections.",
            "http": "Empty: the step's retries (3). Server errors, timeouts, dropped connections.",
            "oauth": "Empty: the step's retries (3). Server errors, timeouts, dropped connections.",
        },
    ),
    PacingField(
        "max_throttle_retries",
        "Retries when throttled (429)",
        "int",
        0,
        PACING_MAX_RETRIES,
        {
            "*": "Empty: 10. Each waits as long as the service asks, up to 5 minutes.",
            "http": "Empty: counted with the retries above. Waits as the server asks.",
            "oauth": "Empty: counted with the retries above. Waits as the server asks.",
        },
    ),
    PacingField(
        "max_backoff",
        "Longest wait between retries (seconds)",
        "seconds",
        1,
        300,
        {"*": "Empty: 30. Waits double from 1 second up to this."},
    ),
    PacingField(
        "outage_wait",
        "Wait out an outage for (seconds)",
        "seconds",
        0,
        86400,
        {
            "*": "Empty: 600 (10 minutes), then the run stops and can be resumed. 0: stop at once.",
            "http": "Empty: 0, the request fails once its retries are used up.",
            "oauth": "Empty: 0, the request fails once its retries are used up.",
        },
    ),
)
BY_KEY = {f.key: f for f in FIELDS}


def fields_for(kind: str | None) -> list[PacingField]:
    """The fields a connection kind shows; every profile field when `kind` is None."""
    if kind is None:
        used = {k for pk in PROFILE_KINDS for k in PACING_FIELDS[pk]}
        return [f for f in FIELDS if f.key in used]
    return [f for f in FIELDS if f.key in PACING_FIELDS.get(kind, ())]


def profile_kinds(f: PacingField) -> str:
    """The `data-when` value that shows a field on the environment form."""
    return " ".join(k for k in PROFILE_KINDS if f.key in PACING_FIELDS[k])


def profile_helps(f: PacingField) -> list[tuple[str, str]]:
    """(profile kinds, help) pairs, one per distinct help text, for the environment form."""
    out: dict[str, list[str]] = {}
    for k in PROFILE_KINDS:
        if f.key in PACING_FIELDS[k]:
            out.setdefault(f.help(k), []).append(k)
    return [(" ".join(kinds), text) for text, kinds in out.items()]


def _range(f: PacingField) -> str:
    low = int(f.low)
    if f.high is None:
        return f"a whole number of at least {low}"
    unit = "whole number" if f.kind == "int" else "number of seconds"
    return f"a {unit} from {low} to {int(f.high):,}"


def from_form(form: Any, kind: str) -> Pacing | None:
    """The pacing the form sets for a connection of `kind` (fields it doesn't use are
    ignored); None when every field is empty. Raises ValueError naming the field."""
    data: dict[str, Any] = {}
    for f in fields_for(kind):
        raw = str(form.get(f.name) or "").strip()
        if not raw:
            continue
        if f.kind == "mode":
            if raw not in ("auto", "fixed"):
                raise ValueError(f"{f.label}: choose automatic or fixed.")
            if raw == "fixed":
                data["adaptive"] = False
            continue
        try:
            value: float = int(raw) if f.kind == "int" else float(raw)
        except ValueError:
            raise ValueError(f"{f.label}: enter {_range(f)}.") from None
        if value < f.low or (f.high is not None and value > f.high):
            raise ValueError(f"{f.label}: enter {_range(f)}.")
        data[f.key] = value
    return Pacing.model_validate(data) if data else None


def form_values(pacing: Pacing | None) -> dict[str, Any]:
    """Form values for editing."""
    out: dict[str, Any] = {}
    if pacing is None:
        return out
    for f in FIELDS:
        v = getattr(pacing, f.key)
        if v is None:
            continue
        if f.kind == "mode":
            out[f.name] = "fixed" if v is False else ""
        elif f.kind == "seconds":
            out[f.name] = int(v) if float(v).is_integer() else v
        else:
            out[f.name] = v
    return out


def is_set(values: dict[str, Any]) -> bool:
    """Whether the form has any pacing value (opens the Advanced section)."""
    return any(values.get(f.name) not in (None, "") for f in FIELDS)
