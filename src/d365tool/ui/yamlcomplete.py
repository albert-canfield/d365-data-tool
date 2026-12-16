"""Completion for the YAML code view (pure: no I/O).

`yaml_context` reads block-style YAML leniently (the line being typed is usually not valid
YAML yet) and works out what belongs at the cursor: a key of some mapping, or the value of
a key, with the path from the document root. `SchemaNav` walks the JSON Schema of a job or
flow along that path, narrowing unions by the `type:` written next to the cursor, so a
step's `transform:` offers the keys of its own transform type. The caller adds names from
the environment (tables, columns, profiles).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_KEY = re.compile(
    r"""^(?P<key>"[^"]*"|'[^']*'|[^\s#{\[\]'"-][^:#]*?|-[^\s:#][^:#]*?)\s*:(?=\s|$)\s*(?P<val>.*)$"""
)
_BLOCK_SCALAR = re.compile(r"^[|>][-+0-9]*\s*(?:#.*)?$")
_WORD = re.compile(r"[\w.$/-]*$")
_WORD_AFTER = re.compile(r"^[\w.$/-]*")
TABLE_KEYS = {"from", "input", "reference", "left", "right", "inputs", "table"}
ENTITY_KEYS = {"entity", "lookup_entity", "target_entity", "related_entity"}
ATTRIBUTE_VALUE_KEYS = {"primary_key", "alternate_key", "fields"}


@dataclass
class Entry:
    key: str
    value: str | None
    line: int
    child: Block | None = None


@dataclass
class Block:
    col: int
    kind: str  # map / seq
    parent: Block | None = None
    key: str | int | None = None
    entries: dict[str, Entry] = field(default_factory=dict)
    items: list[Any] = field(default_factory=list)
    last: str | None = None

    def scalars(self) -> dict[str, str]:
        return {k: _unquote(e.value) for k, e in self.entries.items() if e.value}


@dataclass
class YamlContext:
    kind: str  # key / value / item / none
    prefix: str = ""
    start: int = 0
    end: int = 0
    key: str | None = None  # value: the key whose value is typed
    blocks: list[Block] = field(default_factory=list)  # root ... the block at the cursor
    root: Block | None = None

    @property
    def path(self) -> list[str | int]:
        return [b.key for b in self.blocks[1:]]  # type: ignore[misc]

    @property
    def target(self) -> Block | None:
        return self.blocks[-1] if self.blocks else None

    def path_text(self) -> str:
        return "/".join("[]" if isinstance(p, int) else str(p) for p in self.path)


