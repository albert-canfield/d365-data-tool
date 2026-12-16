"""Dataverse solution messages: list, components, export, stage, import, publish.

Message names and parameters follow the Dataverse Web API reference:
https://learn.microsoft.com/power-apps/developer/data-platform/webapi/reference/actions
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import time
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote
from xml.etree import ElementTree as ET

import httpx

from d365tool.client import DataverseClient, DataverseError
from d365tool.solutions.components import Component, type_label

FORMATTED = "@OData.Community.Display.V1.FormattedValue"
LONG_TIMEOUT = 900.0
POLL_SECONDS = 2.0
WAIT_LIMIT = 3 * 3600.0

SOLUTION_SELECT = (
    "solutionid,uniquename,friendlyname,version,ismanaged,isvisible,installedon,"
    "modifiedon,description,_publisherid_value"
)
SYSTEM_SOLUTIONS = {"default", "active", "basic", "system"}
SYSTEM_PUBLISHERS = {"microsoftcorporation", "microsoftdynamics", "dynamics365", "msdynce"}

# ExportSolution / ExportSolutionAsync settings switches (CLI and form names -> parameters).
EXPORT_SETTINGS: dict[str, tuple[str, str]] = {
    "autonumbering": ("ExportAutoNumberingSettings", "Auto-numbering"),
    "calendar": ("ExportCalendarSettings", "Calendar"),
    "customization": ("ExportCustomizationSettings", "Customization"),
    "emailtracking": ("ExportEmailTrackingSettings", "Email tracking"),
    "general": ("ExportGeneralSettings", "General"),
    "marketing": ("ExportMarketingSettings", "Marketing"),
    "outlooksync": ("ExportOutlookSynchronizationSettings", "Outlook synchronization"),
    "relationshiproles": ("ExportRelationshipRoles", "Relationship roles"),
    "isvconfig": ("ExportIsvConfig", "ISV config"),
    "sales": ("ExportSales", "Sales"),
}

# asyncoperation.statuscode
ASYNC_STATUS = {
    0: "Waiting for resources",
    10: "Waiting",
    20: "In progress",
    21: "Pausing",
    22: "Canceling",
    30: "Succeeded",
    31: "Failed",
    32: "Canceled",
}
ASYNC_DONE_OK = 30
ASYNC_FAILED = {31, 32}

# environmentvariabledefinition.type
ENV_VAR_TYPES = {
    100000000: "Text",
    100000001: "Number",
    100000002: "Yes/No",
    100000003: "JSON",
    100000004: "Data source",
    100000005: "Secret",
}
SECRET_TYPE = 100000005
VALIDATION_TYPES = {0: "Info", 1: "Warning", 2: "Error"}

Progress = Callable[[str, float | None], None]
Sleep = Callable[[float], Awaitable[None]]


class SolutionError(Exception):
    """A solution operation failed (bad file, failed async job, unknown solution, ...)."""


@dataclass
class SolutionInfo:
    id: str
    unique_name: str
    friendly_name: str
    version: str
    managed: bool
    visible: bool = True
    installed_on: str = ""
    modified_on: str = ""
    description: str = ""
    publisher: str = ""
    publisher_unique: str = ""
    prefix: str = ""

    @property
    def system(self) -> bool:
        """Platform and Microsoft solutions the list hides by default."""
        name = self.unique_name.lower()
        return (
            not self.visible
            or name in SYSTEM_SOLUTIONS
            or self.publisher_unique.lower() in SYSTEM_PUBLISHERS
            or self.friendly_name.startswith("Common Data Service")
        )


def _solution(row: dict[str, Any]) -> SolutionInfo:
    pub = row.get("publisherid") or {}
    return SolutionInfo(
        id=str(row.get("solutionid") or ""),
        unique_name=str(row.get("uniquename") or ""),
        friendly_name=str(row.get("friendlyname") or row.get("uniquename") or ""),
        version=str(row.get("version") or ""),
        managed=bool(row.get("ismanaged")),
        visible=row.get("isvisible") is not False,
        installed_on=str(row.get("installedon") or ""),
        modified_on=str(row.get("modifiedon") or ""),
        description=str(row.get("description") or ""),
        publisher=str(pub.get("friendlyname") or row.get(f"_publisherid_value{FORMATTED}") or ""),
        publisher_unique=str(pub.get("uniquename") or ""),
        prefix=str(pub.get("customizationprefix") or ""),
    )


def _odata_str(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _long(client: DataverseClient) -> None:
    """Allow minutes for one-shot messages (export, stage, publish) on big solutions."""
    http = getattr(client, "_http", None)
    if isinstance(http, httpx.AsyncClient):
        http.timeout = httpx.Timeout(LONG_TIMEOUT, connect=30.0)


def version_tuple(v: str) -> tuple[int, ...]:
    parts = []
    for p in (v or "").split("."):
        m = re.match(r"\d+", p.strip())
        parts.append(int(m.group()) if m else 0)
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def compare_versions(a: str, b: str) -> int:
    ta, tb = version_tuple(a), version_tuple(b)
    return (ta > tb) - (ta < tb)


def next_version(v: str) -> str:
    """The version with its last part raised by one (1.0.0.3 -> 1.0.0.4)."""
    parts = list(version_tuple(v))
    parts[-1] += 1
    return ".".join(str(p) for p in parts)


VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")


# reading


async def list_solutions(
    client: DataverseClient, *, include_system: bool = True
) -> list[SolutionInfo]:
    params = {
        "$select": SOLUTION_SELECT,
        "$expand": "publisherid($select=friendlyname,uniquename,customizationprefix)",
        "$orderby": "friendlyname asc",
    }
    out = [_solution(r) async for r in client.iter_records("solutions", params)]
    return out if include_system else [s for s in out if not s.system]


async def get_solution(client: DataverseClient, unique_name: str) -> SolutionInfo:
    params = {
        "$select": SOLUTION_SELECT,
        "$expand": "publisherid($select=friendlyname,uniquename,customizationprefix)",
        "$filter": f"uniquename eq {_odata_str(unique_name)}",
    }
    rows = (await client.get("solutions", params)).get("value", [])
    if not rows:
        raise SolutionError(f"No solution '{unique_name}' in this environment.")
    return _solution(rows[0])


async def find_solution(client: DataverseClient, unique_name: str) -> SolutionInfo | None:
    try:
        return await get_solution(client, unique_name)
    except SolutionError:
        return None


def _bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false"):
        return v.lower() == "true"
    return None


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def components_from_summary(client: DataverseClient, solution_id: str) -> list[Component]:
    """Components with names from the msdyn_solutioncomponentsummary virtual table."""
    params = {"$filter": f"msdyn_solutionid eq {solution_id}"}
    out: list[Component] = []
    async for r in client.iter_records("msdyn_solutioncomponentsummaries", params):
        code = _int(r.get("msdyn_componenttype"))
        tname = str(r.get("msdyn_componenttypename") or "") or type_label(code)
        out.append(
            Component(
                type_code=code,
                type_name=tname,
                object_id=str(r.get("msdyn_objectid") or ""),
                name=str(r.get("msdyn_displayname") or r.get("msdyn_name") or ""),
                schema_name=str(r.get("msdyn_schemaname") or r.get("msdyn_name") or ""),
                parent=str(r.get("msdyn_primaryentityname") or ""),
                managed=_bool(r.get("msdyn_ismanaged")),
            )
        )
    return out


# Cheap name lookups for the fallback path: code -> (entity set, id column, name columns).
_NAME_SOURCES: dict[int, tuple[str, str, tuple[str, ...]]] = {
    20: ("roles", "roleid", ("name",)),
    26: ("savedqueries", "savedqueryid", ("name", "returnedtypecode")),
    29: ("workflows", "workflowid", ("name", "primaryentity")),
    59: ("savedqueryvisualizations", "savedqueryvisualizationid", ("name",)),
    60: ("systemforms", "formid", ("name", "objecttypecode")),
    61: ("webresourceset", "webresourceid", ("name", "displayname")),
    62: ("sitemaps", "sitemapid", ("sitemapname",)),
    80: ("appmodules", "appmoduleid", ("name", "uniquename")),
    90: ("plugintypes", "plugintypeid", ("name", "typename")),
    91: ("pluginassemblies", "pluginassemblyid", ("name",)),
    92: ("sdkmessageprocessingsteps", "sdkmessageprocessingstepid", ("name",)),
    300: ("canvasapps", "canvasappid", ("displayname", "name")),
    380: (
        "environmentvariabledefinitions",
        "environmentvariabledefinitionid",
        ("displayname", "schemaname"),
    ),
}


async def components_from_table(client: DataverseClient, solution_id: str) -> list[Component]:
    """Components from solutioncomponent, with names looked up where it is cheap."""
    params = {
        "$select": "objectid,componenttype,rootcomponentbehavior",
        "$filter": f"_solutionid_value eq {solution_id}",
    }
    out: list[Component] = []
    async for r in client.iter_records("solutioncomponents", params):
        code = _int(r.get("componenttype"))
        formatted = r.get(f"componenttype{FORMATTED}")
        out.append(
            Component(
                type_code=code,
                type_name=str(formatted or type_label(code)),
                object_id=str(r.get("objectid") or ""),
            )
        )
    await _resolve_names(client, out)
    return out


async def _resolve_names(client: DataverseClient, comps: list[Component]) -> None:
    by_code: dict[int, list[Component]] = {}
    for c in comps:
        if c.type_code is not None:
            by_code.setdefault(c.type_code, []).append(c)
    try:
        if 1 in by_code:
            ents: dict[str, tuple[str, str]] = {}
            async for r in client.iter_records(
                "EntityDefinitions", {"$select": "LogicalName,SchemaName,MetadataId"}
            ):
                ents[str(r.get("MetadataId", "")).lower()] = (
                    str(r.get("LogicalName") or ""),
                    str(r.get("SchemaName") or ""),
                )
            for c in by_code[1]:
                hit = ents.get(c.object_id.lower())
                if hit:
                    c.name, c.schema_name = hit
        if 9 in by_code:
            opts: dict[str, str] = {}
            async for r in client.iter_records(
                "GlobalOptionSetDefinitions", {"$select": "Name,MetadataId"}
            ):
                opts[str(r.get("MetadataId", "")).lower()] = str(r.get("Name") or "")
            for c in by_code[9]:
                c.name = opts.get(c.object_id.lower(), "")
    except DataverseError:
        pass
    for code, (entity_set, id_col, cols) in _NAME_SOURCES.items():
        items = by_code.get(code)
        if not items:
            continue
        index = {c.object_id.lower(): c for c in items}
        ids = list(index)
        for i in range(0, len(ids), 25):
            chunk = ids[i : i + 25]
            flt = " or ".join(f"{id_col} eq {x}" for x in chunk)
            try:
                rows = (
                    await client.get(
                        entity_set, {"$select": ",".join((id_col, *cols)), "$filter": flt}
                    )
                ).get("value", [])
            except DataverseError:
                break
            for r in rows:
                c = index.get(str(r.get(id_col, "")).lower())
                if c is None:
                    continue
                c.name = str(r.get(cols[0]) or "")
                if len(cols) > 1 and code in (26, 29, 60):
                    c.parent = str(r.get(cols[1]) or "")
                elif len(cols) > 1:
                    c.schema_name = str(r.get(cols[1]) or "")


async def solution_components(
    client: DataverseClient, solution_id: str
) -> tuple[list[Component], str]:
    """(components, source): the summary table when it answers, else solutioncomponent."""
    try:
        return await components_from_summary(client, solution_id), "summary"
    except DataverseError:
        return await components_from_table(client, solution_id), "solutioncomponent"


async def uninstall_dependencies(client: DataverseClient, unique_name: str) -> list[dict[str, str]]:
    """RetrieveDependenciesForUninstall: what blocks removing a managed solution."""
    p = quote(_odata_str(unique_name))
    path = f"RetrieveDependenciesForUninstall(SolutionUniqueName=@p)?@p={p}"
    data = await client.call_function(path)
    out: list[dict[str, str]] = []
    for r in data.get("value", []):

        def kind(prefix: str, r: dict[str, Any] = r) -> str:
            code = _int(r.get(f"{prefix}componenttype"))
            return str(r.get(f"{prefix}componenttype{FORMATTED}") or type_label(code))

        out.append(
            {
                "required_type": kind("required"),
                "required_id": str(r.get("requiredcomponentobjectid") or ""),
                "dependent_type": kind("dependent"),
                "dependent_id": str(r.get("dependentcomponentobjectid") or ""),
                "dependency_type": str(
                    r.get(f"dependencytype{FORMATTED}") or r.get("dependencytype") or ""
                ),
            }
        )
    return out


_SIGNED_PARAM = re.compile(
    r"([?&](?:sig|code|key|token|access_token|api[-_]?key|sv|se|sp)=)[^&\s\"']+", re.IGNORECASE
)


def mask_signed_urls(value: Any) -> Any:
    """Hide URL query parameters that act as credentials (flow trigger signatures, SAS
    tokens, function keys) in values shown to people."""
    return _SIGNED_PARAM.sub(r"\1***", value) if isinstance(value, str) else value


async def environment_variables(
    client: DataverseClient, definition_ids: list[str]
) -> list[dict[str, Any]]:
    """Environment variable definitions with their current values; secrets are never read."""
    if not definition_ids:
        return []
    out: list[dict[str, Any]] = []
    for i in range(0, len(definition_ids), 25):
        chunk = definition_ids[i : i + 25]
        params = {
            "$select": "environmentvariabledefinitionid,schemaname,displayname,type,defaultvalue",
            "$expand": "environmentvariabledefinition_environmentvariablevalue($select=value)",
            "$filter": " or ".join(f"environmentvariabledefinitionid eq {x}" for x in chunk),
        }
        rows = (await client.get("environmentvariabledefinitions", params)).get("value", [])
        for r in rows:
            t = _int(r.get("type"))
            secret = t == SECRET_TYPE
            values = r.get("environmentvariabledefinition_environmentvariablevalue") or []
            current = values[0].get("value") if values else None
            out.append(
                {
                    "schema_name": str(r.get("schemaname") or ""),
                    "display_name": str(r.get("displayname") or ""),
                    "type": ENV_VAR_TYPES.get(t or 0, str(t or "")),
                    "secret": secret,
                    "default": None if secret else mask_signed_urls(r.get("defaultvalue")),
                    "value": None if secret else mask_signed_urls(current),
                    "has_value": current is not None,
                }
            )
    out.sort(key=lambda x: x["schema_name"].lower())
    return out


async def connection_references(client: DataverseClient, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    out: list[dict[str, Any]] = []
    for i in range(0, len(ids), 25):
        chunk = ids[i : i + 25]
        params = {
            "$select": "connectionreferenceid,connectionreferencelogicalname,"
            "connectionreferencedisplayname,connectorid,connectionid,statecode",
            "$filter": " or ".join(f"connectionreferenceid eq {x}" for x in chunk),
        }
        rows = (await client.get("connectionreferences", params)).get("value", [])
        for r in rows:
            connector = str(r.get("connectorid") or "")
            out.append(
                {
                    "logical_name": str(r.get("connectionreferencelogicalname") or ""),
                    "display_name": str(r.get("connectionreferencedisplayname") or ""),
                    "connector": connector.rstrip("/").rsplit("/", 1)[-1],
                    "connected": bool(r.get("connectionid")),
                    "active": r.get("statecode") in (0, None),
                }
            )
    out.sort(key=lambda x: x["logical_name"].lower())
    return out


# export


def export_body(name: str, managed: bool, settings: list[str] | tuple[str, ...] = ()) -> dict:
    body: dict[str, Any] = {"SolutionName": name, "Managed": managed}
    for s in settings:
        if s not in EXPORT_SETTINGS:
            raise SolutionError(
                f"Unknown export setting '{s}'. Use: {', '.join(sorted(EXPORT_SETTINGS))}"
            )
        body[EXPORT_SETTINGS[s][0]] = True
    return body


def export_file_name(unique_name: str, version: str, managed: bool) -> str:
    v = version.replace(".", "_") if version else ""
    return f"{unique_name}{'_' + v if v else ''}{'_managed' if managed else ''}.zip"


async def export_solution(
    client: DataverseClient,
    name: str,
    *,
    managed: bool,
    settings: list[str] | tuple[str, ...] = (),
    use_async: bool = False,
    progress: Progress | None = None,
    poll: float = POLL_SECONDS,
    limit: float = WAIT_LIMIT,
    sleep: Sleep = asyncio.sleep,
) -> bytes:
    """The exported solution .zip; with `use_async`, ExportSolutionAsync then
    DownloadSolutionExportData once the job finishes."""
    body = export_body(name, managed, settings)
    _long(client)
    say = progress or (lambda msg, pct: None)
    if not use_async:
        say("Exporting", None)
        res = await client.invoke_action("ExportSolution", body)
        return _decode(res.get("ExportSolutionFile"))
    res = await client.invoke_action("ExportSolutionAsync", body)
    op_id, job_id = res.get("AsyncOperationId"), res.get("ExportJobId")
    if not op_id or not job_id:
        raise SolutionError("ExportSolutionAsync returned no job id.")
    say("Export queued", None)
    await wait_async_operation(client, str(op_id), say, poll=poll, limit=limit, sleep=sleep)
    say("Downloading", None)
    res = await client.invoke_action("DownloadSolutionExportData", {"ExportJobId": job_id})
    return _decode(res.get("ExportSolutionFile"))


def _decode(b64: Any) -> bytes:
    if not b64:
        raise SolutionError("Dataverse returned no solution file.")
    try:
        return base64.b64decode(b64)
    except ValueError as e:
        raise SolutionError(f"The solution file could not be decoded: {e}") from e


async def wait_async_operation(
    client: DataverseClient,
    op_id: str,
    progress: Progress | None = None,
    *,
    poll: float = POLL_SECONDS,
    limit: float = WAIT_LIMIT,
    sleep: Sleep = asyncio.sleep,
    on_poll: Callable[[], Awaitable[float | None]] | None = None,
) -> dict[str, Any]:
    """Poll asyncoperations(<id>) until it succeeds; raise SolutionError when it fails."""
    say = progress or (lambda msg, pct: None)
    waited = 0.0
    while True:
        op = await client.get(
            f"asyncoperations({op_id})",
            {"$select": "statuscode,statecode,message,friendlymessage,name"},
        )
        status = _int(op.get("statuscode"))
        if status == ASYNC_DONE_OK:
            return op
        if status in ASYNC_FAILED:
            msg = op.get("friendlymessage") or op.get("message") or ASYNC_STATUS[status or 31]
            raise SolutionError(f"{ASYNC_STATUS.get(status or 31)}: {msg}".strip())
        pct = await on_poll() if on_poll else None
        say(ASYNC_STATUS.get(status or 0, "Waiting"), pct)
        if waited >= limit:
            raise SolutionError(
                f"Still running after {int(limit)} s; check the job in the environment."
            )
        await sleep(poll)
        waited += poll


# the zip itself


@dataclass
class Manifest:
    unique_name: str
    version: str
    managed: bool
    friendly_name: str = ""
    publisher: str = ""


def read_manifest(data: bytes) -> Manifest:
    """UniqueName, Version and Managed from solution.xml inside a solution .zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = {n.lower(): n for n in z.namelist()}
            if "solution.xml" not in names:
                raise SolutionError("This .zip has no solution.xml; is it a solution file?")
            root = ET.fromstring(z.read(names["solution.xml"]))
    except zipfile.BadZipFile as e:
        raise SolutionError("Not a .zip file.") from e
    except ET.ParseError as e:
        raise SolutionError(f"solution.xml could not be read: {e}") from e
    man = root.find("SolutionManifest")
    if man is None:
        raise SolutionError("solution.xml has no SolutionManifest.")

    def text(tag: str) -> str:
        return (man.findtext(tag) or "").strip()

    friendly = ""
    label = man.find("LocalizedNames/LocalizedName")
    if label is not None:
        friendly = label.get("description", "")
    pub = man.find("Publisher")
    return Manifest(
        unique_name=text("UniqueName"),
        version=text("Version"),
        managed=text("Managed") in ("1", "true", "True"),
        friendly_name=friendly,
        publisher=(pub.findtext("UniqueName") or "").strip() if pub is not None else "",
    )


