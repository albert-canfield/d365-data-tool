from __future__ import annotations

import io
import zipfile

import pytest

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile, save_profiles

DEV = "https://contoso-dev.crm.dynamics.com/api/data/v9.2/"
UAT = "https://contoso-uat.crm.dynamics.com/api/data/v9.2/"
PROD = "https://contoso-prod.crm.dynamics.com/api/data/v9.2/"
SOL_ID = "aaaaaaaa-0000-0000-0000-000000000001"
OP_ID = "bbbbbbbb-0000-0000-0000-000000000002"


class FakeTokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


def factory(p: Profile) -> DataverseClient:
    return DataverseClient(p, token_provider=FakeTokens(), http2=False)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def envs(home) -> dict[str, Profile]:
    profiles = {
        "dev": Profile(url="https://contoso-dev.crm.dynamics.com", allow_writes=True),
        "uat": Profile(url="https://contoso-uat.crm.dynamics.com", allow_writes=False),
        "prod": Profile(url="https://contoso-prod.crm.dynamics.com", allow_writes=True),
    }
    for p in profiles.values():
        p.auth = AuthMode.AZCLI
    save_profiles(profiles)
    return profiles


def solution_zip(unique: str = "ContosoCore", version: str = "1.0.0.2", managed: bool = True):
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<ImportExportXml version="9.2" SolutionPackageVersion="9.2">
  <SolutionManifest>
    <UniqueName>{unique}</UniqueName>
    <LocalizedNames>
      <LocalizedName description="Contoso Core" languagecode="1033" />
    </LocalizedNames>
    <Version>{version}</Version>
    <Managed>{1 if managed else 0}</Managed>
    <Publisher><UniqueName>contoso</UniqueName></Publisher>
  </SolutionManifest>
</ImportExportXml>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("solution.xml", xml)
        z.writestr("customizations.xml", "<ImportExportXml />")
        z.writestr("[Content_Types].xml", "<Types />")
    return buf.getvalue()


def sol_row(
    unique: str,
    version: str,
    *,
    managed: bool = False,
    visible: bool = True,
    publisher: str = "Contoso",
    pub_unique: str = "contoso",
    sid: str = SOL_ID,
) -> dict:
    return {
        "solutionid": sid,
        "uniquename": unique,
        "friendlyname": unique.replace("Contoso", "Contoso "),
        "version": version,
        "ismanaged": managed,
        "isvisible": visible,
        "installedon": "2026-01-02T10:00:00Z",
        "modifiedon": "2026-03-04T11:00:00Z",
        "description": f"{unique} description",
        "publisherid": {
            "friendlyname": publisher,
            "uniquename": pub_unique,
            "customizationprefix": "con",
        },
    }


IMPORT_DATA = """<importexportxml start="1" stop="2" progress="100" processed="true">
  <entities>
    <entity id="{1}" name="account" LocalizedName="Account" processed="true">
      <result result="success" errorcode="0" errortext="" />
    </entity>
    <entity id="{2}" name="con_project" LocalizedName="Project" processed="true">
      <result result="failure" errorcode="0x80040216" errortext="The column con_code is missing." />
    </entity>
  </entities>
  <optionSets>
    <optionSet id="con_stage" LocalizedName="Stage" processed="true">
      <result result="warning" errorcode="0" errortext="Option label changed." />
    </optionSet>
  </optionSets>
</importexportxml>"""
