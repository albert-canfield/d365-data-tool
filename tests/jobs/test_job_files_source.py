"""`dataverse_files` source: file / image columns and note attachments to a location, and
FetchXML `top` above 5,000 in the client."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx
from connfixtures import BASE, C1, C2, contact, go, table

from d365tool.connectors import dvfiles
from d365tool.jobs import load_job
from d365tool.jobs.validate import validate_job
from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata

N1 = "44444444-0000-0000-0000-000000000001"
N2 = "44444444-0000-0000-0000-000000000002"
PNG = b"\x89PNG\r\n\x1a\nfull"


def _a(name: str, kind: str, **kw) -> AttributeMeta:
    return AttributeMeta(logical_name=name, attribute_type=kind, **kw)


def meta() -> InMemoryMetadata:
    c = contact()
    c.attributes["contoso_contract"] = _a(
        "contoso_contract", "Virtual", attribute_type_name="FileType"
    )
    c.attributes["contoso_contract_name"] = _a("contoso_contract_name", "String")
    note = EntityMeta(
        logical_name="annotation",
        entity_set_name="annotations",
        primary_id_attribute="annotationid",
        attributes={
            a.logical_name: a
            for a in (
                _a("annotationid", "Uniqueidentifier", is_primary_id=True),
                _a("documentbody", "Memo"),
                _a("filename", "String"),
                _a("mimetype", "String"),
                _a("filesize", "Integer"),
                _a("isdocument", "Boolean"),
            )
        },
    )
    return InMemoryMetadata([c, note])


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    return d


FILES_JOB = """
job: contract-export
sources:
  files:
    type: dataverse_files
    entity: contact
    columns: [contoso_contract, entityimage]
    filter: statecode eq 0
    target: out/files