# stage (the dry run)


@dataclass
class StageResult:
    status: str
    upload_id: str
    details: dict[str, Any]
    validation: list[dict[str, Any]]
    missing: list[dict[str, Any]]
    components: int
    manifest: Manifest | None = None
    target_version: str | None = None
    target_managed: bool | None = None

    @property
    def errors(self) -> int:
        return sum(1 for v in self.validation if v["type"] == "Error")

    @property
    def version_check(self) -> tuple[str, str]:
        """(state, sentence): new / upgrade / same / older / unknown."""
        incoming = self.details.get("SolutionVersion") or (
            self.manifest.version if self.manifest else ""
        )
        if self.target_version is None:
            return "new", f"Not installed in the target; {incoming} will be a new install."
        c = compare_versions(incoming, self.target_version)
        if c > 0:
            return "upgrade", f"Target has {self.target_version}; the file is newer ({incoming})."
        if c == 0:
            return "same", f"Target already has {self.target_version}, the same version."
        return (
            "older",
            f"Target has {self.target_version}, newer than the file ({incoming}). "
            "Dataverse refuses to import an older version of a managed solution.",
        )

    @property
    def ok(self) -> bool:
        return self.status == "Passed" and not self.missing and not self.errors


def _enum(v: Any, names: dict[int, str]) -> str:
    if isinstance(v, int):
        return names.get(v, str(v))
    return str(v or "")


