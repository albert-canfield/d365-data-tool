"""Map input columns to attributes, validate every row and resolve record identities."""

from __future__ import annotations

import base64
import difflib
import json
import mimetypes
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from d365tool.metadata.models import AttributeMeta, EntityMeta, MetadataProvider
from d365tool.oscompat import user_path
from d365tool.write.coerce import (
    INT_TYPES,
    LOOKUP_TYPES,
    OPTION_TYPES,
    STRING_TYPES,
    SUPPORTED_TYPES,
    CoercionError,
    ToUtc,
    coerce,
    flag_value,
    is_empty,
    odata_literal,
    strip_invalid_chars,
    to_guid,
    to_text,
)
from d365tool.write.payloads import FileUpload, Record, Target
from d365tool.write.spec import Action, FieldSpec, MatchSpec, TextLookup, WriteSpec

if TYPE_CHECKING:
    from d365tool.write.duprules import DuplicateRule

LOOKUP_CHUNK = 20
# Elastic tables: the column that, with the primary key, identifies a record.
PARTITION_ID = "partitionid"
_MATCHABLE = (
    STRING_TYPES | INT_TYPES | OPTION_TYPES | LOOKUP_TYPES | {"Uniqueidentifier", "Boolean"}
)
STATE_ATTRS = ("statecode", "statuscode")
# activityparty.participationtypemask by the activity's party-list attribute.
PARTY_MASKS = {
    "from": 1,
    "to": 2,
    "cc": 3,
    "bcc": 4,
    "requiredattendees": 5,
    "optionalattendees": 6,
    "organizer": 7,
    "resources": 10,
    "customers": 11,
    "customer": 11,
    "partners": 11,
    "partner": 11,
}
# Placeholder for an option added at run time; "m" marks a multi-select (text) value.
NEW_OPTION = re.compile(r"§(m?)new:(\d+)§")
# Value statistics a plan reports (`Built.stats` / `WritePlan.stats`).
STAT_STRIPPED = "stripped"
STAT_TRUNCATED = "truncated"
STAT_UNFLAGGED = "unflagged"


def party_collection(entity: EntityMeta) -> str:
    """Collection-valued navigation property holding an activity's parties."""
    return f"{entity.logical_name}_activity_parties"


def new_option_token(i: int, multi: bool = False) -> str:
    return f"§{'m' if multi else ''}new:{i}§"


class WriteSpecError(ValueError):
    """The spec can't be applied to this entity / input (not a per-row problem)."""


class RowIssue(BaseModel):
    row: int
    code: str
    message: str
    match_key: str = ""
    record_id: str | None = None


class NewOption(BaseModel):
    """An option added with InsertOptionValue before the records are sent."""

    attribute: str
    label: str
    option_set: str | None = None  # set for global option sets


@dataclass
class Binding:
    source: str | None  # input column; None for a text lookup
    attr: AttributeMeta
    target: str | None = None  # lookup target entity
    nav: str | None = None  # single-valued navigation property for @odata.bind
    target_set: str | None = None
    settings: FieldSpec = field(default_factory=FieldSpec)
    # Per-row target (settings.target_from): target entity -> navigation property / set.
    navs: dict[str, str] = field(default_factory=dict)
    sets: dict[str, str] = field(default_factory=dict)
    party_mask: int | None = None

    @property
    def name(self) -> str:
        return self.attr.logical_name

    @property
    def lookup(self) -> TextLookup | None:
        return self.settings.lookup

    @property
    def body_key(self) -> str:
        return f"{self.nav}@odata.bind" if self.nav else self.name

    @property
    def is_file(self) -> bool:
        return self.attr.is_file


@dataclass
class Prepared:
    target: Target
    match: MatchSpec
    bindings: list[Binding]
    records: list[Record] = field(default_factory=list)
    invalid: list[RowIssue] = field(default_factory=list)
    skipped: list[RowIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Built:
    records: list[Record]
    invalid: list[RowIssue]
    skipped: list[RowIssue]
    # Rows that need a pre-lookup: normalised match values by row number.
    pending: dict[int, tuple[Any, ...]]
    new_options: list[NewOption] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)


def stats_warnings(stats: dict[str, int]) -> list[str]:
    """Report lines for a plan's value statistics."""
    out = []
    if stats.get(STAT_STRIPPED):
        out.append(
            f"{stats[STAT_STRIPPED]} text value(s) had invalid characters removed "
            "(strip_invalid_chars)"
        )
    if stats.get(STAT_TRUNCATED):
        out.append(
            f"{stats[STAT_TRUNCATED]} text value(s) were cut to the column's maximum length "
            "(truncate_text)"
        )
    if stats.get(STAT_UNFLAGGED):
        out.append(f"{stats[STAT_UNFLAGGED]} value(s) left out because their change flag is false")
    return out


def _near(name: str, candidates: Iterable[str]) -> str:
    near = difflib.get_close_matches(name.lower(), list(candidates), n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(near)}?" if near else ""


