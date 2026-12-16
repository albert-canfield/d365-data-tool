"""Query tooling for the UI: metadata JSON for editors, SQL completion, the FetchXML builder,
FetchXML checks / conversions and the syntax help data."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml.comments import CommentedMap
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from d365tool.config import ConfigError, Profile
from d365tool.jobs.io import JobDocument, merge_into
from d365tool.jobs.models import NAME_RE as SOURCE_NAME_RE
from d365tool.metadata.cache import DEFAULT_TTL, MetadataCache
from d365tool.metadata.models import EntityMeta, InMemoryMetadata, UnknownEntityError
from d365tool.query_runner import load_metadata, table_names
from d365tool.sql import fetchxml_entities, fetchxml_to_query, translate
from d365tool.sql.values import OPTION_TYPES
from d365tool.store import open_store
from d365tool.ui.app import UI, describe_error
from d365tool.ui.cloud import StillDownloading, ensure_editable, off_loop
from d365tool.ui.fetchcheck import check_fetch, parse_fetch, type_group
from d365tool.ui.limits import QUERY_SECONDS, remote
from d365tool.ui.sqlcomplete import FUNCTIONS, KEYWORDS, SqlContext, fuzzy_score, sql_context
from d365tool.ui.workspace import PathError, Workspace

HELP_DIR = Path(__file__).parent / "help"
HELP_TOPICS = ("sql", "fetchxml")
KV_ENTITIES = "ui.querytools.entities.v1"
MEMO_TTL = 300.0
MAX_ITEMS = 100
PAGE_SIZES = (25, 50, 100, 250, 500)
LOOKUP_ROWS = 25
FORMATTED = "@OData.Community.Display.V1.FormattedValue"
MORE = "@Microsoft.Dynamics.CRM.morerecords"
TOTAL = "@Microsoft.Dynamics.CRM.totalrecordcount"
_GUID = re.compile(r"^\{?[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?$")
# Example columns for operator snippets in the help, by operator family.
_SAMPLE = {
    "string": "name",
    "number": "revenue",
    "date": "createdon",
    "option": "statuscode",
    "multi": "categories",
    "bool": "donotemail",
    "lookup": "ownerid",
    "id": "accountid",
    "any": "telephone1",
}
_SAMPLE_VALUE = {
    "string": "Contoso",
    "number": "1000",
    "date": "2025-01-31",
    "option": "1",
    "multi": "1",
    "bool": "1",
    "lookup": "00000000-0000-0000-0000-000000000000",
    "id": "00000000-0000-0000-0000-000000000000",
    "any": "x",
}


def _label(obj: dict[str, Any] | None) -> str | None:
    if not obj:
        return None
    loc = obj.get("UserLocalizedLabel") or {}
    if loc.get("Label"):
        return loc["Label"]
    labels = obj.get("LocalizedLabels") or []
    return labels[0].get("Label") if labels else None


# help data


@lru_cache(maxsize=4)
def load_help(topic: str) -> dict[str, Any]:
    if topic not in HELP_TOPICS:
        raise KeyError(topic)
    data = yaml.safe_load((HELP_DIR / f"{topic}.yaml").read_text(encoding="utf-8"))
    if topic == "fetchxml":
        data["sections"].append(
            {
                "title": "Condition operators",
                "items": [_operator_item(o) for o in data["operators"]],
            }
        )
    return data


def operator_specs() -> dict[str, dict[str, Any]]:
    return {o["op"]: o for o in load_help("fetchxml")["operators"]}


def _operator_item(o: dict[str, Any]) -> dict[str, Any]:
    group = (o.get("types") or ["any"])[0]
    attr, val = _SAMPLE[group], _SAMPLE_VALUE[group]
    op, arity = o["op"], o.get("values")
    if op.startswith("in-fiscal") or "fiscal-period-and-year" in op:
        val = "3"
    head = f'<condition attribute="{attr}" operator="{op}"'
    if arity == "none":
        snippet = head + " />"
    elif arity == "int":
        snippet = head + ' value="${7}" />'
    elif arity == "one":
        snippet = head + f' value="${{{val}}}" />'
    elif arity == "two":
        second = "2025" if "fiscal" in op else ("2025-12-31" if group == "date" else "2000")
        snippet = f"{head}>\n  <value>${{{val}}}</value>\n  <value>{second}</value>\n</condition>"
    else:
        snippet = f"{head}>\n  <value>${{{val}}}</value>\n  <value>2</value>\n</condition>"
    types = ", ".join(o.get("types") or [])
    return {"title": op, "text": f"{o.get('text', '')} ({types})", "snippet": snippet}


# metadata JSON


def entity_json(meta: EntityMeta) -> dict[str, Any]:
    attrs = []
    for a in sorted(meta.attributes.values(), key=lambda x: x.logical_name):
        d: dict[str, Any] = {
            "name": a.logical_name,
            "display": a.display_name,
            "type": a.attribute_type,
            "group": type_group(a),
            "read": a.is_valid_for_read,
            "create": a.is_valid_for_create,
            "update": a.is_valid_for_update,
        }
        if a.attribute_type_name:
            d["type_name"] = a.attribute_type_name
        if a.is_primary_id:
            d["primary_id"] = True
        if a.is_primary_name:
            d["primary_name"] = True
        if a.targets:
            d["targets"] = a.targets
        if a.options:
            d["options"] = [
                {
                    "value": o.value,
                    "label": o.label,
                    **({"state": o.state} if o.state is not None else {}),
                }
                for o in a.options
            ]
        if a.max_length:
            d["max_length"] = a.max_length
        if a.datetime_behavior:
            d["datetime_behavior"] = a.datetime_behavior
        attrs.append(d)
    me = meta.logical_name
    return {
        "logical_name": me,
        "entity_set": meta.entity_set_name,
        "display_name": meta.display_name,
        "primary_id": meta.primary_id_attribute,
        "primary_name": meta.primary_name_attribute,
        "attributes": attrs,
        "keys": [{"name": k.logical_name, "attributes": k.key_attributes} for k in meta.keys],
        # `from` / `to` are ready for a FetchXML link-entity added under this entity:
        # `from` is the related table's column, `to` is this table's.
        "many_to_one": [
            {
                "schema": r.schema_name,
                "entity": r.referenced_entity,
                "from": r.referenced_attribute,
                "to": r.referencing_attribute,
                "nav": r.referencing_navigation_property,
            }
            for r in meta.many_to_one
        ],
        "one_to_many": [
            {
                "schema": r.schema_name,
                "entity": r.referencing_entity,
                "from": r.referencing_attribute,
                "to": r.referenced_attribute,
                "nav": r.referenced_navigation_property,
            }
            for r in meta.one_to_many
        ],
        "many_to_many": [
            {
                "schema": r.schema_name,
                "entity": r.entity2 if r.entity1 == me else r.entity1,
                "intersect": r.intersect_entity,
                "nav": r.entity1_navigation_property
                if r.entity1 == me
                else r.entity2_navigation_property,
            }
            for r in meta.many_to_many
        ],
    }


def flatten_records(records: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    """Result grid for raw Web API records: plain columns plus a label column for lookups
    and choices (their formatted value)."""
    cols: list[str] = []
    seen: set[str] = set()
    labelled: set[str] = set()
    for rec in records:
        for k, v in rec.items():
            if "@" in k:
                continue
            if k not in seen:
                seen.add(k)
                cols.append(k)
            fv = rec.get(k + FORMATTED)
            if fv is not None and k not in labelled:
                if (k.startswith("_") and k.endswith("_value")) or (
                    isinstance(v, bool | int) and str(fv) != str(v) and not _numeric(str(fv))
                ):
                    labelled.add(k)
    header: list[str] = []
    keys: list[tuple[str, bool]] = []
    for c in cols:
        header.append(c)
        keys.append((c, False))
        if c in labelled:
            header.append(f"{c} (label)")
            keys.append((c, True))
    rows = [[rec.get(k + FORMATTED) if lab else rec.get(k) for k, lab in keys] for rec in records]
    return header, rows


def _numeric(text: str) -> bool:
    try:
        float(text.replace(",", ""))
        return True
    except ValueError:
        return False


class QueryTools:
    def __init__(self, ui: UI, ws: Workspace | None = None):
        self.ui = ui
        self.ws = ws
        self._memo: dict[tuple[str, str], tuple[float, Any]] = {}

    def routes(self) -> list[Route]:
        return [
            Route("/fetch", self.fetch_page),
            Route("/fetch/run", self.fetch_run, methods=["POST"]),
            Route("/fetch/use-in-job", self.use_in_job, methods=["POST"]),
            Route("/api/meta/entities", self.api_entities, methods=["GET", "POST"]),
            Route("/api/meta/entity/{name}", self.api_entity),
            Route("/api/sql/complete", self.api_complete, methods=["GET", "POST"]),
            Route("/api/sql/to-fetch", self.api_sql_to_fetch, methods=["POST"]),
            Route("/api/fetch/validate", self.api_validate, methods=["POST"]),
            Route("/api/fetch/to-sql", self.api_fetch_to_sql, methods=["POST"]),
            Route("/api/fetch/lookup", self.api_lookup),
            Route("/api/help/{topic}", self.api_help),
        ]

    # helpers

    def _profile(self, request: Request, form: dict[str, Any] | None = None) -> tuple[str, Profile]:
        raw = (form or {}).get("profile") or request.query_params.get("profile")
        return self.ui.resolve(str(raw) if raw else None)

    def _memo_get(self, key: tuple[str, str]) -> Any:
        hit = self._memo.get(key)
        if hit and time.monotonic() - hit[0] < MEMO_TTL:
            return hit[1]
        return None

    def _memo_put(self, key: tuple[str, str], value: Any) -> None:
        self._memo[key] = (time.monotonic(), value)

    def _forget(self, profile: str) -> None:
        for k in [k for k in list(self._memo) if k[0] == profile]:
            del self._memo[k]

    async def entity_rows(self, name: str, prof: Profile, refresh: bool = False) -> list[list[Any]]:
        """[logical, entity set, display, primary id, primary name] for every entity."""
        key = (name, "\x00entities")
        if not refresh and (hit := self._memo_get(key)) is not None:
            return hit
        with open_store(name) as store:
            rows: list[list[Any]] | None = None
            raw = None if refresh else store.kv_get(KV_ENTITIES)
            if raw:
                data = json.loads(raw)
                if time.time() - data.get("ts", 0) < DEFAULT_TTL:
                    rows = data["rows"]
            if rows is None:
                rows = []
                params = {
                    "$select": "LogicalName,EntitySetName,DisplayName,"
                    "PrimaryIdAttribute,PrimaryNameAttribute"
                }

                async def fetch() -> None:
                    async with self.ui.client_factory(prof) as client:
                        async for page in client.iter_pages("EntityDefinitions", params):
                            rows.extend(
                                [
                                    e["LogicalName"],
                                    e.get("EntitySetName") or "",
                                    _label(e.get("DisplayName")),
                                    e.get("PrimaryIdAttribute"),
                                    e.get("PrimaryNameAttribute"),
                                ]
                                for e in page
                            )

                await remote(fetch())
                rows.sort(key=lambda r: r[0])
                store.kv_set(KV_ENTITIES, json.dumps({"ts": time.time(), "rows": rows}))
        self._memo_put(key, rows)
        return rows

    async def entity_meta(self, name: str, prof: Profile, entity: str) -> EntityMeta:
        """Metadata for a logical or entity set name (UnknownEntityError when there is none)."""
        key = (name, entity.lower())
        if (hit := self._memo_get(key)) is not None:
            return hit

        logical = entity.lower()
        try:
            rows = await self.entity_rows(name, prof)
        except Exception:
            rows = []
        if rows and logical not in {r[0].lower() for r in rows}:
            by_set = {(r[1] or "").lower(): r[0].lower() for r in rows}
            if logical not in by_set:
                raise UnknownEntityError(f"No entity '{entity}'.")
            logical = by_set[logical]

        async def go(cache: MetadataCache) -> EntityMeta:
            await load_metadata(cache, [logical])
            meta = cache.lookup_loaded(logical) or cache.lookup_by_set(logical)
            if meta is None:
                raise UnknownEntityError(f"No entity '{entity}'.")
            return meta

        meta = await remote(self.ui._cache_op(name, prof, go))
        self._memo_put(key, meta)
        self._memo_put((name, meta.logical_name.lower()), meta)
        return meta

    async def metas_for(
        self, name: str, prof: Profile, entities: list[str]
    ) -> tuple[dict[str, EntityMeta], set[str]]:
        metas: dict[str, EntityMeta] = {}
        unknown: set[str] = set()
        for e in dict.fromkeys(x.lower() for x in entities if x):
            try:
                metas[e] = await self.entity_meta(name, prof, e)
            except UnknownEntityError:
                unknown.add(e)
        return metas, unknown

    def _csrf(self, request: Request, form: dict[str, Any]) -> None:
        sent = request.headers.get("x-csrf-token") or str(form.get("csrf") or "")
        if not secrets.compare_digest(sent.encode(), self.ui.token.encode()):
            raise HTTPException(403, "Missing or invalid CSRF token")

    async def _form(self, request: Request) -> dict[str, Any]:
        form = dict(await request.form())
        self._csrf(request, form)
        return form

    # pages

    async def fetch_page(self, request: Request) -> Response:
        jobs = []
        if self.ws is not None:
            entries = await off_loop(self.ws.jobs)
            jobs = [{"ref": j.ref, "name": j.name} for j in entries if not j.error]
        ctx: dict[str, Any] = {
            "jobs": jobs,
            "operators": load_help("fetchxml")["operators"],
            "page_sizes": PAGE_SIZES,
            "xml": request.query_params.get("xml", ""),
            "sql": request.query_params.get("sql", ""),
        }
        try:
            name, _ = self._profile(request)
        except ConfigError as e:
            return self.ui.render(request, "fetch.html", profile=None, error=str(e), **ctx)
        return self.ui.render(request, "fetch.html", profile=name, error=None, **ctx)

    async def fetch_run(self, request: Request) -> Response:
        form = await self._form(request)
        try:
            name, prof = self._profile(request, form)
            xml = str(form.get("fetchxml") or "").strip()
            if not xml:
                raise ValueError("Build a query first.")
        except HTTPException:
            raise
        except Exception as e:
            return self.ui.error(request, describe_error(e))
        if form.get("background"):

            async def work(progress: Any) -> dict[str, Any]:
                return await self.fetch_page_ctx(name, prof, form)

            t = self.ui.query_tasks.start("fetch", work, {"profile": name})
            return self.ui.render(request, "_query_running.html", t=t)
        try:
            ctx = await self.fetch_page_ctx(name, prof, form)
        except HTTPException:
            raise
        except Exception as e:
            return self.ui.error(request, describe_error(e))
        return self.ui.render(request, "_results.html", **ctx)

    async def fetch_page_ctx(
        self, name: str, prof: Profile, form: dict[str, Any]
    ) -> dict[str, Any]:
        """Run one page of a FetchXML query; the context `_results.html` renders."""
        xml = str(form.get("fetchxml") or "").strip()
        page = max(1, _int(form.get("page"), 1))
        count = _int(form.get("count"), 50)
        if count not in PAGE_SIZES:
            count = 50
        root = parse_fetch(xml)
        ent = root.find("entity")
        if ent is None or not ent.get("name"):
            raise ValueError("The query has no <entity name=...>.")
        meta = await self.entity_meta(name, prof, ent.get("name", ""))
        paged = not root.get("top") and root.get("aggregate", "").lower() != "true"
        if paged:
            root.set("count", str(count))
            root.set("page", str(page))
            root.attrib.pop("paging-cookie", None)
        body = ET.tostring(root, encoding="unicode")
        with open_store(name) as store:
            run_id = store.start_run("fetch", meta.logical_name)
            try:
                async with self.ui.client_factory(prof) as client:
                    data = await remote(
                        client.get(
                            meta.entity_set_name,
                            {"fetchXml": body},
                            {"Prefer": 'odata.include-annotations="*"'},
                        ),
                        seconds=QUERY_SECONDS,
                    )
            except BaseException as e:
                status = "cancelled" if isinstance(e, asyncio.CancelledError) else "failed"
                store.finish_run(run_id, status, rows_read=0, detail=str(e)[:500])
                raise
            records = data.get("value", [])
            store.finish_run(run_id, "ok", rows_read=len(records), detail=body[:500])
        header, rows = flatten_records(records)
        total = data.get(TOTAL)
        pager = None
        if paged:
            pager = {
                "page": page,
                "count": count,
                "more": bool(data.get(MORE)),
                "total": total if isinstance(total, int) and total >= 0 else None,
                "first": (page - 1) * count + 1,
            }
        return {
            "header": header,
            "rows": rows,
            "warnings": [],
            "truncated": False,
            "cap": None,
            "pager": pager,
        }

    async def use_in_job(self, request: Request) -> Response:
        form = await self._form(request)
        try:
            if self.ws is None:
                raise ValueError("No jobs folder.")
            ref = str(form.get("job") or "")
            source = str(form.get("source") or "").strip()
            xml = str(form.get("fetchxml") or "").strip()
            if not SOURCE_NAME_RE.match(source):
                raise ValueError(
                    "Source name: letters, digits and underscores, not starting with a digit."
                )
            parse_fetch(xml)
            path = self.ws.resolve(ref)
            if not path.is_file():
                raise PathError(f"{ref}: no such job")
            ensure_editable(path)
            doc = JobDocument.open(path)
            sources = doc.section("sources", CommentedMap)
            if any(str(k).lower() == source.lower() for k in sources):
                raise ValueError(f"The job already has a source named '{source}'.")
            merge_into(sources, {source: {"type": "dataverse", "fetchxml": xml + "\n"}})
            doc.save()
        except StillDownloading as e:
            return JSONResponse({"ok": False, "error": e.detail}, status_code=400)
        except HTTPException:
            raise
        except Exception as e:
            return JSONResponse({"ok": False, "error": describe_error(e)}, status_code=400)
        return JSONResponse(
            {
                "ok": True,
                "job": ref,
                "source": source,
                "url": f"/jobs/edit?job={_quote(ref)}",
            }
        )

    # JSON API

    async def api_entities(self, request: Request) -> Response:
        refresh = request.method == "POST"
        if refresh:
            self._csrf(request, dict(await request.form()))
        try:
            name, prof = self._profile(request)
            if refresh:
                self._forget(name)
            rows = await self.entity_rows(name, prof, refresh=refresh)
        except Exception as e:
            return _json_error(e)
        return JSONResponse(
            {
                "profile": name,
                "fields": ["logical", "set", "display", "primary_id", "primary_name"],
                "entities": rows,
            }
        )

    async def api_entity(self, request: Request) -> Response:
        try:
            name, prof = self._profile(request)
            meta = await self.entity_meta(name, prof, request.path_params["name"])
        except Exception as e:
            return _json_error(e, 404 if isinstance(e, UnknownEntityError) else 400)
        return JSONResponse({"profile": name, **entity_json(meta)})

    async def api_help(self, request: Request) -> Response:
        topic = request.path_params["topic"]
        if topic not in HELP_TOPICS:
            raise HTTPException(404, "No such help topic")
        return JSONResponse(load_help(topic))

    async def api_complete(self, request: Request) -> Response:
        params: dict[str, Any] = dict(request.query_params)
        if request.method == "POST":
            params.update(await self._form(request))
        sql = str(params.get("sql") or "")
        pos = _int(params.get("pos"), len(sql))
        ctx = sql_context(sql, pos)
        out: dict[str, Any] = {
            "context": ctx.kind,
            "from": ctx.start,
            "to": ctx.end,
            "prefix": ctx.prefix,
            "clause": ctx.clause,
            "tables": [{"entity": t.entity, "alias": t.alias} for t in ctx.tables],
            "items": [],
        }
        if ctx.kind == "none":
            return JSONResponse(out)
        try:
            name, prof = self._profile(request, params)
            out["items"] = await self._complete(name, prof, ctx, out)
        except Exception as e:
            out["error"] = describe_error(e)
            out["items"] = _keywords(ctx.prefix)
        return JSONResponse(out)

    async def _complete(
        self, name: str, prof: Profile, ctx: SqlContext, out: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if ctx.kind == "value":
            items = await self._value_items(name, prof, ctx)
            if items is not None:
                return items
            ctx.kind = ctx.fallback or "keyword"
            out["context"] = ctx.kind
            if ctx.kind == "none":
                return []
        if ctx.kind == "entity":
            rows = await self.entity_rows(name, prof)
            scored = []
            for r in rows:
                s = fuzzy_score(ctx.prefix, r[0], r[2], r[1])
                if s:
                    scored.append((-s, r[0], r))
            scored.sort()
            return [
                {
                    "text": r[0],
                    "label": r[2] or r[0],
                    "detail": r[0],
                    "kind": "entity",
                }
                for _, _, r in scored[:MAX_ITEMS]
            ]
        if ctx.kind == "attribute":
            return await self._attribute_items(name, prof, ctx)
        return _keywords(ctx.prefix)

    async def _attribute_items(
        self, name: str, prof: Profile, ctx: SqlContext
    ) -> list[dict[str, Any]]:
        scope = ctx.scope()
        qualify = len(ctx.tables) > 1 and not ctx.qualifier
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for t in scope:
            try:
                meta = await self.entity_meta(name, prof, t.entity)
            except UnknownEntityError:
                continue
            for a in meta.attributes.values():
                s = fuzzy_score(ctx.prefix, a.logical_name, a.display_name)
                if not s:
                    continue
                if not a.is_valid_for_read:
                    s -= 300
                text = f"{t.ref}.{a.logical_name}" if qualify else a.logical_name
                scored.append(
                    (
                        -s,
                        text,
                        {
                            "text": text,
                            "label": a.logical_name,
                            "detail": a.display_name or "",
                            "type": a.attribute_type,
                            "kind": "attribute",
                            "table": t.ref,
                        },
                    )
                )
        if qualify:
            for t in ctx.tables:
                if s := fuzzy_score(ctx.prefix, t.ref):
                    scored.append(
                        (-s - 50, t.ref, {"text": t.ref + ".", "label": t.ref + ".",
                                          "detail": t.entity, "kind": "table"})
                    )  # fmt: skip
        scored.sort(key=lambda x: (x[0], x[1]))
        items = [d for _, _, d in scored[:MAX_ITEMS]]
        if not ctx.qualifier and ctx.prefix:
            items += _keywords(ctx.prefix)
        return items

    async def _value_items(
        self, name: str, prof: Profile, ctx: SqlContext
    ) -> list[dict[str, Any]] | None:
        """Option labels for the compared column; None when it has none."""
        attr = None
        for t in ctx.scope():
            try:
                meta = await self.entity_meta(name, prof, t.entity)
            except UnknownEntityError:
                continue
            attr = meta.attribute(ctx.attribute or "")
            if attr is not None:
                break
        if attr is None or not attr.options:
            return None
        typed = ctx.prefix
        if typed[:1] in ("N", "n") and typed[1:2] == "'":
            typed = typed[1:]
        typed = typed.lstrip("'")
        items = []
        for o in attr.options:
            if attr.attribute_type in OPTION_TYPES:
                text = "'" + o.label.replace("'", "''") + "'"
                label, detail = o.label, str(o.value)
            else:
                text = str(o.value)
                label, detail = f"{o.value}", o.label
            s = fuzzy_score(typed, o.label, str(o.value))
            if s:
                items.append(
                    (-s, o.value, {"text": text, "label": label, "detail": detail, "kind": "value"})
                )
        if not typed:
            items.sort(key=lambda x: x[1])
        else:
            items.sort(key=lambda x: (x[0], x[1]))
        return [d for _, _, d in items[:MAX_ITEMS]]

    async def api_validate(self, request: Request) -> Response:
        form = await self._form(request)
        xml = str(form.get("fetchxml") or "")
        try:
            names = fetchxml_entities(xml)
        except Exception as e:
            return JSONResponse({"ok": False, "errors": [describe_error(e)], "warnings": []})
        try:
            name, prof = self._profile(request, form)
            metas, unknown = await self.metas_for(name, prof, names)
        except Exception as e:
            return JSONResponse(
                {
                    "ok": False,
                    "errors": [f"Metadata unavailable: {describe_error(e)}"],
                    "warnings": [],
                }
            )
        res = check_fetch(xml, metas, operator_specs(), unknown)
        return JSONResponse(
            {
                "ok": res.ok,
                "errors": res.errors,
                "warnings": res.warnings,
                "findings": [
                    {"level": f.level, "message": f.message, "path": f.path} for f in res.findings
                ],
            }
        )

    async def api_fetch_to_sql(self, request: Request) -> Response:
        form = await self._form(request)
        xml = str(form.get("fetchxml") or "")
        try:
            name, prof = self._profile(request, form)
            metas, unknown = await self.metas_for(name, prof, fetchxml_entities(xml))
            if unknown:
                raise UnknownEntityError(f"No entity '{sorted(unknown)[0]}'.")
            r = fetchxml_to_query(xml, InMemoryMetadata(list(metas.values())))
        except Exception as e:
            return JSONResponse({"ok": False, "error": describe_error(e)})
        return JSONResponse(
            {"ok": True, "sql": r.sql, "page_size": r.page_size, "warnings": r.warnings}
        )

    async def api_sql_to_fetch(self, request: Request) -> Response:
        form = await self._form(request)
        sql = str(form.get("sql") or "").strip()
        try:
            if not sql:
                raise ValueError("Enter a SQL statement first.")
            name, prof = self._profile(request, form)
            metas, unknown = await self.metas_for(name, prof, table_names(sql))
            if unknown:
                raise UnknownEntityError(f"No entity '{sorted(unknown)[0]}'.")
            q = translate(sql, InMemoryMetadata(list(metas.values())))
        except Exception as e:
            return JSONResponse({"ok": False, "error": describe_error(e)})
        return JSONResponse({"ok": True, "fetchxml": q.fetchxml, "warnings": list(q.warnings)})

    async def api_lookup(self, request: Request) -> Response:
        q = request.query_params.get("q", "").strip()
        entity = request.query_params.get("entity", "").strip().lower()
        try:
            name, prof = self._profile(request)
            if not entity:
                raise ValueError("Which table?")
            meta = await self.entity_meta(name, prof, entity)
            pid = meta.primary_id_attribute
            pname = meta.primary_name_attribute or pid
            fetch = ET.Element("fetch", top=str(LOOKUP_ROWS))
            ent = ET.SubElement(fetch, "entity", name=meta.logical_name)
            ET.SubElement(ent, "attribute", name=pid)
            if pname != pid:
                ET.SubElement(ent, "attribute", name=pname)
                ET.SubElement(ent, "order", attribute=pname)
            if q:
                filt = ET.SubElement(ent, "filter")
                if _GUID.match(q):
                    ET.SubElement(
                        filt, "condition", attribute=pid, operator="eq", value=q.strip("{}")
                    )
                else:
                    like = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
                    ET.SubElement(
                        filt, "condition", attribute=pname, operator="like", value=f"%{like}%"
                    )
            async with self.ui.client_factory(prof) as client:
                data = await remote(
                    client.get(
                        meta.entity_set_name, {"fetchXml": ET.tostring(fetch, encoding="unicode")}
                    )
                )
        except Exception as e:
            return _json_error(e)
        items = [
            {"id": r.get(pid), "name": r.get(pname) if pname != pid else r.get(pid)}
            for r in data.get("value", [])
        ]
        return JSONResponse({"entity": meta.logical_name, "items": items})


def _keywords(prefix: str) -> list[dict[str, Any]]:
    p = prefix.upper()
    out = []
    for word in KEYWORDS:
        if not p or word.startswith(p):
            out.append({"text": word, "label": word, "detail": "keyword", "kind": "keyword"})
    for fn in FUNCTIONS:
        if p and fn.startswith(p):
            out.append({"text": fn, "label": fn, "detail": "function", "kind": "function"})
    return out


def _json_error(e: BaseException, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": describe_error(e)}, status_code=status)


def _int(v: Any, default: int) -> int:
    try:
        return int(str(v)) if v is not None and str(v) != "" else default
    except ValueError:
        return default


def _quote(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="/")