async def stage_solution(client: DataverseClient, data: bytes) -> StageResult:
    """StageSolution: validate a solution file against the target without importing it."""
    manifest = read_manifest(data)
    _long(client)
    res = await client.invoke_action(
        "StageSolution", {"CustomizationFile": base64.b64encode(data).decode("ascii")}
    )
    r = res.get("StageSolutionResults") or {}
    details = r.get("SolutionDetails") or {}
    validation = [
        {
            "type": _enum(v.get("SolutionValidationResultType"), VALIDATION_TYPES),
            "message": str(v.get("Message") or ""),
            "info": str(v.get("AdditionalInfo") or ""),
            "code": v.get("ErrorCode"),
        }
        for v in r.get("SolutionValidationResults") or []
    ]
    missing = [
        {
            "required": str(
                m.get("RequiredComponentDisplayName") or m.get("RequiredComponentSchemaName") or ""
            ),
            "required_type": str(m.get("RequiredComponentType") or ""),
            "required_solution": str(m.get("RequiredSolutionName") or ""),
            "dependent": str(
                m.get("DependentComponentDisplayName")
                or m.get("DependentComponentSchemaName")
                or ""
            ),
            "dependent_type": str(m.get("DependentComponentType") or ""),
        }
        for m in r.get("MissingDependencies") or []
    ]
    unique = str(details.get("SolutionUniqueName") or (manifest.unique_name if manifest else ""))
    target = await find_solution(client, unique) if unique else None
    return StageResult(
        status=_enum(r.get("StageSolutionStatus"), {0: "Failed", 1: "Passed"}),
        upload_id=str(r.get("StageSolutionUploadId") or ""),
        details=details,
        validation=validation,
        missing=missing,
        components=len(r.get("SolutionComponentsDetails") or []),
        manifest=manifest,
        target_version=target.version if target else None,
        target_managed=target.managed if target else None,
    )


