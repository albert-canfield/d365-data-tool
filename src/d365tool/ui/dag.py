"""The job as a flow diagram: nodes, edges, a layered layout and an SVG drawing.

The graph is built from the job's plain data (not the validated model) so a job with
errors still draws. Layout: longest-path layering (a node sits one column right of its
furthest input), dummy points for edges that span columns, then a few barycentre sweeps
to reduce crossings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from markupsafe import Markup, escape

from d365tool.jobs.models import ERRORS_SUFFIX, sql_tables
from d365tool.jobs.transforms import OUTPUT_SEP, TRANSFORM_LABELS, table_ref

NODE_W = 208
NODE_H = 60
GAP_X = 92
GAP_Y = 26
PAD = 16
SWEEPS = 8


@dataclass
class Node:
    id: str
    # source-file, source-dataverse, step, step-transform, step-script, dest-dataverse,
    # dest-file, missing
    kind: str
    title: str
    subtitle: str
    todo: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    disabled: bool = False
    layer: int = 0
    pos: int = 0
    x: float = 0
    y: float = 0
    dummy: bool = False
    icon: str = ""
    # The runner's node id (`source:<name>`, `step:<name>`, `dest:<name or index>`) and the
    # staging table the node leaves behind, for the debugger and the data viewer.
    run: str = ""
    table: str = ""
    # The environment a source / destination names (`profile:`), how it compares with the
    # job's (err: refused, warn: allowed or unknown, off: the job's own) and why.
    env: str = ""
    env_level: str = ""
    env_note: str = ""
    # Why a real run refuses this node: it writes through a read-only data connection.
    conn_note: str = ""


@dataclass
class Edge:
    src: str
    dst: str
    kind: str = "data"  # data, key_filter, errors, output
    label: str = ""
    table: str = ""
    points: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class Graph:
    nodes: dict[str, Node]
    edges: list[Edge]
    width: float = 0
    height: float = 0
    notes: list[str] = field(default_factory=list)

    def real_nodes(self) -> list[Node]:
        return [n for n in self.nodes.values() if not n.dummy]


def source_id(name: str) -> str:
    return f"source:{name}"


def step_id(i: int) -> str:
    return f"step:{i}"


def dest_id(i: int) -> str:
    return f"dest:{i}"


def _short(s: str, n: int = 28) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def build_graph(data: dict[str, Any], order: list[str] | None = None) -> Graph:
    """Nodes and edges for a job's plain data; `order` is `Job.execution_order()` if known."""
    nodes: dict[str, Node] = {}
    owner: dict[str, tuple[str, str]] = {}  # table (lower) -> (node id, edge kind)
    sources = data.get("sources") or {}
    steps = data.get("steps") or []
    dests = data.get("destinations") or []
    if not isinstance(sources, dict):
        sources = {}
    for name, src in sources.items():
        src = src if isinstance(src, dict) else {}
        t = str(src.get("type", "?"))
        if t == "dataverse":
            what = "FetchXML" if src.get("fetchxml") else "SQL"
            n = Node(source_id(name), "source-dataverse", str(name), f"Dataverse {what}")
            if src.get("key_filter"):
                n.subtitle += " · key filter"
        elif t in DB_TYPES:
            where = src.get("connection") or src.get("table") or ""
            n = Node(source_id(name), "source-db", str(name), f"{DB_TYPES[t]} {where}")
        elif t == "http":
            n = Node(source_id(name), "source-http", str(name), f"Web API {src.get('url', '')}")
        else:
            n = Node(source_id(name), "source-file", str(name), f"{t.upper()} {_where(src)}")
        n.run, n.table = f"source:{name}", str(name)
        nodes[n.id] = n
        owner[str(name).lower()] = (n.id, "data")
    out_labels: dict[str, str] = {}  # `<step>__<output>` (lower) -> output name
    for i, s in enumerate(steps if isinstance(steps, list) else []):
        s = s if isinstance(s, dict) else {}
        name = str(s.get("name") or f"step {i + 1}")
        kind, sub = step_kind(s)
        n = Node(step_id(i), kind, name, sub, todo=len(s.get("todo") or []))
        n.run, n.table = f"step:{name}", name
        nodes[n.id] = n
        owner[name.lower()] = (n.id, "data")
        for out in step_outputs(s):
            owner[(name + OUTPUT_SEP + out).lower()] = (n.id, "data")
            out_labels[(name + OUTPUT_SEP + out).lower()] = out
    for i, d in enumerate(dests if isinstance(dests, list) else []):
        d = d if isinstance(d, dict) else {}
        t = str(d.get("type", "dataverse"))
        label = str(d.get("name") or d.get("description") or f"destination {i + 1}")
        if t in ("csv", "xlsx", "parquet", "xml"):
            n = Node(dest_id(i), "dest-file", label, f"{t.upper()} {_where(d)}")
        elif t in DB_TYPES:
            n = Node(dest_id(i), "dest-db", label, f"{DB_TYPES[t]} {d.get('table', '')}")
        elif t == "http":
            n = Node(dest_id(i), "dest-http", label, f"Web API {d.get('url', '')}")
        elif t == "email":
            n = Node(dest_id(i), "dest-email", label, f"Email to {d.get('to', '')}")
        else:
            sub = f"{d.get('action', '?')} {d.get('entity', '?')}"
            n = Node(dest_id(i), "dest-dataverse", label, sub)
        n.todo = len(d.get("todo") or [])
        n.disabled = d.get("enabled", True) is False
        n.run = f"dest:{d.get('name') or i}"
        n.table = str(d.get("name") or "")
        nodes[n.id] = n
        if d.get("name"):
            owner[str(d["name"]).lower()] = (n.id, "output")
            owner[(str(d["name"]) + ERRORS_SUFFIX).lower()] = (n.id, "errors")
    edges: list[Edge] = []
    seen: set[tuple[str, str, str]] = set()

    def link(table: str, dst: str, kind: str = "", label: str = "") -> None:
        table = table_ref(table)
        key = table.lower()
        if not label and key in out_labels:
            label = out_labels[key]
        if key not in owner:
            mid = f"missing:{key}"
            if mid not in nodes:
                nodes[mid] = Node(mid, "missing", table, "unknown table")
                nodes[mid].errors.append(f"No source, step or destination named '{table}'.")
            owner[key] = (mid, "data")
        src, okind = owner[key]
        k = kind or okind
        if (src, dst, k) not in seen and src != dst:
            seen.add((src, dst, k))
            edges.append(Edge(src, dst, k, label, table=table))

    for name, src in sources.items():
        kf = src.get("key_filter") if isinstance(src, dict) else None
        if isinstance(kf, dict) and kf.get("from"):
            link(str(kf["from"]), source_id(name), "key_filter", "key filter")
    for i, s in enumerate(steps if isinstance(steps, list) else []):
        s = s if isinstance(s, dict) else {}
        sql = s.get("sql")
        reads: list[tuple[str, str]] = []
        if isinstance(s.get("transform"), dict) or isinstance(s.get("script"), dict):
            reads = step_reads(s)
        elif sql:
            try:
                reads = [(t, "") for t in sorted(sql_tables(str(sql)))]
            except Exception as e:  # sqlglot parse errors
                nodes[step_id(i)].errors.append(f"SQL does not parse: {str(e).splitlines()[0]}")
        for t, label in reads:
            link(t, step_id(i), label=label)
    for i, d in enumerate(dests if isinstance(dests, list) else []):
        if isinstance(d, dict) and d.get("from"):
            link(str(d["from"]), dest_id(i), label="when" if d.get("when") else "")
    posts = data.get("post") or []
    sinks = [nid for nid in nodes if nid.startswith(("source:", "step:", "dest:"))]
    sinks = [nid for nid in sinks if not any(e.src == nid for e in edges)]
    for i, a in enumerate(posts if isinstance(posts, list) else []):
        a = a if isinstance(a, dict) else {}
        action = str(a.get("action") or "?")
        src = _where({"connection": a.get("connection"), "path": a.get("from")})
        to = _where({"connection": a.get("to_connection"), "path": a.get("to")})
        sub = f"{src} → {to}" if action != "delete" and to else src
        n = Node(post_id(i), "post", f"{i + 1}. {POST_LABEL.get(action, action)}", sub)
        n.icon = POST_ICON.get(action, "file")
        nodes[n.id] = n
        if i == 0:
            edges += [Edge(sid, n.id, "after") for sid in sinks]
    g = Graph(nodes, edges)
    layout(g, order or [])
    return g