def _unquote(v: str | None) -> str:
    v = (v or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def _strip_comment(v: str) -> str:
    if v.startswith(("'", '"')):
        return v
    i = v.find(" #")
    return v[:i].rstrip() if i >= 0 else v


class _Parser:
    def __init__(self) -> None:
        self.root = Block(0, "map")
        self.stack = [self.root]

    def place(self, col: int, kind: str) -> Block:
        st = self.stack
        while True:
            top = st[-1]
            if top.col > col and len(st) > 1:
                st.pop()
                continue
            if top.col == col and top.kind == kind:
                return top
            if top.col == col and top.kind == "seq" and kind == "map" and len(st) > 1:
                st.pop()
                continue
            break
        top = st[-1]
        blk = Block(col, kind, parent=top)
        if top.kind == "map":
            if top.last is not None:
                top.entries[top.last].child = blk
            blk.key = top.last
        else:
            if not top.items:
                top.items.append(None)
            top.items[-1] = blk
            blk.key = len(top.items) - 1
        st.append(blk)
        return blk


def _dashes(text: str, col: int) -> tuple[list[int], int, str]:
    """Sequence dash columns at the start of `text` (from column `col`), the column after
    them and the rest."""
    cols = []
    while text.startswith("-") and (len(text) == 1 or text[1] == " "):
        cols.append(col)
        n = 1 + len(text[1:]) - len(text[1:].lstrip(" "))
        col += n
        text = text[n:]
    return cols, col, text


def yaml_context(text: str, pos: int) -> YamlContext:
    """What to complete at character offset `pos` of `text`."""
    pos = max(0, min(pos, len(text)))
    lines = text.split("\n")
    line_no = text.count("\n", 0, pos)
    line_start = text.rfind("\n", 0, pos) + 1
    ch = pos - line_start
    p = _Parser()
    ctx = YamlContext("none", start=pos, end=pos, root=p.root)
    scalar_col: int | None = None
    offset = 0
    for i, line in enumerate(lines):
        here = offset
        offset += len(line) + 1
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if scalar_col is not None:
            if i == line_no:
                cut = line[:ch]
                if (ch > scalar_col) if not cut.strip() else (indent > scalar_col):
                    return ctx
            elif not stripped or indent > scalar_col:
                continue
            scalar_col = None
        if i == line_no:
            _cursor_line(p, ctx, line, ch, here)
            if ctx.kind == "none":
                return ctx
            continue
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        dcols, col, rest = _dashes(line[indent:], indent)
        for dc in dcols:
            seq = p.place(dc, "seq")
            seq.items.append(None)
        if not rest or rest.startswith("#"):
            continue
        m = _KEY.match(rest)
        if not m:
            if dcols:
                seq = p.stack[-1]
                if seq.kind == "seq" and seq.items:
                    seq.items[-1] = _strip_comment(rest)
            continue
        blk = p.place(col, "map")
        key = _unquote(m.group("key").strip())
        val = _strip_comment(m.group("val").strip())
        blk.entries[key] = Entry(key, val or None, i)
        blk.last = key
        if _BLOCK_SCALAR.match(val):
            scalar_col = blk.col
    return ctx


def _cursor_line(p: _Parser, ctx: YamlContext, line: str, ch: int, line_offset: int) -> None:
    before = line[:ch]
    after = line[ch:]
    if before.lstrip().startswith("#"):
        return
    indent = len(before) - len(before.lstrip(" "))
    dcols, col, rest = _dashes(before[indent:], indent)
    m = _KEY.match(rest)
    for dc in dcols:
        seq = p.place(dc, "seq")
        seq.items.append(None)
    if m:
        val = m.group("val")
        if val.startswith(("[", "{", "|", ">", "&", "*", "!")):
            return
        blk = p.place(col, "map")
        key = _unquote(m.group("key").strip())
        word = val.lstrip("'\"")
        ctx.kind = "value"
        ctx.key = key
        ctx.prefix = word
        ctx.start = line_offset + ch - len(word)
        tail = re.match(r"^[^\s#'\"]*", after)
        ctx.end = line_offset + ch + (len(tail.group()) if tail else 0)
        blk.entries.setdefault(key, Entry(key, None, -1))
        blk.last = key
    else:
        if not re.fullmatch(r"[\w.$/-]*", rest):
            return
        ctx.kind = "item" if dcols else "key"
        ctx.prefix = rest
        ctx.start = line_offset + ch - len(rest)
        ctx.end = line_offset + ch + len(_WORD_AFTER.match(after).group())  # type: ignore[union-attr]
        if dcols and not rest:
            ctx.kind = "item"
        blk = p.place(col, "map")
    chain = []
    b: Block | None = blk
    while b is not None:
        chain.append(b)
        b = b.parent
    ctx.blocks = chain[::-1]


class SchemaNav:
    """Walks a JSON Schema (pydantic's `model_json_schema` with `$defs`)."""

    def __init__(self, schema: dict[str, Any]):
        self.schema = schema
        self.defs: dict[str, Any] = schema.get("$defs") or {}

    def deref(self, node: Any) -> Any:
        seen = 0
        while isinstance(node, dict) and "$ref" in node and seen < 20:
            name = str(node["$ref"]).rsplit("/", 1)[-1]
            extra = {k: v for k, v in node.items() if k != "$ref"}
            node = {**self.defs.get(name, {}), **extra}
            seen += 1
        return node

    def options(self, node: Any) -> list[dict[str, Any]]:
        node = self.deref(node)
        if not isinstance(node, dict):
            return []
        out: list[dict[str, Any]] = []
        alts = (node.get("anyOf") or []) + (node.get("oneOf") or [])
        if alts:
            base = {k: v for k, v in node.items() if k not in ("anyOf", "oneOf", "discriminator")}
            for a in alts:
                for o in self.options(a):
                    out.append({**base, **o} if base.get("description") else o)
            return out
        if node.get("allOf"):
            merged: dict[str, Any] = {k: v for k, v in node.items() if k != "allOf"}
            for a in node["allOf"]:
                for o in self.options(a):
                    props = {**merged.get("properties", {}), **o.get("properties", {})}
                    merged = {**o, **merged, "properties": props}
            return [merged]
        if node.get("type") == "null":
            return []
        return [node]

    def type_values(self, opt: dict[str, Any]) -> list[str]:
        t = self.deref((opt.get("properties") or {}).get("type") or {})
        vals: list[str] = []
        for o in self.options(t) if t else []:
            if "const" in o:
                vals.append(str(o["const"]))
            vals += [str(x) for x in o.get("enum") or []]
        return vals

    def narrow(self, opts: list[dict[str, Any]], scalars: dict[str, str]) -> list[dict[str, Any]]:
        """The union members that fit the `type:` written in the mapping."""
        typed = [o for o in opts if self.type_values(o)]
        if not typed:
            return opts
        want = scalars.get("type")
        if want:
            hit = [o for o in opts if want in self.type_values(o)]
            return hit or opts
        defaults = [
            o
            for o in typed
            if self.deref((o.get("properties") or {}).get("type") or {}).get("default") is not None
        ]
        return defaults or opts

    def child(self, opts: list[dict[str, Any]], seg: str | int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for o in opts:
            if isinstance(seg, int):
                if "items" in o:
                    out += self.options(o["items"])
                continue
            props = o.get("properties") or {}
            if seg in props:
                out += self.options(props[seg])
            elif isinstance(o.get("additionalProperties"), dict):
                out += self.options(o["additionalProperties"])
        return out

    def at(self, ctx: YamlContext) -> list[dict[str, Any]]:
        """Schema options of the mapping (or sequence) the cursor is in."""
        opts = self.options(self.schema)
        for blk, seg in zip(ctx.blocks, ctx.path, strict=False):
            if blk.kind == "map":
                opts = self.narrow(opts, blk.scalars())
            opts = self.child(opts, seg)
            if not opts:
                return []
        return opts


def _summary(node: dict[str, Any]) -> str:
    d = str(node.get("description") or node.get("title") or "").strip()
    first = d.split("\n", 1)[0]
    return first[:140]


def _type_badge(nav: SchemaNav, node: Any) -> str:
    kinds = []
    for o in nav.options(node):
        t = o.get("type")
        if "const" in o or "enum" in o:
            t = "choice"
        elif t is None and ("properties" in o or "additionalProperties" in o):
            t = "object"
        if t and t not in kinds:
            kinds.append(str(t))
    return "/".join(kinds[:2])


def key_items(nav: SchemaNav, ctx: YamlContext) -> list[dict[str, Any]]:
    target = ctx.target
    if target is None:
        return []
    opts = nav.narrow(nav.at(ctx), target.scalars())
    present = set(target.entries)
    seen: dict[str, dict[str, Any]] = {}
    for o in opts:
        required = set(o.get("required") or [])
        for k, prop in (o.get("properties") or {}).items():
            if k in present or k in seen:
                continue
            p = nav.deref(prop)
            seen[k] = {
                "text": f"{k}: ",
                "label": k,
                "detail": _summary(p),
                "type": _type_badge(nav, prop),
                "kind": "key",
                "required": k in required,
            }
    items = list(seen.values())
    items.sort(key=lambda x: (not x["required"], x["label"] != "type", x["label"]))
    return items


def value_items(nav: SchemaNav, ctx: YamlContext) -> list[dict[str, Any]]:
    """Enum / const / boolean values of the key at the cursor (or of a list item)."""
    target = ctx.target
    if target is None:
        return []
    opts = nav.at(ctx)
    if ctx.kind == "item":
        props = [o for o in opts if "properties" not in o]
    else:
        scalars = {k: v for k, v in target.scalars().items() if k != ctx.key}
        opts = nav.narrow(opts, scalars) if ctx.key != "type" else opts
        props = nav.child(opts, ctx.key or "")
    out: dict[str, dict[str, Any]] = {}
    for p in props:
        vals: list[Any] = []
        if "const" in p:
            vals.append(p["const"])
        vals += list(p.get("enum") or [])
        if p.get("type") == "boolean":
            vals += [True, False]
        for v in vals:
            text = "true" if v is True else "false" if v is False else str(v)
            if text not in out:
                out[text] = {
                    "text": text,
                    "label": text,
                    "detail": _summary(p) if ctx.key == "type" else "",
                    "kind": "value",
                }
    return list(out.values())


def special(ctx: YamlContext, kind: str) -> tuple[str, str | None] | None:
    """Names from outside the schema that fit here: (`entity` | `attribute` | `table` |
    `profile` | `connection` | `jobfile`, the entity for attributes)."""
    path = ctx.path
    target = ctx.target
    key = ctx.key
    top = path[0] if path else None
    if ctx.kind == "value":
        if key in ENTITY_KEYS:
            return ("entity", None)
        if key == "profile":
            return ("profile", None)
        if key == "connection":
            return ("connection", None)
        if (
            kind == "flow"
            and key == "job"
            and top in ("tasks", "on_error", "on_success", "on_finish")
        ):
            return ("jobfile", None)
        if kind == "job" and key in TABLE_KEYS:
            return ("table", None)
        if kind == "job" and key in ATTRIBUTE_VALUE_KEYS and len(path) >= 3 and path[-1] == "match":
            dest = ctx.blocks[-2] if len(ctx.blocks) >= 2 else None
            return ("attribute", dest.scalars().get("entity") if dest else None)
    if ctx.kind == "key" and kind == "job" and target is not None and len(path) >= 3:
        if top == "destinations" and path[-1] == "columns":
            dest = ctx.blocks[-2]
            return ("attribute", dest.scalars().get("entity"))
    if ctx.kind == "item" and kind == "job" and len(path) >= 2:
        last = path[-1] if not isinstance(path[-1], int) else (path[-2] if len(path) > 1 else None)
        if last in TABLE_KEYS:
            return ("table", None)
    return None


def local_tables(root: Block | None) -> list[str]:
    """Source and step names written in the job (what `from:` / `input:` can name)."""
    if root is None:
        return []
    names: list[str] = []
    src = root.entries.get("sources")
    if src and src.child and src.child.kind == "map":
        names += list(src.child.entries)
    steps = root.entries.get("steps")
    if steps and steps.child and steps.child.kind == "seq":
        for it in steps.child.items:
            if isinstance(it, Block) and it.kind == "map":
                n = it.scalars().get("name")
                if n:
                    names.append(n)
    return list(dict.fromkeys(names))


def score(prefix: str, *texts: str | None) -> int:
    """Prefix > word start > substring > subsequence; 0: no match."""
    q = (prefix or "").lower()
    if not q:
        return 1
    best = 0
    for raw in texts:
        if not raw:
            continue
        t = raw.lower()
        if t == q:
            s = 1000
        elif t.startswith(q):
            s = 800 - min(len(t), 200)
        elif any(w.startswith(q) for w in re.split(r"[\s_\-./()]+", t) if w):
            s = 600 - min(len(t), 200)
        elif q in t:
            s = 400 - t.index(q)
        else:
            i, ok = 0, True
            for c in q:
                j = t.find(c, i)
                if j < 0:
                    ok = False
                    break
                i = j + 1
            s = max(1, 150 - len(t)) if ok else 0
        best = max(best, s)
    return best


def rank(items: list[dict[str, Any]], prefix: str, limit: int = 200) -> list[dict[str, Any]]:
    scored = []
    for n, it in enumerate(items):
        by_name = it.get("kind") in ("entity", "attribute")  # display names count too
        s = score(prefix, it.get("label"), it.get("detail") if by_name else None)
        if s:
            scored.append((-s, n, it))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [it for _, _, it in scored[:limit]]
