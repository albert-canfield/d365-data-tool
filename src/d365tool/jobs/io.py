"""Load and dump job YAML.

`load_job` / `dump_job` are the plain path (PyYAML): the runner, the importer and the CLI
use them. `JobDocument` is the editing path (ruamel.yaml round-trip): it changes parts of
a job file while keeping comments, key order and the formatting of everything it doesn't
touch, validates the result with the same parser the runner uses, and writes atomically
with a `.bak` of the previous version.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import LiteralScalarString

from d365tool.jobs.models import BoolWord, Job
from d365tool.oscompat import replace_file


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, data: str) -> yaml.Node:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_Dumper.add_representer(str, _str)


def job_to_dict(job: Job) -> dict[str, Any]:
    return job.model_dump(mode="json", by_alias=True, exclude_defaults=True)


def dump_job(job: Job, header: str | None = None) -> str:
    """YAML text for a job; `header` lines are written as leading comments."""
    body = yaml.dump(
        job_to_dict(job),
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        width=4096,
        default_flow_style=False,
    )
    if not header:
        return body
    lines = [f"# {line}".rstrip() for line in header.splitlines()]
    return "\n".join(lines) + "\n\n" + body


class JobLoader(yaml.SafeLoader):
    """YAML 1.2 booleans: only true / false. `yes`, `no`, `on`, `off` stay text, so names
    like these load as names (YAML 1.1 would make them booleans); the job model reads
    yes / no / on / off as booleans where a value, not a name, is expected."""


JobLoader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:bool"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
JobLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)
_WORD_TAG = "tag:d365tool,2026:yaml11-bool"
JobLoader.add_implicit_resolver(
    _WORD_TAG, re.compile(r"^(?:yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF)$"), list("yYnNoO")
)
JobLoader.add_constructor(_WORD_TAG, lambda loader, node: BoolWord(loader.construct_scalar(node)))


def yaml_load(text: str) -> Any:
    """Parse job YAML (YAML 1.2 booleans, see `JobLoader`)."""
    return yaml.load(text, Loader=JobLoader)  # noqa: S506 - JobLoader is a SafeLoader


def load_job(source: str | Path) -> Job:
    """Parse and validate a job from a path or YAML text."""
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source):
        p = Path(source)
        if p.suffix.lower() in (".yaml", ".yml") or p.exists():
            source = p.read_text(encoding="utf-8")
    data = yaml_load(source)
    if not isinstance(data, dict):
        raise ValueError("a job file must be a YAML mapping")
    return Job.model_validate(data)


# Round-trip editing


_SEQ_RE = re.compile(r"^( *)- ")
_KEY_RE = re.compile(r"^( *)[^\s#-][^#]*:\s*(#.*)?$")


def detect_indent(text: str) -> tuple[int, int, int]:
    """(mapping, sequence, offset) indentation used by `text`, for ruamel's emitter."""
    mapping, offset = 2, 0
    prev_key: int | None = None
    found_map = found_seq = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        seq = _SEQ_RE.match(line)
        if seq and prev_key is not None and not found_seq:
            offset = max(len(seq.group(1)) - prev_key, 0)
            found_seq = True
        elif prev_key is not None and not seq and indent > prev_key and not found_map:
            mapping = indent - prev_key
            found_map = True
        prev_key = indent if _KEY_RE.match(line) and not seq else None
        if found_map and found_seq:
            break
    return mapping, max(offset + 2, mapping), offset


def _yaml(text: str = "") -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096
    m, s, o = detect_indent(text)
    y.indent(mapping=m, sequence=s, offset=o)
    return y


def to_plain(node: Any) -> Any:
    """ruamel containers and scalars as plain dicts, lists, str, int, float, bool."""
    if isinstance(node, Mapping):
        return {str(k): to_plain(v) for k, v in node.items()}
    if isinstance(node, list | tuple):
        return [to_plain(v) for v in node]
    if isinstance(node, bool) or node is None:
        return node
    if isinstance(node, str):
        return str(node)
    if isinstance(node, int):
        return int(node)
    if isinstance(node, float):
        return float(node)
    return node


def to_yaml_value(v: Any) -> Any:
    """A plain value as ruamel nodes (multi-line strings as `|` blocks)."""
    if isinstance(v, Mapping):
        m = CommentedMap()
        for k, x in v.items():
            m[k] = to_yaml_value(x)
        return m
    if isinstance(v, list | tuple):
        s = CommentedSeq()
        s.extend(to_yaml_value(x) for x in v)
        return s
    if isinstance(v, str) and "\n" in v:
        return LiteralScalarString(v)
    return v


def _same(a: Any, b: Any) -> bool:
    return type(to_plain(a)) is type(to_plain(b)) and to_plain(a) == to_plain(b)


def merge_value(old: Any, new: Any) -> Any:
    """`new` with as much of `old`'s formatting (comments, styles, order) kept as possible."""
    if _same(old, new):
        return old
    if isinstance(old, CommentedMap) and isinstance(new, Mapping):
        merge_into(old, new, remove=[k for k in old if k not in new])
        return old
    if isinstance(old, CommentedSeq) and isinstance(new, list) and len(old) == len(new):
        for i, x in enumerate(new):
            old[i] = merge_value(old[i], x)
        return old
    return to_yaml_value(new)