def post_id(i: int) -> str:
    return f"post:{i}"


def _where(d: dict[str, Any]) -> str:
    path = str(d.get("path") or d.get("files") or "")
    conn = d.get("connection")
    return f"{conn}:{path}" if conn else path


def step_kind(s: dict[str, Any]) -> tuple[str, str]:
    """(node kind, subtitle) for a step's plain data."""
    t = s.get("transform")
    if isinstance(t, dict):
        typ = str(t.get("type") or "?")
        return "step-transform", TRANSFORM_LABELS.get(typ, "Transform") + " · transform"
    sc = s.get("script")
    if isinstance(sc, dict):
        lang = sc.get("language") or "python"
        if lang != "python":
            return "step-script", f"{'VB.NET' if lang == 'vb' else 'C#'} script · SSIS"
        return "step-script", f"Python script · {sc.get('mode') or 'rows'}"
    return "step", "SQL step"


def step_reads(s: dict[str, Any]) -> list[tuple[str, str]]:
    """(table, edge label) a transform or script step reads, from its plain data."""
    t = s.get("transform")
    if isinstance(t, dict):
        typ = t.get("type")
        if typ == "merge_join":
            pairs = [(t.get("left"), "left"), (t.get("right"), "right")]
        elif typ == "union_all":
            pairs = [(x, "") for x in t.get("inputs") or []]
        elif typ == "lookup":
            pairs = [(t.get("input"), ""), (t.get("reference"), "reference")]
        else:
            pairs = [(t.get("input"), "")]
        return [(str(x), lb) for x, lb in pairs if x]
    sc = s.get("script")
    if isinstance(sc, dict):
        ins = [str(x) for x in sc.get("inputs") or [] if x]
        return [(x, "" if i == 0 else "table") for i, x in enumerate(ins)]
    return []


