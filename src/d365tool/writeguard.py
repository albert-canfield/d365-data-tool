"""Read-only environments, enforced where requests leave the app.

Every Dataverse, Finance & Operations and Business Central request goes through one of two
clients; both ask `refusal` before sending. When the profile doesn't allow writes, or the
client is made `read_only` (a local-only job run), only reads get through:

- GET and HEAD requests;
- `$batch` bodies whose every part is a GET;
- actions Dataverse only offers as POST although they change nothing (solution export,
  file and attachment downloads).

Anything else is refused before a byte is sent, whatever feature asked for it: the clients
raise their usual error with the code `WritesNotAllowed`.
"""

from __future__ import annotations

import re

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# POST-only actions that read and change nothing. Keep this list short and specific.
READ_ONLY_ACTIONS = frozenset(
    {
        "exportsolution",
        "exportsolutionasync",
        "downloadsolutionexportdata",
        "initializefileblocksdownload",
        "initializeattachmentblocksdownload",
        "initializeannotationblocksdownload",
        "downloadblock",
        "downloadfile",
        "retrievedependenciesforuninstall",
        "whoami",
    }
)

_BATCH_REQUEST_LINE = re.compile(
    rb"^(GET|HEAD|POST|PATCH|PUT|DELETE|MERGE)\s+\S+\s+HTTP/1\.[01]\s*$",
    re.MULTILINE | re.IGNORECASE,
)


CODE = "WritesNotAllowed"


def refusal(
    *, allow_writes: bool, env: str, method: str, path: str, content: bytes | None = None
) -> str | None:
    """Why this request may not be sent, or None when it is a read or writes are allowed."""
    if allow_writes:
        return None
    m = method.upper()
    if m in READ_METHODS or (m == "POST" and is_read_only_post(path, content)):
        return None
    return (
        f'Refused {m} {_short(path)}: {env} is read-only. Turn on "Allow writes" for this '
        "environment (Connections, or `d365 profile set NAME --allow-writes`) if you mean to "
        "change data."
    )


def is_read_only_post(path: str, content: bytes | None) -> bool:
    last = path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    name = last.rsplit(".", 1)[-1].split("(", 1)[0].lower()
    if name == "$batch":
        return batch_is_read_only(content or b"")
    return name in READ_ONLY_ACTIONS


def batch_is_read_only(body: bytes) -> bool:
    """True when every request inside a multipart `$batch` body is a GET (or HEAD)."""
    methods = [m.upper() for m in _BATCH_REQUEST_LINE.findall(body)]
    return bool(methods) and all(m in (b"GET", b"HEAD") for m in methods)


def _short(path: str) -> str:
    p = path.split("?", 1)[0]
    return p if len(p) <= 80 else p[:77] + "..."