def referenced_columns(spec: WriteSpec) -> list[str]:
    """Input columns read by field settings and action parameters (not mapped attributes)."""
    out: list[str] = []
    for f in spec.fields.values():
        out += [c for c in (f.column, f.target_from, f.file_name_from, f.changed_from) if c]
        if f.lookup:
            out += f.lookup.columns
    p = spec.params
    out += [
        c
        for c in (
            p.subordinate,
            p.principal,
            p.principal_type_from,
            p.access_from,
            p.fetchxml_from,
            p.related,
            p.tracking_token_from,
        )
        if c
    ]
    for v in p.parameters.values():
        col = v if isinstance(v, str) else v.column
        if col:
            out.append(col)
    return out


def _is_writable_type(a: AttributeMeta) -> bool:
    return (
        a.attribute_type in SUPPORTED_TYPES
        or a.attribute_type == "PartyList"
        or (a.is_file or a.is_image)
    )


def resolve_columns(spec: WriteSpec, entity: EntityMeta, columns: list[str]) -> list[Binding]:
    """Bind input columns to attributes; lookup target entity sets are filled later."""
    by_lower = {c.lower(): c for c in columns}
    refs = referenced_columns(spec)
    missing = [c for c in refs if c.lower() not in by_lower]
    if missing:
        raise WriteSpecError(
            "Column(s) not in the input: "
            + "; ".join(f"'{c}'{_near(c, by_lower)}" for c in dict.fromkeys(missing))
        )
    pairs: list[tuple[str | None, str]] = []
    if spec.columns:
        for src, dest in spec.columns.items():
            actual = by_lower.get(src.lower())
            if actual is None:
                raise WriteSpecError(
                    f"Mapped column '{src}' is not in the input.{_near(src, by_lower)}"
                )
            pairs.append((actual, dest))
    elif spec.map_by_name:
        used = {c.lower() for c in refs}
        auto = [c for c in columns if c.lower() not in used]
        if not spec.action.is_crud:
            # Other actions read parameter columns; only attribute names bind.
            auto = [c for c in auto if entity.attribute(c) is not None]
        unknown = [c for c in auto if entity.attribute(c) is None]
        if unknown:
            hints = "; ".join(f"'{c}'{_near(c, entity.attributes)}" for c in unknown)
            raise WriteSpecError(
                f"Columns not found on {entity.logical_name}: {hints} "
                "Rename them or map them with --map source=attribute."
            )
        pairs = [(c, c) for c in auto if c.lower() not in spec.fields]
    for attr_name, f in spec.fields.items():
        if f.lookup:
            pairs.append((None, attr_name))
        elif f.column:
            pairs.append((by_lower[f.column.lower()], attr_name))
    out: list[Binding] = []
    seen: dict[str, str] = {}
    for src, dest in pairs:
        attr_name, _, target = dest.strip().lower().partition(":")
        attr = entity.attribute(attr_name)
        if attr is None:
            raise WriteSpecError(
                f"No attribute '{attr_name}' on {entity.logical_name}."
                f"{_near(attr_name, entity.attributes)}"
            )
        label = src or f"lookup on {attr.logical_name}"
        if attr.logical_name in seen:
            raise WriteSpecError(
                f"Columns '{seen[attr.logical_name]}' and '{label}' both map to {attr.logical_name}"
            )
        seen[attr.logical_name] = label
        if not _is_writable_type(attr):
            raise WriteSpecError(
                f"{attr.logical_name} is a {attr.attribute_type} column, which can't be written yet"
            )
        settings = spec.fields.get(attr.logical_name) or FieldSpec()
        b = Binding(source=src, attr=attr, settings=settings)
        _check_settings(spec, entity, b, target)
        if attr.is_lookup:
            _bind_lookup(entity, b, target)
        elif target:
            raise WriteSpecError(f"{attr.logical_name} is not a lookup; ':{target}' is invalid")
        out.append(b)
    return out


def _check_settings(spec: WriteSpec, entity: EntityMeta, b: Binding, target: str) -> None:
    a, s = b.attr, b.settings
    if (s.lookup or s.target or s.target_from) and not a.is_lookup:
        raise WriteSpecError(
            f"{a.logical_name} is not a lookup; lookup/target settings don't apply"
        )
    if s.on_unknown != "error" and a.attribute_type not in (
        "Picklist",
        "MultiSelectPicklist",
        "State",
        "Status",
        "Boolean",
    ):
        raise WriteSpecError(f"{a.logical_name} is not a choice column; on_unknown doesn't apply")
    if s.on_unknown == "create":
        if not spec.action.is_crud:
            raise WriteSpecError(f"on_unknown: create doesn't apply to {spec.action}")
        if a.attribute_type not in ("Picklist", "MultiSelectPicklist"):
            raise WriteSpecError(
                f"{a.logical_name}: options can only be added to choice columns, not "
                f"{a.attribute_type}"
            )
        if a.option_set_is_global and not s.allow_global:
            raise WriteSpecError(
                f"{a.logical_name} uses the global option set '{a.option_set_name}'; adding "
                "options changes every column that shares it. Set allow_global: true to allow it."
            )
    if s.content:
        if not (a.is_file or a.is_image or a.attribute_type in ("String", "Memo")):
            raise WriteSpecError(
                f"{a.logical_name}: content applies to file, image or text columns"
            )
    elif a.is_file or a.is_image:
        raise WriteSpecError(
            f"{a.logical_name} is a {'file' if a.is_file else 'image'} column; set content: path "
            "or content: base64 for it"
        )
    if a.is_file and spec.action not in (Action.CREATE, Action.UPDATE, Action.UPSERT):
        raise WriteSpecError(f"file column {a.logical_name} can't be written by {spec.action}")
    if a.attribute_type == "PartyList":
        mask = PARTY_MASKS.get(a.logical_name)
        if mask is None:
            raise WriteSpecError(f"Unknown party list {a.logical_name}")
        if spec.action not in (Action.CREATE, Action.UPDATE, Action.UPSERT):
            raise WriteSpecError(
                f"party list {a.logical_name} can only be set by create, update or upsert "
                "(activity parties are written with the activity)"
            )
        b.party_mask = mask
    elif s.party_mode != "replace":
        raise WriteSpecError(f"{a.logical_name} is not a party list; party_mode doesn't apply")