def step_outputs(s: dict[str, Any]) -> list[str]:
    """Named outputs of a multi-output transform (tables `<step>__<output>`)."""
    t = s.get("transform")
    if not isinstance(t, dict):
        return []
    if t.get("type") == "conditional_split":
        outs = [str(o.get("name")) for o in t.get("outputs") or [] if isinstance(o, dict)]
        return [o for o in outs if o] + [str(t.get("default_output") or "default")]
    if t.get("type") == "lookup":
        return ["matched"] + (["unmatched"] if t.get("no_match") == "redirect" else [])
    return []


def layout(g: Graph, order: list[str]) -> None:
    real = list(g.nodes)
    hint = {nid: i for i, nid in enumerate(_order_ids(order, g))}
    rank = {nid: hint.get(nid, len(hint) + i) for i, nid in enumerate(real)}
    preds: dict[str, list[str]] = {n: [] for n in real}
    for e in g.edges:
        preds[e.dst].append(e.src)
    # Longest path from the inputs; edges that close a cycle are ignored.
    layer: dict[str, int] = {}
    state: dict[str, int] = {}

    def visit(n: str) -> int:
        if n in layer:
            return layer[n]
        if state.get(n) == 1:
            return -1
        state[n] = 1
        lv = 0
        for p in preds[n]:
            pl = visit(p)
            if pl >= 0:
                lv = max(lv, pl + 1)
        state[n] = 2
        layer[n] = lv
        return lv

    for n in sorted(real, key=rank.__getitem__):
        visit(n)
    posts = [n for n in real if g.nodes[n].kind == "post"]
    if posts:
        top = max((layer[n] for n in real if n not in posts), default=-1) + 1
        for n in posts:
            layer[n] = top
    # Dummy points so long edges route between columns, not through nodes.
    chains: dict[int, list[str]] = {}
    adj: list[tuple[str, str]] = []
    for ei, e in enumerate(g.edges):
        a, b = layer[e.src], layer[e.dst]
        chain = [e.src]
        if b > a + 1:
            for lv in range(a + 1, b):
                did = f"~{ei}:{lv}"
                g.nodes[did] = Node(did, "dummy", "", "", dummy=True)
                layer[did] = lv
                rank[did] = rank[e.src]
                chain.append(did)
        chain.append(e.dst)
        chains[ei] = chain
        adj += list(zip(chain, chain[1:], strict=False))
    up: dict[str, list[str]] = {n: [] for n in g.nodes}
    down: dict[str, list[str]] = {n: [] for n in g.nodes}
    for a, b in adj:
        if layer[b] == layer[a] + 1:
            down[a].append(b)
            up[b].append(a)
    nlayers = max(layer.values(), default=-1) + 1
    layers: list[list[str]] = [[] for _ in range(nlayers)]
    for n in sorted(g.nodes, key=lambda x: (rank[x], x)):
        layers[layer[n]].append(n)
    pos = {n: i for lv in layers for i, n in enumerate(lv)}

    def sweep(rng: range, neigh: dict[str, list[str]]) -> None:
        for lv in rng:

            def bary(n: str) -> float:
                ns = neigh[n]
                return sum(pos[x] for x in ns) / len(ns) if ns else pos[n]

            layers[lv].sort(key=lambda n: (bary(n), pos[n]))
            for i, n in enumerate(layers[lv]):
                pos[n] = i

    for _ in range(SWEEPS):
        sweep(range(1, nlayers), up)
        sweep(range(nlayers - 2, -1, -1), down)
    tallest = max((len(lv) for lv in layers), default=0)
    pitch = NODE_H + GAP_Y
    for lv, members in enumerate(layers):
        offset = (tallest - len(members)) * pitch / 2
        for i, n in enumerate(members):
            node = g.nodes[n]
            node.layer, node.pos = lv, i
            node.x = PAD + lv * (NODE_W + GAP_X)
            node.y = PAD + offset + i * pitch
    g.width = PAD * 2 + max(nlayers, 1) * NODE_W + max(nlayers - 1, 0) * GAP_X
    g.height = PAD * 2 + max(tallest, 1) * pitch - GAP_Y
    for ei, e in enumerate(g.edges):
        pts: list[tuple[float, float]] = []
        chain = chains[ei]
        for j, nid in enumerate(chain):
            n = g.nodes[nid]
            cy = n.y + NODE_H / 2
            if j == 0:
                pts.append((n.x + NODE_W, cy))
            elif j == len(chain) - 1:
                pts.append((n.x, cy))
            else:
                pts += [(n.x, cy), (n.x + NODE_W, cy)]
        e.points = pts


