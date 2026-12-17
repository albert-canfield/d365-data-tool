"""Write specification: what to write, how to match records and how to send."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_CONCURRENCY = 52  # Dataverse service-protection limit on concurrent requests per user.
MAX_BATCH_SIZE = 1000  # $batch hard limit; also the upper end Microsoft suggests for xMultiple.


class Action(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    UPSERT = "upsert"
    DELETE = "delete"
    MERGE = "merge"
    ASSIGN = "assign"
    SETSTATE = "setstate"
    QUALIFY_LEAD = "qualify_lead"
    CONVERT = "convert"
    EXECUTE = "execute"
    BULK_DELETE = "bulk_delete"
    CALCULATE_ROLLUP = "calculate_rollup"
    ASSOCIATE = "associate"
    DISASSOCIATE = "disassociate"
    GRANT_ACCESS = "grant_access"
    REVOKE_ACCESS = "revoke_access"
    MODIFY_ACCESS = "modify_access"
    SEND_EMAIL = "send_email"
    REVISE_QUOTE = "revise_quote"

    @property
    def is_crud(self) -> bool:
        return self in CRUD_ACTIONS


CRUD_ACTIONS = (Action.CREATE, Action.UPDATE, Action.UPSERT, Action.DELETE)
MESSAGE_ACTIONS = tuple(a for a in Action if a not in CRUD_ACTIONS)


class Bypass(StrEnum):
    CUSTOM_SYNC = "custom_sync"
    CUSTOM_ASYNC = "custom_async"
    POWER_AUTOMATE = "power_automate"


AccessRight = Literal[
    "ReadAccess",
    "WriteAccess",
    "AppendAccess",
    "AppendToAccess",
    "CreateAccess",
    "DeleteAccess",
    "ShareAccess",
    "AssignAccess",
]
ACCESS_RIGHTS: tuple[str, ...] = AccessRight.__args__  # type: ignore[attr-defined]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MatchSpec(_Strict):
    """How input rows identify existing records. Set at most one of primary_key,
    alternate_key, fields and duplicate_rule."""

    # Attribute holding the record GUID (normally the entity's primary id attribute).
    primary_key: str | None = Field(None, description="Attribute holding the record GUID.")
    # Attributes of an alternate key defined on the entity.
    alternate_key: list[str] | None = Field(
        None, description="Attributes of an alternate key defined on the entity."
    )
    # Arbitrary attributes resolved to GUIDs with a pre-lookup query.
    fields: list[str] | None = Field(
        None, description="Any attributes; records are found with a lookup query first."
    )
    duplicate_rule: str | None = Field(
        None,
        description="Name or id of a duplicate detection rule; its conditions find the records.",
    )
    on_multiple: Literal["error", "update_all", "update_one", "ignore"] = Field(
        "error",
        description="When match fields find several records: fail the row, write all of "
        "them, write the first one, or skip the row.",
    )
    on_none: Literal["error", "skip", "create"] | None = Field(
        None,
        description="When match fields find no record: fail the row, skip it, or create it "
        "(upsert). Empty: the action's default.",
    )
    on_duplicate_input: Literal["error", "first", "last"] = Field(
        "error",
        description="When several input rows address the same record: reject the later "
        "rows, keep the first row, or keep the last row.",
    )

    @model_validator(mode="after")
    def _one(self) -> MatchSpec:
        given = [
            x for x in (self.primary_key, self.alternate_key, self.fields, self.duplicate_rule) if x
        ]
        if len(given) > 1:
            raise ValueError(
                "match: set only one of primary_key, alternate_key, fields, duplicate_rule"
            )
        if self.duplicate_rule is not None:
            self.duplicate_rule = self.duplicate_rule.strip()
        self.alternate_key = [a.lower() for a in self.alternate_key] if self.alternate_key else None
        self.fields = [a.lower() for a in self.fields] if self.fields else None
        self.primary_key = self.primary_key.lower() if self.primary_key else None
        return self

    @property
    def kind(self) -> Literal["primary_key", "alternate_key", "fields", "duplicate_rule", "none"]:
        if self.primary_key:
            return "primary_key"
        if self.alternate_key:
            return "alternate_key"
        if self.fields:
            return "fields"
        if self.duplicate_rule:
            return "duplicate_rule"
        return "none"

    @property
    def attributes(self) -> list[str]:
        return [self.primary_key] if self.primary_key else (self.alternate_key or self.fields or [])


class TextLookup(_Strict):
    """Resolve a lookup's GUID by matching attributes of the target entity."""

    entity: str = Field(description="Entity to search (the lookup target).")
    by: list[str] = Field(description="Attributes of that entity to match on.")
    columns: list[str] = Field(description="Input columns holding the values, in `by` order.")
    case_sensitive: bool = Field(False, description="Match text with exact case.")
    ignore_diacritics: bool = Field(False, description="Treat 'e' and 'é' as equal.")
    on_missing: Literal["error", "skip_row", "null"] = Field(
        "error", description="No record matches: fail the row, skip it, or clear the lookup."
    )
    on_multiple: Literal["error", "first", "skip_row"] = Field(
        "error", description="Several records match: fail the row, take the first, or skip it."
    )

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @model_validator(mode="after")
    def _aligned(self) -> TextLookup:
        self.by = [b.strip().lower() for b in self.by]
        if not self.by:
            raise ValueError("lookup: `by` needs at least one attribute")
        if len(self.by) != len(self.columns):
            raise ValueError(
                f"lookup: {len(self.by)} `by` attributes but {len(self.columns)} value columns"
            )
        return self


