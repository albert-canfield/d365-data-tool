"""C# / VB.NET scripts: find .NET, locate (or build) the script host, and talk to it.

The host (`hosts/csharp`, built into `d365tool/hosts/csharp_host`) compiles SSIS Script
Component / Script Task code in memory with Roslyn against an SSIS compatibility layer and
runs it over rows streamed as JSON lines, like the Python script worker. It is
framework-dependent: any installed .NET runtime 8 or later runs it.

`--version` names the host's protocol. Protocol 2 answers `{"sync": n}` once the output of
the rows before it is written and continues from a `row_offset`, so a paused or stopped C# /
VB.NET step resumes where it was; with an older host such a step starts over.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from d365tool.jobs.transforms import ScriptStep
from d365tool.oscompat import is_windows, no_window_flags, user_path

MIN_MAJOR = 8
DOWNLOAD_URL = "https://dotnet.microsoft.com/download/dotnet"
HOST_DLL = "D365ScriptHost.dll"
PKG_HOST = Path(__file__).resolve().parent.parent / "hosts" / "csharp_host"
SOURCE = Path(__file__).resolve().parents[3] / "hosts" / "csharp"
LANG_EXT = {"csharp": ".cs", "vb": ".vb"}


class DotnetMissing(Exception):
    """No usable .NET runtime (or script host); the message says what to install."""


@dataclass
class Dotnet:
    path: Path
    runtimes: list[tuple[int, ...]] = field(default_factory=list)
    sdks: list[tuple[int, ...]] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return any(v[0] >= MIN_MAJOR for v in self.runtimes)

    @property
    def can_build(self) -> bool:
        return any(v[0] >= MIN_MAJOR for v in self.sdks)


_cache: dict[str, Any] = {}
_lock = threading.Lock()


def _candidates() -> list[Path]:
    out: list[Path] = []
    env = os.environ.get("D365TOOL_DOTNET")
    if env:
        out.append(Path(env).expanduser())
    root = os.environ.get("DOTNET_ROOT")
    exe = "dotnet.exe" if is_windows() else "dotnet"
    if root:
        out.append(Path(root) / exe)
    found = shutil.which("dotnet")
    if found:
        out.append(Path(found))
    out.append(Path.home() / ".dotnet" / exe)
    if is_windows():
        for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            base = os.environ.get(var)
            if base:
                out.append(Path(base) / "dotnet" / exe)
    else:
        out += [
            Path("/usr/local/share/dotnet/dotnet"),
            Path("/opt/homebrew/opt/dotnet/libexec/dotnet"),
            Path("/usr/share/dotnet/dotnet"),
            Path("/usr/lib/dotnet/dotnet"),
            Path("/snap/bin/dotnet"),
        ]
    return out


def _versions(dotnet: Path, what: str) -> list[tuple[int, ...]]:
    try:
        cp = subprocess.run(
            [str(dotnet), what],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=no_window_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in cp.stdout.splitlines():
        if what == "--list-runtimes" and not line.startswith("Microsoft.NETCore.App "):
            continue
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", line)
        if m:
            out.append(tuple(int(x) for x in m.groups()))
    return out


def find_dotnet(refresh: bool = False) -> Dotnet | None:
    """The first `dotnet` found with a .NET 8+ runtime (else the first found at all)."""
    with _lock:
        if not refresh and "dotnet" in _cache:
            return _cache["dotnet"]
        first: Dotnet | None = None
        seen: set[str] = set()
        for p in _candidates():
            key = str(p).lower() if is_windows() else str(p)
            if key in seen or not p.is_file():
                continue
            seen.add(key)
            d = Dotnet(p, _versions(p, "--list-runtimes"), _versions(p, "--list-sdks"))
            if d.usable:
                first = d
                break
            first = first or d
        _cache["dotnet"] = first
        return first


def missing_message(found: Dotnet | None = None) -> str:
    have = ""
    if found is not None and found.runtimes:
        have = " (found " + ", ".join(".".join(map(str, v)) for v in found.runtimes) + ")"
    arch = "Arm64" if _arm() else "x64"
    system = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, "Linux")
    return (
        f"C# and VB.NET scripts need the .NET runtime {MIN_MAJOR} or later{have}. "
        f"Install it from {DOWNLOAD_URL}: open the latest version and, under '.NET Runtime', "
        f"download the {system} {arch} installer (the SDK works too; ASP.NET Core and Desktop "
        "runtimes are not needed). Then run the script again."
    )


def _arm() -> bool:
    import platform

    return platform.machine().lower() in ("arm64", "aarch64")


def require_dotnet() -> Dotnet:
    d = find_dotnet()
    if d is None or not d.usable:
        d = find_dotnet(refresh=True)
    if d is None or not d.usable:
        raise DotnetMissing(missing_message(d))
    return d


def _stale(dll: Path) -> bool:
    """A checkout whose host source is newer than the built host."""
    if not SOURCE.is_dir() or not dll.is_file():
        return False
    built = dll.stat().st_mtime
    files = [SOURCE / "D365ScriptHost.csproj", *SOURCE.glob("src/*.cs")]
    return any(f.stat().st_mtime > built for f in files if f.is_file())


def _cache_host() -> Path:
    from d365tool.config import home_dir

    return home_dir() / "csharp_host"


def host_dll(build: bool = True) -> Path:
    """The built host; in a source checkout with the .NET SDK it is built (or rebuilt)."""
    with _lock:
        for d in (PKG_HOST, _cache_host()):
            dll = d / HOST_DLL
            if dll.is_file() and not (build and _stale(dll) and _sdk_ok()):
                return dll
    if not build or not SOURCE.is_dir():
        raise DotnetMissing(
            "The C# script host is not installed with this copy of the tool "
            f"({PKG_HOST} is missing); run packaging/build_csharp_host.sh in a source checkout."
        )
    dotnet = require_dotnet()
    if not dotnet.can_build:
        raise DotnetMissing(
            "The C# script host has not been built yet, and building it needs the .NET SDK "
            f"{MIN_MAJOR} or later ({DOWNLOAD_URL}). Or run packaging/build_csharp_host.sh."
        )
    with _lock:
        out = PKG_HOST if os.access(PKG_HOST.parent.parent, os.W_OK) else _cache_host()
        build_host(dotnet.path, out)
        return out / HOST_DLL


def _sdk_ok() -> bool:
    d = find_dotnet()
    return d is not None and d.can_build


def build_host(dotnet: Path, out: Path) -> None:
    project = SOURCE / "D365ScriptHost.csproj"
    cp = subprocess.run(
        [
            str(dotnet),
            "publish",
            str(project),
            "-c",
            "Release",
            "-o",
            str(out),
            "-p:UseAppHost=false",
            "-nologo",
            "-v",
            "quiet",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        creationflags=no_window_flags(),
    )
    if cp.returncode != 0:
        tail = "\n".join((cp.stdout + cp.stderr).strip().splitlines()[-15:])
        raise DotnetMissing(f"building the C# script host failed:\n{tail}")
    (out / HOST_DLL).touch()


def host_command() -> list[str]:
    dotnet = require_dotnet()
    dll = host_dll()
    return [str(dotnet.path), str(dll)]


def host_protocol(cmd: list[str]) -> int:
    """The protocol version of the host `cmd` runs (`--version`; 1 for hosts that don't
    say). Version 2 answers `{"sync": n}` and continues from a `row_offset`."""
    dll = Path(cmd[-1])
    try:
        key = f"protocol:{dll}:{dll.stat().st_mtime_ns}"
    except OSError:
        return 1
    with _lock:
        if key in _cache:
            return int(_cache[key])
    try:
        cp = subprocess.run(
            [*cmd, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=host_env(),
            creationflags=no_window_flags(),
        )
        m = re.search(r"\bprotocol (\d+)", cp.stdout)
        version = int(m.group(1)) if m else 1
    except (OSError, subprocess.SubprocessError):
        version = 1
    with _lock:
        _cache[key] = version
    return version


def host_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    env.setdefault("DOTNET_NOLOGO", "1")
    env["DOTNET_ROLL_FORWARD"] = "Major"
    return env


# Requests


def file_name(spec: Any, language: str) -> str:
    if getattr(spec, "file", None):
        return Path(str(spec.file).replace("\\", "/")).name
    return "main" + LANG_EXT.get(language, ".cs")


def _infer(con: sqlite3.Connection, table: str, col: str) -> str:
    qc = '"' + col.replace('"', '""') + '"'
    qt = '"' + table.replace('"', '""') + '"'
    rows = con.execute(
        f"SELECT typeof(v), min(v), max(v) FROM (SELECT {qc} AS v FROM {qt} LIMIT 2000) "
        "WHERE v IS NOT NULL GROUP BY typeof(v)"
    ).fetchall()
    kinds = {r[0]: r for r in rows}
    if not kinds:
        return "string"
    if set(kinds) == {"integer"}:
        _, lo, hi = kinds["integer"]
        return "int" if -(2**31) <= lo and hi < 2**31 else "long"
    if set(kinds) <= {"integer", "real"}:
        return "double"
    if set(kinds) == {"blob"}:
        return "bytes"
    return "string"


def column_types(
    con: sqlite3.Connection | None, table: str | None, cols: list[str], declared: dict[str, str]
) -> list[dict[str, str]]:
    low = {k.lower(): v for k, v in declared.items()}
    out = []
    for c in cols:
        t = low.get(c.lower())
        if t is None:
            t = _infer(con, table, c) if con is not None and table is not None else "string"
        out.append({"name": c, "type": t})
    return out


def resolve_path_map(path_map: dict[str, str], base_dir: Path) -> list[list[str]]:
    out = []
    for src, dst in path_map.items():
        target = user_path(dst, base_dir)
        out.append([src, str(target.resolve()) if not target.is_absolute() else str(target)])
    return out


def make_mapped_dirs(path_map: list[list[str]]) -> None:
    """Create the local folders that stand for mapped Windows folders (they exist on the
    machine the package came from)."""
    for _, dst in path_map:
        try:
            Path(dst).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def resolve_connections(conns: dict[str, str], base_dir: Path) -> dict[str, str]:
    out = {}
    for name, value in conns.items():
        v = str(value)
        if v and "=" not in v and not re.match(r"^[A-Za-z]:[\\/]|^\\\\", v):
            v = str(user_path(v, base_dir))
        out[name] = v
    return out


def plain_vars(vars: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in vars.items():
        if v is None or isinstance(v, bool | int | float | str):
            out[k] = v
        else:
            out[k] = str(v)
    return out


def component_header(
    spec: ScriptStep,
    code: str,
    *,
    con: sqlite3.Connection | None,
    input_table: str | None,
    input_cols: list[str] | None,
    out_cols: list[str],
    vars: dict[str, Any],
    base_dir: Path,
    op: str = "run",
) -> dict[str, Any]:
    """The host request for a Script Component step."""
    ins = (
        column_types(con, input_table, input_cols, spec.column_types)
        if input_cols is not None
        else None
    )
    in_types = {c["name"].lower(): c["type"] for c in ins or []}
    declared = {k.lower(): v for k, v in spec.column_types.items()}

    def typed(cols: list[str]) -> list[dict[str, str]]:
        return [
            {"name": c, "type": declared.get(c.lower()) or in_types.get(c.lower()) or "string"}
            for c in cols
        ]

    outputs: list[dict[str, Any]] = []
    if spec.output != "none":
        outputs.append(
            {
                "name": spec.output_name,
                "columns": typed(out_cols),
                "synchronous": spec.output == "sync" and ins is not None,
            }
        )
    for name, cols in spec.extra_outputs.items():
        outputs.append({"name": name, "columns": typed(cols), "synchronous": False})
    return {
        "op": op,
        "kind": "component",
        "language": spec.language,
        "files": [{"name": file_name(spec, spec.language), "code": code}],
        "input": {"name": spec.input_name, "columns": ins} if ins is not None else None,
        "outputs": outputs,
        "vars": plain_vars(vars),
        "var_types": dict(spec.var_types),
        "path_map": resolve_path_map(spec.path_map, base_dir),
        "connections": resolve_connections(spec.connections, base_dir),
        "on_error": spec.on_error,
    }


def task_header(
    language: str,
    code: str,
    *,
    vars: dict[str, Any],
    base_dir: Path,
    name: str | None = None,
    path_map: dict[str, str] | None = None,
    connections: dict[str, str] | None = None,
    var_types: dict[str, str] | None = None,
    op: str = "run",
) -> dict[str, Any]:
    """The host request for a Script Task."""
    return {
        "op": op,
        "kind": "task",
        "language": language,
        "files": [{"name": name or "ScriptMain" + LANG_EXT.get(language, ".cs"), "code": code}],
        "vars": plain_vars(vars),
        "var_types": dict(var_types or {}),
        "path_map": resolve_path_map(path_map or {}, base_dir),
        "connections": resolve_connections(connections or {}, base_dir),
    }


@dataclass
class Diagnostic:
    file: str | None
    line: int
    column: int
    end_line: int
    end_column: int
    id: str
    severity: str
    message: str

    def __str__(self) -> str:
        where = f"{self.file} line {self.line}, column {self.column}: " if self.file else ""
        return f"{where}{self.id} {self.message}"


@dataclass
class CompileResult:
    ok: bool
    diagnostics: list[Diagnostic] = field(default_factory=list)

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]


def _diags(raw: list[dict[str, Any]] | None) -> list[Diagnostic]:
    return [
        Diagnostic(
            d.get("file"),
            int(d.get("line") or 0),
            int(d.get("column") or 0),
            int(d.get("end_line") or 0),
            int(d.get("end_column") or 0),
            str(d.get("id") or ""),
            str(d.get("severity") or "error"),
            str(d.get("message") or ""),
        )
        for d in raw or []
    ]


def compile_request(header: dict[str, Any], timeout: float = 120.0) -> CompileResult:
    """Compile only (no rows, nothing runs): the host's diagnostics."""
    header = {**header, "op": "compile"}
    cmd = host_command()
    try:
        cp = subprocess.run(
            cmd,
            input=(json.dumps(header, default=str) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            env=host_env(),
            creationflags=no_window_flags(),
        )
    except subprocess.TimeoutExpired:
        return CompileResult(False, [_host_diag(f"compiling took more than {timeout:g} s")])
    for raw in cp.stdout.decode("utf-8", errors="replace").splitlines():
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        if "diagnostics" in msg and "ok" in msg:
            return CompileResult(bool(msg["ok"]), _diags(msg["diagnostics"]))
        if "error" in msg:
            err = msg["error"]
            return CompileResult(
                False, _diags(err.get("diagnostics")) or [_host_diag(err.get("message", ""))]
            )
    tail = cp.stderr.decode("utf-8", errors="replace").strip()[-500:]
    return CompileResult(False, [_host_diag(f"the script host gave no answer. {tail}")])


def _host_diag(message: str) -> Diagnostic:
    return Diagnostic(None, 0, 0, 0, 0, "HOST", "error", message)


def compile_step(
    spec: ScriptStep,
    code: str,
    *,
    input_cols: list[str] | None,
    out_cols: list[str],
    vars: dict[str, Any],
    base_dir: Path,
    con: sqlite3.Connection | None = None,
    input_table: str | None = None,
) -> CompileResult:
    header = component_header(
        spec,
        code,
        con=con,
        input_table=input_table,
        input_cols=input_cols,
        out_cols=out_cols,
        vars=vars,
        base_dir=base_dir,
    )
    return compile_request(header)


WINDOWS_ONLY = {
    "Microsoft.Win32": "the Windows registry (Microsoft.Win32)",
    "System.Runtime.InteropServices.ComTypes": "COM interop",
    "System.Windows.Forms.Form": "Windows Forms windows",
    "System.Drawing": "System.Drawing (Windows graphics)",
    "System.Data.OleDb": "OLE DB (System.Data.OleDb)",
    "System.Data.SqlClient": "System.Data.SqlClient (use a SQL step or a data connection)",
    "Microsoft.Data.SqlClient": "Microsoft.Data.SqlClient (a separate package)",
    "System.DirectoryServices": "Active Directory (System.DirectoryServices)",
    "System.Management": "WMI (System.Management)",
    "Microsoft.Office.Interop": "Office automation (COM)",
    "System.Web": "System.Web (.NET Framework only)",
    "System.ServiceModel": "WCF (System.ServiceModel)",
    "Microsoft.SharePoint": "SharePoint server APIs",
    "Microsoft.Xrm": "the Dynamics SDK assemblies (Microsoft.Xrm.*)",
    "Microsoft.Crm": "the Dynamics SDK assemblies (Microsoft.Crm.*)",
    "Newtonsoft.Json": "Newtonsoft.Json (a third-party DLL)",
}
_PATTERNS = {
    "Registry.": "the Windows registry",
    "Marshal.GetActiveObject": "COM interop",
    "[DllImport": "native Windows DLL calls (DllImport)",
    "<DllImport": "native Windows DLL calls (DllImport)",
    "CreateObject(": "COM objects (CreateObject)",
}


def unsupported_apis(code: str) -> list[str]:
    """Windows-only or third-party APIs the script uses (these need a rewrite)."""
    found: list[str] = []
    for ns, label in WINDOWS_ONLY.items():
        if re.search(r"(?<![\w.])" + re.escape(ns) + r"(?![\w])", code) and label not in found:
            found.append(label)
    for pat, label in _PATTERNS.items():
        if pat in code and label not in found:
            found.append(label)
    return found


def step_columns(job: Any, step: Any, base_dir: Path) -> tuple[list[str] | None, list[str]]:
    """(input columns, output columns) of a script step, found offline (no data read).
    Input columns are None when they can't be known without running the job."""
    from d365tool.jobs.transforms import table_ref
    from d365tool.jobs.validate import check_structure

    spec = step.script
    ins: list[str] | None = None
    if spec.inputs:
        _, st = check_structure(job, base_dir=base_dir)
        ins = st.columns.get(table_ref(spec.inputs[0]).lower())
        if ins is None:
            ins = [c for c in spec.column_types if c not in spec.columns] or None
    outs = list(spec.columns) or list(ins or [])
    return ins, outs


def compile_job_step(job: Any, step: Any, base_dir: Path, code: str | None = None) -> CompileResult:
    """Compile a job's C# / VB.NET script step with its real input columns (offline)."""
    from d365tool.jobs.script import script_source

    spec = step.script
    if code is None:
        code, _ = script_source(spec, base_dir)
    ins, outs = step_columns(job, step, base_dir)
    if spec.inputs and ins is None:
        res = CompileResult(False)
        res.diagnostics.append(
            _host_diag(
                f"the columns of '{spec.inputs[0]}' are not known before a run; list them in "
                "column_types to compile now"
            )
        )
        return res
    return compile_step(
        spec, code, input_cols=ins, out_cols=outs or ["_"], vars=dict(job.vars), base_dir=base_dir
    )
