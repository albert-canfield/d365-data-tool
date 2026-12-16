"""Jobs authoring tools: read, create and change job and flow files in the jobs folder.

Content is checked before anything is saved: it must parse, validate against the job (or
flow) model and pass `validate_job` / `validate_flow` (offline, and against the metadata of
an open environment when there is one). Invalid content is refused with its findings.
Saving goes through the round-trip editor (`JobDocument`), so comments and layout of the
existing file are kept and the previous version stays as `<name>.bak`. Only files inside
the jobs folder are touched, and never data.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError

from d365tool.config import ConfigError, ProfileKind
from d365tool.examples import example_names, read_example
from d365tool.jobs import history
from d365tool.jobs.io import JobDocument, merge_into, yaml_load
from d365tool.jobs.validate import PLACEHOLDER_PROFILE
from d365tool.mcp.access import AccessDenied
from d365tool.mcp.server import ServerContext, audited, friendly_error
from d365tool.metadata.cache import MetadataCache
from d365tool.oscompat import safe_name
from d365tool.store import open_store

MAX_DIFF_CHARS = 20_000
MAX_SHOWN_FINDINGS = 25
SUFFIXES = (".yaml", ".yml")


class AuthoringRefused(ValueError):
    """Content that was not saved, with the reasons."""


def _finding(level: str, where: str, message: str) -> dict[str, str]:
    return {"level": level, "where": where, "message": message}


def _pydantic_findings(e: ValidationError) -> list[dict[str, str]]:
    return [
        _finding("error", ".".join(str(x) for x in err["loc"]) or "file", err["msg"])
        for err in e.errors()
    ]


def _yaml_message(e: Exception) -> str:
    """One line for a YAML syntax error, with the line number when the parser gives one."""
    mark = getattr(e, "problem_mark", None)
    problem = getattr(e, "problem", None) or getattr(e, "context", None)
    if mark is not None and problem:
        return f"line {mark.line + 1}: {problem}"
    lines = str(e).strip().splitlines()
    return lines[0] if lines else "not valid YAML"


def merge_patch(target: Any, patch: Any) -> Any:
    """JSON merge patch (RFC 7386): objects merge, `null` deletes a key, anything else
    (lists included) replaces the value."""
    if not isinstance(patch, dict):
        return patch
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge_patch(out.get(k), v)
    return out


def _doc_class(kind: str) -> type[JobDocument]:
    if kind == "flow":
        from d365tool.ui.flowdesigner import FlowDocument

        return FlowDocument
    return JobDocument


def _model_of(kind: str, text: str) -> tuple[Any, list[dict[str, str]]]:
    """(the parsed Job / Flow, error findings). Parse errors come back as findings."""
    from d365tool.jobs.flow_models import Flow
    from d365tool.jobs.models import Job

    try:
        data = yaml_load(text)
    except Exception as e:
        return None, [_finding("error", "yaml", _yaml_message(e))]
    if not isinstance(data, dict):
        return None, [_finding("error", "file", f"a {kind} file must be a YAML mapping")]
    other = "flow" if kind == "job" else "job"
    if kind not in data:
        hint = f" (this looks like a {other}; use the {other} tools)" if other in data else ""
        return None, [_finding("error", kind, f"the top-level `{kind}:` name is missing{hint}")]
    if other in data:
        return None, [_finding("error", other, f"a {kind} file has no top-level `{other}:` key")]
    try:
        return (Job if kind == "job" else Flow).model_validate(data), []
    except ValidationError as e:
        return None, _pydantic_findings(e)
    except ValueError as e:
        return None, [_finding("error", kind, str(e))]


async def _structure_findings(
    ctx: ServerContext, kind: str, model: Any, base: Path, profile: str | None
) -> tuple[list[dict[str, str]], str, list[str]]:
    """(findings, what they were checked against, notes)."""
    notes: list[str] = []
    if kind == "flow":
        from d365tool.jobs.flow_validate import connection_kinds, validate_flow
        from d365tool.jobs.io import load_job

        found = validate_flow(
            model, base_dir=base, connections=connection_kinds(), load_job=load_job
        )
        return [f.model_dump() for f in found], "offline", notes

    from d365tool.jobs.mcp_tools import _validate

    wanted = profile
    if wanted is None and model.profile and model.profile.strip() != PLACEHOLDER_PROFILE:
        wanted = model.profile
    env: str | None = None
    found: list[Any]
    try:
        name, prof = ctx.resolve(wanted)
        if prof.kind != ProfileKind.DATAVERSE:
            raise ValueError(f"environment '{name}' is not a Dataverse environment")
        env = name
    except (AccessDenied, ValueError, KeyError, ConfigError) as e:
        notes.append(f"Checked offline only: {friendly_error(e)}")
    if env is None:
        found = await _validate(model, base, None, None)
        return [f.model_dump() for f in found], "offline", notes
    try:
        with open_store(env) as store:
            async with ctx.client_factory(prof) as client:
                found = await _validate(model, base, MetadataCache(client, store), env)
        return [f.model_dump() for f in found], f"environment '{env}'", notes
    except Exception as e:
        notes.append(
            f"Checked offline only: metadata of '{env}' was not available ({friendly_error(e)})"
        )
        found = await _validate(model, base, None, None)
        return [f.model_dump() for f in found], "offline", notes


def _refuse(kind: str, errors: list[dict[str, str]]) -> AuthoringRefused:
    shown = errors[:MAX_SHOWN_FINDINGS]
    lines = [f"- {f['where']}: {f['message']}" for f in shown]
    if len(errors) > len(shown):
        lines.append(f"- ... {len(errors) - len(shown)} more")
    n = len(errors)
    return AuthoringRefused(
        f"Not saved: the {kind} has {n} error{'s' if n != 1 else ''}. Nothing was written.\n"
        + "\n".join(lines)
        + f"\nFix them and call the tool again (read d365://schema/{kind} for the format)."
    )


def _diff(ref: str, old: str, new: str) -> str:
    text = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{ref}" if old else "/dev/null",
            tofile=f"b/{ref}",
        )
    )
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + "\n... (diff shortened)\n"
    return text


def _workspace(ctx: ServerContext) -> Any:
    from d365tool.ui.workspace import Workspace

    return Workspace(ctx.jobs_root())


def _stem(name: str) -> str:
    stem = name.strip()
    if stem.lower().endswith(SUFFIXES):
        stem = stem.rsplit(".", 1)[0]
    stem = safe_name(re.sub(r"\s+", "-", stem), default="job", max_len=100, strict=True)
    return stem.lstrip("._-") or "job"


def _entries(ws: Any, kind: str) -> list[Any]:
    return ws.jobs() if kind == "job" else ws.flows()


def locate(ctx: ServerContext, name: str, kind: str) -> tuple[Any, str, Path]:
    """The existing job or flow file for a ref (`etl/load.yaml`), a file stem or its name."""
    from d365tool.ui.workspace import PathError

    ws = _workspace(ctx)
    text = (name or "").strip()
    if not text:
        raise ValueError(f"Give the {kind}'s file or name.")
    try:
        if text.lower().endswith(SUFFIXES):
            path = ws.resolve(text.replace("\\", "/"))
        else:
            hits = [
                e
                for e in _entries(ws, kind)
                if not ws.is_draft(e.ref)
                and (
                    e.name.lower() == text.lower()
                    or Path(e.ref).stem.lower() == _stem(text).lower()
                )
            ]
            exact = [e for e in hits if e.name == text or Path(e.ref).stem == text]
            hits = exact or hits
            if len(hits) > 1:
                raise ValueError(
                    f"Several {kind}s match '{name}': " + ", ".join(e.ref for e in hits) + ". "
                    "Use the file path."
                )
            if not hits:
                raise ValueError(f"No {kind} '{name}' in the jobs folder (see list_{kind}s).")
            path = ws.resolve(hits[0].ref)
    except PathError as e:
        raise ValueError(f"{name}: {e}") from None
    if not path.is_file():
        raise ValueError(f"No {kind} file '{name}' in the jobs folder (see list_{kind}s).")
    return ws, ws.ref(path), path


def summarize(kind: str, model: Any) -> dict[str, Any]:
    if model is None:
        return {}
    if kind == "flow":
        from d365tool.jobs.flow_models import walk

        return {
            "flow": model.flow,
            "description": model.description,
            "profile": model.profile,
            "enabled": model.enabled,
            "params": list(model.params),
            "vars": list(model.vars),
            "tasks": [{"path": p, "type": t.type} for p, t in walk(model.tasks)],
        }
    return {
        "job": model.job,
        "description": model.description,
        "profile": model.profile,
        "enabled": model.enabled,
        "after": model.after,
        "vars": list(model.vars),
        "sources": [{"name": n, "type": s.type} for n, s in model.sources.items()],
        "steps": [{"name": s.name, "kind": s.kind} for s in model.steps],
        "destinations": [
            {
                "name": d.name,
                "type": d.type,
                "from": d.from_,
                "target": getattr(d, "entity", None)
                or getattr(d, "table", None)
                or getattr(d, "path", None),
                "action": getattr(d, "action", None) or getattr(d, "mode", None),
            }
            for d in model.destinations
        ],
        "checks": len(model.checks),
    }


def read_file(ctx: ServerContext, name: str, kind: str) -> dict[str, Any]:
    _, ref, path = locate(ctx, name, kind)
    text = path.read_text(encoding="utf-8")
    model, errors = _model_of(kind, text)
    out: dict[str, Any] = {
        "ref": ref,
        "kind": kind,
        "yaml": text,
        "summary": summarize(kind, model),
    }
    if errors:
        out["valid"] = False
        out["findings"] = errors
    return out


async def create_file(
    ctx: ServerContext, kind: str, name: str, text: str, profile: str | None
) -> dict[str, Any]:
    from d365tool.ui.workspace import PathError

    if not (text or "").strip():
        raise AuthoringRefused("The yaml is empty. Nothing was written.")
    ws = _workspace(ctx)
    ref = f"{_stem(name)}.yaml"
    try:
        path = ws.resolve(ref)
    except PathError as e:
        raise ValueError(f"{name}: {e}") from None
    if path.exists():
        raise ValueError(f"{ref} already exists; use update_{kind} to change it.")
    for e in _entries(ws, kind):
        if e.name.lower() == name.strip().lower():
            raise ValueError(
                f"A {kind} named '{e.name}' already exists ({e.ref}); use update_{kind}."
            )
    try:
        doc = _doc_class(kind)(text if text.endswith("\n") else text + "\n", path)
    except Exception as e:
        raise _refuse(kind, [_finding("error", "yaml", _yaml_message(e))]) from None
    if kind not in doc.doc and ("flow" if kind == "job" else "job") not in doc.doc:
        doc.doc.insert(0, kind, name.strip())
    return await _finish(ctx, kind, ws, ref, path, doc, "", profile, created=True)


async def update_file(
    ctx: ServerContext,
    kind: str,
    name: str,
    text: str | None,
    patch: dict[str, Any] | None,
    profile: str | None,
) -> dict[str, Any]:
    if (text is None or not text.strip()) == (patch is None):
        raise ValueError("Give either `yaml` (the whole new content) or `patch`, not both.")
    ws, ref, path = locate(ctx, name, kind)
    old = path.read_text(encoding="utf-8")
    doc = _doc_class(kind).open(path)
    before = doc.plain()
    if patch is not None:
        if not isinstance(patch, dict) or not patch:
            raise ValueError("`patch` must be a non-empty JSON object (null deletes a key).")
        new_plain = merge_patch(doc.plain(), patch)
    else:
        assert text is not None
        try:
            new_plain = _doc_class(kind)(text if text.endswith("\n") else text + "\n").plain()
        except Exception as e:
            raise _refuse(kind, [_finding("error", "yaml", _yaml_message(e))]) from None
    merge_into(doc.doc, new_plain, remove=[k for k in doc.doc if k not in new_plain])
    if doc.plain() == before:
        return {"ref": ref, "kind": kind, "created": False, "saved": False, "changed": False}
    return await _finish(ctx, kind, ws, ref, path, doc, old, profile, created=False)


async def _finish(
    ctx: ServerContext,
    kind: str,
    ws: Any,
    ref: str,
    path: Path,
    doc: JobDocument,
    old: str,
    profile: str | None,
    *,
    created: bool,
) -> dict[str, Any]:
    new = doc.text()
    model, errors = _model_of(kind, new)
    findings: list[dict[str, str]] = []
    checked, notes = "model", []
    if not errors:
        findings, checked, notes = await _structure_findings(ctx, kind, model, path.parent, profile)
        errors = [f for f in findings if f["level"] == "error"]
    if errors:
        raise _refuse(kind, errors)
    warnings = [f for f in findings if f["level"] == "warning"]
    out: dict[str, Any] = {
        "ref": ref,
        "kind": kind,
        "created": created,
        "checked": checked,
        "warnings": warnings,
        "notes": notes,
    }
    path_exists = path.exists()
    with history.source("mcp", f"{'create' if created else 'update'}_{kind}"):
        doc.save(path, backup=not created)
    return {
        **out,
        "saved": True,
        "changed": True,
        "backup": f"{ref}.bak" if path_exists and not created else None,
        "diff": _diff(ref, old, new),
    }


def history_of(ctx: ServerContext, name: str, kind: str, limit: int) -> dict[str, Any]:
    _, ref, path = locate(ctx, name, kind)
    fh = history.FileHistory(path)
    versions = fh.versions()
    cur = fh.current_hash()
    shown = versions[-max(1, min(limit, 200)) :][::-1]
    return {
        "ref": ref,
        "kind": kind,
        "total": len(versions),
        "versions": [
            {
                "version": v.label,
                "time": v.time,
                "size": v.size,
                "hash": v.hash[:12],
                "source": v.source,
                "tag": v.tag,
                "note": v.note,
                "current": v.hash == cur,
            }
            for v in shown
        ],
    }


def diff_of(
    ctx: ServerContext, name: str, kind: str, a: str | None, b: str | None
) -> dict[str, Any]:
    _, ref, path = locate(ctx, name, kind)
    try:
        text = history.unified(path, a, b)
    except history.HistoryError as e:
        raise ValueError(str(e)) from None
    if len(text) > MAX_DIFF_CHARS:
        text = text[:MAX_DIFF_CHARS] + "\n... (diff shortened)\n"
    return {"ref": ref, "kind": kind, "a": a or "previous", "b": b or "current", "diff": text}


def register(server: MCPServer, ctx: ServerContext) -> None:
    @server.tool()
    async def list_examples(name: str | None = None) -> dict[str, Any]:
        """The shipped example jobs and flows (small, valid, generic data). With `name`,
        returns that example's YAML. The same texts are the resources d365://examples/{name}."""

        async def go() -> dict[str, Any]:
            if name:
                ex = read_example(name)
                return {"name": ex.name, "kind": ex.kind, "title": ex.title, "yaml": ex.text}
            items = [
                {"name": n, "kind": (e := read_example(n)).kind, "title": e.title}
                for n in example_names()
            ]
            return {"total": len(items), "examples": items}

        return await audited(ctx, "list_examples", None, {"name": name}, go)

    @server.tool()
    async def get_job(name: str) -> dict[str, Any]:
        """A job file's YAML and a parsed summary (sources, steps, destinations). `name` is
        the file (as list_jobs shows it), its stem or the job's name."""

        async def go() -> dict[str, Any]:
            return read_file(ctx, name, "job")

        return await audited(ctx, "get_job", None, {"name": name}, go)

    @server.tool()
    async def get_flow(name: str) -> dict[str, Any]:
        """A flow file's YAML and a parsed summary (params, vars, task tree). `name` is the
        file (as list_flows shows it), its stem or the flow's name."""

        async def go() -> dict[str, Any]:
            return read_file(ctx, name, "flow")

        return await audited(ctx, "get_flow", None, {"name": name}, go)

    @server.tool()
    async def create_job(name: str, yaml: str, profile: str | None = None) -> dict[str, Any]:
        """Create a job file in the jobs folder from YAML text (`name` becomes the file name;
        a missing `job:` key is set to it). The content must pass the job model and
        validate_job (against the environment's metadata when it is open, else offline);
        otherwise nothing is saved and the findings come back. Returns a unified diff."""

        async def go() -> dict[str, Any]:
            return await create_file(ctx, "job", name, yaml, profile)

        return await audited(
            ctx, "create_job", profile, {"name": name, "yaml": yaml, "profile": profile}, go
        )

    @server.tool()
    async def update_job(
        name: str,
        yaml: str | None = None,
        patch: dict[str, Any] | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Change a job file. Give `yaml` (the whole new content) or `patch` (a JSON merge
        patch: objects merge, null deletes a key, lists are replaced whole). Comments and
        layout of the existing file are kept; the old version is saved as <file>.bak. The
        result is validated like create_job before saving; returns a unified diff."""

        async def go() -> dict[str, Any]:
            return await update_file(ctx, "job", name, yaml, patch, profile)

        args = {"name": name, "yaml": yaml, "patch": patch, "profile": profile}
        return await audited(ctx, "update_job", profile, args, go)

    @server.tool()
    async def create_flow(name: str, yaml: str, profile: str | None = None) -> dict[str, Any]:
        """Create a flow file in the jobs folder from YAML text (`name` becomes the file
        name; a missing `flow:` key is set to it). Checked with the flow model and
        validate_flow before saving; returns a unified diff."""

        async def go() -> dict[str, Any]:
            return await create_file(ctx, "flow", name, yaml, profile)

        return await audited(
            ctx, "create_flow", profile, {"name": name, "yaml": yaml, "profile": profile}, go
        )

    @server.tool()
    async def update_flow(
        name: str,
        yaml: str | None = None,
        patch: dict[str, Any] | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Change a flow file with `yaml` (the whole new content) or `patch` (JSON merge
        patch). Comments are kept, the old version is saved as <file>.bak, and the result is
        validated before saving; returns a unified diff."""

        async def go() -> dict[str, Any]:
            return await update_file(ctx, "flow", name, yaml, patch, profile)

        args = {"name": name, "yaml": yaml, "patch": patch, "profile": profile}
        return await audited(ctx, "update_flow", profile, args, go)

    @server.tool()
    async def file_history(name: str, kind: str = "job", limit: int = 20) -> dict[str, Any]:
        """The saved versions of a job or flow file, newest first: version, time, where the
        change came from (designer, code, mcp, import, restore...), tag and note. `kind` is
        job or flow. Reads only."""

        async def go() -> dict[str, Any]:
            return history_of(ctx, name, _kind(kind), limit)

        return await audited(
            ctx, "file_history", None, {"name": name, "kind": kind, "limit": limit}, go
        )

    @server.tool()
    async def file_diff(
        name: str, a: str | None = None, b: str | None = None, kind: str = "job"
    ) -> dict[str, Any]:
        """Unified diff between two versions of a job or flow file. `a` and `b` are version
        numbers (v3), tags, `previous` or `current` (the file now); by default the previous
        version against the current file. Reads only."""

        async def go() -> dict[str, Any]:
            return diff_of(ctx, name, _kind(kind), a, b)

        return await audited(
            ctx, "file_diff", None, {"name": name, "a": a, "b": b, "kind": kind}, go
        )


def _kind(kind: str) -> str:
    k = (kind or "job").strip().lower()
    if k not in ("job", "flow"):
        raise ValueError("kind is job or flow")
    return k
