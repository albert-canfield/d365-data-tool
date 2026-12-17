"""A control flow as a diagram: tasks as cards, containers as nested group boxes, and
precedence arrows labelled by outcome (line style tells success / failure / completion).

Drawn from the flow's plain data so a flow with errors still draws. Each task list is laid
out top to bottom in layers (a task sits one layer below its furthest predecessor); a
container's box holds the layout of its own list (`if` shows a then and an else lane,
`parallel` puts its tasks side by side).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from markupsafe import Markup, escape

from d365tool.jobs.flow_models import CONTAINER_TYPES, HANDLERS, TASK_LABELS

CARD_W = 216
CARD_H = 58
GAP_X = 30
GAP_Y = 46
PAD = 16
HEAD = 46
LANE_HEAD = 22
EMPTY_H = 52
MARGIN = 24

TYPE_ICON = {
    "job": "workflow",
    "sequence": "layers",
    "foreach": "refresh",
    "for": "refresh",
    "if": "filter",
    "parallel": "layers",
    "file": "folder",
    "mail": "mail",
    "process": "terminal",
    "sql": "database",
    "http": "globe",
    "set": "sliders",
    "wait": "clock",
    "script": "braces",
    "fail": "x-circle",
    "succeed": "check-circle",
}


@dataclass
class Box:
    path: str
    type: str
    title: str
    subtitle: str
    w: float = CARD_W
    h: float = CARD_H
    x: float = 0
    y: float = 0
    container: bool = False
    disabled: bool = False
    todo: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    handlers: int = 0
    # A job task whose job writes only local files (`local_only`).
    local: bool = False
    lanes: list[tuple[str, float, float, float]] = field(default_factory=list)  # label,x,w,h
    empty: list[tuple[float, float, float, str]] = field(default_factory=list)  # x,y,w,label


@dataclass
class Arrow:
    src: str
    dst: str
    on: str = "success"
    when: str | None = None
    implicit: bool = False
    points: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class FlowGraph:
    boxes: list[Box]
    arrows: list[Arrow]
    width: float
    height: float

    def by_path(self) -> dict[str, Box]:
        return {b.path: b for b in self.boxes}


def _short(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def subtitle(t: dict[str, Any]) -> str:
    typ = str(t.get("type") or "?")
    if typ == "job":
        return f"job {t.get('job') or '?'}"
    if typ == "foreach":
        ov = t.get("over") if isinstance(t.get("over"), dict) else {}
        var = t.get("as") or "item"
        for k in ("files", "query", "items", "range", "source"):
            if k in ov:
                what = {
                    "files": f"file in {ov[k]}",
                    "query": "row of a query",
                    "items": f"item of {len(ov[k]) if isinstance(ov[k], list) else '?'}",
                    "range": f"number in {ov[k]}",
                    "source": "row of a file",
                }[k]
                return f"each {what} as {var}"
        return f"each … as {var}"
    if typ == "for":
        return f"while {t.get('condition') or '?'}"
    if typ == "if":
        return f"if {t.get('condition') or '?'}"
    if typ == "parallel":
        n = t.get("max_concurrency")
        return f"at once{f' (max {n})' if n else ''}"
    if typ == "sequence":
        return f"{len(t.get('tasks') or [])} task(s)"
    if typ == "file":
        to = f" → {t.get('to')}" if t.get("to") else ""
        return f"{t.get('action') or '?'} {t.get('path') or ''}{to}"
    if typ == "mail":
        return f"to {t.get('to') or '?'}"
    if typ == "process":
        return " ".join([str(t.get("command") or "?"), *map(str, t.get("args") or [])])
    if typ == "sql":
        return f"{t.get('connection') or '?'}: {t.get('query') or ''}"
    if typ == "http":
        return f"{t.get('method') or 'GET'} {t.get('url') or ''}"
    if typ == "set":
        return f"{t.get('var') or '?'} = {t.get('expression') or t.get('value') or ''}"
    if typ == "wait":
        return f"{t['seconds']}s" if t.get("seconds") is not None else f"for {t.get('until_file')}"
    if typ == "script":
        return t.get("file") or "Python code"
    if typ == "fail":
        return str(t.get("message") or "fail")
    if typ == "succeed":
        return "end the flow"
    return TASK_LABELS.get(typ, typ)


def _deps(tasks: list[dict[str, Any]]) -> dict[str, list[tuple[str, str, str | None, bool]]]:
    out: dict[str, list[tuple[str, str, str | None, bool]]] = {}
    prev: str | None = None
    for t in tasks:
        name = str(t.get("name"))
        after = t.get("after")
        if after is None:
            out[name] = [(prev, "success", None, True)] if prev else []
        else:
            items = [after] if isinstance(after, str | dict) else after
            deps: list[tuple[str, str, str | None, bool]] = []
            for c in items if isinstance(items, list) else []:
                if isinstance(c, str):
                    n, _, on = c.partition(":")
                    deps.append((n.strip(), on.strip() or "success", None, False))
                elif isinstance(c, dict) and c.get("task"):
                    on = str(c.get("on") or "success")
                    deps.append((str(c["task"]), on, c.get("when"), False))
            out[name] = deps
        prev = name
    return out


def _tasks(v: Any) -> list[dict[str, Any]]:
    return [t for t in v if isinstance(t, dict) and t.get("name")] if isinstance(v, list) else []


class _Layout:
    def __init__(
        self, notes: dict[str, tuple[list[str], list[str]]], local: set[str] | None = None
    ):
        self.boxes: list[Box] = []
        self.arrows: list[Arrow] = []
        self.notes = notes
        self.local = local or set()

    def box(self, t: dict[str, Any], path: str) -> Box:
        typ = str(t.get("type") or "?")
        b = Box(
            path=path,
            type=typ,
            title=str(t.get("name")),
            subtitle=subtitle(t),
            disabled=t.get("enabled", True) is False,
            todo=len(t.get("todo") or []),
            handlers=sum(len(_tasks(t.get(h))) for h in HANDLERS),
            local=path in self.local,
        )
        errs, warns = self.notes.get(path, ([], []))
        b.errors, b.warnings = list(errs), list(warns)
        self.boxes.append(b)
        if typ not in CONTAINER_TYPES:
            return b
        b.container = True
        if typ == "if":
            lanes = []
            x = PAD
            tallest = 0.0
            for label, key in (("then", "then"), ("else", "else")):
                sub = _tasks(t.get(key))
                w, h, placed = self.list(sub, path + "/", row=False)
                if not sub:
                    w, h = CARD_W, EMPTY_H
                    b.empty.append((x, HEAD + LANE_HEAD, w, f"no {label} tasks"))
                self.shift(placed, x, HEAD + LANE_HEAD)
                lanes.append((label, x, w, h))
                x += w + GAP_X
                tallest = max(tallest, h)
            b.lanes = [(lb, lx, lw, tallest) for lb, lx, lw, _ in lanes]
            b.w = x - GAP_X + PAD
            b.h = HEAD + LANE_HEAD + tallest + PAD
            return b
        sub = _tasks(t.get("tasks"))
        w, h, placed = self.list(sub, path + "/", row=typ == "parallel")
        if not sub:
            w, h = CARD_W, EMPTY_H
            b.empty.append((PAD, HEAD, w, "empty: add tasks from the palette"))
        self.shift(placed, PAD, HEAD)
        b.w = w + 2 * PAD
        b.h = HEAD + h + PAD
        return b

    @staticmethod
    def shift(placed: list[Box], dx: float, dy: float) -> None:
        for p in placed:
            p.x += dx
            p.y += dy

    def list(
        self, tasks: list[dict[str, Any]], prefix: str, row: bool = False
    ) -> tuple[float, float, list[Box]]:
        """Lay out one task list; returns (width, height, every box placed inside it)."""
        if not tasks:
            return 0.0, 0.0, []
        start = len(self.boxes)
        tops: dict[str, Box] = {}
        for t in tasks:
            tops[str(t["name"])] = self.box(t, prefix + str(t["name"]))
        deps = {} if row else _deps(tasks)
        layer: dict[str, int] = {}
        state: dict[str, int] = {}

        def visit(n: str) -> int:
            if n in layer:
                return layer[n]
            if state.get(n) == 1:
                return 0
            state[n] = 1
            lv = 0
            for p, *_ in deps.get(n, []):
                if p in tops:
                    lv = max(lv, visit(p) + 1)
            state[n] = 2
            layer[n] = lv
            return lv

        for n in tops:
            visit(n)
        nlayers = max(layer.values(), default=0) + 1
        rows: list[list[str]] = [[] for _ in range(nlayers)]
        for n in tops:
            rows[layer[n]].append(n)
        widths = [sum(tops[n].w for n in r) + GAP_X * (len(r) - 1) for r in rows]
        width = max(widths)
        y = 0.0
        moves: dict[str, tuple[float, float]] = {}
        for r, rw in zip(rows, widths, strict=True):
            x = (width - rw) / 2
            rh = max(tops[n].h for n in r)
            for n in r:
                moves[n] = (x, y)
                x += tops[n].w + GAP_X
            y += rh + GAP_Y
        height = y - GAP_Y
        placed = self.boxes[start:]
        # Move every top-level box of this list with its descendants.
        for n, (dx, dy) in moves.items():
            top = tops[n]
            for b in placed:
                if b is top or b.path.startswith(top.path + "/"):
                    b.x += dx
                    b.y += dy
        for n, items in deps.items():
            for p, on, when, implicit in items:
                if p in tops:
                    self.arrows.append(
                        Arrow(tops[p].path, tops[n].path, on, when, implicit and not when)
                    )
        return width, height, placed


def build(
    data: dict[str, Any],
    notes: dict[str, tuple[list[str], list[str]]] | None = None,
    key: str = "tasks",
    prefix: str = "",
    local: set[str] | None = None,
) -> FlowGraph:
    """The diagram of a flow's plain data (its `key` list, paths starting with `prefix`);
    `notes` maps task path -> (errors, warnings); `local`: paths of job tasks whose job
    writes only local files."""
    lay = _Layout(notes or {}, local)
    w, h, placed = lay.list(_tasks(data.get(key)), prefix)
    lay.shift(placed, MARGIN, MARGIN)
    by = {b.path: b for b in lay.boxes}
    for a in lay.arrows:
        s, d = by[a.src], by[a.dst]
        x0, y0 = s.x + s.w / 2, s.y + s.h
        x1, y1 = d.x + d.w / 2, d.y
        a.points = [(x0, y0), (x1, y1)]
    width = max(w, CARD_W) + 2 * MARGIN
    height = max(h, CARD_H) + 2 * MARGIN
    return FlowGraph(lay.boxes, lay.arrows, width, height)


def _curve(points: list[tuple[float, float]]) -> str:
    (x0, y0), (x1, y1) = points[0], points[-1]
    dy = max((y1 - y0) / 2, 18)
    return f"M{x0:.1f},{y0:.1f} C{x0:.1f},{y0 + dy:.1f} {x1:.1f},{y1 - dy:.1f} {x1:.1f},{y1:.1f}"


def render(g: FlowGraph, href: str, selected: str | None = None) -> Markup:
    """SVG for the flow; clicking a card or a container header loads `href` + path."""
    out = [
        f'<svg class="dag flowdag" xmlns="http://www.w3.org/2000/svg" width="{g.width:.0f}" '
        f'height="{g.height:.0f}" viewBox="0 0 {g.width:.0f} {g.height:.0f}" role="img" '
        'aria-label="Control flow diagram">',
        '<defs><marker id="farrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
        'class="arrowhead"/></marker></defs>',
    ]
    containers = sorted((b for b in g.boxes if b.container), key=lambda b: b.path.count("/"))
    for b in containers:
        out.append(_group(b, href, selected))
    for a in g.arrows:
        cls = ["edge", "prec", f"p-{a.on}"]
        if a.when:
            cls.append("p-expr")
        if a.implicit:
            cls.append("p-implicit")
        tip = ("" if a.implicit else a.on) + (f" when {a.when}" if a.when else "")
        title = f"<title>{escape(tip.strip())}</title>" if tip.strip() else ""
        out.append(
            f'<path class="{" ".join(cls)}" d="{_curve(a.points)}" marker-end="url(#farrow)" '
            f'data-src="task:{escape(a.src)}" data-dst="task:{escape(a.dst)}">{title}</path>'
        )
        if not a.implicit:
            (x0, y0), (x1, y1) = a.points[0], a.points[-1]
            label = a.on + (" · ƒx" if a.when else "")
            out.append(
                f'<text class="elabel plabel" x="{(x0 + x1) / 2 + 6:.1f}" '
                f'y="{(y0 + y1) / 2 + 4:.1f}">{escape(label)}</text>'
            )
    for b in g.boxes:
        if not b.container:
            out.append(_card(b, href, selected))
    out.append("</svg>")
    return Markup("".join(out))


def _attrs(b: Box, href: str) -> str:
    link = href + quote(b.path, safe="")
    return (
        f'tabindex="0" role="link" hx-get="{escape(link)}&amp;panel=1" hx-target="#panel" '
        f'hx-push-url="{escape(link)}" hx-trigger="click, keyup[key==\'Enter\']"'
    )


def _classes(b: Box, base: str, selected: str | None) -> str:
    cls = [base, f"k-t-{b.type}"]
    if b.errors:
        cls.append("has-err")
    elif b.warnings:
        cls.append("has-warn")
    if b.todo:
        cls.append("todo")
    if b.disabled:
        cls.append("disabled")
    if b.path == selected:
        cls.append("sel")
    return " ".join(cls)


def _tip(b: Box) -> str:
    parts = [TASK_LABELS.get(b.type, b.type), b.title, b.subtitle, *b.errors, *b.warnings]
    if b.todo:
        parts.append(f"{b.todo} TODO item(s)")
    if b.handlers:
        parts.append(f"{b.handlers} event handler task(s)")
    return "\n".join(p for p in parts if p)


def _status(x: float, y: float, node: str) -> str:
    """Slots the debugger fills: status icon, row / iteration count, breakpoint dot."""
    return (
        f'<circle class="bp" cx="{x - 9:.1f}" cy="{y:.1f}" r="5" data-bp="{escape(node)}">'
        "<title>Breakpoint: click to hold the run here</title></circle>"
    )


def _badges(b: Box) -> list[tuple[str, str]]:
    out = []
    if b.errors:
        out.append((f"{len(b.errors)} err", "err"))
    if b.warnings:
        out.append((f"{len(b.warnings)} warn", "warn"))
    if b.todo:
        out.append((f"TODO {b.todo}", "todo"))
    if b.handlers:
        out.append((f"⚑ {b.handlers}", "handlers"))
    if b.disabled:
        out.append(("off", "off"))
    if b.local:
        out.append(("local files", "local"))
    return out


def _badge_svg(b: Box, right: float, top: float) -> str:
    out = []
    bx = right - 8
    for text, kind in _badges(b):
        w = 8 + 7 * len(text)
        bx -= w
        out.append(
            f'<g class="nbadge b-{kind}"><rect x="{bx:.1f}" y="{top - 8:.1f}" width="{w}" '
            f'height="16" rx="8"/><text x="{bx + w / 2:.1f}" y="{top + 4:.1f}" '
            f'text-anchor="middle">{escape(text)}</text></g>'
        )
        bx -= 4
    return "".join(out)


def _card(b: Box, href: str, selected: str | None) -> str:
    node = f"task:{b.path}"
    icon = TYPE_ICON.get(b.type, "file")
    return (
        f'<g class="{_classes(b, "node fnode", selected)}" data-node="{escape(node)}" '
        f'data-type="{escape(b.type)}" {_attrs(b, href)}>'
        f"<title>{escape(_tip(b))}</title>"
        f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.0f}" height="{b.h:.0f}" rx="9"/>'
        f'<rect class="ntile" x="{b.x + 12:.1f}" y="{b.y + 15:.1f}" width="28" height="28" '
        'rx="7"/>'
        f'<use class="nicon" href="/static/icons.svg#{icon}" x="{b.x + 18:.1f}" '
        f'y="{b.y + 21:.1f}" width="16" height="16"/>'
        f'<text class="t1" x="{b.x + 50:.1f}" y="{b.y + 25:.1f}">{escape(_short(b.title, 21))}'
        "</text>"
        f'<text class="t2" x="{b.x + 50:.1f}" y="{b.y + 42:.1f}">'
        f"{escape(_short(b.subtitle, 27))}</text>"
        f'<text class="nrows" x="{b.x + b.w - 10:.1f}" y="{b.y + b.h - 8:.1f}" '
        'text-anchor="end"></text>'
        f'<g class="nstat" transform="translate({b.x + b.w - 20:.1f},{b.y + 10:.1f})"></g>'
        + _status(b.x, b.y + b.h / 2, node)
        + _badge_svg(b, b.x + b.w, b.y)
        + "</g>"
    )


def _group(b: Box, href: str, selected: str | None) -> str:
    node = f"task:{b.path}"
    icon = TYPE_ICON.get(b.type, "layers")
    label = TASK_LABELS.get(b.type, b.type)
    parts = [
        f'<g class="{_classes(b, "fgroup", selected)}" data-node="{escape(node)}" '
        f'data-type="{escape(b.type)}">',
        f'<rect class="gbox" x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.0f}" height="{b.h:.0f}" '
        'rx="12"/>',
        f'<g class="ghead" {_attrs(b, href)}><title>{escape(_tip(b))}</title>'
        f'<rect class="gheadbg" x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.0f}" height="{HEAD}" '
        'rx="12"/>'
        f'<use class="nicon" href="/static/icons.svg#{icon}" x="{b.x + 12:.1f}" '
        f'y="{b.y + 9:.1f}" width="16" height="16"/>'
        f'<text class="t1" x="{b.x + 34:.1f}" y="{b.y + 21:.1f}">'
        f'{escape(_short(b.title, 24))} <tspan class="gkind">{escape(label)}</tspan></text>'
        f'<text class="t2 gsub" x="{b.x + 34:.1f}" y="{b.y + 36:.1f}">'
        f"{escape(_short(b.subtitle, max(int((b.w - 50) / 6.2), 12)))}</text>"
        f'<text class="nrows gprog" x="{b.x + b.w - 12:.1f}" y="{b.y + b.h - 6:.1f}" '
        'text-anchor="end"></text>'
        f'<g class="nstat" transform="translate({b.x + b.w - 20:.1f},{b.y - 6:.1f})"></g>'
        + _status(b.x, b.y + HEAD / 2, node)
        + _badge_svg(b, b.x + b.w - 40, b.y)
        + "</g>",
    ]
    for lb, lx, lw, lh in b.lanes:
        parts.append(
            f'<rect class="glane" x="{b.x + lx - 6:.1f}" y="{b.y + HEAD + 2:.1f}" '
            f'width="{lw + 12:.0f}" height="{lh + LANE_HEAD + 4:.0f}" rx="8"/>'
            f'<text class="glabel" x="{b.x + lx:.1f}" y="{b.y + HEAD + 16:.1f}">{lb}</text>'
        )
    for ex, ey, ew, text in b.empty:
        parts.append(
            f'<rect class="gempty" x="{b.x + ex:.1f}" y="{b.y + ey:.1f}" width="{ew:.0f}" '
            f'height="{EMPTY_H - 12}" rx="8"/><text class="t2" x="{b.x + ex + ew / 2:.1f}" '
            f'y="{b.y + ey + EMPTY_H / 2 - 2:.1f}" text-anchor="middle">{escape(text)}</text>'
        )
    parts.append("</g>")
    return "".join(parts)
