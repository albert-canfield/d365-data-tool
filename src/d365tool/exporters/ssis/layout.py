"""The designer layout (`DesignTimeProperties` CDATA): node positions, edges, annotations.

Nodes are placed in layers by their longest distance from a start node, so the diagram
reads top to bottom; edges are straight segments. The designer re-routes edges when a
node is moved, and rebuilds the whole layout if this section is removed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from xml.sax.saxutils import quoteattr

if TYPE_CHECKING:
    from d365tool.exporters.ssis.dtsx import DataFlow, Package

NS = (
    'xmlns="clr-namespace:Microsoft.SqlServer.IntegrationServices.Designer.Model.Serialization;'
    'assembly=Microsoft.SqlServer.IntegrationServices.Graph" '
    'xmlns:mssgle="clr-namespace:Microsoft.SqlServer.Graph.LayoutEngine;'
    'assembly=Microsoft.SqlServer.Graph" '
    'xmlns:assembly="http://schemas.microsoft.com/winfx/2006/xaml" '
    'xmlns:mssgm="clr-namespace:Microsoft.SqlServer.Graph.Model;assembly=Microsoft.SqlServer.Graph"'
)
HEADER = "\n".join(
    [
        '<?xml version="1.0"?>',
        "<!--This CDATA section contains the layout information of the package. The section "
        "includes information such as (x,y) coordinates, width, and height.-->",
        "<!--If you manually edit this section and make a mistake, you can delete it. -->",
        "<!--The package will still be able to load normally but the previous layout "
        "information will be lost and the designer will automatically re-arrange the elements "
        "on the design surface.-->",
        "<Objects",
        '  Version="8">',
        "  <!--Each node below will contain properties that do not affect runtime behavior.-->",
    ]
)

NODE_H = 42
GAP_X = 40
GAP_Y = 60
NOTE_W = 360


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.2f}".rstrip("0").rstrip(".")


def node_width(name: str) -> int:
    return max(120, 7 * len(name) + 60)


def place(nodes: list[str], edges: list[tuple[str, str]]) -> dict[str, tuple[float, float, int]]:
    """Node -> (left, top, width), layered by longest path from a root."""
    level = {n: 0 for n in nodes}
    for _ in range(len(nodes)):
        changed = False
        for a, b in edges:
            if a in level and b in level and level[b] < level[a] + 1:
                level[b] = level[a] + 1
                changed = True
        if not changed:
            break
    rows: dict[int, list[str]] = {}
    for n in nodes:
        rows.setdefault(level[n], []).append(n)
    out: dict[str, tuple[float, float, int]] = {}
    widest = max((sum(node_width(n) + GAP_X for n in row) for row in rows.values()), default=0)
    for lv, row in sorted(rows.items()):
        total = sum(node_width(n) + GAP_X for n in row) - GAP_X
        x = 40 + (widest - total) / 2
        for n in row:
            w = node_width(n)
            out[n] = (x, 40 + lv * (NODE_H + GAP_Y), w)
            x += w + GAP_X
    return out


def _edge(
    edge_id: str, start: tuple[float, float, int], end: tuple[float, float, int], data: bool
) -> str:
    sx, sy = start[0] + start[2] / 2, start[1] + NODE_H
    ex, ey = end[0] + end[2] / 2, end[1]
    dx, dy = ex - sx, ey - sy
    label = (
        '<mssgm:EdgeLabel BoundingBox="0,0,0,0" RelativePosition="Any" />'
        if data
        else "<EdgeLabelCollection />"
    )
    return f"""
        <EdgeLayout
          Id={quoteattr(edge_id)}
          TopLeft="{_fmt(sx)},{_fmt(sy)}">
          <EdgeLayout.Curve>
            <mssgle:Curve
              StartConnector="{{assembly:Null}}"
              EndConnector="{_fmt(dx)},{_fmt(dy)}"
              Start="0,0"
              End="{_fmt(dx)},{_fmt(dy - 7.5)}">
              <mssgle:Curve.Segments>
                <mssgle:SegmentCollection
                  Capacity="5">
                  <mssgle:LineSegment
                    End="{_fmt(dx)},{_fmt(dy - 7.5)}" />
                </mssgle:SegmentCollection>
              </mssgle:Curve.Segments>
            </mssgle:Curve>
          </EdgeLayout.Curve>
          <EdgeLayout.Labels>
            {label}
          </EdgeLayout.Labels>
        </EdgeLayout>"""


def _node(node_id: str, pos: tuple[float, float, int]) -> str:
    return f"""
        <NodeLayout
          Size="{pos[2]},{NODE_H}"
          Id={quoteattr(node_id)}
          TopLeft="{_fmt(pos[0])},{_fmt(pos[1])}" />"""


def _notes(parent: str, notes: list[tuple[str, str]], top: float) -> str:
    out = []
    y = top
    for guid, text in notes:
        lines = text.count("\n") + 1
        h = 24 + 16 * lines
        out.append(
            f"""
        <AnnotationLayout
          Text={quoteattr(text)}
          ParentId={quoteattr(parent)}
          FontInfo="{{assembly:Null}}"
          Size="{NOTE_W},{h}"
          Id="{guid.strip("{}").lower()}"
          TopLeft="40,{_fmt(y)}" />"""
        )
        y += h + 20
    return "".join(out)


def _graph(body: str) -> str:
    return f"""
    <LayoutInfo>
      <GraphLayout
        Capacity="16" {NS}>{body}
      </GraphLayout>
    </LayoutInfo>"""


def _flow_layout(flow: DataFlow, ids: object) -> str:
    names = [c.ref_id for c in flow.components]
    edges = [(p.start.owner.ref_id, p.end.owner.ref_id) for p in flow.paths]  # type: ignore[union-attr]
    notes = [(ids.guid(a.key), a.text) for a in flow.annotations]  # type: ignore[attr-defined]
    pos = place(names, edges)
    shift = 0.0
    if notes:
        shift = NOTE_W + 60
        pos = {k: (x + shift, y, w) for k, (x, y, w) in pos.items()}
    body = "".join(_node(n, pos[n]) for n in names)
    body += "".join(
        _edge(f"{flow.ref_id}.Paths[{p.name}]", pos[a], pos[b], True)
        for p, (a, b) in zip(flow.paths, edges, strict=True)
    )
    body += _notes(flow.ref_id, notes, 40)
    return f"""
  <TaskHost
    design-time-name={quoteattr(flow.ref_id)}>{_graph(body)}
  </TaskHost>"""


def package_layout(pkg: Package) -> str:
    names = [t.ref_id for t in pkg.tasks]
    edges = [(c.start.ref_id, c.end.ref_id) for c in pkg.constraints]
    pos = place(names, edges)
    body = "".join(_node(n, pos[n]) for n in names)
    for i, (a, b) in enumerate(edges):
        name = "Constraint" if i == 0 else f"Constraint {i}"
        body += _edge(f"Package.PrecedenceConstraints[{name}]", pos[a], pos[b], False)
    out = [
        HEADER,
        f"""
  <Package
    design-time-name="Package">{_graph(body)}
  </Package>""",
    ]
    for t in pkg.tasks:
        if t.flow is not None and t.flow.components:
            out.append(_flow_layout(t.flow, pkg.ids))
    out.append("\n</Objects>")
    return "".join(out)
