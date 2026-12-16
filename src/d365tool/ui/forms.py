"""HTML form fields generated from the job's pydantic models, and parsing them back.

Widgets follow the field's type, so fields added to the models show up without UI
changes: bool -> checkbox, int -> number, Literal / Enum -> select, list[str] -> one per
line, nested model -> fieldset, anything else -> a small YAML box.
"""

from __future__ import annotations

import inspect
import types
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import yaml
from pydantic import BaseModel
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from d365tool.ui import fieldhelp

CODE_FIELDS = {"sql", "fetchxml", "when", "expression", "original", "code"}
PROSE_FIELDS = {"description", "reason"}
USE = "__use"


@dataclass
class FormField:
    key: str  # YAML key (alias when there is one)
    name: str  # HTML input name
    kind: str
    label: str
    help: str | None = None
    required: bool = False
    default: Any = None
    choices: list[str] = field(default_factory=list)
    children: list[FormField] = field(default_factory=list)
    optional: bool = False
    present: bool = False  # optional nested model: set in the file
    value: Any = None
    text: str = ""
    selected: list[str] = field(default_factory=list)
    checked: bool = False
    help_key: str | None = None  # key in help/fields.yaml (see ui.fieldhelp)
    fhelp: fieldhelp.FieldHelp | None = None  # format and examples for the "?" popover


def _unwrap(ann: Any) -> tuple[Any, bool]:
    """(annotation without Optional / Annotated, whether None is allowed)."""
    optional = False
    while True:
        origin = get_origin(ann)
        if origin is Annotated:
            ann = get_args(ann)[0]
            continue
        if origin in (Union, types.UnionType):
            args = [a for a in get_args(ann) if a is not type(None)]
            if len(args) < len(get_args(ann)):
                optional = True
            if len(args) == 1:
                ann = args[0]
                continue
            return Union[tuple(args)], optional  # noqa: UP007
        return ann, optional


def _is_model(ann: Any) -> bool:
    return inspect.isclass(ann) and issubclass(ann, BaseModel)


def _literal_values(ann: Any) -> list[str] | None:
    if get_origin(ann) is Literal:
        return [str(a) for a in get_args(ann)]
    if inspect.isclass(ann) and issubclass(ann, Enum):
        return [str(e.value) for e in ann]
    return None


def field_kind(key: str, ann: Any) -> tuple[str, list[str]]:
    ann, _ = _unwrap(ann)
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        args = list(get_args(ann))
        if str in args and any(get_origin(a) is list for a in args) and len(args) == 2:
            return "strlist", []
        lits = [v for a in args for v in (_literal_values(a) or [])]
        if lits and all(_literal_values(a) is not None or a is int for a in args):
            return "litint", lits
        if all(a in (str, int, float, bool) for a in args):
            return "scalar", []
        return "yaml", []
    if ann is bool:
        return "bool", []
    if ann is int:
        return "int", []
    if ann is float:
        return "float", []
    if ann is str:
        if key in CODE_FIELDS:
            return "code", []
        return ("prose" if key in PROSE_FIELDS else "text"), []
    lits = _literal_values(ann)
    if lits is not None:
        return "select", lits
    if _is_model(ann):
        return "model", []
    if origin is list:
        (item,) = get_args(ann) or (Any,)
        if item is str:
            return "lines", []
        lits = _literal_values(_unwrap(item)[0])
        if lits is not None:
            return "multi", lits
        return "yaml", []
    if origin is dict and get_args(ann) == (str, str):
        return "kv", []
    return "yaml", []


def _default(info: FieldInfo) -> Any:
    if info.default is not PydanticUndefined:
        v = info.default
    elif info.default_factory is not None:
        v = info.default_factory()  # type: ignore[call-arg]
    else:
        return None
    if isinstance(v, BaseModel):
        return v.model_dump(mode="json", by_alias=True)
    if isinstance(v, Enum):
        return v.value
    if isinstance(v, list):
        return [x.value if isinstance(x, Enum) else x for x in v]
    return v


def _label(key: str) -> str:
    return key.replace("_", " ").capitalize()


def _yaml_text(v: Any) -> str:
    if v is None or v == {} or v == []:
        return ""
    return yaml.safe_dump(v, sort_keys=False, allow_unicode=True, width=4096).rstrip()


def describe(
    model: type[BaseModel],
    raw: dict[str, Any] | None,
    prefix: str = "",
    skip: set[str] = frozenset(),
    *,
    help_prefix: str | None = None,
    help_family: str | None = None,
) -> list[FormField]:
    """Form fields for `model`, filled from the plain YAML data `raw`.

    Each field gets its help (`help_key` `<help_prefix>.<key>`, one-line `help`, `fhelp`);
    `help_prefix` defaults to the model's registered prefix (`fieldhelp.model_prefix`), and
    "" turns help lookups off. `help_family` is the prefix fallbacks may shorten."""
    raw = raw if isinstance(raw, dict) else {}
    hp, fam = _help_prefix(model, help_prefix, help_family)
    out = []
    for attr, info in model.model_fields.items():
        key = info.alias or attr
        if key in skip or attr in skip:
            continue
        kind, choices = field_kind(key, info.annotation)
        _, optional = _unwrap(info.annotation)
        name = prefix + key
        hkey = f"{hp}.{key}" if hp else None
        entry, text = (
            fieldhelp.resolve(hkey, fam, info.description) if hkey else (None, info.description)
        )
        ff = FormField(
            key=key,
            name=name,
            kind=kind,
            label=_label(key),
            help=text or None,
            help_key=hkey,
            fhelp=entry,
            required=info.is_required(),
            default=_default(info),
            choices=choices,
            optional=optional,
        )
        present = key in raw
        v = raw.get(key, ff.default)
        ff.value = v
        if kind == "model":
            sub, _ = _unwrap(info.annotation)
            ff.present = present and v is not None
            ff.children = describe(
                sub,
                v if isinstance(v, dict) else {},
                prefix=name + ".",
                help_prefix=hkey or "",
                help_family=fam,
            )
        elif kind == "bool":
            ff.checked = bool(v)
        elif kind in ("select", "litint"):
            ff.selected = [] if v is None else [str(v)]
            ff.text = "" if v is None else str(v)
        elif kind == "multi":
            ff.selected = [str(x) for x in (v or [])]
        elif kind == "lines":
            ff.text = "\n".join(str(x) for x in (v or []))
        elif kind == "strlist":
            ff.text = (
                ", ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))
            )
        elif kind == "kv":
            ff.text = "\n".join(f"{k} = {x}" for k, x in (v or {}).items())
        elif kind == "yaml":
            ff.text = _yaml_text(v)
        else:
            ff.text = "" if v is None else str(v)
        out.append(ff)
    return out


