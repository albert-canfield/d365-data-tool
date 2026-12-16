"""Short descriptions, accepted formats and examples for form fields (`help/fields.yaml`).

Keys are dotted paths: `<prefix>.<field>`, where the prefix names the model (`job`,
`source.csv`, `destination.dataverse`, `step.transform.lookup`, `flow.task.foreach`,
`schedule`, ...) and nested model fields add their key (`destination.dataverse.match.fields`).
A lookup falls back to the family (the prefix without its type: `source.<field>`,
`flow.task.<field>`) and then to `common.<field>`.

An entry:

    job.vars:
      text: Values steps read as :name in SQL and @name in expressions.
      format: A mapping, one `name: value` per line.
      examples:
        - label: Dates and a limit
          value: {since: '2024-01-01', batch: 500}
      check: expression     # how a test checks string examples (expression, flow_expression,
                            # cron, fetchxml); values are also validated against the field type
      docs: /help/queries#sql   # longer documentation
      hint: a mapping, e.g. since: 2024-01-01   # inline error hint (default: format + example)

Examples are plain YAML values; `example_text(value, kind)` writes them the way the form
widget takes them (one per line, `name = value`, comma-separated, YAML or plain text).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).parent
FIELDS_FILE = HERE / "help" / "fields.yaml"
MAX_WORDS = 16


@dataclass(frozen=True)
class Example:
    value: Any
    label: str = ""


@dataclass(frozen=True)
class FieldHelp:
    key: str
    text: str = ""
    format: str = ""
    examples: tuple[Example, ...] = ()
    docs: str = ""
    check: str = ""
    hint: str = ""
    details: str = ""

    @property
    def has_popover(self) -> bool:
        return bool(self.format or self.examples)

    def examples_as(self, kind: str = "text") -> list[tuple[str, str]]:
        """(label, text as typed into a `kind` widget) per example."""
        return [(e.label, example_text(e.value, kind)) for e in self.examples]

    def inline_hint(self, kind: str = "text") -> str:
        """'Expected <format>, e.g. <example>' for an error message next to the field."""
        if self.hint:
            return self.hint
        fmt = self.format.rstrip(".")
        if fmt:
            fmt = fmt[0].lower() + fmt[1:]
        ex = one_line(self.examples[0].value, kind) if self.examples else ""
        if fmt and ex:
            return f"Expected {fmt}, e.g. {ex}"
        if fmt:
            return f"Expected {fmt}"
        return f"e.g. {ex}" if ex else ""


def example_text(value: Any, kind: str = "text") -> str:
    """An example value written the way a widget of `kind` takes it."""
    if isinstance(value, str):
        return value.rstrip("\n")
    if kind == "lines" and isinstance(value, list):
        return "\n".join(str(x) for x in value)
    if kind == "strlist" and isinstance(value, list):
        return ", ".join(str(x) for x in value)
    if kind == "kv" and isinstance(value, dict):
        return "\n".join(f"{k} = {v}" for k, v in value.items())
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=4096).rstrip()


def one_line(value: Any, kind: str = "text") -> str:
    """A short single-line form of an example, for error messages."""
    if isinstance(value, str):
        first = value.strip().split("\n")[0]
        return first if len(first) <= 80 else first[:77] + "..."
    if kind == "kv" and isinstance(value, dict):
        return "; ".join(f"{k} = {v}" for k, v in value.items())
    if kind == "strlist" and isinstance(value, list):
        return ", ".join(str(x) for x in value)
    text = yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=4096).strip()
    return text if len(text) <= 100 else text[:97] + "..."


def short(description: str | None) -> str:
    """The first sentence of a model field description."""
    if not description:
        return ""
    text = description.strip().replace("`", "")
    first = re.split(r"(?<!e\.g\.)(?<!i\.e\.)(?<=[.!?])\s+(?=[A-Z'(])", text, maxsplit=1)[0]
    return first.strip()


def words(text: str) -> int:
    return len(text.split())


def _entry(key: str, raw: Any) -> FieldHelp:
    if isinstance(raw, str):
        return FieldHelp(key=key, text=raw)
    if not isinstance(raw, dict):
        raise ValueError(f"fields.yaml: {key}: expected a mapping or a text")
    unknown = set(raw) - {"text", "format", "examples", "docs", "check", "hint", "details"}
    if unknown:
        raise ValueError(f"fields.yaml: {key}: unknown keys {', '.join(sorted(unknown))}")
    exs = []
    for ex in raw.get("examples") or []:
        if isinstance(ex, dict) and "value" in ex:
            exs.append(Example(value=ex["value"], label=str(ex.get("label") or "")))
        else:
            exs.append(Example(value=ex))
    return FieldHelp(
        key=key,
        text=str(raw.get("text") or "").strip(),
        format=str(raw.get("format") or "").strip(),
        examples=tuple(exs),
        docs=str(raw.get("docs") or ""),
        check=str(raw.get("check") or ""),
        hint=str(raw.get("hint") or ""),
        details=str(raw.get("details") or "").strip(),
    )


def entries() -> dict[str, FieldHelp]:
    """Every entry of help/fields.yaml (read again when the file changes)."""
    try:
        stamp = FIELDS_FILE.stat().st_mtime_ns
    except OSError:
        stamp = 0
    return _load(stamp)


@lru_cache(maxsize=1)
def _load(stamp: int) -> dict[str, FieldHelp]:
    data = yaml.safe_load(FIELDS_FILE.read_text(encoding="utf-8")) or {}
    return {str(k): _entry(str(k), v) for k, v in data.items()}


def candidates(key: str, family: str | None = None) -> list[str]:
    """Keys tried for `key`, most specific first. `family`: the prefix part that may be
    shortened (e.g. 'source.csv' in 'source.csv.auth.params')."""
    out = [key]
    if family and key.startswith(family + "."):
        rest = key[len(family) + 1 :]
        parent = family.rsplit(".", 1)[0] if "." in family else ""
        if parent:
            out.append(f"{parent}.{rest}")
        out.append(f"common.{rest}")
    elif "." in key:
        out.append("common." + key.split(".", 1)[1])
    return list(dict.fromkeys(out))


def help_for(key: str, family: str | None = None) -> FieldHelp | None:
    """The entry for `key` (with family / common fallbacks), or None."""
    data = entries()
    for k in candidates(key, family):
        if k in data:
            return data[k]
    return None


def resolve(
    key: str, family: str | None = None, description: str | None = None
) -> tuple[FieldHelp | None, str]:
    """(entry, the one-line description shown under the label).

    The description comes from the field's own or its family's entry, else the model's
    description when it is short, else a `common.` entry, else the model description's
    first sentence. When the model's description says more than the line shown, the entry
    carries it as `details` for the popover."""
    entry = help_for(key, family)
    model = short(description)
    if entry and entry.text and not entry.key.startswith("common."):
        text = entry.text
    elif model and words(model) <= MAX_WORDS:
        text = model
    elif entry and entry.text:
        text = entry.text
    else:
        text = model
    full = (description or "").strip()
    if entry is not None and full and full != text and not entry.details:
        entry = replace(entry, details=full)
    return entry, text


def model_prefix(model: type) -> str | None:
    """The help prefix for a model class (`source.csv`, `flow.task.foreach`, ...)."""
    return _prefixes().get(model)


@lru_cache(maxsize=1)
def _prefixes() -> dict[type, str]:
    from d365tool.jobs import models as m
    from d365tool.jobs import transforms as tr
    from d365tool.jobs.flow_models import TASK_MODELS, Flow, VarSpec

    out: dict[type, str] = {
        m.Job: "job",
        m.Step: "step",
        m.FileAction: "post",
        m.Check: "check",
        tr.ScriptStep: "step.script",
        m.CsvSource: "source.csv",
        m.XlsxSource: "source.xlsx",
        m.ParquetSource: "source.parquet",
        m.JsonSource: "source.json",
        m.XmlSource: "source.xml",
        m.DataverseSource: "source.dataverse",
        m.DataverseChangesSource: "source.dataverse_changes",
        m.DataverseAuditSource: "source.dataverse_audit",
        m.DataverseMetadataSource: "source.dataverse_metadata",
        m.DataverseFilesSource: "source.dataverse_files",
        m.SqlServerSource: "source.sqlserver",
        m.DbSource: "source.db",
        m.HttpSource: "source.http",
        m.ODataSource: "source.odata",
        m.DataverseDestination: "destination.dataverse",
        m.FileDestination: "destination.file",
        m.XmlDestination: "destination.xml",
        m.SqlServerDestination: "destination.sqlserver",
        m.DbDestination: "destination.db",
        m.HttpDestination: "destination.http",
        m.EmailDestination: "destination.email",
        m.ODataDestination: "destination.odata",
        Flow: "flow",
        VarSpec: "flow.var",
    }
    for t, model in tr.TRANSFORM_MODELS.items():
        out.setdefault(model, f"step.transform.{t}")
    for t, model in TASK_MODELS.items():
        out[model] = f"flow.task.{t}"
    return out


@dataclass
class Popover:
    """What the popover template needs, ready to render."""

    id: str
    title: str
    entry: FieldHelp
    kind: str = "text"
    target: str = ""
    examples: list[tuple[str, str]] = field(default_factory=list)


def popover(
    key: str, target: str = "", kind: str = "text", title: str = "", entry: FieldHelp | None = None
) -> Popover | None:
    """Popover data for a hand-written form field (None when the entry has no format)."""
    h = entry or help_for(key)
    if h is None or not h.has_popover:
        return None
    pid = "fh-" + re.sub(r"[^A-Za-z0-9_-]+", "-", target or key)
    return Popover(
        id=pid,
        title=title or key.rsplit(".", 1)[-1].replace("_", " ").capitalize(),
        entry=h,
        kind=kind,
        target=target,
        examples=h.examples_as(kind),
    )


def note(key: str) -> str:
    """The one-line description for a hand-written form field."""
    h = help_for(key)
    return h.text if h else ""