# import


ImportMode = Literal["update", "holding", "upgrade"]
IMPORT_MODES: dict[str, str] = {
    "update": "Update (replace the existing solution in place)",
    "holding": "Stage for upgrade (import as a holding solution)",
    "upgrade": "Upgrade (stage and apply in one step)",
}


@dataclass
class ImportOptions:
    overwrite_unmanaged: bool = False
    publish_workflows: bool = True
    convert_to_managed: bool = False
    mode: ImportMode = "update"
    apply_upgrade: bool = False
    skip_product_update_dependencies: bool = False

    def body(self, data: bytes, job_id: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "OverwriteUnmanagedCustomizations": self.overwrite_unmanaged,
            "PublishWorkflows": self.publish_workflows,
            "CustomizationFile": base64.b64encode(data).decode("ascii"),
            "ImportJobId": job_id,
        }
        if self.convert_to_managed:
            body["ConvertToManaged"] = True
        if self.skip_product_update_dependencies:
            body["SkipProductUpdateDependencies"] = True
        if self.mode == "holding":
            body["HoldingSolution"] = True
        return body

    @property
    def action(self) -> str:
        return "StageAndUpgradeAsync" if self.mode == "upgrade" else "ImportSolutionAsync"

    def describe(self) -> list[str]:
        out = [IMPORT_MODES[self.mode]]
        out.append(
            "Overwrite unmanaged customizations"
            if self.overwrite_unmanaged
            else "Keep unmanaged customizations"
        )
        out.append("Activate processes" if self.publish_workflows else "Leave processes off")
        if self.convert_to_managed:
            out.append("Convert unmanaged components to managed")
        if self.mode == "holding" and self.apply_upgrade:
            out.append("Apply the upgrade afterwards (DeleteAndPromote)")
        return out


