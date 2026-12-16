"""Write engine: create / update / upsert / delete records in Dataverse.

Two steps, so the counts are seen before anything changes:
`plan_write` validates and resolves every row and stores a plan; `execute_plan` runs it.
"""

from d365tool.write.engine import (
    DEFAULT_PLAN_TTL,
    RunResult,
    WriteGuardError,
    WritePlan,
    execute_plan,
    load_plan,
    plan_write,
    require_writes,
    resume_run,
)
from d365tool.write.prepare import RowIssue, WriteSpecError
from d365tool.write.readers import InputError, read_rows
from d365tool.write.spec import Action, Bypass, ErrorsSpec, MatchSpec, WriteOptions, WriteSpec

__all__ = [
    "DEFAULT_PLAN_TTL",
    "Action",
    "Bypass",
    "ErrorsSpec",
    "InputError",
    "MatchSpec",
    "RowIssue",
    "RunResult",
    "WriteGuardError",
    "WriteOptions",
    "WritePlan",
    "WriteSpec",
    "WriteSpecError",
    "execute_plan",
    "load_plan",
    "plan_write",
    "read_rows",
    "require_writes",
    "resume_run",
]
