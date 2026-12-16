"""What Business Central's `$metadata` says beyond entity sets: bound actions per entity
type, and navigation properties with their target sets (for `$expand` and deep insert)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

from d365tool.metadata.models import UnknownEntityError
from d365tool.metadata.odata import ODataEntity, parse_csdl


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


@dataclass
class Navigation:
    name: str
    target_type: str  # qualified entity type name
    collection: bool


@dataclass
class ServiceMetadata:
    """One `$metadata` document, parsed once and kept in memory."""

    entities: dict[str, ODataEntity] = field(default_factory=dict)  # lower set name -> entity
    # qualified entity type (lower) -> bound action names
    actions: dict[str, list[str]] = field(default_factory=dict)
    # qualified entity type (lower) -> navigation properties
    navigation: dict[str, list[Navigation]] = field(default_factory=dict)
    # unbound actions (published codeunits)
    unbound: list[str] = field(default_factory=list)

    def entity(self, name: str) -> ODataEntity:
        e = self.entities.get(name.lower())
        if e is None:
            raise UnknownEntityError(f"No entity '{name}'.")
        return e

    def by_type(self, qname: str) -> ODataEntity | None:
        low = qname.lower()
        return next(
            (e for e in self.entities.values() if f"{e.namespace}.{e.type_name}".lower() == low),
            None,
        )

    def actions_of(self, entity: ODataEntity) -> list[str]:
        return self.actions.get(f"{entity.namespace}.{entity.type_name}".lower(), [])

    def nav(self, entity: ODataEntity, name: str) -> Navigation | None:
        navs = self.navigation.get(f"{entity.namespace}.{entity.type_name}".lower(), [])
        return next((n for n in navs if n.name.lower() == name.lower()), None)


def parse_service(xml: str | bytes) -> ServiceMetadata:
    out = ServiceMetadata(entities={e.name.lower(): e for e in parse_csdl(xml)})
    root = ET.fromstring(xml)
    for schema in (e for e in root.iter() if _local(e.tag) == "Schema"):
        ns = schema.get("Namespace", "")
        alias = schema.get("Alias")

        def qualify(t: str, ns: str = ns, alias: str | None = alias) -> str:
            if alias and t.startswith(alias + "."):
                return ns + t[len(alias) :]
            return t

        for el in schema:
            tag = _local(el.tag)
            if tag == "Action" and el.get("IsBound", "false").lower() == "true":
                params = [p for p in el if _local(p.tag) == "Parameter"]
                if params:
                    bound = qualify(params[0].get("Type", ""))
                    out.actions.setdefault(bound.lower(), []).append(el.get("Name", ""))
            elif tag == "EntityType":
                navs = []
                for n in el:
                    if _local(n.tag) != "NavigationProperty":
                        continue
                    t = n.get("Type", "")
                    many = t.startswith("Collection(")
                    t = t[len("Collection(") : -1] if many else t
                    navs.append(Navigation(n.get("Name", ""), qualify(t), many))
                out.navigation[f"{ns}.{el.get('Name')}".lower()] = navs
            elif tag == "EntityContainer":
                out.unbound += [a.get("Name", "") for a in el if _local(a.tag) == "ActionImport"]
    return out


async def load_service(client: Any) -> ServiceMetadata:
    """Parse (once per client) the `$metadata` of `client`'s service root."""
    cached = getattr(client, "_service_meta", None)
    if cached is None:
        cached = parse_service(await client.metadata_xml())
        client._service_meta = cached
    return cached