@dataclass
class ImportResult:
    job_id: str
    async_operation_id: str
    unique_name: str
    seconds: float
    results: list[dict[str, str]] = field(default_factory=list)
    formatted: str | None = None
    promoted: str | None = None

    @property
    def failures(self) -> int:
        return sum(1 for r in self.results if r["result"] == "failure")

    @property
    def warnings(self) -> int:
        return sum(1 for r in self.results if r["result"] == "warning")


async def import_progress(client: DataverseClient, job_id: str) -> float | None:
    try:
        job = await client.get(f"importjobs({job_id})", {"$select": "progress"})
    except DataverseError:
        return None
    p = job.get("progress")
    return float(p) if isinstance(p, int | float) else None


async def import_solution(
    client: DataverseClient,
    data: bytes,
    opts: ImportOptions,
    *,
    progress: Progress | None = None,
    poll: float = POLL_SECONDS,
    limit: float = WAIT_LIMIT,
    sleep: Sleep = asyncio.sleep,
) -> ImportResult:
    """ImportSolutionAsync (or StageAndUpgradeAsync), wait for it, read the import job log,
    and with holding + apply_upgrade run DeleteAndPromote. Callers check the write guard."""
    manifest = read_manifest(data)
    say = progress or (lambda msg, pct: None)
    job_id = str(uuid.uuid4())
    started = time.monotonic()
    _long(client)
    say("Uploading", None)
    res = await client.invoke_action(opts.action, opts.body(data, job_id))
    op_id = str(res.get("AsyncOperationId") or "")
    if not op_id:
        raise SolutionError(f"{opts.action} returned no asynchronous operation id.")
    say("Import queued", 0.0)
    error: SolutionError | None = None
    try:
        await wait_async_operation(
            client,
            op_id,
            say,
            poll=poll,
            limit=limit,
            sleep=sleep,
            on_poll=lambda: import_progress(client, job_id),
        )
    except SolutionError as e:
        error = e
    result = ImportResult(
        job_id=job_id,
        async_operation_id=op_id,
        unique_name=manifest.unique_name,
        seconds=0.0,
    )
    result.results, result.formatted = await import_job_log(client, job_id)
    result.seconds = time.monotonic() - started
    if error is not None:
        raise ImportFailed(str(error), result)
    if opts.mode == "holding" and opts.apply_upgrade:
        say("Applying the upgrade", None)
        promoted = await client.invoke_action(
            "DeleteAndPromote", {"UniqueName": manifest.unique_name}
        )
        result.promoted = str(promoted.get("SolutionId") or "")
    say("Done", 100.0)
    return result


