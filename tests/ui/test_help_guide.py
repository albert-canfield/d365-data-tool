from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import typer.main
import yaml

from d365tool.cli import app as cli_app
from d365tool.config import DataConnectionKind
from d365tool.jobs.flow_models import CONTAINER_TYPES, TASK_MODELS
from d365tool.jobs.models import CHECK_TYPES
from d365tool.jobs.transforms import TRANSFORM_MODELS
from d365tool.mcp.access import GROUP_LABELS
from d365tool.ui import guide
from d365tool.write import Action, Bypass

ROOT = Path(__file__).resolve().parents[2]
PAGES = guide.load_guide()
SLUGS = [p.slug for p in PAGES]


def page_ids(slug: str) -> set[str]:
    p = guide.get_page(slug)
    assert p is not None
    return {h.id for h in p.headings}


def source(slug: str) -> str:
    p = guide.get_page(slug)
    assert p is not None
    return p.source


def test_guide_lists_the_expected_pages():
    assert SLUGS == [
        "overview",
        "getting-started",
        "queries",
        "jobs",
        "flows",
        "versions",
        "running-safely",
        "connectors",
        "scheduling",
        "ssis",
        "solutions",
        "mcp",
        "cli",
        "reference",
    ]
    assert len(set(SLUGS)) == len(SLUGS)


@pytest.mark.parametrize("slug", SLUGS)
def test_every_page_has_content(slug):
    p = guide.get_page(slug)
    assert p is not None and p.title and p.summary
    if p.special:
        assert p.toc()
        return
    assert (guide.PAGES_DIR / f"{slug}.md").is_file()
    assert len(p.source) > 600, f"{slug} is too short"
    assert p.html.startswith("<h1")
    assert len(p.toc()) >= 2


def test_every_markdown_file_is_listed():
    files = {f.stem for f in guide.PAGES_DIR.glob("*.md")}
    listed = {p.slug for p in PAGES if not p.special}
    assert files == listed


@pytest.mark.parametrize("slug", SLUGS)
def test_routes_render(client, slug):
    url = "/help" if slug == "overview" else f"/help/{slug}"
    r = client.get(url)
    assert r.status_code == 200
    page = guide.get_page(slug)
    assert page is not None
    assert f"{page.title} - Help" in r.text
    assert 'aria-label="User guide contents"' in r.text
    assert "data-guide-search" in r.text
    assert 'aria-current="page"' in r.text
    if not page.special:
        assert f'id="{page.headings[0].id}"' in r.text


def test_overview_is_also_reachable_by_name(client):
    assert client.get("/help/overview").status_code == 200


def test_unknown_page_is_404(client):
    assert client.get("/help/no-such-page").status_code == 404


def test_reference_page_keeps_the_cheat_sheets(client):
    t = client.get("/help/reference").text
    assert "Keyboard shortcuts" in t and "cheat sheet" in t
    assert "${" not in t.split('id="hp-sql"', 1)[1].split('id="hp-about"', 1)[0]
    for anchor in ("keys", "sql", "fetchxml", "about"):
        assert f'href="/help/reference#{anchor}"' in t


def test_search_index_covers_every_page(client):
    j = client.get("/help/search.json").json()
    entries = j["entries"]
    assert {e["page"] for e in entries} == set(SLUGS)
    assert any(e["anchor"] == "transforms" and e["page"] == "jobs" for e in entries)
    assert all({"url", "title", "anchor", "heading", "text"} <= set(e) for e in entries)


def test_toc_links_resolve(client):
    for p in PAGES:
        t = client.get(p.url).text
        toc = t.split("data-guide-pages>", 1)[1].split("data-guide-results", 1)[0]
        hrefs = re.findall(r'href="([^"]+)"', toc)
        assert hrefs
        for href in hrefs:
            path, _, frag = href.partition("#")
            slug = "overview" if path == "/help" else path.removeprefix("/help/")
            assert slug in SLUGS, href
            if frag:
                assert frag in page_ids(slug), href
        assert any(h == p.url for h in hrefs)


def test_internal_links_and_anchors_are_not_broken():
    broken: list[str] = []
    for p in PAGES:
        if p.special:
            continue
        own = {h.id for h in p.headings}
        for href in re.findall(r'href="([^"]+)"', p.html):
            if href.startswith(("http://", "https://")):
                continue
            path, _, frag = href.partition("#")
            if not path:
                if frag not in own:
                    broken.append(f"{p.slug}: #{frag}")
                continue
            if not path.startswith("/help"):
                broken.append(f"{p.slug}: {href}")
                continue
            slug = "overview" if path == "/help" else path.removeprefix("/help/")
            if slug not in SLUGS:
                broken.append(f"{p.slug}: {href}")
            elif frag and frag not in page_ids(slug):
                broken.append(f"{p.slug}: {href}")
    assert not broken, broken


def test_heading_ids_are_unique_per_page():
    for p in PAGES:
        ids = [h.id for h in p.headings]
        assert len(ids) == len(set(ids)), p.slug
        assert all(re.fullmatch(r"[A-Za-z0-9_-]+", i) for i in ids)


