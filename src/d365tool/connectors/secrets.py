"""Expand keyring references inside configuration strings."""

from __future__ import annotations

import re
from collections.abc import Callable

from d365tool.config import resolve_secret

_REF = re.compile(r"\$\{(keychain:[^}]+)\}")


def expand(text: str, resolve: Callable[[str], str] | None = None) -> str:
    """Replace each `${keychain:service/name}` with the secret; a whole-value
    `keychain:service/name` is resolved too."""
    resolve = resolve or resolve_secret
    if text.startswith("keychain:") and "${" not in text:
        return resolve(text)
    return _REF.sub(lambda m: resolve(m.group(1)), text)


def expand_all(values: dict[str, str]) -> dict[str, str]:
    return {k: expand(v) for k, v in values.items()}


def redact(text: str) -> str:
    """The text with secret references shown but never their values (for logs)."""
    return re.sub(r"(?i)(pwd|password|accesstoken)=[^;]*", r"\1=***", text)
