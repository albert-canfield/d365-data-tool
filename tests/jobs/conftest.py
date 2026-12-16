from __future__ import annotations

import asyncio

import pytest
import respx
from jobfixtures import JOB_YAML, FakeDataverse, metadata, write_input

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job
from d365tool.store import Store


class FakeTokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def profile() -> Profile:
    return Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store.sqlite")
    yield s
    s.close()


@pytest.fixture
def client(profile):
    async def sleep(s: float) -> None:
        pass

    c = DataverseClient(profile, token_provider=FakeTokens(), sleep=sleep, http2=False)
    yield c
    asyncio.run(c.aclose())


@pytest.fixture
def meta():
    return metadata()


@pytest.fixture
def workdir(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    write_input(d)
    return d


@pytest.fixture
def job():
    return load_job(JOB_YAML)


@pytest.fixture
def dv():
    fake = FakeDataverse()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield fake