class FieldSpec(_Strict):
    """Per-attribute settings beyond a plain column mapping."""

    column: str | None = Field(None, description="Input column holding the value.")
    target: str | None = Field(None, description="Fixed target entity of a polymorphic lookup.")
    target_from: str | None = Field(
        None,
        description="Input column holding the target entity per row (owner type, customer "
        "type, regarding type), e.g. 'systemuser' or 'team'.",
    )
    lookup: TextLookup | None = Field(None, description="Find the GUID by matching text.")
    on_unknown: Literal["error", "null", "skip_row", "create"] = Field(
        "error",
        description="Choice label not in the option set: fail the row, clear the value, skip "
        "the row, or add the option (local option sets; global ones need allow_global).",
    )
    allow_global: bool = Field(
        False, description="Let on_unknown: create add options to a global option set."
    )
    content: Literal["path", "base64"] | None = Field(
        None,
        description="File, image and note-attachment columns: the input holds a file path or "
        "base64 data.",
    )
    file_name_from: str | None = Field(
        None, description="Input column with the file name (for base64 content)."
    )
    party_mode: Literal["replace", "append"] = Field(
        "replace",
        description="Party lists on update: replace this list's parties, or add to them.",
    )
    changed_from: str | None = Field(
        None,
        description="Input column saying whether this field changed (true/false); when "
        "false the field is left out of the row's write. Empty: send it.",
    )

    @model_validator(mode="after")
    def _check(self) -> FieldSpec:
        if self.lookup and self.column:
            raise ValueError("a field takes either column or lookup, not both")
        if self.target and self.target_from:
            raise ValueError("set target or target_from, not both")
        if self.target:
            self.target = self.target.strip().lower()
        return self


class ParamValue(_Strict):
    """A message parameter: an input column or a constant, optionally typed."""

    column: str | None = Field(None, description="Input column holding the value.")
    value: Any = Field(None, description="Constant value.")
    type: (
        Literal["string", "integer", "decimal", "boolean", "datetime", "guid", "entity", "json"]
        | None
    ) = Field(None, description="Convert the value to this type; 'entity' makes a reference.")
    entity: str | None = Field(None, description="For type 'entity': the referenced entity.")

    @model_validator(mode="after")
    def _check(self) -> ParamValue:
        if self.column is None and self.value is None:
            raise ValueError("a parameter needs column or value")
        if self.type == "entity" and not self.entity:
            raise ValueError("a parameter of type entity needs `entity`")
        return self


