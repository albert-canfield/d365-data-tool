"""SSIS project files: .slnx, .dtproj, Project.params, .database and a shared .conmgr."""

from __future__ import annotations

import base64
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from d365tool.exporters.ssis.dtsx import Ids, Package

SSIS_PROJECT_TYPE = "c9674dcb-5085-4a16-b785-4c70dd1589bd"
SSIS_NS = "www.microsoft.com/SqlServer/SSIS"

# Project.params DataType codes (System.TypeCode).
TYPE_CODES = {bool: 3, int: 11, float: 14, str: 18}


def slnx(project: str) -> str:
    return f"""<Solution>
  <Configurations>
    <BuildType Name="Development" />
    <Platform Name="Default" />
  </Configurations>
  <Project Path={quoteattr(f"{project}/{project}.dtproj")} Type="{SSIS_PROJECT_TYPE}">
    <Platform Project="?" />
  </Project>
</Solution>
"""


def database(project: str, ids: Ids) -> str:
    ns = (
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:ddl2="http://schemas.microsoft.com/analysisservices/2003/engine/2" '
        'xmlns:ddl2_2="http://schemas.microsoft.com/analysisservices/2003/engine/2/2" '
        'xmlns:ddl100_100="http://schemas.microsoft.com/analysisservices/2008/engine/100/100" '
        'xmlns:ddl200="http://schemas.microsoft.com/analysisservices/2010/engine/200" '
        'xmlns:ddl200_200="http://schemas.microsoft.com/analysisservices/2010/engine/200/200" '
        'xmlns:ddl300="http://schemas.microsoft.com/analysisservices/2011/engine/300" '
        'xmlns:ddl300_300="http://schemas.microsoft.com/analysisservices/2011/engine/300/300" '
        'xmlns:ddl400="http://schemas.microsoft.com/analysisservices/2012/engine/400" '
        'xmlns:ddl400_400="http://schemas.microsoft.com/analysisservices/2012/engine/400/400" '
        'xmlns:ddl500="http://schemas.microsoft.com/analysisservices/2013/engine/500" '
        'xmlns:ddl500_500="http://schemas.microsoft.com/analysisservices/2013/engine/500/500" '
        'xmlns:dwd="http://schemas.microsoft.com/DataWarehouse/Designer/1.0"'
    )
    name = escape(project)
    dtn = ids.guid("database", upper=False).strip("{}")
    engine = "http://schemas.microsoft.com/analysisservices/2003/engine"
    return f"""<Database {ns} dwd:design-time-name="{dtn}" xmlns="{engine}">
  <ID>{name}</ID>
  <Name>{name}</Name>
  <CreatedTimestamp>0001-01-01T00:00:00Z</CreatedTimestamp>
  <LastSchemaUpdate>0001-01-01T00:00:00Z</LastSchemaUpdate>
  <LastProcessed>0001-01-01T00:00:00Z</LastProcessed>
  <State>Unprocessed</State>
  <LastUpdate>0001-01-01T00:00:00Z</LastUpdate>
  <DataSourceImpersonationInfo>
    <ImpersonationMode>Default</ImpersonationMode>
    <ImpersonationInfoSecurity>Unchanged</ImpersonationInfoSecurity>
  </DataSourceImpersonationInfo>
</Database>
"""


def _prop(name: str, value: Any, indent: str) -> str:
    text = "" if value is None else escape(str(value))
    if text == "":
        return f'{indent}<SSIS:Property SSIS:Name="{name}">\n{indent}</SSIS:Property>'
    return f'{indent}<SSIS:Property SSIS:Name="{name}">{text}</SSIS:Property>'


def param_value(v: Any) -> tuple[str, int]:
    if isinstance(v, bool):
        return ("true" if v else "false"), 3
    if isinstance(v, int):
        return str(v), 11
    if isinstance(v, float):
        return repr(v), 14
    return ("" if v is None else str(v)), 18


def params(values: dict[str, Any], ids: Ids) -> str:
    if not values:
        return f'<?xml version="1.0"?>\n<SSIS:Parameters xmlns:SSIS="{SSIS_NS}" />\n'
    out = [
        '<?xml version="1.0"?>',
        '<SSIS:Parameters xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">',
    ]
    for name, v in values.items():
        text, code = param_value(v)
        pad = "      "
        out += [
            f"  <SSIS:Parameter SSIS:Name={quoteattr(name)}>",
            "    <SSIS:Properties>",
            _prop("ID", ids.guid(f"param:{name}", upper=False), pad),
            _prop("CreationName", "", pad),
            _prop("Description", "", pad),
            _prop("IncludeInDebugDump", 0, pad),
            _prop("Required", 0, pad),
            _prop("Sensitive", 0, pad),
            _prop("Value", text, pad),
            _prop("DataType", code, pad),
            "    </SSIS:Properties>",
            "  </SSIS:Parameter>",
        ]
    out.append("</SSIS:Parameters>")
    return "\n".join(out) + "\n"


def crm_connection_string(url: str | None, client_id: str | None, tenant: str | None) -> str:
    """A KingswaySoft connection string without any secret (supply it in Visual Studio)."""
    parts = {
        "AuthenticationType": "OAuth",
        "ServiceEndpoint": "WebAPI",
        "UserName": "",
        "Domain": "",
        "ServerUrl": url or "https://contoso.crm.dynamics.com",
        "ProxyMode": "NoProxy",
        "OAuthType": "ClientCredentials" if client_id else "Password",
        "ClientAppId": client_id or "",
        "Tenant": tenant or "",
        "ServiceTimeout": "120",
        "RetryOnIntermittentErrors": "True",
        "IgnoreCertificateErrors": "False",
        "TimezoneConversionEngine": "Auto",
    }
    return ";".join(f"{k}={v}" for k, v in parts.items())


