from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path

from pydantic import BaseModel

from d365tool.config import ConfigError, data_dir, home_dir
from d365tool.notify import NotifyConfig
from d365tool.oscompat import atomic_write_text


class ScheduleSpec(BaseModel):
    name: str
    jobs: list[str]
    cron: str
    profile: str | None = None
    notify: NotifyConfig | None = None
    env: str | None = None  # environment name for flow parameters (`run-all --env`)
    unattended: bool = False  # run while signed out (Windows S4U); see schedule.unattended
    wake: bool = False  # wake the computer for each run (Windows); guidance elsewhere
    enabled: bool = True  # intent: Off removes the OS entry, On installs it; the spec is kept
    created_at: float = 0.0

    def file(self) -> Path:
        return spec_path(self.name)


def check_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        raise ConfigError("schedule names use letters, digits, '.', '_' and '-'")
    return name


def schedules_dir() -> Path:
    d = home_dir() / "schedules"
    d.mkdir(parents=True, exist_ok=True)
    return d


def spec_path(name: str) -> Path:
    return schedules_dir() / f"{check_name(name)}.json"


def lock_path(name: str) -> Path:
    return data_dir() / "locks" / f"{check_name(name)}.lock"


def log_path(name: str) -> Path:
    return data_dir() / "schedule-logs" / f"{check_name(name)}.log"


def runs_root() -> Path:
    return data_dir() / "runs"


def save_spec(spec: ScheduleSpec) -> None:
    spec.created_at = spec.created_at or time.time()
    atomic_write_text(spec.file(), spec.model_dump_json(indent=2, exclude_none=True))


def load_spec(name: str) -> ScheduleSpec:
    p = spec_path(name)
    if not p.exists():
        raise ConfigError(f"No schedule named '{name}'. Run `d365 schedule list`.")
    return ScheduleSpec.model_validate(json.loads(p.read_text(encoding="utf-8")))


def list_specs() -> list[ScheduleSpec]:
    out = []
    for p in sorted(schedules_dir().glob("*.json")):
        try:
            out.append(ScheduleSpec.model_validate(json.loads(p.read_text(encoding="utf-8"))))
        except (ValueError, OSError):
            continue
    return out


def delete_spec(name: str) -> None:
    spec_path(name).unlink(missing_ok=True)


def d365_executable() -> list[str]:
    if getattr(sys, "frozen", False):
        # Packaged desktop app: the bundle's own executable runs the CLI with `cli ...`.
        return [sys.executable, "cli"]
    found = shutil.which("d365")
    if found:
        return [found]
    sibling = Path(sys.executable).parent / ("d365.exe" if sys.platform == "win32" else "d365")
    if sibling.exists():
        return [str(sibling)]
    return [sys.executable, "-c", "from d365tool.cli import main; main()"]


def build_command(spec: ScheduleSpec, exe: list[str] | None = None) -> list[str]:
    """The argv a scheduler launches: `d365 run-all <jobs> --yes ...`."""
    argv = [*(exe or d365_executable()), "run-all", *spec.jobs, "--yes"]
    if spec.profile:
        argv += ["--profile", spec.profile]
    if spec.env:
        argv += ["--env", spec.env]
    argv += [
        "--lock",
        str(lock_path(spec.name)),
        "--log-file",
        str(log_path(spec.name)),
        "--logs",
        str(runs_root()),
    ]
    if spec.notify:
        argv += ["--notify", str(spec.file())]
    return argv