def _relationship_nav(entity: EntityMeta, attr: AttributeMeta, target: str) -> str | None:
    rel = next(
        (
            r
            for r in entity.many_to_one
            if r.referencing_attribute.lower() == attr.logical_name
            and r.referenced_entity.lower() == target
        ),
        None,
    )
    if rel is not None and rel.referencing_navigation_property:
        return rel.referencing_navigation_property
    if attr.attribute_type == "Owner":
        # Owner relationships reference the abstract "owner" entity; the Web API binds
        # ownerid itself to /systemusers(..) or /teams(..).
        return attr.logical_name
    return None


def _bind_lookup(entity: EntityMeta, b: Binding, explicit: str) -> None:
    attr, s = b.attr, b.settings
    target = explicit or s.target or (s.lookup.entity if s.lookup else "")
    if target and attr.targets and target not in attr.targets:
        raise WriteSpecError(
            f"{attr.logical_name} can't point to '{target}'; targets: {', '.join(attr.targets)}"
        )
    if not target and s.target_from:
        for t in attr.targets:
            nav = _relationship_nav(entity, attr, t)
            if nav:
                b.navs[t] = nav
        if not b.navs:
            raise WriteSpecError(
                f"No relationship metadata for {attr.logical_name}; refresh metadata with "
                "`d365 meta --refresh`."
            )
        return
    if not target:
        if len(attr.targets) == 1:
            target = attr.targets[0]
        else:
            opts = ", ".join(attr.targets) or "unknown"
            raise WriteSpecError(
                f"{attr.logical_name} is polymorphic (targets: {opts}); map it with an "
                f"explicit target, e.g. --map {b.source}={attr.logical_name}:<target>, or set "
                "target_from to a column holding the target per row"
            )
    b.target = target
    nav = _relationship_nav(entity, attr, target)
    if nav is None:
        raise WriteSpecError(
            f"No relationship metadata for {attr.logical_name} -> {target}; "
            "refresh metadata with `d365 meta --refresh`."
        )
    b.nav = nav


def lookup_targets(bindings: list[Binding]) -> set[str]:
    out: set[str] = set()
    for b in bindings:
        if b.target:
            out.add(b.target)
        out.update(b.navs)
    return out


def bind_targets(bindings: list[Binding], metadata: MetadataProvider) -> None:
    for b in bindings:
        if b.target:
            b.target_set = metadata.get_entity(b.target).entity_set_name
        for t in b.navs:
            b.sets[t] = metadata.get_entity(t).entity_set_name
        if b.lookup:
            tm = metadata.get_entity(b.lookup.entity)
            for a in b.lookup.by:
                am = tm.attribute(a)
                if am is None:
                    raise WriteSpecError(
                        f"{b.name}: lookup attribute '{a}' is not on {tm.logical_name}."
                        f"{_near(a, tm.attributes)}"
                    )
                if am.attribute_type not in _MATCHABLE:
                    raise WriteSpecError(
                        f"{b.name}: can't look up by {a} ({am.attribute_type}); use text, "
                        "number, GUID or choice"
                    )