"""


class FakeFiles:
    def __init__(self) -> None:
        self.contracts = {C1: b"hello contract"}
        self.images = {C1: None, C2: PNG}
        self.inits: list[dict] = []
        self.blocks: list[dict] = []
        self.list_params: list[dict] = []

    def install(self, router) -> None:
        router.get(BASE + "contacts").mock(side_effect=self.list)
        router.post(BASE + "InitializeFileBlocksDownload").mock(side_effect=self.init)
        router.post(BASE + "DownloadBlock").mock(side_effect=self.block)
        router.get(url__regex=r".*/contacts\([0-9a-f-]+\)/contoso_contract/\$value").mock(
            side_effect=self.file
        )
        router.get(url__regex=r".*/contacts\([0-9a-f-]+\)/entityimage/\$value.*").mock(
            side_effect=self.image
        )

    def list(self, request: httpx.Request) -> httpx.Response:
        self.list_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "value": [
                    {"contactid": C1, "contoso_contract": "f1", "contoso_contract_name": "a.pdf"},
                    {"contactid": C2, "contoso_contract": None},
                ]
            },
        )

    def init(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.inits.append(body)
        rid = body["Target"]["contactid"]
        data = self.contracts[rid]
        return httpx.Response(
            200,
            json={
                "FileSizeInBytes": len(data),
                "FileName": "a.pdf",
                "FileContinuationToken": f"tok-{rid}",
                "IsChunkingSupported": True,
            },
        )

    def block(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.blocks.append(body)
        rid = body["FileContinuationToken"][4:]
        data = self.contracts[rid][body["Offset"] : body["Offset"] + body["BlockLength"]]
        return httpx.Response(200, json={"Data": base64.b64encode(data).decode()})

    def file(self, request: httpx.Request) -> httpx.Response:
        rid = request.url.path.split("contacts(")[1].split(")")[0]
        return httpx.Response(
            200,
            content=self.contracts[rid],
            headers={"mimetype": "application/pdf", "x-ms-file-name": "a.pdf"},
        )

    def image(self, request: httpx.Request) -> httpx.Response:
        rid = request.url.path.split("contacts(")[1].split(")")[0]
        full = request.url.params.get("size") == "full"
        data = self.images[rid]
        if full and data is None:
            return httpx.Response(204)
        return httpx.Response(200, content=data or b"thumb", headers={"Content-Type": "image/png"})


async def test_files_are_saved_with_one_row_each(store, client, workdir, tmp_path):
    fake = FakeFiles()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        fake.install(router)
        rep = await go(FILES_JOB, store, client, workdir, tmp_path, meta=meta())
    assert rep.status == "ok", rep.errors
    assert fake.list_params[0]["$filter"] == "statecode eq 0"
    assert fake.list_params[0]["$select"] == "contactid,contoso_contract,contoso_contract_name"
    rows = {(r["record_id"], r["column"]): r for r in table(rep, "files")}
    assert set(rows) == {(C1, "contoso_contract"), (C1, "entityimage"), (C2, "entityimage")}
    doc = rows[(C1, "contoso_contract")]
    assert doc["status"] == "saved" and doc["file_name"] == "a.pdf" and doc["size"] == 14
    assert doc["mime_type"] == "application/pdf"
    saved = workdir / "out/files/contact" / C1 / "contoso_contract/a.pdf"
    assert saved.read_bytes() == b"hello contract"
    assert doc["saved_path"] == str(saved)
    assert rows[(C1, "entityimage")]["status"] == "thumbnail"
    full = rows[(C2, "entityimage")]
    assert full["status"] == "saved" and full["file_name"] == "entityimage.png"
    assert (workdir / "out/files/contact" / C2 / "entityimage/entityimage.png").read_bytes() == PNG
    assert fake.inits[0]["FileAttributeName"] == "contoso_contract"
    assert fake.inits[0]["Target"]["@odata.type"] == "Microsoft.Dynamics.CRM.contact"
    assert not fake.blocks
    assert rep.sources["files"]["files"] == 3 and rep.sources["files"]["failed"] == 0


async def test_large_files_download_in_blocks(store, client, workdir, tmp_path, monkeypatch):
    monkeypatch.setattr(dvfiles, "SINGLE_MAX", 4)
    monkeypatch.setattr(dvfiles, "BLOCK", 5)
    fake = FakeFiles()
    job = FILES_JOB.replace("[contoso_contract, entityimage]", "[contoso_contract]").replace(
        "target: out/files", "target: out\n    path_template: '{column}/{id}_{file_name}'"
    )
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        fake.install(router)
        rep = await go(job, store, client, workdir, tmp_path, meta=meta())
    assert rep.status == "ok", rep.errors
    assert [b["Offset"] for b in fake.blocks] == [0, 5, 10]
    assert all(b["BlockLength"] == 5 for b in fake.blocks)
    assert (workdir / "out/contoso_contract" / f"{C1}_a.pdf").read_bytes() == b"hello contract"


async def test_dry_run_lists_without_downloading(store, client, workdir, tmp_path):
    fake = FakeFiles()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        fake.install(router)
        rep = await go(FILES_JOB, store, client, workdir, tmp_path, meta=meta(), dry_run=True)
    assert rep.status in ("ok", "planned"), rep.errors
    rows = table(rep, "files")
    assert {r["status"] for r in rows} == {"would_download"}
    assert not fake.inits and not (workdir / "out").exists()


async def test_download_failure_is_a_row_not_a_crash(store, client, workdir, tmp_path):
    fake = FakeFiles()
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        fake.install(router)
        router.post(BASE + "InitializeFileBlocksDownload").respond(
            404, json={"error": {"code": "0x80040217", "message": "No FileAttachment records"}}
        )
        job = FILES_JOB.replace("[contoso_contract, entityimage]", "[contoso_contract]")
        rep = await go(job, store, client, workdir, tmp_path, meta=meta())
    [row] = table(rep, "files")
    assert row["status"] == "failed" and "No FileAttachment" in row["error"]
    assert any("failed to download" in w for w in rep.warnings)


async def test_note_attachments(store, client, workdir, tmp_path):
    job = """
job: notes
sources:
  notes:
    type: dataverse_files
    entity: annotation
    filter: _objectid_value eq 11111111-0000-0000-0000-000000000001
    target: out/notes
    path_template: '{id}/{file_name}'
