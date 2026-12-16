"""Structural FetchXML comparison for tests."""

from __future__ import annotations

import xml.etree.ElementTree as ET

_RANK = {
    "all-attributes": 0,
    "attribute": 0,
    "order": 1,
    "filter": 2,
    "condition": 2,
    "link-entity": 3,
}
_DEFAULTS = {("filter", "type"): "and", ("order", "descending"): "false"}


def canonical(xml: str) -> tuple:
    """Formatting-insensitive form of FetchXML: quotes, whitespace, attribute order and
    defaults don't matter; the order of conditions, orders and links does."""
    return _canon(ET.fromstring(xml))


def _canon(el: ET.Element) -> tuple:
    attrs = {
        k: v.lower() if v.lower() in ("true", "false") else v
        for k, v in el.attrib.items()
        if _DEFAULTS.get((el.tag, k)) != v.lower()
    }
    if el.tag == "link-entity":
        attrs.setdefault("link-type", "inner")
    children = sorted(el, key=lambda c: _RANK.get(c.tag, 9))
    return (
        el.tag,
        tuple(sorted(attrs.items())),
        (el.text or "").strip() if el.tag == "value" else "",
        tuple(_canon(c) for c in children),
    )


def pretty(xml: str) -> str:
    el = ET.fromstring(xml)
    ET.indent(el)
    return ET.tostring(el, encoding="unicode")