def resolve_match(
    spec: WriteSpec,
    entity: EntityMeta,
    bindings: list[Binding],
    rule: DuplicateRule | None = None,
) -> MatchSpec:
    m = spec.match
    bound = {b.name for b in bindings if b.source is not None}
    pk = entity.primary_id_attribute.lower()
    if not spec.needs_record:
        if m.kind != "none":
            raise WriteSpecError(
                "create doesn't take a match; use upsert to match existing records"
                if spec.action == Action.CREATE
                else f"{spec.action} doesn't act on matched records; remove match"
            )
        return m
    if m.kind == "none":
        if pk in bound:
            return MatchSpec(
                primary_key=pk,
                on_multiple=m.on_multiple,
                on_duplicate_input=m.on_duplicate_input,
            )
        keys = "; ".join(f"{k.logical_name}: {','.join(k.key_attributes)}" for k in entity.keys)
        raise WriteSpecError(
            f"{spec.action} needs a match: include the {pk} column, or pass --key "
            f"<alternate key attributes>{f' (keys: {keys})' if keys else ''} or --match-fields."
        )
    if m.on_none == "create" and spec.action not in (Action.UPDATE, Action.UPSERT):
        raise WriteSpecError(f"match.on_none: create doesn't apply to {spec.action}")
    if m.on_none is not None and m.kind == "primary_key":
        raise WriteSpecError(
            "match.on_none applies to matches that look records up, not primary_key"
        )
    if m.duplicate_rule:
        if rule is None:
            raise WriteSpecError("Matching on a duplicate detection rule needs a connection")
        missing = [a for a in rule.base_attributes if a not in bound]
        if missing:
            raise WriteSpecError(
                f"Duplicate rule '{rule.name}' compares {', '.join(rule.base_attributes)}; map "
                f"{', '.join(missing)} from the input"
            )
        if m.on_multiple == "update_all" and spec.action not in (
            Action.UPDATE,
            Action.UPSERT,
            Action.DELETE,
        ):
            raise WriteSpecError(f"match.on_multiple update_all doesn't apply to {spec.action}")
        return m
    missing = [a for a in m.attributes if a not in bound]
    if missing:
        raise WriteSpecError(f"Match column(s) {', '.join(missing)} are not mapped from the input")
    if m.primary_key:
        a = entity.attribute(m.primary_key)
        if a is None or a.attribute_type != "Uniqueidentifier":
            raise WriteSpecError(f"{m.primary_key} is not a GUID column")
    if m.alternate_key:
        wanted = set(m.alternate_key)
        if not any({x.lower() for x in k.key_attributes} == wanted for k in entity.keys):
            keys = "; ".join(f"{k.logical_name}: {','.join(k.key_attributes)}" for k in entity.keys)
            raise WriteSpecError(
                f"No alternate key on {entity.logical_name} with exactly "
                f"[{', '.join(m.alternate_key)}]. Defined keys: {keys or 'none'}. "
                "Use --match-fields to match on other columns with a lookup query."
            )
        for a in m.alternate_key:
            if entity.attributes[a].is_lookup:
                raise WriteSpecError(f"Alternate keys with lookup column {a} aren't supported yet")
    if m.fields:
        for a in m.fields:
            t = entity.attributes[a].attribute_type
            if t not in _MATCHABLE:
                raise WriteSpecError(f"Can't match on {a} ({t}); use text, number, GUID or choice")
    if m.on_multiple == "update_all" and spec.action not in (
        Action.UPDATE,
        Action.UPSERT,
        Action.DELETE,
    ):
        raise WriteSpecError(f"match.on_multiple update_all doesn't apply to {spec.action}")
    return m


def check_writable(
    spec: WriteSpec, match: MatchSpec, bindings: list[Binding], entity: EntityMeta
) -> list[str]:
    """Reject attributes that can't be set by this action; return warnings."""
    match_attrs = set(match.attributes)
    warnings: list[str] = []
    bad: list[str] = []
    action = spec.action
    names = {b.name for b in bindings}
    if action == Action.SETSTATE and not names & set(STATE_ATTRS):
        raise WriteSpecError("setstate needs statecode and/or statuscode mapped")
    if action == Action.ASSIGN and "ownerid" not in names and not spec.params.principal:
        raise WriteSpecError("assign needs ownerid mapped or params.principal")
    for b in bindings:
        a = b.attr
        if a.logical_name in match_attrs:
            if b.settings.changed_from:
                raise WriteSpecError(
                    f"{a.logical_name} is a match column; a change flag (changed_from) can't "
                    "leave it out"
                )
            continue
        if action == Action.DELETE:
            if not (entity.is_elastic and a.logical_name == PARTITION_ID):
                warnings.append(f"{b.source} is ignored for delete")
            continue
        if not action.is_crud:
            used = (
                (action == Action.MERGE)
                or (action == Action.SETSTATE and a.logical_name in STATE_ATTRS)
                or (action == Action.ASSIGN and a.logical_name == "ownerid")
            )
            if not used:
                warnings.append(f"{b.source or a.logical_name} is ignored for {action}")
                continue
            if action != Action.MERGE:
                continue
        if a.logical_name in STATE_ATTRS or a.is_file:
            continue  # sent after the main write
        ok = {
            Action.CREATE: a.is_valid_for_create,
            Action.UPDATE: a.is_valid_for_update,
            Action.UPSERT: a.is_valid_for_create or a.is_valid_for_update,
            Action.MERGE: a.is_valid_for_update,
        }[action]
        if a.attribute_type == "PartyList":
            ok = True
        if not ok:
            bad.append(a.logical_name)
        elif action == Action.UPSERT and not (a.is_valid_for_create and a.is_valid_for_update):
            which = "update" if a.is_valid_for_create else "create"
            warnings.append(f"{a.logical_name} isn't valid for {which}; those records may fail")
    if bad:
        raise WriteSpecError(f"Not valid for {action} on {entity.logical_name}: {', '.join(bad)}")
    return warnings


def _norm(v: Any) -> Any:
    return v.lower() if isinstance(v, str) else v


# Per-row value builders


