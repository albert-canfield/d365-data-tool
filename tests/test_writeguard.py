"""Read-only environments: nothing that can change data leaves the app."""

from __future__ import annotations

import httpx
import pytest
import respx

from d365tool import writeguard
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import Profile

URL = "https://contoso.crm.dynamics.com"
API = URL + "/api/data/v9.2/"


class Tokens:
    async def get_token(self) -> str:
        return "t"

    def invalidate(self) -> None:
        pass


def client(allow_writes: bool) -> DataverseClient:
    return DataverseClient(
        Profile(url=URL, allow_writes=allow_writes), token_provider=Tokens(), max_retries=0
    )


def batch(*lines: str) -> bytes:
    parts = [
        f"--b\r\nContent-Type: application/http\r\n\r\n{line} HTTP/1.1\r\n\r\n" for line in lines
    ]
    return ("".join(parts) + "--b--\r\n").encode()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "accounts"),
        ("PATCH", "accounts(00000000-0000-0000-0000-000000000001)"),
        ("PUT", "accounts(00000000-0000-0000-0000-000000000001)/name"),
        ("DELETE", "accounts(00000000-0000-0000-0000-000000000001)"),
        ("POST", "accounts/Microsoft.Dynamics.CRM.CreateMultiple"),
        ("POST", "accounts/Microsoft.Dynamics.CRM.UpsertMultiple"),
        ("POST", "BulkDelete"),
        ("POST", "Merge"),
        ("POST", "QualifyLead"),
        ("POST", "PublishAllXml"),
        ("POST", "PublishXml"),
        ("POST", "InsertOptionValue"),
        ("POST", "ImportSolutionAsync"),
        ("POST", "StageSolution"),
        ("POST", "contoso_CustomApi"),
        ("POST", "accounts(00000000-0000-0000-0000-000000000001)/contact_customer_accounts/$ref"),
    ],
)
def test_every_kind_of_write_is_refused(method, path):
    why = writeguard.refusal(allow_writes=False, env="prod", method=method, path=path)
    assert why and "read-only" in why


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "accounts?$select=name"),
        ("GET", "EntityDefinitions(LogicalName='account')"),
        ("POST", "ExportSolution"),
        ("POST", "ExportSolutionAsync"),
        ("POST", "DownloadSolutionExportData"),
        ("POST", "InitializeFileBlocksDownload"),
        ("POST", "DownloadBlock"),
    ],
)
def test_reads_pass(method, path):
    assert writeguard.refusal(allow_writes=False, env="prod", method=method, path=path) is None


def test_batch_of_reads_passes_and_any_write_inside_is_refused():
    reads = batch("GET accounts?$top=1", "GET contacts?$top=1")
    mixed = batch("GET accounts?$top=1", "PATCH accounts(1)")
    assert (
        writeguard.refusal(
            allow_writes=False, env="prod", method="POST", path="$batch", content=reads
        )
        is None
    )
    assert writeguard.refusal(
        allow_writes=False, env="prod", method="POST", path="$batch", content=mixed
    )
    assert writeguard.refusal(
        allow_writes=False, env="prod", method="POST", path="$batch", content=b"garbage"
    )


def test_writes_allowed_lets_everything_through():
    assert (
        writeguard.refusal(allow_writes=True, env="dev", method="DELETE", path="accounts(1)")
        is None
    )


@respx.mock
async def test_read_only_client_sends_nothing_that_writes():
    create = respx.post(API + "accounts").mock(return_value=httpx.Response(204))
    patch = respx.patch(API + "accounts(1)").mock(return_value=httpx.Response(204))
    read = respx.get(API + "accounts").mock(return_value=httpx.Response(200, json={"value": []}))
    async with client(allow_writes=False) as c:
        with pytest.raises(DataverseError) as e:
            await c.request("POST", "accounts", json={"name": "Contoso"})
        assert e.value.code == writeguard.CODE
        with pytest.raises(DataverseError):
            await c.request("PATCH", "accounts(1)", json={"name": "x"})
        with pytest.raises(DataverseError):
            await c.post_batch(batch("PATCH accounts(1)"), "b")
        await c.get("accounts")
    assert not create.called and not patch.called and read.called


@respx.mock
async def test_writable_client_sends_writes():
    create = respx.post(API + "accounts").mock(return_value=httpx.Response(204))
    async with client(allow_writes=True) as c:
        await c.request("POST", "accounts", json={"name": "Contoso"})
    assert create.called


@respx.mock
async def test_read_only_odata_client_refuses_writes():
    from d365tool.connectors.odata import ODataError, open_client

    profile = Profile(kind="fo", url="https://contoso.operations.dynamics.com")
    sent = respx.route(method="PATCH").mock(return_value=httpx.Response(204))
    async with open_client(profile, token_provider=Tokens()) as c:
        with pytest.raises(ODataError) as e:
            await c.request(
                "PATCH", "CustomersV3(dataAreaId='usmf',CustomerAccount='1')", json_body={}
            )
    assert e.value.code == writeguard.CODE and not sent.called