def test_field_help_links_point_into_the_guide():
    raw = yaml.safe_load((guide.HELP_DIR / "fields.yaml").read_text(encoding="utf-8"))
    docs = [v["docs"] for v in raw.values() if isinstance(v, dict) and v.get("docs")]
    assert docs
    for href in docs:
        path, _, frag = href.partition("#")
        slug = "overview" if path == "/help" else path.removeprefix("/help/")
        assert slug in SLUGS, href
        assert not frag or frag in page_ids(slug), href
    for topic in ("sql", "fetchxml"):
        raw = yaml.safe_load((guide.HELP_DIR / f"{topic}.yaml").read_text(encoding="utf-8"))
        text = yaml.safe_dump(raw)
        for href in re.findall(r"/help[\w/#-]*", text):
            path, _, frag = href.partition("#")
            slug = "overview" if path == "/help" else path.removeprefix("/help/")
            assert slug in SLUGS and (not frag or frag in page_ids(slug)), href


def test_syntax_drawer_links_to_the_guide(client):
    t = client.get("/query?profile=dev").text
    assert 'href="/help/queries#sql"' in t


def test_every_transform_is_documented():
    ids = page_ids("jobs")
    for t in TRANSFORM_MODELS:
        assert f"t-{t.replace('_', '-')}" in ids, t
    text = source("jobs")
    for t in TRANSFORM_MODELS:
        assert f"type: {t}" in text, f"no example for {t}"


def test_every_flow_task_and_container_is_documented():
    text = source("flows")
    for t in TASK_MODELS:
        assert f"`{t}`" in text, t
    for t in CONTAINER_TYPES:
        assert f"`{t}`" in text, t
    for word in ("on_error", "on_success", "on_finish", "success", "failure", "completion"):
        assert f"`{word}`" in text or f"{word}" in text


def test_every_destination_action_and_bypass_is_documented():
    text = source("jobs")
    for a in Action:
        assert f"`{a.value}`" in text, a
    for b in Bypass:
        assert b.value in text, b


def test_every_check_type_is_documented():
    text = source("running-safely")
    for c in CHECK_TYPES:
        assert f"`{c}`" in text, c


def test_connectors_page_lists_every_kind_and_extra():
    text = source("connectors")
    for k in DataConnectionKind:
        assert f"`{k.value}`" in text, k
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for extra in pyproject["project"]["optional-dependencies"]:
        assert f"`{extra}`" in text, extra


def test_mcp_page_names_every_tool_group():
    text = source("mcp")
    for label in GROUP_LABELS.values():
        assert f"**{label}**" in text, label


def test_cli_reference_covers_every_command():
    p = guide.get_page("cli")
    assert p is not None
    root = typer.main.get_command(cli_app)
    missing: list[str] = []

    def walk(cmd, path):
        names = cmd.list_commands(None) if hasattr(cmd, "list_commands") else []
        if len(path) > 1 and not names:
            cid = "cmd-" + guide.slugify(" ".join(path))
            if f'id="{cid}"' not in p.html:
                missing.append(" ".join(path))
        for n in names:
            walk(cmd.get_command(None, n), [*path, n])

    walk(root, ["d365"])
    assert not missing, missing
    assert 'id="cmd-d365-run"' in p.html and "--dry-run" in p.html


def test_cli_reference_leaves_no_marker():
    p = guide.get_page("cli")
    assert p is not None and guide.CLI_MARKER not in p.html


def test_pages_follow_the_public_wording_rules():
    banned = [
        r"\bAI\b",
        r"\bClaude\b",
        r"\bLLMs?\b",
        r"\bassistants?\b",
        r"\bagents?\b",
        r"replacement for",
        r"\bChatGPT\b",
        r"\bCopilot\b",
        r"\bCursor\b",
    ]
    for p in PAGES:
        text = p.source
        for rx in banned:
            assert not re.search(rx, text), f"{p.slug}: {rx}"


def test_examples_use_placeholder_data():
    for p in PAGES:
        for domain in re.findall(r"@([\w-]+(?:\.[\w-]+)+)", p.source):
            assert domain.endswith((".invalid", "example.com")), (p.slug, domain)


def test_help_files_ship_with_the_package():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/d365tool"]
    assert "exclude" not in wheel and "only-include" not in wheel
    assert guide.PAGES_DIR.is_relative_to(ROOT / "src" / "d365tool")
    assert (guide.HELP_DIR / "guide.yaml").is_file()


def test_markdown_renderer_basics():
    html, headings, sections = guide.render(
        "# Title\n\nSome `code <b>` and **bold** and [a link](/help/jobs#steps).\n\n"
        "## Part {#part}\n\n- one\n- two\n\n1. first\n2. second\n\n"
        "| A | B |\n|---|---|\n| `x` | y |\n\n```yaml\nk: <v>\n```\n\n> a note\n\n## Part\n"
    )
    assert '<h1 id="title">Title</h1>' in html
    assert "<code>code &lt;b&gt;</code>" in html and "<strong>bold</strong>" in html
    assert '<a href="/help/jobs#steps">a link</a>' in html
    assert '<h2 id="part">' in html and '<h2 id="part-2">' in html
    assert "<ul><li>one</li><li>two</li></ul>" in html and "<ol><li>first</li>" in html
    assert "<th>A</th>" in html and "<td><code>x</code></td>" in html
    assert "k: &lt;v&gt;" in html and 'class="guide-note"' in html
    assert [h.id for h in headings] == ["title", "part", "part-2"]
    assert any(s.anchor == "part" for s in sections)


def test_markdown_renderer_escapes_html_and_marks_external_links():
    html, _, _ = guide.render("<script>x</script> [site](https://example.invalid)")
    assert "<script>" not in html
    assert 'target="_blank" rel="noopener"' in html