class ImportFailed(SolutionError):
    def __init__(self, message: str, result: ImportResult) -> None:
        super().__init__(message)
        self.result = result


async def import_job_log(
    client: DataverseClient, job_id: str
) -> tuple[list[dict[str, str]], str | None]:
    """(component results from importjob.data, RetrieveFormattedImportJobResults text)."""
    rows: list[dict[str, str]] = []
    try:
        job = await client.get(f"importjobs({job_id})", {"$select": "data,progress,solutionname"})
        rows = parse_import_data(str(job.get("data") or ""))
    except DataverseError:
        pass
    formatted: str | None = None
    try:
        res = await client.call_function(f"RetrieveFormattedImportJobResults(ImportJobId={job_id})")
        formatted = res.get("FormattedResults") or None
    except DataverseError:
        pass
    return rows, formatted


def parse_import_data(xml: str) -> list[dict[str, str]]:
    """Every element of importjob.data that carries a <result>: what, name, result, error."""
    if not xml.strip():
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    out: list[dict[str, str]] = []
    parents = {c: p for p in root.iter() for c in p}
    for el in root.iter():
        res = el.find("result")
        if res is None or el is root:
            continue
        group = parents.get(el)
        out.append(
            {
                "kind": (group.tag if group is not None and group is not root else el.tag),
                "name": el.get("LocalizedName") or el.get("name") or el.get("id") or el.tag,
                "result": (res.get("result") or "").lower(),
                "error": res.get("errortext") or "",
                "code": res.get("errorcode") or "",
            }
        )
    return out