def _help_prefix(
    model: type[BaseModel], help_prefix: str | None, help_family: str | None
) -> tuple[str, str | None]:
    hp = fieldhelp.model_prefix(model) if help_prefix is None else help_prefix
    hp = hp or ""
    return hp, (help_family if help_family is not None else hp or None)


def _with_hint(msg: str, hkey: str | None, fam: str | None, kind: str) -> str:
    """`msg` plus the field's expected format, e.g. 'Expected a list of names, e.g. ...'."""
    entry = fieldhelp.help_for(hkey, fam) if hkey else None
    hint = entry.inline_hint(kind) if entry is not None else ""
    if not hint or hint in msg:
        return msg
    return f"{msg.rstrip('.')}. {hint}"


class FormErrors(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _get(form: Any, name: str) -> str | None:
    v = form.get(name)
    return None if v is None else str(v)


def _getlist(form: Any, name: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(x) for x in form.getlist(name)]
    v = form.get(name)
    return [] if v is None else v if isinstance(v, list) else [str(v)]


def parse(
    model: type[BaseModel],
    form: Any,
    existing: dict[str, Any] | None,
    prefix: str = "",
    skip: set[str] = frozenset(),
    *,
    help_prefix: str | None = None,
    help_family: str | None = None,
) -> tuple[dict[str, Any], set[str]]:
    """(new values, keys the form manages). A managed key missing from the values is to be
    removed. Values equal to the model default are left out unless the file had the key.
    Errors name the field and add its expected format from the field help."""
    existing = existing if isinstance(existing, dict) else {}
    hp, fam = _help_prefix(model, help_prefix, help_family)
    errors: list[str] = []
    out: dict[str, Any] = {}
    managed: set[str] = set()
    for attr, info in model.model_fields.items():
        key = info.alias or attr
        if key in skip or attr in skip:
            continue
        name = prefix + key
        kind, choices = field_kind(key, info.annotation)
        managed.add(key)
        hkey = f"{hp}.{key}" if hp else None
        try:
            v = _parse_one(kind, choices, info, form, name, existing.get(key), hkey or "", fam)
        except FormErrors as e:
            errors += e.errors
            continue
        except ValueError as e:
            errors.append(_with_hint(f"{name}: {e}", hkey, fam, kind))
            continue
        if v is None:
            continue
        if key not in existing and (v == _default(info) or (kind == "model" and v == {})):
            continue
        out[key] = v
    if errors:
        raise FormErrors(errors)
    return out, managed


def _parse_one(
    kind: str,
    choices: list[str],
    info: FieldInfo,
    form: Any,
    name: str,
    old: Any,
    help_key: str = "",
    help_family: str | None = None,
) -> Any:
    if kind == "model":
        sub, optional = _unwrap(info.annotation)
        if optional and "1" not in _getlist(form, name + "." + USE):
            return None
        vals, _ = parse(
            sub,
            form,
            old if isinstance(old, dict) else {},
            prefix=name + ".",
            help_prefix=help_key,
            help_family=help_family,
        )
        return vals
    if kind == "bool":
        return "1" in _getlist(form, name)
    if kind == "multi":
        if name not in form:
            return old
        return [c for c in _getlist(form, name) if c in choices]
    raw = _get(form, name)
    if raw is None:
        return old
    text = raw.replace("\r\n", "\n")
    if kind in ("code", "prose", "text"):
        if kind == "text":
            text = text.strip()
        else:
            text = "\n".join(line.rstrip() for line in text.strip("\n").split("\n"))
        return text if text.strip() else None
    text = text.strip()
    if not text:
        return None
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    if kind == "select":
        if text not in choices:
            raise ValueError(f"choose one of {', '.join(choices)}")
        return text
    if kind == "litint":
        if text in choices:
            return text
        return int(text)
    if kind == "scalar":
        v = yaml.safe_load(text)
        return v if isinstance(v, str | int | float | bool) else text
    if kind == "lines":
        return [x.strip() for x in text.split("\n") if x.strip()]
    if kind == "strlist":
        parts = [x.strip() for x in text.split(",") if x.strip()]
        return parts[0] if len(parts) == 1 else parts or None
    if kind == "kv":
        out = {}
        for line in text.split("\n"):
            if not line.strip():
                continue
            k, sep, v = line.partition("=")
            if not sep:
                raise ValueError(f"expected 'name = value', got '{line.strip()}'")
            out[k.strip()] = v.strip()
        return out
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"not valid YAML: {str(e).splitlines()[0]}") from None
