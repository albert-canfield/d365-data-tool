"""XML files as tables (stdlib ElementTree). Documents declaring entities are refused,
and external entities are never fetched."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


class XmlFileError(ValueError):
    pass


_DECL = re.compile(rb"<!ENTITY", re.I)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if tag.startswith("{") else tag.split(":")[-1]


def parse(path: Path, encoding: str | None = None) -> ET.Element:
    if not path.exists():
        raise XmlFileError(f"{path}: no such file")
    data = path.read_bytes()
    if _DECL.search(data):
        raise XmlFileError(f"{path}: entity declarations are not allowed in XML input")
    parser = ET.XMLParser(encoding=encoding) if encoding else ET.XMLParser()
    try:
        parser.feed(data)
        return parser.close()
    except ET.ParseError as e:
        raise XmlFileError(f"{path}: not well-formed XML ({e})") from None


def _flatten(el: ET.Element, prefix: str, sep: str, row: dict[str, Any]) -> None:
    def put(key: str, value: Any) -> None:
        if key in row:
            cur = row[key]
            row[key] = [*cur, value] if isinstance(cur, list) else [cur, value]
        else:
            row[key] = value

    for k, v in el.attrib.items():
        put(f"{prefix}{sep}{_local(k)}" if prefix else _local(k), v)
    children = list(el)
    text = (el.text or "").strip()
    if not children:
        if prefix:
            if text or not el.attrib:
                put(prefix, text or None)
        elif text:
            put("_text", text)
        return
    for c in children:
        name = _local(c.tag) if isinstance(c.tag, str) else None
        if name is None:
            continue
        _flatten(c, f"{prefix}{sep}{name}" if prefix else name, sep, row)


def records(root: ET.Element, path: str | None, namespaces: dict[str, str]) -> list[ET.Element]:
    if not path:
        return [c for c in root if isinstance(c.tag, str)]
    p = path.strip()
    if p.startswith("//"):
        p = "." + p
    elif p.startswith("/"):
        p = p[1:]
        first, _, rest = p.partition("/")
        if _local(first) != _local(root.tag):
            return []
        p = rest or "."
    else:
        first, _, rest = p.partition("/")
        if rest and _local(first) == _local(root.tag) and root.find(first, namespaces) is None:
            p = rest
    try:
        return list(root.iterfind(p, namespaces))
    except (SyntaxError, KeyError) as e:
        raise XmlFileError(f"records '{path}': {e}") from None


def read_xml(
    path: Path,
    *,
    records_path: str | None = None,
    namespaces: dict[str, str] | None = None,
    separator: str = "_",
    columns: list[str] | None = None,
    encoding: str | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    root = parse(path, encoding)
    rows: list[dict[str, Any]] = []
    seen: dict[str, None] = {}
    for el in records(root, records_path, namespaces or {}):
        row: dict[str, Any] = {}
        _flatten(el, "", separator, row)
        for k, v in row.items():
            if isinstance(v, list):
                row[k] = json.dumps(v, ensure_ascii=False)
            seen.setdefault(k, None)
        rows.append(row)
    cols = list(seen)
    if columns:
        low = {c.lower(): c for c in cols}
        cols = [low.get(c.lower(), c) for c in columns]
    return cols, [{c: r.get(c) for c in cols} for r in rows]


_PLAIN = re.compile(r"^[A-Za-z_][\w.\-]*$")


def _stream_path(path: str | None, namespaces: dict[str, str] | None) -> list[str] | None:
    """The element names under the root that `records` selects, when it is a plain path
    a streaming parse can follow: None for anything else (predicates, wildcards, `//`,
    prefixes, namespaces)."""
    if namespaces:
        return None
    if not path:
        return []
    p = path.strip()
    if p.startswith("//") or any(c in p for c in "[]@*:()"):
        return None
    absolute = p.startswith("/")
    parts = [x for x in p.strip("/").split("/")]
    if not parts or not all(_PLAIN.match(x) for x in parts):
        return None
    if absolute:
        return ["/", *parts] if len(parts) > 1 else None
    return parts


def _no_entities(path: Path) -> None:
    tail = b""
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            if _DECL.search(tail + chunk):
                raise XmlFileError(f"{path}: entity declarations are not allowed in XML input")
            tail = chunk[-16:]


def iter_xml(
    path: Path,
    *,
    records_path: str | None = None,
    namespaces: dict[str, str] | None = None,
    separator: str = "_",
    columns: list[str] | None = None,
    encoding: str | None = None,
    size: int = 5000,
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    """`read_xml` in batches; at least one batch. The `records` path is followed with an
    incremental parse that drops each element once read (memory holds one batch); only
    paths outside the streamable subset (see `_compile`) parse the whole document."""
    steps = _stream_path(records_path, namespaces)
    if steps is None or (steps and steps[0] != "/" and len(steps) > 1):
        matcher = _matcher(path, records_path, namespaces or {}, encoding)
        if matcher is not None:
            yield from _iter_matching(path, matcher, separator, columns, encoding, size)
            return
        cols, rows = read_xml(
            path,
            records_path=records_path,
            namespaces=namespaces,
            separator=separator,
            columns=columns,
            encoding=encoding,
        )
        for start in range(0, len(rows), max(1, size)):
            yield cols, rows[start : start + size]
        if not rows:
            yield cols, []
        return
    if not path.exists():
        raise XmlFileError(f"{path}: no such file")
    _no_entities(path)
    parser = ET.XMLParser(encoding=encoding) if encoding else ET.XMLParser()
    rows: list[dict[str, Any]] = []
    seen: dict[str, None] = {}
    sent = False
    stack: list[ET.Element] = []

    def batch() -> tuple[list[str], list[dict[str, Any]]]:
        cols = list(seen)
        if columns:
            low = {c.lower(): c for c in cols}
            cols = [low.get(c.lower(), c) for c in columns]
        return cols, [{c: r.get(c) for c in cols} for r in rows]

    def matches() -> bool:
        # stack[0] is the root; a record sits at depth len(steps) (+1 for the root).
        if not steps:
            return len(stack) == 2
        if steps[0] == "/":
            want = steps[1:]
            if len(stack) != len(want):
                return False
            return all(_local(e.tag) == w for e, w in zip(stack, want, strict=True))
        return len(stack) == 2 and _local(stack[1].tag) == steps[0]

    try:
        for event, el in ET.iterparse(path, events=("start", "end"), parser=parser):
            if event == "start":
                stack.append(el)
                continue
            if isinstance(el.tag, str) and matches():
                row: dict[str, Any] = {}
                _flatten(el, "", separator, row)
                for k, v in row.items():
                    if isinstance(v, list):
                        row[k] = json.dumps(v, ensure_ascii=False)
                    seen.setdefault(k, None)
                rows.append(row)
                if len(stack) > 1:
                    stack[-2].remove(el)
                if len(rows) >= size:
                    yield batch()
                    rows, sent = [], True
            stack.pop()
    except ET.ParseError as e:
        raise XmlFileError(f"{path}: not well-formed XML ({e})") from None
    if rows or not sent:
        yield batch()


_POSITION = re.compile(r"(\d+)|last\(\)(?:-(\d+))?")
_PRED = re.compile(r"""^(@?)([^\s=!'"]+|\.)\s*(?:(!?=)\s*(['"])(.*)\4)?$""", re.S)


@dataclass
class _Pred:
    kind: str  # "attr", "child", "self", "pos" ([n]) or "last" ([last()], [last()-k])
    name: str  # attribute key or child tag ("." for self)
    op: str | None  # None: exists; "=" or "!="
    value: str | None  # n for "pos", k for "last"


@dataclass
class _Step:
    descendant: bool  # any depth below the previous step (`//`)
    tag: str  # "*", "{*}name", "{ns}*" or a full tag
    preds: list[_Pred]

    def tag_ok(self, tag: Any) -> bool:
        return _tag_ok(self.tag, tag)

    @property
    def last_offset(self) -> int | None:
        return next((int(p.value or 0) for p in self.preds if p.kind == "last"), None)

    def ok(self, el: ET.Element, full: bool, pos: int = 0) -> bool:
        """Whether `el` fits; predicates on content only count when `full` (`el` ended).
        `pos` is its position among the siblings with its tag; `[last()]` is left to the
        caller (it is only known once the parent ends)."""
        if not self.tag_ok(el.tag):
            return False
        for p in self.preds:
            if p.kind == "last":
                continue
            if p.kind == "pos":
                if pos != int(p.value or 0):
                    return False
            elif p.kind == "attr":
                got = el.get(p.name)
                if (p.op is None and got is None) or (p.op == "=" and got != p.value):
                    return False
                if p.op == "!=" and got == p.value:
                    return False
            elif full and not _content_ok(el, p):
                return False
        return True


def _tag_ok(want: str, tag: Any) -> bool:
    if not isinstance(tag, str):
        return False
    if want == "*":
        return True
    if want.startswith("{}"):
        return tag == want[2:]
    if want.startswith("{*}"):
        return _local(tag) == want[3:]
    if want.endswith("}*"):
        return tag.startswith(want[:-1])
    return tag == want


def _content_ok(el: ET.Element, p: _Pred) -> bool:
    if p.kind == "self":
        return ("".join(el.itertext()) == p.value) == (p.op == "=")
    kids = [c for c in el if _tag_ok(p.name, c.tag)]
    if p.op is None:
        return bool(kids)
    return any(("".join(c.itertext()) == p.value) == (p.op == "=") for c in kids)


class _Unstreamable(Exception):
    pass


def _segments(path: str) -> list[str]:
    """`path` split on `/`, except inside predicates, `{namespace}` and quotes."""
    out, cur, depth, quote = [], "", 0, ""
    for ch in path:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "/" and depth == 0:
            out.append(cur)
            cur = ""
            continue
        cur += ch
    out.append(cur)
    return out


def _resolve(name: str, namespaces: dict[str, str], attribute: bool = False) -> str:
    if name.startswith("{") or name == "*":
        return name
    if ":" in name:
        prefix, _, local = name.partition(":")
        if prefix not in namespaces:
            raise XmlFileError(f"records: prefix '{prefix}' is not in the namespaces map")
        return f"{{{namespaces[prefix]}}}{local}"
    if not attribute and namespaces.get(""):
        return f"{{{namespaces['']}}}{name}"
    return name


def _step(seg: str, descendant: bool, namespaces: dict[str, str]) -> _Step:
    head, _, tail = seg.partition("[")
    head = head.strip()
    if not head or head in (".", "..") or "(" in head:
        raise _Unstreamable
    preds: list[_Pred] = []
    tail = "[" + tail if tail else ""
    while tail:
        end = _segments_end(tail)
        body, tail = tail[1:end].strip(), tail[end + 1 :].strip()
        if tail and not tail.startswith("["):
            raise _Unstreamable
        position = _POSITION.fullmatch(body)
        if position:
            n, k = position.groups()
            if (n is not None and int(n) < 1) or (k is not None and int(k) < 1):
                raise _Unstreamable  # ElementPath refuses these; the whole read says why
            preds.append(_Pred("pos" if n else "last", "", None, n or k or "0"))
            continue
        m = _PRED.match(body)
        if not m:
            raise _Unstreamable  # other functions and the like
        at, name, op, _, value = m.groups()
        if at:
            preds.append(_Pred("attr", _resolve(name, namespaces, True), op, value))
        elif name == ".":
            if op is None:
                raise _Unstreamable
            preds.append(_Pred("self", ".", op, value))
        elif name.lstrip("-").isdigit() or any(c in name for c in "(/"):
            raise _Unstreamable
        else:
            preds.append(_Pred("child", _resolve(name, namespaces), op, value))
    return _Step(descendant, _resolve(head, namespaces), preds)


def _segments_end(text: str) -> int:
    """Index of the `]` closing the predicate that `text` starts with."""
    quote = ""
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "]":
            return i
    raise _Unstreamable


def _compile(path: str, namespaces: dict[str, str]) -> list[_Step]:
    """Steps for a relative ElementPath: names, `*`, `{ns}name`, `prefix:name`, `//`, `.`,
    and predicates on attributes (`[@a]`, `[@a='v']`, `[@a!='v']`) and positions (`[n]`),
    plus, on the last step only, on child elements or text (`[tag]`, `[tag='v']`,
    `[.='v']`) and the position from the end (`[last()]`, `[last()-k]`)."""
    steps: list[_Step] = []
    descendant = False
    for seg in _segments(path):
        if seg == "":
            if descendant or not steps and path.startswith("/"):
                raise _Unstreamable
            descendant = True
            continue
        if seg.strip() == ".":
            continue
        steps.append(_step(seg, descendant, namespaces))
        descendant = False
    if descendant or not steps:
        raise _Unstreamable
    if any(p.kind not in ("attr", "pos") for s in steps[:-1] for p in s.preds):
        raise _Unstreamable
    if sum(p.kind == "last" for p in steps[-1].preds) > 1:
        raise _Unstreamable
    return steps


@dataclass
class _Matcher:
    steps: list[_Step] | None  # None: the path selects nothing

    @property
    def last_offset(self) -> int | None:
        """k for a final `[last()-k]` (0 for `[last()]`); None without one."""
        return self.steps[-1].last_offset if self.steps else None

    def match(self, els: list[ET.Element], full: bool, positions: list[int]) -> bool:
        """Whether the last of `els` (the elements below the root, outermost first) is a
        record; `full` once it has ended (its content is complete). `positions` holds each
        one's position among its siblings with the same tag."""
        steps = self.steps
        if not steps or not els:
            return False
        last = len(els) - 1

        def go(i: int, j: int) -> bool:
            if i == len(steps):
                return j == len(els)
            st = steps[i]
            if st.descendant:
                return any(
                    st.ok(els[k], full and k == last, positions[k]) and go(i + 1, k + 1)
                    for k in range(j, len(els))
                )
            return (
                j < len(els)
                and st.ok(els[j], full and j == last, positions[j])
                and go(i + 1, j + 1)
            )

        return go(0, 0)


def _parser(encoding: str | None) -> ET.XMLParser:
    return ET.XMLParser(encoding=encoding) if encoding else ET.XMLParser()


def _matcher(
    path: Path, records_path: str | None, namespaces: dict[str, str], encoding: str | None
) -> _Matcher | None:
    """How `records` would select elements, worked out from the root (and, for a relative
    path starting with the root's name, its children) without reading the whole document;
    None when the path needs the whole tree."""
    if not records_path or not path.exists():
        return None
    _no_entities(path)
    p = records_path.strip()
    try:
        with path.open("rb") as fh:
            events = ET.iterparse(fh, events=("start", "end"), parser=_parser(encoding))
            _, root = next(events)
            if p.startswith("//"):
                return _Matcher(_compile("." + p, namespaces))
            if p.startswith("/"):
                first, *rest = _segments(p[1:])
                if _local(first) != _local(root.tag):
                    return _Matcher(None)
                return _Matcher(_compile("/".join(rest), namespaces)) if rest else None
            first, *rest = _segments(p)
            if rest and _local(first) == _local(root.tag):
                probe = _step(first, False, namespaces)
                if any(pr.kind != "attr" for pr in probe.preds):
                    return None
                if not _has_child(events, root, probe):
                    p = "/".join(rest)
            return _Matcher(_compile(p, namespaces))
    except _Unstreamable:
        return None
    except (StopIteration, ET.ParseError):
        return None  # the whole read reports it


def _has_child(events: Iterator[tuple[str, Any]], root: ET.Element, step: _Step) -> bool:
    depth = 1
    for event, el in events:
        if event == "start":
            depth += 1
            if depth == 2 and step.ok(el, False):
                return True
        else:
            depth -= 1
            if depth == 1:
                root.remove(el)
    return False


@dataclass
class _Slot:
    """A record candidate, kept in document order until it is decided."""

    row: dict[str, Any] | None = None
    ended: bool = False
    keep: bool | None = True  # None: `[last()]` waits for the parent to end

    @property
    def done(self) -> bool:
        return self.ended and self.keep is not None


def _iter_matching(
    path: Path,
    matcher: _Matcher,
    separator: str,
    columns: list[str] | None,
    encoding: str | None,
    size: int,
) -> Iterator[tuple[list[str], list[dict[str, Any]]]]:
    rows: list[dict[str, Any]] = []
    seen: dict[str, None] = {}
    sent = False
    stack: list[ET.Element] = []
    positions: list[int] = []  # per open element, among its siblings with the same tag
    counts: list[dict[str, int]] = []  # per open element, its children seen so far by tag
    # Per open element: its `[last()]` candidates (slot, tag, position) among its children.
    waiting: list[list[tuple[_Slot, str, int]]] = []
    # Per open element: its slot when it may be a record (its content is then kept).
    slots: list[_Slot | None] = []
    pending: deque[_Slot] = deque()
    offset = matcher.last_offset
    step = max(size, 1)

    def batch(part: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
        cols = list(seen)
        if columns:
            low = {c.lower(): c for c in cols}
            cols = [low.get(c.lower(), c) for c in columns]
        return cols, [{c: r.get(c) for c in cols} for r in part]

    try:
        with path.open("rb") as fh:
            for event, el in ET.iterparse(fh, events=("start", "end"), parser=_parser(encoding)):
                if event == "start":
                    pos = 1
                    if counts:
                        pos = counts[-1][el.tag] = counts[-1].get(el.tag, 0) + 1
                        if offset is not None and waiting[-1]:
                            # Earlier siblings with this tag are now too far from the end.
                            keep = []
                            for w in waiting[-1]:
                                if w[1] == el.tag and pos - w[2] > offset:
                                    w[0].keep = False
                                else:
                                    keep.append(w)
                            waiting[-1] = keep
                    stack.append(el)
                    positions.append(pos)
                    counts.append({})
                    waiting.append([])
                    slot = None
                    if matcher.match(stack[1:], False, positions[1:]):
                        slot = _Slot()
                        if offset is not None:
                            slot.keep = None
                            waiting[-2].append((slot, el.tag, pos))
                        pending.append(slot)
                    slots.append(slot)
                    continue
                slot = slots.pop()
                if slot is not None:
                    slot.ended = True
                    if matcher.match(stack[1:], True, positions[1:]):
                        row: dict[str, Any] = {}
                        _flatten(el, "", separator, row)
                        for k, v in row.items():
                            if isinstance(v, list):
                                row[k] = json.dumps(v, ensure_ascii=False)
                            seen.setdefault(k, None)
                        slot.row = row
                children = counts.pop()
                for w in waiting.pop():
                    w[0].keep = children[w[1]] - w[2] == offset
                positions.pop()
                while pending and pending[0].done:
                    done = pending.popleft()
                    if done.keep and done.row is not None:
                        rows.append(done.row)
                stack.pop()
                if stack and not any(s is not None for s in slots):
                    stack[-1].remove(el)
                while len(rows) >= step:
                    yield batch(rows[:step])
                    rows, sent = rows[step:], True
    except ET.ParseError as e:
        raise XmlFileError(f"{path}: not well-formed XML ({e})") from None
    if rows or not sent:
        yield batch(rows)


_BAD = re.compile(r"[^\w.\-]")


def xml_name(name: str) -> str:
    """A column name as a valid XML element / attribute name."""
    n = _BAD.sub("_", name.strip()) or "_"
    if not (n[0].isalpha() or n[0] == "_") or n.lower().startswith("xml"):
        n = "_" + n
    return n


def _text(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v)) if abs(v) < 1e15 else repr(v)
    return str(v)


def write_xml(
    path: Path,
    columns: list[str],
    rows: list[list[Any]],
    *,
    root: str = "rows",
    record: str = "row",
    attributes: list[str] | None = None,
    encoding: str = "utf-8",
) -> list[str]:
    return write_xml_batches(
        path, columns, [rows], root=root, record=record, attributes=attributes, encoding=encoding
    )


def write_xml_batches(
    path: Path,
    columns: list[str],
    batches: Iterable[Sequence[Sequence[Any]]],
    *,
    root: str = "rows",
    record: str = "row",
    attributes: list[str] | None = None,
    encoding: str = "utf-8",
) -> list[str]:
    """Write records one at a time (indented as `ET.indent` would), so only one batch of
    rows is in memory."""
    attrs = {a.lower() for a in attributes or []}
    names = [xml_name(c) for c in columns]
    warnings: list[str] = []
    renamed = [f"{c} -> {n}" for c, n in zip(columns, names, strict=True) if c != n]
    if renamed:
        warnings.append(f"{path.name}: column names changed for XML: {', '.join(renamed)}")
    as_attr = [c.lower() in attrs for c in columns]
    root_tag, rec_tag = xml_name(root), xml_name(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, errors="xmlcharrefreplace", newline="\n") as fh:
        fh.write(f"<?xml version='1.0' encoding='{encoding}'?>\n")
        empty = True
        for rows in batches:
            for r in rows:
                rec = ET.Element(rec_tag)
                for n, a, v in zip(names, as_attr, r, strict=True):
                    if v is None:
                        continue
                    if a:
                        rec.set(n, _text(v))
                    else:
                        ET.SubElement(rec, n).text = _text(v)
                ET.indent(rec, level=1)
                if empty:
                    fh.write(f"<{root_tag}>")
                    empty = False
                fh.write("\n  " + ET.tostring(rec, encoding="unicode"))
        fh.write(f"<{root_tag} />" if empty else f"\n</{root_tag}>")
    return warnings
