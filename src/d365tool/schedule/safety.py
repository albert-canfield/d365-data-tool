"""Keep secrets out of scheduler files.

A launchd plist, a crontab line and a Task Scheduler definition are readable by anyone who can
read the user's files (and Task Scheduler XML can be exported by administrators), so the
command and environment a schedule passes must be plain settings only: the config folder,
profile and environment names, file paths. Secrets stay in the keyring or a certificate file
and are resolved by the scheduled command at run time.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from d365tool.config import ConfigError

SECRET_KEY_RE = re.compile(r"SECRET|PASSWORD|PASSWD|PWD|TOKEN|KEY|CREDENTIAL", re.IGNORECASE)
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|client_secret|token|api[_-]?key|accountkey|sig)\s*[=:]"
)
PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
TOKEN_SPLIT_RE = re.compile(r"[\s/\\:;,=&?'\"<>]+")
MIN_SECRET_LEN = 32
ENTROPY_BITS = 4.2
# Share of adjacent letters/digits that switch between lower, upper and digit: about 0.6 in
# random tokens, under 0.35 in words and paths such as "AppData-Local-Microsoft.Terminal".
MIXING = 0.4


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _classes(s: str) -> int:
    return sum(
        (
            any(c.islower() for c in s),
            any(c.isupper() for c in s),
            any(c.isdigit() for c in s),
            any(not c.isalnum() for c in s),
        )
    )


def _mixing(s: str) -> float:
    t = [0 if c.islower() else 1 if c.isupper() else 2 for c in s if c.isalnum()]
    return sum(a != b for a, b in zip(t, t[1:], strict=False)) / max(1, len(t) - 1)


def looks_secret(value: str) -> bool:
    """True for JWTs, private keys, `password=`-style assignments and long random tokens."""
    if JWT_RE.search(value) or PRIVATE_KEY_RE.search(value) or ASSIGNMENT_RE.search(value):
        return True
    for tok in TOKEN_SPLIT_RE.split(value):
        if (
            len(tok) >= MIN_SECRET_LEN
            and _classes(tok) >= 3
            and _entropy(tok) >= ENTROPY_BITS
            and _mixing(tok) >= MIXING
        ):
            return True
    return False


def check_env(env: dict[str, str]) -> dict[str, str]:
    """Refuse environment variables that are, or look like, secrets."""
    for k, v in env.items():
        if SECRET_KEY_RE.search(k):
            raise ConfigError(f"Refusing to put '{k}' in a schedule: it looks like a secret.")
        if looks_secret(v):
            raise ConfigError(f"Refusing to put the value of '{k}' in a schedule: it looks secret.")
    return env


def check_argv(argv: list[str]) -> list[str]:
    for a in argv:
        if looks_secret(a):
            raise ConfigError("Refusing to schedule a command with a secret-looking argument.")
    return argv
