"""Small, valid example jobs and flows shipped with the tool (generic contoso data).

`d365 init` copies them into a new project, and MCP clients read them through
`d365://examples/{name}` and `list_examples`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).parent
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Example:
    name: str
    kind: str  # job / flow
    title: str
    text: str


def example_names() -> list[str]:
    return sorted(p.stem for p in HERE.glob("*.yaml"))


def read_example(name: str) -> Example:
    """The example called `name` (its file stem); ValueError when there is none."""
    if not NAME_RE.fullmatch(name or "") or name not in example_names():
        raise ValueError(f"No example '{name}'. Available: {', '.join(example_names())}.")
    text = (HERE / f"{name}.yaml").read_text(encoding="utf-8")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    kind = "flow" if re.search(r"^flow:", text, re.M) else "job"
    title = first.lstrip("# ").strip() if first.startswith("#") else name
    return Example(name=name, kind=kind, title=title, text=text)


def examples() -> list[Example]:
    return [read_example(n) for n in example_names()]
