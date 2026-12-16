"""The user guide: Markdown pages in `ui/help/pages/`, listed in `ui/help/guide.yaml`.

Pages are plain Markdown (headings, paragraphs, lists, tables, fenced code, `> ` notes and
inline code, bold, italics and links). Headings get ids from their text, or from a trailing
`{#id}`, so `/help/<page>#<id>` is a stable deep link. A page whose source holds the line
`<!-- cli-reference -->` gets the command reference generated from the typer app, so it
cannot drift from `d365 --help`.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

HELP_DIR = Path(__file__).parent / "help"
PAGES_DIR = HELP_DIR / "pages"
CLI_MARKER = "<!-- cli-reference -->"

_HEADING = re.compile(r"^(#{1,4})\s+(.*?)\s*(?:\{#([A-Za-z0-9_-]+)\})?\s*$")
_BULLET = re.compile(r"^(\s*)[-*]\s+(.*)$")
_NUMBERED = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_INLINE = re.compile(
    r"`([^`]+)`|\*\*(.+?)\*\*|(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])|\[([^\]]+)\]\(([^)\s]+)\)"
)


@dataclass
class Heading:
    level: int
    id: str
    text: str


@dataclass
class Section:
    """One searchable chunk: a heading (or the page intro) and its plain text."""

    anchor: str
    title: str
    text: str


@dataclass
class Page:
    slug: str
    title: str
    summary: str
    icon: str = "info"
    special: str = ""
    source: str = ""
    html: str = ""
    headings: list[Heading] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)

    @property
    def url(self) -> str:
        return "/help" if self.slug == "overview" else f"/help/{self.slug}"

    def toc(self) -> list[Heading]:
        return [h for h in self.headings if h.level == 2]


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", re.sub(r"`", "", text).lower()).strip("-")
    return s or "section"


def _inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(html.escape(text[pos : m.start()], quote=False))
        code, bold, em, label, href = m.groups()
        if code is not None:
            out.append(f"<code>{html.escape(code, quote=False)}</code>")
        elif bold is not None:
            out.append(f"<strong>{_inline(bold)}</strong>")
        elif em is not None:
            out.append(f"<em>{_inline(em)}</em>")
        else:
            external = href.startswith(("http://", "https://"))
            attrs = ' target="_blank" rel="noopener"' if external else ""
            out.append(f'<a href="{html.escape(href)}"{attrs}>{_inline(label)}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out)


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", _INLINE.sub(lambda m: next(g for g in m.groups()[:4] if g), text))


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def render(md: str) -> tuple[str, list[Heading], list[Section]]:
    """Markdown to HTML, with the headings (for the contents) and plain-text sections."""
    lines = md.splitlines()
    out: list[str] = []
    headings: list[Heading] = []
    sections: list[Section] = [Section("", "", "")]
    used: set[str] = set()
    i = 0

    def add_text(t: str) -> None:
        sections[-1].text += " " + t

    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("```"):
            lang = line[3:].strip()
            i += 1
            buf: list[str] = []
            while i < len(lines) and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            cls = f' class="lang-{html.escape(lang)}"' if lang else ""
            code = html.escape("\n".join(buf), quote=False)
            out.append(f'<pre tabindex="0"><code{cls}>{code}</code></pre>')
            add_text(" ".join(buf))
            continue
        m = _HEADING.match(line)
        if m:
            level = len(m.group(1))
            text = m.group(2)
            base = m.group(3) or slugify(text)
            hid, n = base, 2
            while hid in used:
                hid, n = f"{base}-{n}", n + 1
            used.add(hid)
            headings.append(Heading(level, hid, _plain(text)))
            if level >= 2:
                sections.append(Section(hid, _plain(text), ""))
            link = f'<a class="anchor" href="#{hid}" aria-label="Link to this section">#</a>'
            out.append(
                f'<h{level} id="{hid}">{_inline(text)}{link if level > 1 else ""}</h{level}>'
            )
            i += 1
            continue
        if line.startswith("> "):
            buf = []
            while i < len(lines) and lines[i].startswith(">"):
                buf.append(lines[i][1:].strip())
                i += 1
            text = " ".join(buf)
            out.append(f'<div class="guide-note" role="note"><p>{_inline(text)}</p></div>')
            add_text(_plain(text))
            continue
        if (
            line.lstrip().startswith("|")
            and i + 1 < len(lines)
            and set(lines[i + 1].strip()) <= set("|-: ")
        ):
            head = _cells(line)
            i += 2
            rows: list[list[str]] = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            t = "".join(f"<th>{_inline(c)}</th>" for c in head)
            body = "".join(
                "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows
            )
            out.append(
                f'<div class="guide-table"><table><thead><tr>{t}</tr></thead>'
                f"<tbody>{body}</tbody></table></div>"
            )
            add_text(" ".join(_plain(c) for r in [head, *rows] for c in r))
            continue
        lm = _BULLET.match(line) or _NUMBERED.match(line)
        if lm:
            ordered = bool(_NUMBERED.match(line)) and not _BULLET.match(line)
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while i < len(lines):
                cur = lines[i]
                bm = _BULLET.match(cur) or _NUMBERED.match(cur)
                if bm and len(bm.group(1)) == 0:
                    items.append(bm.group(2))
                elif cur.startswith("  ") and cur.strip() and items:
                    items[-1] += " " + cur.strip()
                else:
                    break
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in items) + f"</{tag}>")
            add_text(" ".join(_plain(x) for x in items))
            continue
        buf = []
        while i < len(lines) and lines[i].strip() and not _starts_block(lines[i]):
            buf.append(lines[i].strip())
            i += 1
        text = " ".join(buf)
        out.append(f"<p>{_inline(text)}</p>")
        add_text(_plain(text))
    return "\n".join(out), headings, [s for s in sections if s.text.strip() or s.title]


def _starts_block(line: str) -> bool:
    return bool(
        line.startswith(("```", "> "))
        or _HEADING.match(line)
        or _BULLET.match(line)
        or _NUMBERED.match(line)
        or line.lstrip().startswith("|")
    )


def cli_reference() -> str:
    """Markdown for every `d365` command, read from the typer app."""
    import typer.main

    from d365tool.cli import app

    root = typer.main.get_command(app)
    top: list[str] = []
    detail: list[str] = []

    def options(cmd: Any) -> list[str]:
        rows = ["| Option | What it does |", "|---|---|"]
        for p in cmd.params:
            name = p.name
            if p.param_type_name == "option":
                flags = " / ".join(p.opts + p.secondary_opts)
                if name in ("install_completion", "show_completion"):
                    continue
                text = (getattr(p, "help", "") or "").replace("|", "/")
                rows.append(f"| `{flags}` | {text} |")
            else:
                req = "" if not p.required else " (required)"
                rows.append(f"| `{name.upper()}` | Argument{req} |")
        return rows if len(rows) > 2 else []

    def walk(cmd: Any, path: list[str]) -> None:
        full = " ".join(path)
        names = cmd.list_commands(None) if hasattr(cmd, "list_commands") else []
        if len(path) > 1 and not names:
            slug = slugify(full)
            text = ((cmd.help or "").strip().split("\n\n")[0]).replace("\n", " ")
            detail.append(f"### `{full}` {{#cmd-{slug}}}\n")
            detail.append(text + "\n")
            usage = f"{full} " + " ".join(
                f"{p.name.upper()}" if p.param_type_name != "option" else ""
                for p in cmd.params
                if p.param_type_name != "option"
            )
            detail.append(f"```\n{usage.strip()} [OPTIONS]\n```\n")
            detail.extend(options(cmd))
            detail.append("")
        for n in names:
            walk(cmd.get_command(None, n), [*path, n])

    def listing(cmd: Any, path: list[str]) -> None:
        names = cmd.list_commands(None) if hasattr(cmd, "list_commands") else []
        if len(path) > 1:
            full = " ".join(path)
            text = ((cmd.help or "").strip().split("\n\n")[0]).replace("\n", " ")
            label = f"`{full}`" if names else f"[`{full}`](#cmd-{slugify(full)})"
            top.append(f"| {label} | {text} |")
        for n in names:
            listing(cmd.get_command(None, n), [*path, n])

    listing(root, ["d365"])
    walk(root, ["d365"])
    head = [
        "## All commands {#all-commands}\n",
        "| Command | What it does |",
        "|---|---|",
        *top,
        "",
    ]
    return "\n".join([*head, "## Command details {#command-details}\n", *detail])


@lru_cache(maxsize=1)
def load_guide() -> list[Page]:
    data = yaml.safe_load((HELP_DIR / "guide.yaml").read_text(encoding="utf-8"))
    pages: list[Page] = []
    for raw in data["pages"]:
        p = Page(
            slug=raw["slug"],
            title=raw["title"],
            summary=raw.get("summary", ""),
            icon=raw.get("icon", "info"),
            special=raw.get("special", ""),
        )
        if not p.special:
            p.source = (PAGES_DIR / f"{p.slug}.md").read_text(encoding="utf-8")
            md = (
                p.source.replace(CLI_MARKER, cli_reference())
                if CLI_MARKER in p.source
                else p.source
            )
            p.html, p.headings, p.sections = render(md)
        else:
            for sec in raw.get("sections", []):
                p.headings.append(Heading(2, sec["id"], sec["title"]))
                p.sections.append(Section(sec["id"], sec["title"], sec["title"]))
        pages.append(p)
    return pages


def get_page(slug: str) -> Page | None:
    return next((p for p in load_guide() if p.slug == slug), None)


def search_index() -> list[dict[str, str]]:
    """One entry per page section, for the guide's search box."""
    out: list[dict[str, str]] = []
    for p in load_guide():
        out.append(
            {
                "page": p.slug,
                "url": p.url,
                "title": p.title,
                "anchor": "",
                "heading": "",
                "text": p.summary,
            }
        )
        for s in p.sections:
            out.append(
                {
                    "page": p.slug,
                    "url": p.url,
                    "title": p.title,
                    "anchor": s.anchor,
                    "heading": s.title,
                    "text": s.text.strip(),
                }
            )
    return out
