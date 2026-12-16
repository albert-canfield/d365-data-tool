"""Solution operations as the CLI and the app run them: a client per environment, the write
guard, and a run-history entry for every export, stage, import and publish."""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from d365tool.client import DataverseClient
from d365tool.config import Profile
from d365tool.oscompat import replace_file, user_path
from d365tool.solutions import api
from d365tool.solutions.api import ImportFailed, ImportOptions, Progress, SolutionError
from d365tool.solutions.components import Component, group_components
from d365tool.solutions.guard import RunRecord, SolutionGuardError, check_write, read_refusal

ClientFactory = Callable[[Profile], DataverseClient]


def _readable(name: str, prof: Profile) -> None:
    msg = read_refusal(name, prof)
    if msg:
        raise SolutionGuardError(msg)


async def list_for(
    name: str, prof: Profile, factory: ClientFactory, *, include_system: bool = True
) -> list[api.SolutionInfo]:
    _readable(name, prof)
    async with factory(prof) as client:
        return await api.list_solutions(client, include_system=include_system)


async def compare_envs(
    envs: dict[str, Profile], factory: ClientFactory, *, include_system: bool = False
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(matrix rows, {environment: error}) over the given environments, read in parallel."""

    async def one(n: str, p: Profile) -> list[api.SolutionInfo]:
        return await list_for(n, p, factory, include_system=include_system)

    results = await asyncio.gather(*(one(n, p) for n, p in envs.items()), return_exceptions=True)
    lists: dict[str, list[api.SolutionInfo]] = {}
    errors: dict[str, str] = {}
    for n, r in zip(envs, results, strict=True):
        if isinstance(r, BaseException):
            errors[n] = str(r)
            lists[n] = []
        else:
            lists[n] = r
    return api.compare_matrix(lists), errors


async def info(name: str, prof: Profile, factory: ClientFactory, unique: str) -> api.SolutionInfo:
    _readable(name, prof)
    async with factory(prof) as client:
        return await api.get_solution(client, unique)


@dataclass
class Detail:
    solution: api.SolutionInfo
    components: list[Component]
    source: str
    env_vars: list[dict[str, Any]]
    conn_refs: list[dict[str, Any]]

    @property
    def groups(self) -> list[dict[str, object]]:
        return group_components(self.components)


async def detail(name: str, prof: Profile, factory: ClientFactory, unique: str) -> Detail:
    _readable(name, prof)
    async with factory(prof) as client:
        sol = await api.get_solution(client, unique)
        comps, source = await api.solution_components(client, sol.id)
        env_ids = [c.object_id for c in comps if c.group == "envvars" and _is_definition(c)]
        ref_ids = [c.object_id for c in comps if c.group == "connrefs"]
        env_vars = await _soft(api.environment_variables(client, env_ids))
        conn_refs = await _soft(api.connection_references(client, ref_ids))
    return Detail(sol, comps, source, env_vars, conn_refs)


def _is_definition(c: Component) -> bool:
    return c.type_code == 380 or "value" not in c.type_name.lower()


async def _soft(coro: Any) -> list[dict[str, Any]]:
    from d365tool.client import DataverseError

    try:
        return await coro
    except DataverseError:
        return []


async def components_of(
    name: str, prof: Profile, factory: ClientFactory, unique: str
) -> list[Component]:
    _readable(name, prof)
    async with factory(prof) as client:
        sol = await api.get_solution(client, unique)
        comps, _ = await api.solution_components(client, sol.id)
        return comps


async def dependencies(
    name: str, prof: Profile, factory: ClientFactory, unique: str
) -> list[dict[str, str]]:
    _readable(name, prof)
    async with factory(prof) as client:
        return await api.uninstall_dependencies(client, unique)


def write_bytes(path: Path, data: bytes) -> None:
    """Write through a temporary file in the same folder, then replace `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def export_target(out: Path, sol: api.SolutionInfo, managed: bool) -> Path:
    """`out` as given when it names a .zip, else the usual file name inside that folder."""
    if out.suffix.lower() == ".zip":
        return out
    return out / api.export_file_name(sol.unique_name, sol.version, managed)


async def export(
    name: str,
    prof: Profile,
    factory: ClientFactory,
    unique: str,
    out: Path,
    *,
    managed: bool,
    settings: list[str] | tuple[str, ...] = (),
    use_async: bool = False,
    bump_to: str | None = None,
    confirm_name: str | None = None,
    confirm_production: bool = False,
    progress: Progress | None = None,
    poll: float = api.POLL_SECONDS,
) -> tuple[Path, api.SolutionInfo, int]:
    """Export to `out` (a folder or a .zip path); returns (file, solution, bytes).

    With `bump_to` the solution's version is changed first; that is a write, so it goes
    through the same guard as an import."""
    _readable(name, prof)
    if bump_to:
        check_write(name, prof, confirm_name=confirm_name, confirm_production=confirm_production)
    api.export_body(unique, managed, settings)
    rec = RunRecord(
        name,
        "solution_export",
        unique,
        managed=managed,
        settings=list(settings) or None,
        bump_to=bump_to,
        use_async=use_async or None,
    )
    try:
        async with factory(prof) as client:
            sol = await api.get_solution(client, unique)
            if bump_to:
                if progress:
                    progress(f"Setting version {bump_to}", None)
                await api.set_version(client, sol.id, bump_to)
                sol.version = bump_to
            data = await api.export_solution(
                client,
                sol.unique_name,
                managed=managed,
                settings=settings,
                use_async=use_async,
                progress=progress,
                poll=poll,
            )
        path = export_target(user_path(out), sol, managed)
        write_bytes(path, data)
    except BaseException as e:
        rec.fail(e)
        raise
    rec.finish("ok", file=str(path), version=sol.version, bytes=len(data))
    return path, sol, len(data)


async def stage(
    name: str, prof: Profile, factory: ClientFactory, data: bytes, file_name: str = ""
) -> api.StageResult:
    """The dry run of an import: StageSolution, the version check and missing dependencies."""
    _readable(name, prof)
    manifest = api.read_manifest(data)
    rec = RunRecord(
        name,
        "solution_import",
        manifest.unique_name,
        dry_run=True,
        file=file_name or None,
        version=manifest.version,
    )
    try:
        async with factory(prof) as client:
            res = await api.stage_solution(client, data)
    except BaseException as e:
        rec.fail(e)
        raise
    rec.finish(
        "planned",
        status_detail=res.status,
        missing=len(res.missing),
        errors=res.errors,
        target_version=res.target_version,
    )
    return res


async def import_(
    name: str,
    prof: Profile,
    factory: ClientFactory,
    data: bytes,
    opts: ImportOptions,
    *,
    confirm_name: str | None,
    confirm_production: bool,
    file_name: str = "",
    progress: Progress | None = None,
    poll: float = api.POLL_SECONDS,
) -> api.ImportResult:
    check_write(name, prof, confirm_name=confirm_name, confirm_production=confirm_production)
    manifest = api.read_manifest(data)
    rec = RunRecord(
        name,
        "solution_import",
        manifest.unique_name,
        file=file_name or None,
        version=manifest.version,
        managed=manifest.managed,
        options=opts.describe(),
    )
    try:
        async with factory(prof) as client:
            res = await api.import_solution(client, data, opts, progress=progress, poll=poll)
    except ImportFailed as e:
        rec.finish(
            "failed",
            failed=max(1, e.result.failures),
            error=str(e),
            import_job=e.result.job_id,
        )
        raise
    except BaseException as e:
        rec.fail(e)
        raise
    rec.finish(
        "completed_with_errors" if res.failures else "ok",
        written=len(res.results),
        failed=res.failures,
        import_job=res.job_id,
        warnings=res.warnings,
        promoted=res.promoted,
    )
    return res


async def publish(
    name: str,
    prof: Profile,
    factory: ClientFactory,
    *,
    confirm_name: str | None,
    confirm_production: bool,
) -> float:
    """PublishAllXml; returns the seconds it took."""
    import time

    check_write(name, prof, confirm_name=confirm_name, confirm_production=confirm_production)
    rec = RunRecord(name, "solution_publish", "all customizations")
    started = time.monotonic()
    try:
        async with factory(prof) as client:
            await api.publish_all(client)
    except BaseException as e:
        rec.fail(e)
        raise
    secs = time.monotonic() - started
    rec.finish("ok", seconds=round(secs, 1))
    return secs


__all__ = [
    "Detail",
    "SolutionError",
    "SolutionGuardError",
    "compare_envs",
    "components_of",
    "dependencies",
    "detail",
    "export",
    "import_",
    "info",
    "list_for",
    "publish",
    "stage",
]