# other writes (guarded by the caller)


async def publish_all(client: DataverseClient) -> None:
    _long(client)
    await client.invoke_action("PublishAllXml", {})


async def set_version(client: DataverseClient, solution_id: str, version: str) -> None:
    if not VERSION_RE.match(version):
        raise SolutionError("A version looks like 1.0.0.0 (two to four numbers).")
    await client.request(
        "PATCH",
        f"solutions({solution_id})",
        json={"version": version},
        headers={"If-Match": "*"},
    )


# comparing environments


def compare_matrix(
    lists: dict[str, list[SolutionInfo]],
) -> list[dict[str, Any]]:
    """One row per unique name: per environment the version and newer / older / same /
    missing against the highest version found."""
    envs = list(lists)
    by_env = {e: {s.unique_name.lower(): s for s in lists[e]} for e in envs}
    names: dict[str, SolutionInfo] = {}
    for e in envs:
        for s in lists[e]:
            names.setdefault(s.unique_name.lower(), s)
    rows: list[dict[str, Any]] = []
    for key, first in sorted(names.items(), key=lambda kv: kv[1].friendly_name.lower()):
        present = [by_env[e][key] for e in envs if key in by_env[e]]
        top = max((s.version for s in present), key=version_tuple)
        equal = all(compare_versions(s.version, top) == 0 for s in present)
        cells = []
        for e in envs:
            s = by_env[e].get(key)
            if s is None:
                state = "missing"
            elif equal:
                state = "same"
            elif compare_versions(s.version, top) == 0:
                state = "newer"
            else:
                state = "older"
            cells.append(
                {"env": e, "state": state, "version": s.version if s else "", "solution": s}
            )
        rows.append(
            {
                "unique_name": first.unique_name,
                "friendly_name": first.friendly_name,
                "publisher": first.publisher,
                "differs": not equal or len(present) < len(envs),
                "system": all(s.system for s in present),
                "cells": cells,
            }
        )
    return rows
