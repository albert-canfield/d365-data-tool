from __future__ import annotations

import httpx
import pytest
import respx
from odatafixtures import FO_METADATA, FO_ROOT, FO_URL, fo_client, fo_profile

from d365tool.auth import build_token_provider, scope_for
from d365tool.config import Profile, ProfileKind, env_profiles, load_profiles, save_profiles
from d365tool.connectors.odata import ODataError, key_predicate, open_client
from d365tool.metadata.models import UnknownEntityError
from d365tool.metadata.odata import ODataMetadataCache, parse_csdl
from d365tool.store import Store


@pytest.fixture
def router():
    with respx.mock(assert_all_mocked=True) as r:
        yield r


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "fo.sqlite")
    yield s
    s.close()


def test_profile_kind_defaults_and_round_trip(tmp_path):
    dv = Profile(url="https://org.crm.dynamics.com")
    assert dv.kind == ProfileKind.DATAVERSE
    fo = fo_profile(company="usmf", cross_company=True)
    assert scope_for(fo) == FO_URL + "/.default"
    path = tmp_path / "profiles.yaml"
    save_profiles({"dv": dv, "fo": fo}, path)
    text = path.read_text()
    # Dataverse profiles are written as before (no kind / cross_company keys).
    assert text.count("kind:") == 1 and "cross_company: true" in text
    loaded = load_profiles(path)
    assert loaded["fo"].kind == ProfileKind.FO and loaded["fo"].company == "usmf"
    assert loaded["dv"].kind == ProfileKind.DATAVERSE


def test_profile_field_rules():
    with pytest.raises(ValueError, match="fo profiles only"):
        Profile(url="https://org.crm.dynamics.com", cross_company=True)
    with pytest.raises(ValueError, match="bc profiles only"):
        fo_profile(environment="sandbox")


def test_env_profile_kind_and_cross_company():
    env = {
        "D365TOOL_PROFILE_FOPROD_KIND": "fo",
        "D365TOOL_PROFILE_FOPROD_URL": FO_URL,
        "D365TOOL_PROFILE_FOPROD_CROSS_COMPANY": "true",
        "D365TOOL_PROFILE_FOPROD_COMPANY": "usmf",
    }
    p = env_profiles(env)["foprod"]
    assert p.kind == ProfileKind.FO and p.cross_company and p.company == "usmf"


def test_multiplex_members_follow_kind():
    main = fo_profile(multiplex=["other"])
    pool = build_token_provider(main, {"other": Profile(url="https://org.crm.dynamics.com")})
    assert all(scope_for(p._profile) == FO_URL + "/.default" for p in pool._providers)


def test_open_client_refuses_dataverse():
    from d365tool.config import ConfigError

    with pytest.raises(ConfigError):
        open_client(Profile(url="https://org.crm.dynamics.com"))


def test_parse_metadata_keys_enums_read_only():
    ents = {e.name: e for e in parse_csdl(FO_METADATA)}
    c = ents["CustomersV3"]
    assert c.type_name == "CustomerV3" and c.keys == ["dataAreaId", "CustomerAccount"]
    assert c.prop("isonetimecustomer").members == {"No": 0, "Yes": 1}
    assert c.prop("CreatedDateTime").read_only
    assert c.prop("dataAreaId").max_length == 4 and not c.prop("dataAreaId").nullable
    assert c.navigation == ["CustomerGroup"]


def test_key_predicate():
    types = {"dataAreaId": "Edm.String", "CustomerAccount": "Edm.String"}
    got = key_predicate({"dataAreaId": "usmf", "CustomerAccount": "C'1/2"}, types)
    assert got == "(dataAreaId='usmf',CustomerAccount='C%27%271%2F2')"
    assert key_predicate({"id": "{ABC}"}, {"id": "Edm.Guid"}) == "(ABC)"


async def test_paging_cross_company_and_429_retry(router):
    calls = {"n": 0}
    waits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        assert request.url.params["cross-company"] == "true"
        assert request.headers["Prefer"] == "odata.maxpagesize=10000"
        assert request.headers["Authorization"] == "Bearer tok"
        if "$skiptoken" in str(request.url):
            return httpx.Response(200, json={"value": [{"CustomerAccount": "C2"}]})
        return httpx.Response(
            200,
            json={
                "value": [{"CustomerAccount": "C1"}],
                "@odata.nextLink": FO_ROOT + "CustomersV3?cross-company=true&$skiptoken=1",
            },
        )

    router.get(url__startswith=FO_ROOT + "CustomersV3").mock(side_effect=handler)

    async def sleep(s: float) -> None:
        waits.append(s)

    async with fo_client(fo_profile(cross_company=True), sleep=sleep, page_size=50000) as c:
        recs = [r async for r in c.iter_records("CustomersV3", {"$select": "CustomerAccount"})]
    assert [r["CustomerAccount"] for r in recs] == ["C1", "C2"]
    assert waits == [7.0]


async def test_error_body_uses_inner_message(router):
    router.get(url__startswith=FO_ROOT + "CustomersV3").respond(
        400,
        json={
            "error": {
                "code": "",
                "message": "An error has occurred.",
                "innererror": {"message": "Write failed for table row of type 'CustTable'."},
            }
        },
    )
    async with fo_client() as c:
        with pytest.raises(ODataError) as ei:
            await c.get("CustomersV3")
    assert "Write failed for table row" in str(ei.value) and ei.value.status == 400


async def test_metadata_cache_loads_once_and_lists(router, store):
    route = router.get(FO_ROOT + "$metadata").respond(200, text=FO_METADATA)
    async with fo_client() as c:
        cache = ODataMetadataCache(c, store)
        e = await cache.get("customersv3")
        assert e.name == "CustomersV3"
        assert (await cache.get("CustomerGroup")).name == "CustomerGroups"  # by type name
        listed = await cache.list_entities()
        assert ("CustomerV3", "CustomersV3", None) in listed
        with pytest.raises(UnknownEntityError):
            await cache.get("VendorsV2")
    assert route.call_count == 1
    # A new cache reads from the store without any request.
    again = ODataMetadataCache(None, store)
    assert (await again.get("CustomersV3")).keys == ["dataAreaId", "CustomerAccount"]
