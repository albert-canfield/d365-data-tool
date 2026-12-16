"""Control flows: YAML files with a top-level `flow:` key that run jobs and other tasks in
order, in loops, branches and parallel groups.

    flow: nightly-contacts
    profile: uat
    params:
      inbox: {type: str, default: in/}
    vars:
      loaded: {type: int, default: 0}
    tasks:
      - name: each_file
        type: foreach
        over: {files: "{inbox}*.csv", connection: contoso_sftp}
        as: file
        tasks:
          - name: import
            type: job
            job: contacts.yaml
            vars: {path: "{file}"}
      - name: report
        type: mail
        connection: contoso_smtp
        to: ops@contoso.com
        subject: "Contacts loaded: {loaded}"
        after: [{task: each_file, on: completion}]

Precedence: a task without `after:` runs once the task before it (in its list) succeeded;
`after: []` starts it with its container. Each constraint names a sibling and an outcome
(success, failure, completion) and may add a `when:` expression; `after_mode: any` needs
only one of them. Expressions are the job expression language with `@name` for
params and vars; text fields take `{name}` placeholders.

Params are inputs (per environment from `environments/<env>.yaml` next to the flows, or
`--var`); vars change while the flow runs (`set` tasks, loop variables, task results).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from d365tool.jobs.models import Origin, Todo, yaml11_bool

TASK_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
VAR_NAME_RE = re.compile(r"^[A-Za-z_]\w{0,99}$")
VAR_TYPES = ("str", "int", "float", "bool", "date", "datetime", "list", "any")
OUTCOMES = ("success", "failure", "completion")
CONTAINER_TYPES = ("sequence", "foreach", "for", "if", "parallel")
HANDLERS = ("on_error", "on_success", "on_finish")
# Variables every flow has; handlers see error_task / error_message of the failure.
SYSTEM_VARS = ("flow_name", "run_id", "env", "dry_run", "error_task", "error_message")
JOB_METRICS = ("status", "run_id", "rows_read", "rows_written", "rows_failed")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class VarSpec(_Model):
    type: Literal["str", "int", "float", "bool", "date", "datetime", "list", "any"] = Field(
        "any", description="Value type; values from the command line are converted to it."
    )
    default: Any = Field(None, description="Starting value.")
    description: str | None = None
    required: bool = Field(False, description="Params only: the run fails without a value.")


def _var_spec(v: Any) -> Any:
    """`name: value` is short for `name: {default: value}`."""
    if isinstance(v, dict) and set(v) <= {"type", "default", "description", "required"}:
        return v
    return {"default": v, "type": _type_of(v)}


def _type_of(v: Any) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, datetime):
        return "datetime"
    if isinstance(v, date):
        return "date"
    if isinstance(v, list):
        return "list"
    return "str" if isinstance(v, str) else "any"


def coerce(value: Any, typ: str) -> Any:
    """`value` converted to a declared var type (raises ValueError)."""
    if value is None or typ == "any":
        return value
    if typ == "str":
        return value if isinstance(value, str) else str(value)
    if typ == "bool":
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"not a true/false value: {value!r}")
    if typ == "int":
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return int(str(value).strip())
    if typ == "float":
        return float(value)
    if typ == "date":
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return date.fromisoformat(str(value).strip()[:10]).isoformat()
    if typ == "datetime":
        if isinstance(value, datetime):
            return value.isoformat(timespec="seconds")
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day).isoformat(timespec="seconds")
        return datetime.fromisoformat(str(value).strip()).isoformat(timespec="seconds")
    if typ == "list":
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            return [x.strip() for x in value.split(",") if x.strip()]
        return [value]
    return value


class Constraint(_Model):
    """Run after a sibling task ended a certain way (SSIS precedence constraint)."""

    task: str = Field(description="Name of a task in the same list.")
    on: Literal["success", "failure", "completion"] = Field(
        "success", description="success, failure or completion (either)."
    )
    when: str | None = Field(
        None, description="Expression that must also be true, e.g. @loaded > 0."
    )

    @model_validator(mode="before")
    @classmethod
    def _short(cls, v: Any) -> Any:
        if isinstance(v, str):
            name, _, on = v.partition(":")
            return {"task": name.strip(), "on": on.strip() or "success"}
        return v


class Retry(_Model):
    attempts: int = Field(1, ge=1, le=100, description="Tries in total (1: no retry).")
    delay: float = Field(0.0, ge=0, description="Seconds before the first retry.")
    backoff: float = Field(1.0, ge=1, description="Multiply the delay by this after each try.")


class TaskBase(_Model):
    name: str = Field(description="Unique among its siblings; letters, digits, _ . -")
    description: str | None = None
    enabled: bool = Field(True, description="A disabled task is skipped and counts as success.")
    after: list[Constraint] | None = Field(
        None,
        description="Precedence: tasks this one waits for. Empty list: start with the "
        "container; missing: after the previous task succeeded.",
    )
    after_mode: Literal["all", "any"] = Field(
        "all", description="all: every constraint must hold (AND); any: one is enough (OR)."
    )
    retry: Retry | None = None
    timeout: float | None = Field(None, gt=0, description="Seconds before an attempt is stopped.")
    continue_on_error: bool = Field(
        False, description="A failure does not fail the container; later tasks still run."
    )
    on_error: list[Task] = Field(default_factory=list, description="Tasks run when this fails.")
    on_success: list[Task] = Field(
        default_factory=list, description="Tasks run when this succeeds."
    )
    on_finish: list[Task] = Field(default_factory=list, description="Tasks run either way.")
    todo: list[Todo] = Field(default_factory=list)

    _bools = field_validator("enabled", "continue_on_error", mode="before")(yaml11_bool)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not TASK_NAME_RE.match(v):
            raise ValueError(f"task name '{v}': use letters, digits, '_', '.' or '-'")
        if v in HANDLERS:
            raise ValueError(f"'{v}' is reserved for event handlers; pick another task name")
        return v

    @field_validator("after", mode="before")
    @classmethod
    def _after(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [v]
        return v

    def children(self) -> list[tuple[str, list[Task]]]:
        """(branch, tasks) lists this task contains; branch is '' or 'then' / 'else'."""
        return []

    @property
    def is_container(self) -> bool:
        return False


class JobTask(TaskBase):
    """Run a job file."""

    type: Literal["job"]
    job: str = Field(description="Job file, relative to the flow file.")
    vars: dict[str, Any] = Field(
        default_factory=dict, description="Job var values; text takes {name} placeholders."
    )
    profile: str | None = Field(None, description="Environment profile; default: the flow's.")
    dry_run: bool | None = Field(None, description="Always plan only (never write).")
    set: dict[str, Literal["status", "run_id", "rows_read", "rows_written", "rows_failed"]] = Field(
        default_factory=dict, description="Flow vars to fill from the job's result."
    )


class _Container(TaskBase):
    tasks: list[Task] = Field(default_factory=list)

    def children(self) -> list[tuple[str, list[Task]]]:
        return [("", self.tasks)]

    @property
    def is_container(self) -> bool:
        return True


class SequenceTask(_Container):
    """A group of tasks (SSIS Sequence container)."""

    type: Literal["sequence"]


class Over(_Model):
    """What a foreach loop walks: exactly one of files, items, range, query or source."""

    files: str | None = Field(None, description="Glob of files (local or a remote location).")
    connection: str | None = Field(
        None, description="Data connection: a file store for files, a database for query."
    )
    items: list[Any] | None = Field(None, description="A fixed list of values.")
    range: list[int] | None = Field(
        None, description="[from, to] or [from, to, step]; `to` is included."
    )
    query: str | None = Field(None, description="SELECT whose rows are walked.")
    params: list[Any] = Field(default_factory=list, description="Values for query placeholders.")
    source: dict[str, Any] | None = Field(
        None, description="A file source definition (type csv/xlsx/json/...) whose rows are walked."
    )

    @model_validator(mode="after")
    def _one(self) -> Over:
        kinds = ("files", "items", "range", "query", "source")
        got = [k for k in kinds if getattr(self, k) is not None]
        if len(got) != 1:
            raise ValueError("over: give exactly one of files, items, range, query or source")
        if self.range is not None and len(self.range) not in (2, 3):
            raise ValueError("over.range: [from, to] or [from, to, step]")
        if self.range is not None and len(self.range) == 3 and self.range[2] == 0:
            raise ValueError("over.range: step can't be 0")
        if self.query is not None and not self.connection:
            raise ValueError("over.query needs a database connection")
        return self

    @property
    def kind(self) -> str:
        for k in ("files", "items", "range", "query", "source"):
            if getattr(self, k) is not None:
                return k
        return "items"


class ForeachTask(_Container):
    """Run the tasks once per file, row, list item or number (SSIS Foreach Loop)."""

    type: Literal["foreach"]
    over: Over
    as_: str = Field(
        "item",
        alias="as",
        description="Variable holding the current value (a row is an object: {row.col}).",
    )
    columns: dict[str, str] = Field(
        default_factory=dict, description="Rows: copy column -> flow var each iteration."
    )
    max_iterations: int = Field(100000, ge=1, description="Fail beyond this many iterations.")

    @field_validator("as_")
    @classmethod
    def _as(cls, v: str) -> str:
        if not VAR_NAME_RE.match(v):
            raise ValueError(f"as: '{v}' is not a variable name")
        return v


class ForTask(_Container):
    """init; while condition: tasks; increment (SSIS For Loop)."""

    type: Literal["for"]
    init: dict[str, Any] = Field(
        default_factory=dict, description="Var -> expression, evaluated once before the loop."
    )
    condition: str = Field(description="Expression checked before each iteration.")
    increment: dict[str, Any] = Field(
        default_factory=dict, description="Var -> expression, evaluated after each iteration."
    )
    max_iterations: int = Field(100000, ge=1, description="Fail beyond this many iterations.")


class IfTask(TaskBase):
    """Run `then` when the condition holds, else `else`."""

    type: Literal["if"]
    condition: str = Field(description="Expression, e.g. @row_count > 0.")
    then: list[Task] = Field(default_factory=list)
    else_: list[Task] = Field(default_factory=list, alias="else")

    def children(self) -> list[tuple[str, list[Task]]]:
        return [("then", self.then), ("else", self.else_)]

    @property
    def is_container(self) -> bool:
        return True


class ParallelTask(_Container):
    """Run the tasks at the same time; fails if any of them failed."""

    type: Literal["parallel"]
    max_concurrency: int | None = Field(None, ge=1, description="At most this many at once.")


class FileTask(TaskBase):
    """Copy, move, rename, delete files, make folders, zip or unzip (SSIS File System task)."""

    type: Literal["file"]
    action: Literal["copy", "move", "rename", "delete", "mkdir", "zip", "unzip"]
    path: str = Field(description="File, glob, folder or URL to act on; {name} placeholders.")
    to: str | None = Field(None, description="Target file, or folder ending in '/'.")
    connection: str | None = Field(None, description="File-store data connection for `path`.")
    to_connection: str | None = Field(
        None, description="File-store data connection for `to` (default: `connection`)."
    )
    if_exists: Literal["error", "overwrite", "skip"] = Field(
        "error", description="A target exists: fail, replace it, or skip the file."
    )
    if_missing: Literal["error", "ignore"] | None = Field(
        None, description="Nothing matches: fail or carry on (default: ignore for delete)."
    )
    result_var: str | None = Field(None, description="Var for the list of files acted on.")


class MailTask(TaskBase):
    """Send an email through an SMTP data connection (SSIS Send Mail task)."""

    type: Literal["mail"]
    connection: str = Field(description="SMTP data connection.")
    to: list[str] | str
    cc: list[str] | str | None = None
    bcc: list[str] | str | None = None
    subject: str = Field(description="{name} placeholders take flow vars.")
    body: str = Field("", description="{name} placeholders take flow vars.")
    html: bool = False
    attach: list[str] = Field(default_factory=list, description="Files to attach (paths or URLs).")
    attach_connection: str | None = Field(
        None, description="File-store data connection the attachments are on."
    )


class ProcessTask(TaskBase):
    """Run a program (SSIS Execute Process task). No shell: arguments are passed as given."""

    type: Literal["process"]
    command: str = Field(description="Program to run (a path or a name on PATH).")
    args: list[str] = Field(default_factory=list, description="Arguments; {name} placeholders.")
    cwd: str | None = Field(None, description="Working folder (default: the flow's folder).")
    env: dict[str, str] = Field(default_factory=dict, description="Extra environment variables.")
    success_codes: list[int] = Field(default_factory=lambda: [0])
    stdout_var: str | None = Field(None, description="Var for the program's output (trimmed).")
    exit_code_var: str | None = None


class SqlTask(TaskBase):
    """Run SQL on a SQL Server, PostgreSQL, MySQL or Oracle data connection."""

    type: Literal["sql"]
    connection: str = Field(description="Database data connection.")
    query: str = Field(description="SQL; placeholders take `params` in order.")
    params: list[Any] = Field(default_factory=list, description="Values; {name} placeholders.")
    result: Literal["none", "scalar", "row", "rows", "row_count"] = Field(
        "none", description="What to keep in result_var."
    )
    result_var: str | None = None


class HttpTask(TaskBase):
    """Call a web API."""

    type: Literal["http"]
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"] = "GET"
    url: str = Field(description="Full URL, or a path relative to the connection's base URL.")
    connection: str | None = Field(None, description="HTTP data connection (base URL, auth).")
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = Field(None, description="Request body; {name} placeholders.")
    json_body: Any = Field(None, alias="json", description="JSON request body (YAML).")
    success_codes: list[int] = Field(
        default_factory=list, description="Accepted statuses (default: any 2xx)."
    )
    result_var: str | None = Field(None, description="Var for the response (JSON or text).")
    status_var: str | None = None


class SetTask(TaskBase):
    """Set a variable from an expression or a value."""

    type: Literal["set"]
    var: str
    expression: str | None = Field(None, description="Expression, e.g. @loaded + 1.")
    value: Any = Field(None, description="A value instead; text takes {name} placeholders.")

    @model_validator(mode="after")
    def _one(self) -> SetTask:
        if (self.expression is None) == (self.value is None):
            raise ValueError("set: give exactly one of expression or value")
        return self


class WaitTask(TaskBase):
    """Wait a number of seconds, or until a file exists."""

    type: Literal["wait"]
    seconds: float | None = Field(None, ge=0)
    until_file: str | None = Field(None, description="File or glob to wait for.")
    connection: str | None = Field(None, description="File-store data connection.")
    poll: float = Field(5.0, gt=0, description="Seconds between checks.")

    @model_validator(mode="after")
    def _one(self) -> WaitTask:
        if (self.seconds is None) == (self.until_file is None):
            raise ValueError("wait: give exactly one of seconds or until_file")
        return self


class ScriptTask(TaskBase):
    """Code in a separate process. Python: `def process(rows, ctx)` gets one row holding the
    flow's vars and returns a dict of vars to change. C# / VB.NET: SSIS Script Task code
    (ScriptMain.Main with Dts.Variables, Dts.TaskResult, Dts.Events), run by the .NET host."""

    type: Literal["script"]
    language: Literal["python", "csharp", "vb"] = Field(
        "python", description="python, csharp (C#) or vb (VB.NET)."
    )
    code: str | None = None
    file: str | None = Field(None, description="A .py / .cs / .vb file, relative to the flow file.")
    path_map: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: Windows folder -> local folder for hard-coded paths.",
    )
    connections: dict[str, str] = Field(
        default_factory=dict,
        description="C# / VB.NET: connection name -> file path or connection string.",
    )
    var_types: dict[str, str] = Field(
        default_factory=dict, description="C# / VB.NET: var -> type (default: from its value)."
    )

    @model_validator(mode="after")
    def _one(self) -> ScriptTask:
        if bool(self.code and self.code.strip()) == bool(self.file):
            raise ValueError("script: give exactly one of code or file")
        return self


class FailTask(TaskBase):
    """Fail here with a message."""

    type: Literal["fail"]
    message: str = Field("failed by the flow", description="{name} placeholders.")


class SucceedTask(TaskBase):
    """End the whole flow here, successfully."""

    type: Literal["succeed"]
    message: str | None = None


Task = Annotated[
    JobTask
    | SequenceTask
    | ForeachTask
    | ForTask
    | IfTask
    | ParallelTask
    | FileTask
    | MailTask
    | ProcessTask
    | SqlTask
    | HttpTask
    | SetTask
    | WaitTask
    | ScriptTask
    | FailTask
    | SucceedTask,
    Field(discriminator="type"),
]

TASK_MODELS: dict[str, type[TaskBase]] = {
    "job": JobTask,
    "sequence": SequenceTask,
    "foreach": ForeachTask,
    "for": ForTask,
    "if": IfTask,
    "parallel": ParallelTask,
    "file": FileTask,
    "mail": MailTask,
    "process": ProcessTask,
    "sql": SqlTask,
    "http": HttpTask,
    "set": SetTask,
    "wait": WaitTask,
    "script": ScriptTask,
    "fail": FailTask,
    "succeed": SucceedTask,
}

TASK_LABELS = {
    "job": "Run job",
    "sequence": "Sequence",
    "foreach": "For each",
    "for": "For loop",
    "if": "If / else",
    "parallel": "Parallel",
    "file": "File system",
    "mail": "Send mail",
    "process": "Run program",
    "sql": "Execute SQL",
    "http": "Web request",
    "set": "Set variable",
    "wait": "Wait",
    "script": "Script",
    "fail": "Fail",
    "succeed": "End flow",
}


class Flow(_Model):
    flow: str = Field(description="Flow name.")
    description: str | None = None
    profile: str | None = Field(None, description="Default environment profile for job tasks.")
    enabled: bool = True
    params: dict[str, VarSpec] = Field(
        default_factory=dict, description="Inputs, set per environment or with --var."
    )
    vars: dict[str, VarSpec] = Field(default_factory=dict, description="Working variables.")
    tasks: list[Task] = Field(default_factory=list)
    on_error: list[Task] = Field(default_factory=list)
    on_success: list[Task] = Field(default_factory=list)
    on_finish: list[Task] = Field(default_factory=list)
    origin: Origin | None = None
    todo: list[Todo] = Field(default_factory=list)

    _bools = field_validator("enabled", mode="before")(yaml11_bool)

    @field_validator("params", "vars", mode="before")
    @classmethod
    def _specs(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: _var_spec(x) for k, x in v.items()}
        return v

    @model_validator(mode="after")
    def _names(self) -> Flow:
        for k in [*self.params, *self.vars]:
            if not VAR_NAME_RE.match(k):
                raise ValueError(f"'{k}' is not a variable name (letters, digits, _)")
            if k in SYSTEM_VARS:
                raise ValueError(f"'{k}' is a built-in variable")
        both = set(self.params) & set(self.vars)
        if both:
            raise ValueError(f"declared as both param and var: {', '.join(sorted(both))}")
        return self


for _m in (TaskBase, *TASK_MODELS.values(), Flow):
    _m.model_rebuild()


class Environment(_Model):
    """`environments/<env>.yaml`: param values (and the profile) for one environment."""

    profile: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    # Per-flow overrides: flow name -> param values.
    flows: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def values_for(self, flow: str) -> dict[str, Any]:
        return {**self.params, **self.flows.get(flow, {})}


def is_flow_data(data: Any) -> bool:
    return isinstance(data, dict) and "flow" in data and "job" not in data


def walk(tasks: list[Any], prefix: str = "") -> list[tuple[str, TaskBase]]:
    """(path, task) for every task, depth first; handler lists are included under
    `<task>/on_error/...` (paths without loop indexes)."""
    out: list[tuple[str, TaskBase]] = []
    for t in tasks:
        path = f"{prefix}{t.name}"
        out.append((path, t))
        for _branch, kids in t.children():
            out += walk(kids, path + "/")
        for h in HANDLERS:
            out += walk(getattr(t, h), f"{path}/{h}/")
    return out
