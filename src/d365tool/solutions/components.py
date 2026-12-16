"""Solution component types: codes, labels and the groups the app shows them in."""

from __future__ import annotations

from dataclasses import dataclass, field

# solutioncomponent.componenttype codes that are fixed across environments. Newer component
# kinds (environment variables, connection references, ...) get per-environment codes, so
# they are recognised by their type name instead.
TYPE_LABELS: dict[int, str] = {
    1: "Table",
    2: "Column",
    3: "Relationship",
    9: "Choice",
    10: "Table relationship",
    14: "Key",
    20: "Security role",
    21: "Role privilege",
    24: "Form (legacy)",
    25: "Organization",
    26: "View",
    29: "Process",
    31: "Report",
    36: "Email template",
    37: "Contract template",
    38: "Article template",
    39: "Mail merge template",
    44: "Duplicate rule",
    59: "Chart",
    60: "Form",
    61: "Web resource",
    62: "Site map",
    63: "Connection role",
    65: "Hierarchy rule",
    66: "Custom control",
    70: "Field security profile",
    80: "Model-driven app",
    90: "Plug-in type",
    91: "Plug-in assembly",
    92: "Plug-in step",
    93: "Plug-in step image",
    95: "Service endpoint",
    150: "Routing rule",
    152: "SLA",
    300: "Canvas app",
    371: "Connector",
    372: "Connector",
    380: "Environment variable definition",
    381: "Environment variable value",
    400: "AI project type",
    401: "AI project",
    402: "AI configuration",
    430: "Entity analytics configuration",
    431: "Attribute image configuration",
    432: "Entity image configuration",
}

# (group id, label) in display order.
GROUPS: list[tuple[str, str]] = [
    ("tables", "Tables"),
    ("columns", "Columns"),
    ("relationships", "Relationships and keys"),
    ("forms", "Forms"),
    ("views", "Views and charts"),
    ("choices", "Choices (option sets)"),
    ("webresources", "Web resources"),
    ("plugins", "Plug-ins and steps"),
    ("processes", "Processes and flows"),
    ("roles", "Security roles"),
    ("envvars", "Environment variables"),
    ("connrefs", "Connection references"),
    ("apps", "Apps and site maps"),
    ("other", "Other"),
]
GROUP_LABELS = dict(GROUPS)

_CODE_GROUP: dict[int, str] = {
    1: "tables",
    2: "columns",
    3: "relationships",
    10: "relationships",
    14: "relationships",
    9: "choices",
    20: "roles",
    21: "roles",
    70: "roles",
    24: "forms",
    60: "forms",
    26: "views",
    59: "views",
    29: "processes",
    61: "webresources",
    62: "apps",
    80: "apps",
    300: "apps",
    90: "plugins",
    91: "plugins",
    92: "plugins",
    93: "plugins",
    95: "plugins",
    380: "envvars",
    381: "envvars",
}

# Lower-case words in a component type name -> group; checked in order.
_NAME_GROUP: list[tuple[tuple[str, ...], str]] = [
    (("environment variable",), "envvars"),
    (("connection reference",), "connrefs"),
    (("plug-in", "plugin", "sdk message", "service endpoint"), "plugins"),
    (("web resource",), "webresources"),
    (("security role", "role privilege", "field security"), "roles"),
    (("relationship", "key"), "relationships"),
    (("attribute", "column"), "columns"),
    (("form",), "forms"),
    (("view", "chart", "visualization", "saved query"), "views"),
    (("option set", "optionset", "choice"), "choices"),
    (("flow", "process", "workflow"), "processes"),
    (("app", "site map", "sitemap"), "apps"),
    (("entity", "table"), "tables"),
]


def type_label(code: int | None, name: str | None = None) -> str:
    if name:
        return name
    if code is None:
        return "Unknown"
    return TYPE_LABELS.get(code, f"Type {code}")


def group_of(code: int | None, name: str | None = None) -> str:
    if code in _CODE_GROUP and code is not None:
        return _CODE_GROUP[code]
    low = (name or "").lower()
    for words, gid in _NAME_GROUP:
        if any(w in low for w in words):
            return gid
    return "other"


@dataclass
class Component:
    type_code: int | None
    type_name: str
    object_id: str
    name: str = ""
    schema_name: str = ""
    parent: str = ""
    managed: bool | None = None
    group: str = field(default="")

    def __post_init__(self) -> None:
        if not self.group:
            self.group = group_of(self.type_code, self.type_name)

    @property
    def label(self) -> str:
        return self.name or self.schema_name or self.object_id

    @property
    def key(self) -> tuple[str, str]:
        return (self.group, (self.schema_name or self.name or self.object_id).lower())


def group_components(components: list[Component]) -> list[dict[str, object]]:
    """[{id, label, items}] in display order; empty groups left out."""
    by: dict[str, list[Component]] = {}
    for c in components:
        by.setdefault(c.group, []).append(c)
    out: list[dict[str, object]] = []
    for gid, label in GROUPS:
        items = by.get(gid)
        if items:
            items.sort(key=lambda c: (c.parent.lower(), c.type_name.lower(), c.label.lower()))
            out.append({"id": gid, "label": label, "items": items})
    return out


def diff_components(a: list[Component], b: list[Component]) -> dict[str, list[dict[str, object]]]:
    """Components only in `a` (removed going a -> b) and only in `b` (added), grouped.

    Two components match when their object ids match (imported components keep their ids)
    or, failing that, when their group and name match."""
    ids_b = {c.object_id.lower() for c in b if c.object_id}
    ids_a = {c.object_id.lower() for c in a if c.object_id}
    keys_a = {c.key for c in a}
    keys_b = {c.key for c in b}
    only_a = [c for c in a if c.object_id.lower() not in ids_b and c.key not in keys_b]
    only_b = [c for c in b if c.object_id.lower() not in ids_a and c.key not in keys_a]
    return {"removed": group_components(only_a), "added": group_components(only_b)}
