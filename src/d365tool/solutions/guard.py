"""Who may import, publish or change a solution, and the run history of those operations."""

from __future__ import annotations

import json
from typing import Any

from d365tool.config import Profile, ProfileKind
from d365tool.store import open_store


class SolutionGuardError(Exception):
    """A solution write was refused (read-only environment, confirmation missing, ...)."""


def env_type(name: str, prof: Profile) -> str | None:
    """The environment's type as set on the Environments page, or guessed from its name."""
    from d365tool.ui.shell import env_view

    return env_view(name, prof)["type"]


def is_production(name: str, prof: Profile) -> bool:
    return env_type(name, prof) == "Production"


def read_refusal(name: str, prof: Profile) -> str | None:
    if prof.kind != ProfileKind.DATAVERSE:
        return f"'{name}' is a {prof.kind_label} environment; solutions are a Dataverse feature."
    return None


def write_refusal(name: str, prof: Profile) -> str | None:
    """Why solution writes are not allowed on this environment at all, or None."""
    msg = read_refusal(name, prof)
    if msg:
        return msg
    if not prof.allow_writes:
        return (
            f"'{name}' is read-only. Allow writes on it (Environments page, or "
            "allow_writes: true in its profile) to import or publish."
        )
    return None


def check_write(
    name: str, prof: Profile, *, confirm_name: str | None, confirm_production: bool
) -> None:
    """Raise SolutionGuardError unless writes are allowed, the typed name matches and, on a
    Production environment, the extra confirmation was given."""
    msg = write_refusal(name, prof)
    if msg:
        raise SolutionGuardError(msg)
    if (confirm_name or "").strip() != name:
        raise SolutionGuardError("The environment name you typed doesn't match. Nothing changed.")
    if is_production(name, prof) and not confirm_production:
        raise SolutionGuardError(
            f"'{name}' is a Production environment. Confirm that you mean to change "
            "Production as well."
        )


class RunRecord:
    """One export, import, stage or publish in the environment's run history."""

    def __init__(self, profile: str, kind: str, target: str, **detail: Any) -> None:
        self.profile = profile
        self.detail = {k: v for k, v in detail.items() if v is not None}
        with open_store(profile) as store:
            self.run_id = store.start_run(kind, target)
            store.set_run_detail(self.run_id, json.dumps(self.detail))

    def finish(self, status: str = "ok", *, written: int = 0, failed: int = 0, **more: Any) -> None:
        self.detail.update({k: v for k, v in more.items() if v is not None})
        with open_store(self.profile) as store:
            store.finish_run(
                self.run_id,
                status,
                rows_written=written,
                rows_failed=failed,
                detail=json.dumps(self.detail, default=str),
            )

    def fail(self, error: BaseException | str) -> None:
        self.finish("failed", error=str(error))