"""
    seen = {}

    def notes(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        return httpx.Response(
            200,
            json={"value": [{"annotationid": N1, "filename": "memo.txt", "mimetype": "text/plain",
                             "filesize": 2, "isdocument": True}]},
        )  # fmt: skip

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "annotations").mock(side_effect=notes)
        router.get(BASE + f"annotations({N1})").respond(
            200, json={"documentbody": base64.b64encode(b"hi").decode()}
        )
        rep = await go(job, store, client, workdir, tmp_path, meta=meta())
    assert rep.status == "ok", rep.errors
    assert seen["$filter"] == (
        "isdocument eq true and (_objectid_value eq 11111111-0000-0000-0000-000000000001)"
    )
    [row] = table(rep, "notes")
    assert row["file_name"] == "memo.txt" and row["status"] == "saved"
    assert (workdir / "out/notes" / N1 / "memo.txt").read_text() == "hi"


async def test_fetchxml_selects_the_id_and_file_columns(store, client, workdir, tmp_path):
    job = """
job: f
sources:
  files:
    type: dataverse_files
    entity: contact
    columns: [contoso_contract]
    fetchxml: >-
      <fetch><entity name="contact">
      <filter><condition attribute="statecode" operator="eq" value="0"/></filter></entity></fetch>
    target: out
"""
    sent = []

    def fetch(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["fetchXml"])
        return httpx.Response(200, json={"value": []})

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "contacts").mock(side_effect=fetch)
        rep = await go(job, store, client, workdir, tmp_path, meta=meta())
    assert rep.status == "ok", rep.errors
    assert '<attribute name="contactid" />' in sent[0]
    assert '<attribute name="contoso_contract_name" />' in sent[0]


def test_column_checks():
    m = meta()
    c = m.get_entity("contact")
    assert dvfiles.file_columns(c, []) == ["contoso_contract", "entityimage"]
    with pytest.raises(dvfiles.FilesError, match="not a file or image"):
        dvfiles.file_columns(c, ["lastname"])
    with pytest.raises(dvfiles.FilesError, match="documentbody"):
        dvfiles.file_columns(m.get_entity("annotation"), ["subject"])
    with pytest.raises(dvfiles.FilesError, match="path template"):
        dvfiles.target_path("{nope}", c, "1", "x", "a.txt")
    assert dvfiles.target_path("../{id}/{file_name}", c, "1", "x", "a:b.txt") == "1/a_b.txt"


async def test_validate_files_source():
    job = load_job(FILES_JOB.replace("entityimage]", "lastname]"))
    m = meta()

    async def entity_of(name):
        try:
            return m.get_entity(name)
        except KeyError:
            return None

    findings = await validate_job(job, entity_of=entity_of)
    assert any("lastname is not a file or image column" in f.message for f in findings)
    bad = load_job(FILES_JOB + "    path_template: '{nope}'\n")
    assert any("path template" in f.message for f in await validate_job(bad))
    with pytest.raises(ValueError, match="filter or fetchxml"):
        load_job(FILES_JOB + "    fetchxml: <fetch/>\n")


# FetchXML top above 5,000


async def test_client_pages_fetchxml_top_above_5000(client):
    pages = []

    def answer(request: httpx.Request) -> httpx.Response:
        xml = request.url.params["fetchXml"]
        pages.append(xml)
        n = len(pages)
        return httpx.Response(
            200,
            json={
                "value": [{"contactid": f"{n}-{i}"} for i in range(5000)],
                "@Microsoft.Dynamics.CRM.morerecords": True,
                "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": (
                    f'<cookie pagenumber="{n}" pagingcookie="%253ccookie%2520page%253d%2522{n}%2522%253e" />'  # noqa: E501
                ),
            },
        )

    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "contacts").mock(side_effect=answer)
        got = []
        async with client:
            async for page in client.fetchxml(
                "contacts", '<fetch top="7500"><entity name="contact"/></fetch>'
            ):
                got += page
    assert len(got) == 7500 and len(pages) == 2
    assert 'top="' not in pages[0] and 'count="5000"' in pages[0] and 'page="1"' in pages[0]
    assert 'page="2"' in pages[1]
