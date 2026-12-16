"""XML files as tables (stdlib ElementTree). Documents declaring entities are refused,
and external entities are never fetched."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Sequence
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
    """`read_xml` in batches; at least one batch. A plain `records` path is followed with
    an incremental parse that drops each record once read (memory holds one batch);
    anything else parses the whole document."""
    steps = _stream_path(records_path, namespaces)
    if steps is None or (steps and steps[0] != "/" and len(steps) > 1):
        # A relative path may or may not start with the root's name (see `records`).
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
