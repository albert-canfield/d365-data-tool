"""Input time zone: how date/time values without an offset are read before sending.

Dataverse stores date/times by the column's DateTimeBehavior
(https://learn.microsoft.com/power-apps/developer/data-platform/behavior-format-date-time-attribute):

- UserLocal: stored in UTC, so a local value is converted to UTC first;
- DateOnly: only the date is kept, never shifted;
- TimeZoneIndependent: stored as given, so the wall-clock value is sent unchanged.

`options.input_time_zone` names the zone of naive values: `utc` (the default), a fixed
offset (`+01:00`, `-0530`), an IANA name (`Europe/London`, needs the system time zone
database, which Windows lacks unless the `tzdata` package is installed) or `user` (the time
zone in the writing user's personal settings, resolved by Dataverse with
`UtcTimeFromLocalTime` once per distinct local hour).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_OFFSET = re.compile(r"^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


class TimeZoneError(ValueError):
    pass


@dataclass
class InputTimeZone:
    """Converts naive local date/times to UTC."""

    kind: str  # utc | fixed | iana | user
    text: str
    tz: Any = None
    # kind user: the user's time zone code and the UTC offset (minutes) per local hour.
    code: int | None = None
    offsets: dict[str, int] = field(default_factory=dict)

    def to_utc(self, dt: datetime) -> datetime:
        if self.kind == "utc":
            return dt.replace(tzinfo=UTC)
        if self.kind == "user":
            key = hour_key(dt)
            if key not in self.offsets:
                raise TimeZoneError(
                    f"no offset known for local time {dt.isoformat()} in the user's time zone"
                )
            return (dt - timedelta(minutes=self.offsets[key])).replace(tzinfo=UTC)
        return dt.replace(tzinfo=self.tz).astimezone(UTC)


def hour_key(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H")


def parse_time_zone(text: str | None, *, load: bool = True) -> InputTimeZone | None:
    """None for empty; raises TimeZoneError with a usable hint for unknown names.

    `load=False` checks only the syntax (a job stays valid on a computer without time zone
    data; the run then fails with the hint)."""
    if text is None or not str(text).strip():
        return None
    s = str(text).strip()
    low = s.lower()
    if low in ("utc", "z", "gmt", "+00:00", "00:00"):
        return InputTimeZone("utc", s)
    if low == "user":
        return InputTimeZone("user", s)
    m = _OFFSET.match(s.replace(" ", ""))
    if m:
        sign, hh, mm = m.group(1), int(m.group(2)), int(m.group(3) or 0)
        if hh > 14 or mm > 59:
            raise TimeZoneError(f"input_time_zone: {s!r} is not a valid UTC offset")
        delta = timedelta(hours=hh, minutes=mm)
        return InputTimeZone("fixed", s, timezone(-delta if sign == "-" else delta))
    if "/" not in s and not s.isalpha():
        raise TimeZoneError(
            f"input_time_zone: {s!r} is not utc, user, an offset like +01:00 or an IANA name "
            "like Europe/London"
        )
    if not load:
        return InputTimeZone("iana", s)
    try:
        return InputTimeZone("iana", s, ZoneInfo(s))
    except (ZoneInfoNotFoundError, ValueError):
        raise TimeZoneError(
            f"input_time_zone: no time zone data for {s!r} on this computer (Windows has no "
            "built-in time zone database). Use a fixed offset such as +01:00 instead (it "
            "doesn't follow daylight saving time), or install the tzdata package."
        ) from None


def check_time_zone(text: str | None) -> str | None:
    """Field validator: the value, or ValueError when it can't be used."""
    parse_time_zone(text, load=False)
    return text


def local_hours(values: list[datetime]) -> list[str]:
    return sorted({hour_key(v) for v in values if v.tzinfo is None})


async def resolve_user_offsets(
    tz: InputTimeZone,
    get: Any,
    user_id: str,
    hours: list[str],
) -> int:
    """Fill `tz.offsets` for the user's time zone; returns the requests made.

    The zone code comes from the user's settings (`usersettings.timezonecode`); Dataverse
    converts one local time per hour with the UtcTimeFromLocalTime function
    (https://learn.microsoft.com/dotnet/api/microsoft.crm.sdk.messages.utctimefromlocaltimerequest).
    `get(path)` returns the JSON of a GET.
    """
    requests = 0
    if tz.code is None:
        settings = await get(f"usersettingscollection({user_id})?$select=timezonecode")
        requests += 1
        code = settings.get("timezonecode")
        if code is None:
            raise TimeZoneError("input_time_zone: user: the user's time zone isn't set")
        tz.code = int(code)
    for h in hours:
        if h in tz.offsets:
            continue
        local = datetime.strptime(h, "%Y-%m-%dT%H")
        data = await get(
            f"UtcTimeFromLocalTime(TimeZoneCode={tz.code},"
            f"LocalTime={local.strftime('%Y-%m-%dT%H:%M:%SZ')})"
        )
        requests += 1
        raw = str(data.get("UtcTime") or "")
        try:
            utc = datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            raise TimeZoneError(f"input_time_zone: user: unexpected UtcTime {raw!r}") from None
        tz.offsets[h] = int((local - utc).total_seconds() // 60)
    return requests
