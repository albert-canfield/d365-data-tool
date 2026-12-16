"""A `$batch` endpoint for respx: records every part and answers each with a handler."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

API = "/api/data/v9.2/"


@dataclass
class Part:
    method: str
    path: str  # relative to the API root, still URL-encoded
    headers: dict[str, str]
    body: Any


def parse_parts(request: httpx.Request) -> list[Part]:
    ctype = request.headers["content-type"]
    boundary = re.search(r'boundary="?([^";]+)"?', ctype).group(1)  # type: ignore[union-attr]
    out = []
    for chunk in request.content.decode().split(f"--{boundary}")[1:]:
        if chunk.startswith("--"):
            break
        _, _, http = chunk.partition("\r\n\r\n")
        head, _, body = http.partition("\r\n\r\n")
        lines = head.split("\r\n")
        method, url, _ = lines[0].split(" ", 2)
        hdrs = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        body = body.strip()
        out.append(Part(method, url.split(API, 1)[-1], hdrs, json.loads(body) if body else None))
    return out


Answer = tuple[int, dict[str, str], Any]


def respond(answers: list[Answer]) -> httpx.Response:
    b = "batchresponse_test"
    lines = []
    for status, hdrs, body in answers:
        lines += [
            f"--{b}",
            "Content-Type: application/http",
            "Content-Transfer-Encoding: binary",
            "",
        ]
        lines.append(f"HTTP/1.1 {status} X")
        if body is not None:
            lines.append("Content-Type: application/json")
        lines += [f"{k}: {v}" for k, v in hdrs.items()]
        lines.append("")
        lines.append(json.dumps(body) if body is not None else "")
    lines += [f"--{b}--", ""]
    return httpx.Response(
        200,
        headers={"Content-Type": f"multipart/mixed; boundary={b}"},
        content="\r\n".join(lines).encode(),
    )


@dataclass
class BatchFake:
    """Answers each part with `handler(part)`; default 204 (POST create: 204 + entity id)."""

    handler: Callable[[Part], Answer] | None = None
    parts: list[Part] = field(default_factory=list)
    calls: int = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        parts = parse_parts(request)
        self.parts += parts
        return respond([(self.handler or _default)(p) for p in parts])

    def of(self, method: str) -> list[Part]:
        return [p for p in self.parts if p.method == method]


def _default(p: Part) -> Answer:
    if p.method == "POST" and "(" not in p.path and "/" not in p.path:
        return (
            204,
            {"OData-EntityId": f"https://x/{API}{p.path}(99999999-0000-0000-0000-000000000001)"},
            None,
        )
    return 204, {}, None