def _order_ids(order: list[str], g: Graph) -> list[str]:
    """Map `execution_order()` names (`dest[i]`, lower-case tables) to node ids."""
    by_table = {}
    for nid, n in g.nodes.items():
        if nid.startswith(("source:", "step:")):
            by_table[n.title.lower()] = nid
    out = []
    for o in order:
        if o.startswith("dest[") and o.endswith("]"):
            out.append(dest_id(int(o[5:-1])))
        elif o in by_table:
            out.append(by_table[o])
    return out


def _path(points: list[tuple[float, float]]) -> str:
    if not points:
        return ""
    d = [f"M{points[0][0]:.1f},{points[0][1]:.1f}"]
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        if abs(y0 - y1) < 0.5:
            d.append(f"L{x1:.1f},{y1:.1f}")
        else:
            dx = (x1 - x0) / 2
            d.append(f"C{x0 + dx:.1f},{y0:.1f} {x1 - dx:.1f},{y1:.1f} {x1:.1f},{y1:.1f}")
    return " ".join(d)


DB_TYPES = {"sqlserver": "SQL Server", "postgres": "PostgreSQL", "mysql": "MySQL",
            "oracle": "Oracle"}  # fmt: skip
POST_LABEL = {"copy": "Copy files", "move": "Move files", "rename": "Move files",
              "delete": "Delete files"}  # fmt: skip