class _Skip(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


@dataclass
class _RowCtx:
    spec: WriteSpec
    entity: EntityMeta
    bindings: list[Binding]
    base_dir: Path
    new_options: list[NewOption]
    lookups: dict[str, dict[int, tuple[str, Any]]]
    party_sets: dict[str, str]
    bound: set[str]
    to_utc: ToUtc | None = None
    stats: dict[str, int] = field(default_factory=dict)

    def count(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1


def _clean_text(ctx: _RowCtx, b: Binding, raw: Any, match_attrs: set[str]) -> Any:
    """Apply strip_invalid_chars and truncate_text to a text column's value."""
    o = ctx.spec.options
    if not (o.strip_invalid_chars or o.truncate_text):
        return raw
    text = to_text(raw)
    if o.strip_invalid_chars:
        cleaned = strip_invalid_chars(text)
        if cleaned != text:
            ctx.count(STAT_STRIPPED)
            text = cleaned
    n = b.attr.max_length
    if o.truncate_text and n is not None and len(text) > n and b.name not in match_attrs:
        ctx.count(STAT_TRUNCATED)
        text = text[:n]
    return text


def _left_out(ctx: _RowCtx, b: Binding, src: dict[str, Any]) -> bool:
    """Whether the field's change flag says it didn't change in this row."""
    col = b.settings.changed_from
    if not col or flag_value(col, src.get(col)) is not False:
        return False
    ctx.count(STAT_UNFLAGGED)
    return True


def _option_or_policy(ctx: _RowCtx, b: Binding, raw: Any) -> Any:
    """Coerce a choice value, applying the field's on_unknown policy per unknown label."""
    a, policy = b.attr, b.settings.on_unknown
    if policy == "error":
        return coerce(a, raw)
    parts: list[Any]
    if a.attribute_type == "MultiSelectPicklist":
        parts = [p.strip() for p in re.split(r"[;,]", str(raw)) if p.strip()]
    else:
        parts = [raw]
    out: list[str] = []
    for p in parts:
        try:
            v = coerce(a, p)
            out.append(str(v))
        except CoercionError as e:
            if e.code != "UNKNOWN_OPTION":
                raise
            if policy == "null":
                continue
            if policy == "skip_row":
                raise _Skip("UNKNOWN_OPTION", e.message) from None
            label = str(p).strip()
            if re.fullmatch(r"-?\d+", label):
                raise
            idx = next(
                (
                    i
                    for i, n in enumerate(ctx.new_options)
                    if n.attribute == a.logical_name and n.label.casefold() == label.casefold()
                ),
                None,
            )
            if idx is None:
                ctx.new_options.append(
                    NewOption(
                        attribute=a.logical_name,
                        label=label,
                        option_set=a.option_set_name if a.option_set_is_global else None,
                    )
                )
                idx = len(ctx.new_options) - 1
            out.append(new_option_token(idx, a.attribute_type == "MultiSelectPicklist"))
    if not out:
        return None
    if a.attribute_type == "MultiSelectPicklist":
        return ",".join(out)
    v = out[0]
    return int(v) if re.fullmatch(r"-?\d+", v) else v


def _read_content(
    ctx: _RowCtx, b: Binding, raw: Any, row: dict[str, Any]
) -> tuple[str, bytes | None, str | None]:
    """(file name, bytes if read now, absolute path) for a content column."""
    s = b.settings
    if s.content == "path":
        p = user_path(str(raw), ctx.base_dir)
        if not p.is_file():
            raise CoercionError("FILE_NOT_FOUND", f"{b.name}: no such file: {p}")
        name = p.name
        if s.file_name_from and not is_empty(row.get(s.file_name_from)):
            name = str(row[s.file_name_from])
        if b.is_file:
            return name, None, str(p)
        return name, p.read_bytes(), str(p)
    try:
        data = base64.b64decode(str(raw).strip(), validate=True)
    except ValueError:
        raise CoercionError("INVALID_BASE64", f"{b.name}: value is not valid base64") from None
    name = (
        str(row[s.file_name_from])
        if s.file_name_from and not is_empty(row.get(s.file_name_from))
        else f"{b.name}.bin"
    )
    return name, data, None


def _mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def parse_parties(raw: Any) -> list[tuple[str | None, str]]:
    """Party list cell -> [(entity or None for a plain address, id or address)].

    Accepts JSON ([{"type": "contact", "id": "..."}, {"email": "a@b.c"}]) or a delimited
    "contact:<guid>;systemuser:<guid>;someone@contoso.com".
    """
    if isinstance(raw, list):
        items: list[Any] = raw
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                items = json.loads(text)
            except ValueError:
                raise CoercionError(
                    "INVALID_PARTY", f"party list is not valid JSON: {text[:80]}"
                ) from None
        else:
            items = [p.strip() for p in re.split(r"[;\n]", text) if p.strip()]
    out: list[tuple[str | None, str]] = []
    for it in items:
        if isinstance(it, dict):
            low = {str(k).lower(): v for k, v in it.items()}
            if low.get("email") or low.get("addressused"):
                out.append((None, str(low.get("email") or low.get("addressused"))))
            elif low.get("type") and low.get("id"):
                out.append((str(low["type"]).lower(), str(low["id"])))
            else:
                raise CoercionError("INVALID_PARTY", f"party needs type+id or email: {it}")
            continue
        s = str(it)
        kind, sep, ident = s.partition(":")
        if sep and "@" not in kind:
            out.append((kind.strip().lower(), ident.strip()))
        elif "@" in s:
            out.append((None, s))
        else:
            raise CoercionError("INVALID_PARTY", f"party '{s}' is not type:id or an email address")
    return out


def party_types(bindings: list[Binding], rows: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for b in bindings:
        if b.party_mask is None or b.source is None:
            continue
        for r in rows:
            raw = r.get(b.source)
            if is_empty(raw):
                continue
            try:
                out.update(t for t, _ in parse_parties(raw) if t)
            except CoercionError:
                continue
    return out


def _parties(b: Binding, raw: Any, sets: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    for kind, ident in parse_parties(raw):
        item: dict[str, Any] = {"participationtypemask": b.party_mask}
        if kind is None:
            item["addressused"] = ident
        else:
            es = sets.get(kind)
            if es is None:
                raise CoercionError("INVALID_PARTY", f"{b.name}: unknown party type '{kind}'")
            item[f"partyid_{kind}@odata.bind"] = f"/{es}({to_guid(b.name, ident)})"
        out.append(item)
    return out


def _target_of(b: Binding, row: dict[str, Any]) -> tuple[str, str]:
    """(navigation property, entity set) of a per-row polymorphic target."""
    raw = row.get(b.settings.target_from or "")
    t = str(raw or "").strip().lower()
    if t in b.navs:
        return b.navs[t], b.sets[t]
    for name, es in b.sets.items():
        if es.lower() == t:
            return b.navs[name], es
    raise CoercionError(
        "INVALID_TARGET",
        f"{b.name}: target '{raw}' is not one of {', '.join(sorted(b.navs)) or 'none'}",
    )


def _state(
    spec: WriteSpec, entity: EntityMeta, rec: Record, values: dict[str, Any]
) -> CoercionError | None:
    """Move statecode/statuscode out of the body when they need a separate PATCH."""
    sc, st = values.get("statecode"), values.get("statuscode")
    if sc is None and st is None:
        return None
    implied = None
    sattr = entity.attribute("statuscode")
    if st is not None and sattr is not None:
        opt = next((o for o in sattr.options if o.value == st), None)
        implied = opt.state if opt else None
        if sc is not None and implied is not None and implied != sc:
            return CoercionError(
                "INVALID_STATUS",
                f"statuscode {st} belongs to statecode {implied}, not {sc}",
            )
    if rec.op == Action.SETSTATE:
        pass
    elif rec.op == Action.CREATE:
        cattr = entity.attribute("statecode")
        state_value = sc if sc is not None else implied
        if not state_value and (sc is None or (cattr is not None and cattr.is_valid_for_create)):
            return None  # the initial state: fine in the create body
    elif rec.op not in (Action.UPDATE, Action.UPSERT):
        return None
    state: dict[str, int] = {}
    if sc is not None or implied is not None:
        state["statecode"] = sc if sc is not None else implied
    if st is not None:
        state["statuscode"] = st
    for k in STATE_ATTRS:
        rec.body.pop(k, None)
    rec.state = state
    return None


def _row_values(
    ctx: _RowCtx, i: int, src: dict[str, Any], match_attrs: set[str], rec: Record
) -> tuple[dict[str, Any], list[CoercionError]]:
    spec, entity = ctx.spec, ctx.entity
    pk = entity.primary_id_attribute.lower()
    in_body = spec.action != Action.DELETE
    empty_null = spec.options.empty_as_null and not spec.options.ignore_nulls
    values: dict[str, Any] = {}
    errors: list[CoercionError] = []
    for b in ctx.bindings:
        nav, tset = b.nav, b.target_set
        try:
            if _left_out(ctx, b, src):
                continue
            if b.lookup is not None:
                res = ctx.lookups.get(b.name, {}).get(i)
                if res is None:
                    if empty_null and in_body:
                        rec.body[b.body_key] = None
                    continue
                kind, val = res
                if kind == "skip":
                    raise _Skip("LOOKUP_SKIPPED", val)
                if kind == "error":
                    errors.append(CoercionError(val[0], val[1]))
                    continue
                if kind == "null":
                    if in_body and not spec.options.ignore_nulls:
                        rec.body[b.body_key] = None
                    continue
                v = val
            else:
                assert b.source is not None
                raw = src.get(b.source)
                if is_empty(raw):
                    if empty_null and in_body and b.name not in match_attrs and b.name != pk:
                        if b.party_mask is None and not b.is_file:
                            if b.settings.target_from:
                                continue  # no target to clear against
                            rec.body[b.body_key] = None
                    continue
                if b.attr.attribute_type in STRING_TYPES and not b.settings.content:
                    raw = _clean_text(ctx, b, raw, match_attrs)
                if b.party_mask is not None:
                    coll = party_collection(entity)
                    rec.body.setdefault(coll, []).extend(_parties(b, raw, ctx.party_sets))
                    rec.party_modes[str(b.party_mask)] = b.settings.party_mode
                    rec.batch_only = True
                    continue
                if b.settings.content:
                    name, data, path = _read_content(ctx, b, raw, src)
                    if b.is_file:
                        rec.files.append(
                            FileUpload(
                                attribute=b.name,
                                name=name,
                                mime=_mime(name),
                                path=path,
                                data=base64.b64encode(data).decode() if data is not None else None,
                            )
                        )
                        continue
                    assert data is not None
                    v = base64.b64encode(data).decode()
                    values[b.name] = v
                    if in_body:
                        rec.body[b.name] = v
                        if entity.attribute("filename") and "filename" not in ctx.bound:
                            rec.body.setdefault("filename", name)
                        if entity.attribute("mimetype") and "mimetype" not in ctx.bound:
                            rec.body.setdefault("mimetype", _mime(name))
                    continue
                if b.attr.attribute_type in OPTION_TYPES | {"MultiSelectPicklist"}:
                    v = _option_or_policy(ctx, b, raw)
                    if v is None:
                        if in_body and not spec.options.ignore_nulls:
                            rec.body[b.name] = None
                        continue
                else:
                    v = coerce(b.attr, raw, to_utc=ctx.to_utc)
                if b.settings.target_from:
                    nav, tset = _target_of(b, src)
        except CoercionError as e:
            errors.append(e)
            continue
        values[b.name] = v
        if in_body:
            if nav:
                rec.body[f"{nav}@odata.bind"] = f"/{tset}({v})"
            else:
                rec.body[b.name] = v
    return values, errors


def build_records(
    spec: WriteSpec,
    entity: EntityMeta,
    match: MatchSpec,
    bindings: list[Binding],
    rows: list[dict[str, Any]],
    *,
    lookups: dict[str, dict[int, tuple[str, Any]]] | None = None,
    party_sets: dict[str, str] | None = None,
    base_dir: Path | None = None,
    to_utc: ToUtc | None = None,
    rule: DuplicateRule | None = None,
) -> Built:
    """Coerce rows into records, with invalid and skipped rows and pending pre-lookups.

    With a duplicate-rule match, `pending` holds the rule's base attribute values (not
    normalised; empty values are None) for `resolve_rule_matches`."""
    pk = entity.primary_id_attribute.lower()
    by_attr = {b.name: b for b in bindings}
    ctx = _RowCtx(
        spec,
        entity,
        bindings,
        base_dir or Path.cwd(),
        [],
        lookups or {},
        party_sets or {},
        {b.name for b in bindings},
        to_utc,
    )
    out = Built([], [], [], {}, ctx.new_options, ctx.stats)
    key_attrs = match.alternate_key or []
    key_lookup = spec.action not in (Action.UPSERT, Action.DELETE) or (
        spec.action == Action.UPSERT and spec.options.ignore_unchanged
    )
    lookup_attrs = match.fields or (key_attrs if key_lookup else None) or []
    match_attrs = set(match.attributes)
    for i, src in enumerate(rows, start=1):
        rec = Record(row=i, op=spec.action, body={})
        try:
            values, errors = _row_values(ctx, i, src, match_attrs, rec)
        except _Skip as s:
            out.skipped.append(RowIssue(row=i, code=s.code, message=s.message))
            continue
        if not errors and spec.action in (
            Action.CREATE,
            Action.UPDATE,
            Action.UPSERT,
            Action.SETSTATE,
        ):
            err = _state(spec, entity, rec, values)
            if err:
                errors.append(err)
        if errors:
            out.invalid.append(
                RowIssue(row=i, code=errors[0].code, message="; ".join(e.message for e in errors))
            )
            continue
        if spec.options.ignore_nulls:
            rec.body = {k: v for k, v in rec.body.items() if v is not None}
        if entity.is_elastic and isinstance(values.get(PARTITION_ID), str):
            rec.partition_id = values[PARTITION_ID]
        if not spec.needs_record:
            if spec.action == Action.CREATE and pk in values:
                rec.record_id = rec.body.pop(pk)
            rec.match_key = rec.record_id or ""
        elif match.duplicate_rule and rule is not None:
            attrs = rule.base_attributes
            rec.match_key = ", ".join(f"{a}={values.get(a, '')}" for a in attrs)
            out.pending[i] = tuple(values.get(a) for a in attrs)
        elif match.primary_key:
            rec.record_id = values.get(pk)
            rec.body.pop(pk, None)
            rec.match_key = rec.record_id or ""
            if rec.record_id is None:
                if spec.action == Action.UPSERT:
                    rec.op = Action.CREATE
                else:
                    out.invalid.append(
                        RowIssue(row=i, code="MISSING_KEY", message=f"{pk} is empty")
                    )
                    continue
        else:
            attrs = key_attrs or match.fields or []
            missing = [a for a in attrs if a not in values]
            rec.match_key = ", ".join(f"{a}={values.get(a, '')}" for a in attrs)
            if missing:
                out.invalid.append(
                    RowIssue(
                        row=i,
                        code="MISSING_KEY",
                        message=f"match column(s) empty: {', '.join(missing)}",
                        match_key=rec.match_key,
                    )
                )
                continue
            if lookup_attrs:
                out.pending[i] = tuple(_norm(values[a]) for a in lookup_attrs)
            else:
                seg = ",".join(f"{a}={odata_literal(by_attr[a].attr, values[a])}" for a in attrs)
                rec.key_path = f"{entity.entity_set_name}({seg})"
        if rec.op == Action.UPDATE:
            for a in match_attrs:
                b = by_attr.get(a)
                if b and not b.attr.is_valid_for_update:
                    rec.body.pop(b.body_key, None)
        out.records.append(rec)
    return out


LookupFn = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]


async def resolve_pending(
    spec: WriteSpec,
    entity: EntityMeta,
    match: MatchSpec,
    bindings: list[Binding],
    records: list[Record],
    pending: dict[int, tuple[Any, ...]],
    query: LookupFn,
) -> tuple[list[Record], list[RowIssue], list[RowIssue]]:
    """Resolve match values to record GUIDs with OData queries.

    Returns kept records, invalid rows (not found for update, ambiguous) and skipped rows
    (delete of a record that doesn't exist, ignored multiple matches).
    """
    if not pending:
        return records, [], []
    by_attr = {b.name: b for b in bindings}
    attrs = match.fields or match.alternate_key or []
    pk = entity.primary_id_attribute.lower()
    cols = [f"_{a}_value" if by_attr[a].attr.is_lookup else a for a in attrs]
    unique = list(dict.fromkeys(pending.values()))
    found: dict[tuple[Any, ...], list[str]] = {}
    for start in range(0, len(unique), LOOKUP_CHUNK):
        chunk = unique[start : start + LOOKUP_CHUNK]
        clauses = []
        for key in chunk:
            parts = [
                f"{c} eq {odata_literal(by_attr[a].attr, v)}"
                for a, c, v in zip(attrs, cols, key, strict=True)
            ]
            clauses.append("(" + " and ".join(parts) + ")")
        params = {"$select": ",".join([pk, *cols]), "$filter": " or ".join(clauses)}
        for rec in await query(entity.entity_set_name, params):
            k = tuple(_norm(rec.get(c)) for c in cols)
            found.setdefault(k, []).append(str(rec.get(pk)))
    kept: list[Record] = []
    invalid: list[RowIssue] = []
    skipped: list[RowIssue] = []
    for rec in records:
        key = pending.get(rec.row)
        if key is None:
            kept.append(rec)
            continue
        ids = list(dict.fromkeys(found.get(key, [])))
        apply_matches(rec, ids, match, [by_attr[a] for a in attrs], kept, invalid, skipped)
    return kept, invalid, skipped


def apply_matches(
    rec: Record,
    ids: list[str],
    match: MatchSpec,
    match_bindings: list[Binding],
    kept: list[Record],
    invalid: list[RowIssue],
    skipped: list[RowIssue],
) -> None:
    """Apply the match policies (on_multiple, on_none) to the record ids a row's lookup found."""

    def issue(code: str, message: str) -> RowIssue:
        return RowIssue(row=rec.row, code=code, message=message, match_key=rec.match_key)

    if len(ids) > 1:
        policy = match.on_multiple
        if policy == "error":
            invalid.append(issue("AMBIGUOUS_MATCH", f"{len(ids)} records match {rec.match_key}"))
            return
        if policy == "ignore":
            skipped.append(issue("MULTIPLE_MATCHES", f"{len(ids)} records match {rec.match_key}"))
            return
        if policy == "update_all":
            rec.also_ids = ids[1:]
        ids = ids[:1]
    if not ids:
        none = match.on_none
        msg = f"no record matches {rec.match_key}"
        if none == "create" or (none is None and rec.op == Action.UPSERT):
            rec.op = Action.CREATE
            kept.append(rec)
        elif none == "skip" or (none is None and rec.op == Action.DELETE):
            skipped.append(issue("NOT_FOUND", msg))
        else:
            invalid.append(issue("NOT_FOUND", msg))
        return
    rec.record_id = ids[0]
    if rec.op == Action.UPSERT:
        rec.op = Action.UPDATE
        for b in match_bindings:
            if not b.attr.is_valid_for_update:
                rec.body.pop(b.body_key, None)
    kept.append(rec)


def record_ident(rec: Record, pending: dict[int, tuple[Any, ...]] | None = None) -> str | None:
    """What makes two rows address the same record (lower-cased), or None when unknown:
    the record id or key path, or the match values of a row awaiting a pre-lookup."""
    if pending and rec.row in pending:
        return ("match:" + repr(pending[rec.row])).lower()
    ident = rec.record_id or rec.key_path
    return ident.lower() if ident is not None else None


def dedupe(
    records: list[Record],
    pending: dict[int, tuple[Any, ...]] | None = None,
    policy: str = "error",
    row_offset: int = 0,
) -> tuple[list[Record], list[RowIssue], list[RowIssue]]:
    """Handle rows that address a record already addressed by another row.

    UpsertMultiple fails the whole request on duplicate keys and UpdateMultiple silently
    drops later duplicates, so neither is safe to send. Rows awaiting a pre-lookup are
    compared by their match values. policy: error (later rows invalid), first (later rows
    skipped), last (earlier rows skipped). Returns kept, invalid and skipped rows.
    """
    pending = pending or {}
    seen: dict[str, Record] = {}
    order: list[Record | None] = []
    pos: dict[int, int] = {}
    invalid: list[RowIssue] = []
    skipped: list[RowIssue] = []
    for rec in records:
        ident = record_ident(rec, pending)
        if ident is None:
            order.append(rec)
            continue
        prev = seen.get(ident)
        if prev is None:
            seen[ident] = rec
            pos[rec.row] = len(order)
            order.append(rec)
            continue
        if policy == "last":
            skipped.append(
                RowIssue(
                    row=prev.row,
                    code="DUPLICATE_KEY",
                    message=f"same record as row {rec.row + row_offset} ({rec.match_key}); "
                    "keeping the last",
                    match_key=prev.match_key,
                )
            )
            order[pos.pop(prev.row)] = None
            seen[ident] = rec
            pos[rec.row] = len(order)
            order.append(rec)
            continue
        issue = RowIssue(
            row=rec.row,
            code="DUPLICATE_KEY",
            message=f"same record as row {prev.row + row_offset} ({rec.match_key})",
            match_key=rec.match_key,
        )
        (skipped if policy == "first" else invalid).append(issue)
    return [r for r in order if r is not None], invalid, skipped
