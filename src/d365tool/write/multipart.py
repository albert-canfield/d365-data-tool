"""Build and parse OData `$batch` multipart/mixed bodies (no change sets on the way out)."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

CRLF = "\r\n"


@dataclass
class BatchPart:
    method: str
    url: str  # absolute path, e.g. /api/data/v9.2/contacts(...)
    headers: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] | None = None


@dataclass
class PartResponse:
    status: int
    headers: dict[str, str]
    body: str

    def json(self) -> Any:
        return json.loads(self.body) if self.body.strip() else None

    def error(self) -> tuple[str | None, str]:
        try:
            err = (self.json() or {}).get("error", {})
            return err.get("code") or None, err.get("message") or self.body[:500]
        except (ValueError, AttributeError):
            return None, self.body.strip()[:500]


def new_boundary() -> str:
    return f"batch_{uuid.uuid4()}"


def build_batch(parts: list[BatchPart], boundary: str) -> bytes:
    """Each part is an independent request, so one failure doesn't roll back the others."""
    out: list[str] = []
    for p in parts:
        out.append(f"--{boundary}")
        out.append("Content-Type: application/http")
        out.append("Content-Transfer-Encoding: binary")
        out.append("")
        out.append(f"{p.method} {p.url} HTTP/1.1")
        hdrs = dict(p.headers)
        if p.body is not None:
            hdrs["Content-Type"] = "application/json; type=entry"
        out.extend(f"{k}: {v}" for k, v in hdrs.items())
        out.append("")
        if p.body is not None:
            out.append(json.dumps(p.body, ensure_ascii=False, separators=(",", ":")))
        else:
            out.append("")
    out.append(f"--{boundary}--")
    out.append("")
    return CRLF.join(out).encode("utf-8")


def _boundary(content_type: str) -> str | None:
    m = re.search(r'boundary="?([^";]+)"?', content_type, re.I)
    return m.group(1).strip() if m else None


def _split_headers(block: str) -> tuple[dict[str, str], str]:
    parts = re.split(r"\r?\n\r?\n", block, maxsplit=1)
    if len(parts) == 1:
        return _parse_headers(block), ""
    return _parse_headers(parts[0]), parts[1]


def _parse_headers(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in re.split(r"\r?\n", text):
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip().lower()] = v.strip()
    return out


def parse_batch(content_type: str, body: str) -> list[PartResponse]:
    """Parse a `$batch` response into per-request responses, flattening change sets."""
    boundary = _boundary(content_type)
    if not boundary:
        raise ValueError(f"Not a multipart response: {content_type}")
    out: list[PartResponse] = []
    for chunk in body.split(f"--{boundary}")[1:]:
        if chunk.startswith("--"):
            break
        chunk = chunk.lstrip("\r\n")
        part_headers, rest = _split_headers(chunk)
        ctype = part_headers.get("content-type", "")
        if ctype.lower().startswith("multipart/mixed"):
            out.extend(parse_batch(ctype, rest))
            continue
        rest = rest.lstrip("\r\n")
        status_line, _, after = rest.partition("\n")
        m = re.match(r"HTTP/\d\.\d\s+(\d{3})", status_line.strip())
        if not m:
            continue
        resp_headers, resp_body = _split_headers(after)
        out.append(
            PartResponse(
                status=int(m.group(1)),
                headers=resp_headers,
                body=resp_body.rstrip("\r\n"),
            )
        )
    return out


def entity_id(headers: dict[str, str]) -> str | None:
    """GUID from an OData-EntityId / Location header, if the address is a GUID."""
    loc = headers.get("odata-entityid") or headers.get("location") or ""
    m = re.search(r"\(([0-9a-fA-F-]{36})\)\s*$", loc)
    return m.group(1).lower() if m else None