class ActionParams(_Strict):
    """Settings for actions other than create / update / upsert / delete."""

    subordinate: str | None = Field(
        None, description="merge: input column with the GUID of the record merged away."
    )
    perform_parenting_checks: bool = Field(
        False, description="merge: check that both records have the same parent."
    )
    principal: str | None = Field(
        None, description="assign / sharing: input column with the user or team GUID."
    )
    principal_type: Literal["systemuser", "team"] = Field(
        "systemuser", description="assign / sharing: whether principal is a user or a team."
    )
    principal_type_from: str | None = Field(
        None, description="assign / sharing: input column with 'systemuser' or 'team' per row."
    )
    access: list[AccessRight] = Field(
        default_factory=list, description="grant_access / modify_access: rights to give."
    )
    access_from: str | None = Field(
        None, description="Input column with comma-separated access rights per row."
    )
    create_account: bool = Field(False, description="qualify_lead: create an account.")
    create_contact: bool = Field(False, description="qualify_lead: create a contact.")
    create_opportunity: bool = Field(False, description="qualify_lead: create an opportunity.")
    status: int | None = Field(
        None, description="qualify_lead / convert: status code of the closed record."
    )
    to: Literal["quote", "order", "invoice", "won", "lost", "closed"] | None = Field(
        None, description="convert: what to turn the record into, or how to close it."
    )
    subject: str | None = Field(None, description="convert (won/lost/closed): close subject.")
    name: str | None = Field(
        None, description="execute: unique name of the custom action or Custom API."
    )
    bound: bool = Field(False, description="execute: the action is bound to the entity.")
    function: bool = Field(False, description="execute: call it as a function (GET).")
    workflow_id: str | None = Field(
        None, description="execute: run this classic workflow (process) on each record."
    )
    parameters: dict[str, str | ParamValue] = Field(
        default_factory=dict,
        description="execute / qualify_lead: parameter name -> input column, or a ParamValue.",
    )
    result: str | None = Field(
        None, description="execute: response property to report as the record id."
    )
    fetchxml: str | None = Field(None, description="bulk_delete: FetchXML of what to delete.")
    fetchxml_from: str | None = Field(
        None, description="bulk_delete: input column holding FetchXML per row."
    )
    job_name: str | None = Field(None, description="bulk_delete: name of the system job.")
    field: str | None = Field(None, description="calculate_rollup: the rollup column.")
    relationship: str | None = Field(
        None, description="associate / disassociate: relationship schema or navigation name."
    )
    related: str | None = Field(
        None, description="associate / disassociate: input column with the related GUID."
    )
    issue_send: bool = Field(True, description="send_email: send it (false: mark as sent).")
    tracking_token_from: str | None = Field(
        None, description="send_email: input column with a tracking token."
    )


def check_action_params(action: Action | str, p: ActionParams) -> None:
    """Raise ValueError when the action lacks a parameter it can't run without."""
    a = Action(action)
    need: dict[Action, list[tuple[bool, str]]] = {
        Action.MERGE: [(bool(p.subordinate), "params.subordinate")],
        Action.CONVERT: [(bool(p.to), "params.to")],
        Action.EXECUTE: [(bool(p.name or p.workflow_id), "params.name or params.workflow_id")],
        Action.BULK_DELETE: [
            (bool(p.fetchxml or p.fetchxml_from), "params.fetchxml or params.fetchxml_from")
        ],
        Action.CALCULATE_ROLLUP: [(bool(p.field), "params.field")],
        Action.ASSOCIATE: [
            (bool(p.relationship), "params.relationship"),
            (bool(p.related), "params.related"),
        ],
        Action.GRANT_ACCESS: [
            (bool(p.principal), "params.principal"),
            (bool(p.access or p.access_from), "params.access or params.access_from"),
        ],
        Action.REVOKE_ACCESS: [(bool(p.principal), "params.principal")],
    }
    need[Action.DISASSOCIATE] = need[Action.ASSOCIATE]
    need[Action.MODIFY_ACCESS] = need[Action.GRANT_ACCESS]
    missing = [what for ok, what in need.get(a, []) if not ok]
    if missing:
        raise ValueError(f"action {a} needs {', '.join(missing)}")
    if a == Action.EXECUTE and p.name and p.workflow_id:
        raise ValueError("execute: set params.name or params.workflow_id, not both")
    if p.fetchxml and p.fetchxml_from:
        raise ValueError("bulk_delete: set params.fetchxml or params.fetchxml_from, not both")