def conmgr(name: str, dtsid: str, connection_string: str) -> str:
    return f"""<?xml version="1.0"?>
<DTS:ConnectionManager xmlns:DTS="www.microsoft.com/SqlServer/Dts"
  DTS:ObjectName={quoteattr(name)}
  DTS:DTSID="{dtsid}"
  DTS:CreationName="DynamicsCRM">
  <DTS:ObjectData>
    <CrmConnectionManager
      ConnectionString={quoteattr(connection_string)}
      ConnectByProxy="False" />
  </DTS:ObjectData>
</DTS:ConnectionManager>
"""


_STATE = (
    '<SourceControlInfo xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\r\n'
    "  <Enabled>false</Enabled>\r\n  <ProjectName></ProjectName>\r\n  <AuxPath></AuxPath>\r\n"
    "  <LocalPath></LocalPath>\r\n  <Provider></Provider>\r\n</SourceControlInfo>"
)


def dtproj(
    project: str,
    packages: list[tuple[Package, bool]],
    connections: list[str],
    ids: Ids,
    created: str,
    creator: str,
) -> str:
    """`packages`: (package, entry point) in project order."""
    pad = "          "
    state = base64.b64encode(_STATE.encode("utf-8")).decode("ascii")
    pkg_list = "\n".join(
        f"          <SSIS:Package SSIS:Name={quoteattr(p.name + '.dtsx')} "
        f'SSIS:EntryPoint="{1 if entry else 0}" />'
        for p, entry in packages
    )
    cm_list = "\n".join(
        f"          <SSIS:ConnectionManager SSIS:Name={quoteattr(c)} />" for c in connections
    )
    meta = []
    for p, _ in packages:
        pp = pad + "      "
        meta += [
            f"            <SSIS:PackageMetaData SSIS:Name={quoteattr(p.name + '.dtsx')}>",
            "              <SSIS:Properties>",
            _prop("ID", p.dtsid, pp),
            _prop("Name", p.name, pp),
            _prop("VersionMajor", 1, pp),
            _prop("VersionMinor", 0, pp),
            _prop("VersionBuild", 1, pp),
            _prop("VersionComments", "", pp),
            _prop("VersionGUID", p.version_guid, pp),
            _prop("PackageFormatVersion", 8, pp),
            _prop("Description", "", pp),
            _prop("ProtectionLevel", 0, pp),
            "              </SSIS:Properties>",
            "              <SSIS:Parameters />",
            "            </SSIS:PackageMetaData>",
        ]
    name = escape(project)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Project xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <DeploymentModel>Project</DeploymentModel>
  <ProductVersion>17.0.1016.0</ProductVersion>
  <SchemaVersion>9.0.1.0</SchemaVersion>
  <State>$base64${state}</State>
  <Database>
    <Name>{name}.database</Name>
    <FullPath>{name}.database</FullPath>
  </Database>
  <DataSources />
  <DataSourceViews />
  <DeploymentModelSpecificContent>
    <Manifest>
      <SSIS:Project SSIS:ProtectionLevel="DontSaveSensitive" xmlns:SSIS="{SSIS_NS}">
        <SSIS:Properties>
{_prop("ID", ids.guid("project", upper=False), "          ")}
{_prop("Name", project, "          ")}
{_prop("VersionMajor", 1, "          ")}
{_prop("VersionMinor", 0, "          ")}
{_prop("VersionBuild", 0, "          ")}
{_prop("VersionComments", "", "          ")}
{_prop("CreationDate", created, "          ")}
{_prop("CreatorName", creator, "          ")}
{_prop("CreatorComputerName", "", "          ")}
{_prop("Description", "", "          ")}
{_prop("FormatVersion", 1, "          ")}
        </SSIS:Properties>
        <SSIS:Packages>
{pkg_list}
        </SSIS:Packages>
        <SSIS:ConnectionManagers>
{cm_list}
        </SSIS:ConnectionManagers>
        <SSIS:DeploymentInfo>
          <SSIS:ProjectConnectionParameters />
          <SSIS:PackageInfo>
{chr(10).join(meta)}
          </SSIS:PackageInfo>
        </SSIS:DeploymentInfo>
      </SSIS:Project>
    </Manifest>
  </DeploymentModelSpecificContent>
  <ControlFlowParts />
  <Miscellaneous />
  <Configurations>
    <Configuration>
      <Name>Development</Name>
      <Options>
        <OutputPath>bin</OutputPath>
        <ConnectionMappings />
        <ConnectionProviderMappings />
        <ConnectionSecurityMappings />
        <DatabaseStorageLocations />
        <TargetServerVersion>SQLServer2022</TargetServerVersion>
        <AzureMode>false</AzureMode>
        <LinkedAzureTenantId />
        <LinkedAzureAccountId />
        <LinkedAzureSSISIR />
        <LinkedAzureStorage />
        <RemoteExecutionFolder />
        <ParameterConfigurationValues />
      </Options>
    </Configuration>
  </Configurations>
</Project>
"""