POST_ICON = {"copy": "copy", "move": "arrow-right", "rename": "arrow-right", "delete": "trash"}

KIND_ICON = {
    "source-file": "file",
    "source-db": "database",
    "source-http": "globe",
    "dest-db": "database",
    "dest-http": "globe",
    "dest-email": "mail",
    "post": "flag",
    "source-dataverse": "database",
    "step": "terminal",
    "step-transform": "transform",
    "step-script": "braces",
    "dest-dataverse": "target",
    "dest-file": "download",
    "missing": "alert",
}

KIND_LABEL = {
    "source-file": "File source",
    "source-dataverse": "Dataverse source",
    "step": "SQL step",
    "step-transform": "Transform",
    "step-script": "Python script (local code)",
    "dest-dataverse": "Dataverse destination",
    "dest-file": "File output",
    "source-db": "Database source",
    "source-http": "Web API source",
    "dest-db": "Database destination",
    "dest-http": "Web API destination",
    "dest-email": "Email",
    "post": "After the job (file action)",
    "missing": "Unknown table",
}


def render_svg(g: Graph, href: str, selected: str | None = None) -> Markup:
    """SVG markup; clicking a node loads `href` + node id into the side panel (htmx)."""
    out = [
        f'<svg class="dag" xmlns="http://www.w3.org/2000/svg" width="{g.width:.0f}" '
        f'height="{g.height:.0f}" viewBox="0 0 {g.width:.0f} {g.height:.0f}" role="img" '
        'aria-label="Job flow diagram">',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
        'class="arrowhead"/></marker></defs>',
    ]
    for e in g.edges:
        title = f"<title>{escape(e.label or e.kind)}</title>" if e.label or e.kind != "data" else ""
        out.append(
            f'<path class="edge e-{e.kind}" d="{_path(e.points)}" marker-end="url(#arrow)">'
            f"{title}</path>"
        )
        src = g.nodes.get(e.src)
        if e.table and e.points and src is not None and src.run:
            out.append(
                f'<path class="ehit" d="{_path(e.points)}" data-table="{escape(e.table)}">'
                f"<title>Rows of {escape(e.table)} (data viewer)</title></path>"
            )
            (x0, y0) = e.points[0]
            out.append(
                f'<text class="erows" data-erows="{escape(src.run)}" x="{x0 + 8:.1f}" '
                f'y="{y0 - 6:.1f}"></text>'
            )
        if e.label and e.points and e.label not in ("when",):
            x, y = e.points[-1]
            out.append(
                f'<text class="elabel" x="{x - GAP_X / 2:.1f}" y="{y - 7:.1f}" '
                f'text-anchor="middle">{escape(_short(e.label, 14))}</text>'
            )
    for n in g.real_nodes():
        cls = ["node", f"k-{n.kind}"]
        if n.errors:
            cls.append("has-err")
        elif n.warnings:
            cls.append("has-warn")
        if n.todo:
            cls.append("todo")
        if n.disabled:
            cls.append("disabled")
        if n.id == selected:
            cls.append("sel")
        link = href + quote(n.id, safe="")
        tip = [KIND_LABEL.get(n.kind, n.kind), n.title, n.subtitle, *n.errors, *n.warnings]
        if n.env_note:
            tip.append(n.env_note)
        if n.conn_note:
            tip.append(n.conn_note)
        if n.todo:
            tip.append(f"{n.todo} TODO item(s)")
        attrs = ""
        if n.kind != "missing":
            attrs = (
                f'tabindex="0" role="link" hx-get="{escape(link)}&amp;panel=1" '
                f'hx-target="#panel" hx-push-url="{escape(link)}" '
                "hx-trigger=\"click, keyup[key=='Enter']\""
            )
        icon = n.icon or KIND_ICON.get(n.kind, "file")
        dbg = f' data-run="{escape(n.run)}"' if n.run else ""
        if n.table:
            dbg += f' data-table="{escape(n.table)}"'
        out.append(
            f'<g class="{" ".join(cls)}" data-node="{escape(n.id)}"{dbg} {attrs}>'
            f"<title>{escape(chr(10).join(t for t in tip if t))}</title>"
            f'<rect x="{n.x:.1f}" y="{n.y:.1f}" width="{NODE_W}" height="{NODE_H}" rx="8"/>'
            f'<rect class="band" x="{n.x:.1f}" y="{n.y:.1f}" width="6" height="{NODE_H}" rx="3"/>'
            f'<rect class="ntile" x="{n.x + 14:.1f}" y="{n.y + 16:.1f}" width="28" height="28" '
            'rx="7"/>'
            f'<use class="nicon" href="/static/icons.svg#{icon}" '
            f'x="{n.x + 20:.1f}" y="{n.y + 22:.1f}" width="16" height="16"/>'
            f'<text class="t1" x="{n.x + 52:.1f}" y="{n.y + 26:.1f}">{escape(_short(n.title, 22))}'
            "</text>"
            f'<text class="t2" x="{n.x + 52:.1f}" y="{n.y + 43:.1f}">'
            f"{escape(_short(n.subtitle, 26))}</text>"
        )
        if n.run:
            out.append(
                f'<text class="nrows" x="{n.x + NODE_W - 10:.1f}" y="{n.y + NODE_H - 7:.1f}" '
                'text-anchor="end"></text>'
                f'<g class="nstat" transform="translate({n.x + NODE_W - 22:.1f},{n.y + 8:.1f})">'
                "</g>"
                f'<circle class="bp" cx="{n.x - 9:.1f}" cy="{n.y + NODE_H / 2:.1f}" r="5" '
                f'data-bp="{escape(n.run)}"><title>Breakpoint: click to hold the run here'
                "</title></circle>"
            )
        bx = n.x + NODE_W - 8
        for text, kind in _badges(n):
            w = 8 + 7 * len(text)
            bx -= w
            out.append(
                f'<g class="nbadge b-{kind}"><rect x="{bx:.1f}" y="{n.y - 8:.1f}" '
                f'width="{w}" height="16" rx="8"/><text x="{bx + w / 2:.1f}" '
                f'y="{n.y + 4:.1f}" text-anchor="middle">{escape(text)}</text></g>'
            )
            bx -= 4
        out.append("</g>")
    out.append("</svg>")
    return Markup("".join(out))


def _badges(n: Node) -> list[tuple[str, str]]:
    b = []
    if n.errors:
        b.append((f"{len(n.errors)} err", "err"))
    if n.warnings:
        b.append((f"{len(n.warnings)} warn", "warn"))
    if n.todo:
        b.append((f"TODO {n.todo}", "todo"))
    if n.disabled:
        b.append(("off", "off"))
    if n.env:
        b.append((f"env {_short(n.env, 12)}", f"env b-{n.env_level or 'off'}"))
    if n.conn_note:
        b.append(("read-only", "warn"))
    return b