class WriteOptions(_Strict):
    batch_size: int = Field(100, ge=1, le=MAX_BATCH_SIZE)
    concurrency: Literal["auto"] | int = "auto"
    max_concurrency: int | None = Field(
        None,
        ge=1,
        le=MAX_CONCURRENCY,
        description="Most requests at once with concurrency auto (default 52).",
    )
    bypass: list[Bypass] = Field(default_factory=list)
    # Hard cap on records written by one plan; None means no cap.
    max_records: int | None = Field(None, ge=1)
    # Empty cells are omitted by default; with this set they clear the column instead.
    empty_as_null: bool = False
    ignore_unchanged: bool = Field(
        False, description="Read matched records first and send only changed columns."
    )
    ignore_nulls: bool = Field(False, description="Never send null or empty values.")
    language_code: int = Field(1033, description="Label language for options added on the fly.")
    impersonate: str | None = Field(
        None,
        description="Write as this user: a systemuser id, or domainname:, email: or fullname: "
        "followed by the value.",
    )
    duplicate_detection: bool = Field(
        False, description="Let duplicate detection rules reject creates and updates."
    )
    input_time_zone: str | None = Field(
        None,
        description="Time zone of date/times without an offset: an IANA name, +01:00, utc or "
        "user. Empty: UTC.",
    )
    strip_invalid_chars: bool = Field(
        False,
        description="Remove characters XML 1.0 can't carry (control characters other than "
        "tab, CR and LF; unpaired surrogates; U+FFFE/U+FFFF) from text values.",
    )
    truncate_text: bool = Field(
        False,
        description="Cut text longer than the column's maximum length instead of failing the "
        "row (match columns are never cut).",
    )

    @field_validator("concurrency")
    @classmethod
    def _conc(cls, v: str | int) -> str | int:
        if isinstance(v, int) and not 1 <= v <= MAX_CONCURRENCY:
            raise ValueError(f"concurrency must be 'auto' or 1..{MAX_CONCURRENCY}")
        return v

    @field_validator("input_time_zone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        from d365tool.write.timezone import check_time_zone

        return check_time_zone(v)

    @field_validator("impersonate")
    @classmethod
    def _who(cls, v: str | None) -> str | None:
        from d365tool.write.impersonate import parse_caller

        if v is not None:
            parse_caller(v)
        return v


class ErrorsSpec(_Strict):
    # fail: stop at the first failed record (and refuse to start with invalid rows).
    # redirect: write failed rows to rejected.csv and carry on.
    # ignore: count failed rows (operations.csv) and carry on.
    mode: Literal["fail", "redirect", "ignore"] = "fail"
    max_errors: int | None = Field(
        None, ge=0, description="Stop the run once more than this many rows have failed."
    )


class WriteSpec(_Strict):
    entity: str
    action: Action
    match: MatchSpec = Field(default_factory=MatchSpec)
    # Source column -> attribute. Empty: map columns to attributes by name (case-insensitive).
    # A polymorphic lookup takes an explicit target as "attribute:target", e.g.
    # "parentcustomerid:account".
    columns: dict[str, str] = Field(default_factory=dict)
    # Attribute -> settings (text lookups, per-row lookup targets, option handling, files).
    fields: dict[str, FieldSpec] = Field(default_factory=dict)
    params: ActionParams = Field(default_factory=ActionParams)
    options: WriteOptions = Field(default_factory=WriteOptions)
    errors: ErrorsSpec = Field(default_factory=ErrorsSpec)
    # Folder name for logs; defaults to the entity name.
    job: str | None = None
    # With `columns` empty, bind the remaining input columns to attributes by name.
    map_by_name: bool = True

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("fields")
    @classmethod
    def _lower_fields(cls, v: dict[str, FieldSpec]) -> dict[str, FieldSpec]:
        return {k.strip().lower(): f for k, f in v.items()}

    @model_validator(mode="after")
    def _action_params(self) -> WriteSpec:
        check_action_params(self.action, self.params)
        return self

    @property
    def needs_record(self) -> bool:
        """Whether each row must identify an existing record."""
        if self.action in (Action.CREATE, Action.BULK_DELETE):
            return False
        if self.action == Action.EXECUTE:
            return self.params.bound or bool(self.params.workflow_id)
        return True

    def bypass_headers(self) -> dict[str, str]:
        b = set(self.options.bypass)
        out: dict[str, str] = {}
        if self.options.duplicate_detection:
            # https://learn.microsoft.com/power-apps/developer/data-platform/webapi/manage-duplicate-detection-create-update
            out["MSCRM.SuppressDuplicateDetection"] = "false"
        logic = [
            name
            for flag, name in (
                (Bypass.CUSTOM_SYNC, "CustomSync"),
                (Bypass.CUSTOM_ASYNC, "CustomAsync"),
            )
            if flag in b
        ]
        if logic:
            out["MSCRM.BypassBusinessLogicExecution"] = ",".join(logic)
        if Bypass.POWER_AUTOMATE in b:
            out["MSCRM.SuppressCallbackRegistrationExpanderJob"] = "true"
        return out