def _pop_tail_comment(node: Any) -> Any:
    """Detach the comment that follows a block container's last entry.

    ruamel attaches a comment line written before the next key to the previous entry's
    deepest last value; it has to move when entries are appended or removed."""
    if isinstance(node, CommentedMap) and node and not node.fa.flow_style():
        last = list(node)[-1]
        inner = _pop_tail_comment(node[last])
        if inner is not None:
            return inner
        tok = node.ca.items.get(last)
        if tok and len(tok) > 2 and tok[2] is not None:
            c, tok[2] = tok[2], None
            return c
    elif isinstance(node, CommentedSeq) and node and not node.fa.flow_style():
        last = len(node) - 1
        inner = _pop_tail_comment(node[last])
        if inner is not None:
            return inner
        tok = node.ca.items.get(last)
        if tok and tok[0] is not None:
            c, tok[0] = tok[0], None
            return c
    return None


def _put_tail_comment(node: CommentedMap, comment: Any) -> None:
    if comment is None or not node:
        return
    last = list(node)[-1]
    value = node[last]
    if isinstance(value, CommentedMap) and value and not value.fa.flow_style():
        _put_tail_comment(value, comment)
        return
    entry = node.ca.items.setdefault(last, [None, None, None, None])
    entry[2] = comment


def merge_into(node: CommentedMap, new: Mapping[str, Any], remove: Iterable[str] = ()) -> None:
    """Set `new`'s keys on `node` in place (existing keys keep their position) and delete
    `remove` keys that `new` doesn't have."""
    remove = [k for k in remove if k in node and k not in new]
    adding = [k for k in new if k not in node]
    tail = _pop_tail_comment(node) if adding or remove else None
    for k, v in new.items():
        if k in node:
            node[k] = merge_value(node[k], v)
        else:
            node[k] = to_yaml_value(v)
    for k in remove:
        del node[k]
    _put_tail_comment(node, tail)


def append_item(seq: CommentedSeq, value: Any) -> Any:
    """Append to a sequence, keeping a comment that followed its last item at the end."""
    tail = _pop_tail_comment(seq)
    item = to_yaml_value(value)
    seq.append(item)
    if tail is not None:
        if isinstance(item, CommentedMap):
            _put_tail_comment(item, tail)
        else:
            seq.ca.items.setdefault(len(seq) - 1, [None, None, None, None])[0] = tail
    return item


def rename_key(node: CommentedMap, old: str, new: str) -> None:
    """Rename a mapping key in place, keeping its position and comments."""
    if old == new:
        return
    if new in node:
        raise ValueError(f"'{new}' already exists")
    keys = list(node)
    pos = keys.index(old)
    value = node.pop(old)
    comment = node.ca.items.pop(old, None)
    node.insert(pos, new, value)
    if comment is not None:
        node.ca.items[new] = comment


class JobDocument:
    """A job file opened for editing; `doc` is the ruamel tree."""

    def __init__(self, text: str, path: Path | None = None):
        self.path = path
        self.original = text
        self._yaml = _yaml(text)
        doc = self._yaml.load(text) if text.strip() else CommentedMap()
        if not isinstance(doc, CommentedMap):
            raise ValueError("a job file must be a YAML mapping")
        self.doc: CommentedMap = doc

    @classmethod
    def open(cls, path: Path) -> JobDocument:
        return cls(path.read_text(encoding="utf-8"), path)

    @classmethod
    def new(cls, data: Mapping[str, Any], path: Path | None = None) -> JobDocument:
        d = cls("", path)
        merge_into(d.doc, data)
        return d

    def text(self) -> str:
        buf = io.StringIO()
        self._yaml.dump(self.doc, buf)
        return buf.getvalue()

    def plain(self) -> dict[str, Any]:
        return to_plain(self.doc)

    def job(self) -> Job:
        """Validate the current tree exactly as the runner will read it."""
        return load_job(self.text())

    def section(self, key: str, kind: type) -> Any:
        """The `sources` mapping or `steps` / `destinations` list, created when missing."""
        cur = self.doc.get(key)
        if not isinstance(cur, kind):
            cur = CommentedMap() if kind is CommentedMap else CommentedSeq()
            self.doc[key] = cur
        if not cur:
            cur.fa.set_block_style()
        return cur

    def save(self, path: Path | None = None, *, backup: bool = True) -> Job:
        """Validate, then write atomically; the previous file is kept as `<name>.bak`."""
        target = path or self.path
        if target is None:
            raise ValueError("no path to save to")
        text = self.text()
        job = load_job(text)
        write_text_atomic(target, text, backup=backup)
        self.path = target
        self.original = text
        return job


def write_text_atomic(path: Path, text: str, *, backup: bool = True) -> None:
    """Write through a temporary file; the replaced content is kept as `<name>.bak` and as a
    version in `.d365-history/` (see `d365tool.jobs.history`)."""
    from d365tool.jobs import history

    path.parent.mkdir(parents=True, exist_ok=True)
    old = history.snapshot(path)
    if backup and old is not None:
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    history.record_change(path, old, text.encode("utf-8"))
