from __future__ import annotations

import pytest

from d365tool.config import (
    AuthMode,
    ConfigError,
    Profile,
    data_dir,
    load_profiles,
    profiles_path,
    resolve_profile_name,
    save_profiles,
    store_path,
)
from d365tool.store import SCHEMA_VERSION, Store, open_store


def test_profile_roundtrip(home):
    profs = {
        "dev": Profile(url="https://x.crm.dynamics.com/", tenant="t"),
        "job": Profile(
            url="https://y.crm.dynamics.com",
            auth=AuthMode.SERVICE_PRINCIPAL,
            client_id="c",
            secret_ref="keychain:d365tool/job",
        ),
    }
    save_profiles(profs)
    assert profiles_path().parent == home
    loaded = load_profiles()
    assert loaded == profs
    assert loaded["dev"].url == "https://x.crm.dynamics.com"
    assert loaded["dev"].allow_writes is False
    assert loaded["dev"].auth is AuthMode.AZCLI


def test_invalid_profiles_file():
    profiles_path().parent.mkdir(parents=True)
    profiles_path().write_text("profiles:\n  a:\n    url: nope\n")
    with pytest.raises(ConfigError):
        load_profiles()


def test_resolve_profile_name():
    p = Profile(url="https://x.crm.dynamics.com")
    assert resolve_profile_name(None, {"only": p}) == "only"
    assert resolve_profile_name(None, {"default": p, "b": p}) == "default"
    with pytest.raises(ConfigError):
        resolve_profile_name(None, {"a": p, "b": p})
    with pytest.raises(ConfigError):
        resolve_profile_name("zzz", {"a": p})


def test_data_dir_under_home(home):
    assert data_dir() == home / "data"
    assert store_path("a/b").parent == home / "data"


def test_store_migrates_and_wal(tmp_path):
    path = tmp_path / "s.sqlite"
    with Store(path) as s:
        assert s.schema_version() == SCHEMA_VERSION
        assert s.journal_mode() == "wal"
        assert s.integrity_check() == "ok"
    with Store(path) as s:  # reopen: no re-migration error
        assert s.schema_version() == SCHEMA_VERSION


def test_store_rejects_newer_schema(tmp_path):
    path = tmp_path / "s.sqlite"
    with Store(path) as s:
        s.conn.execute("UPDATE schema_version SET version=99")
    with pytest.raises(RuntimeError):
        Store(path)


def test_metadata_ttl_runs_kv():
    with open_store("p") as s:
        s.put_meta_json("Account", "accounts", "{}")
        assert s.get_meta_json("account", ttl=60) == "{}"
        assert s.get_meta_json("account", ttl=-1) is None
        assert s.find_meta_json_by_set("ACCOUNTS") == "{}"
        s.put_entity_list([("account", "accounts", "Account")])
        assert s.get_entity_list(60) == [("account", "accounts", "Account")]
        s.clear_caches()
        assert s.get_entity_list(60) is None
        rid = s.start_run("export", "account")
        s.finish_run(rid, "ok", rows_read=5)
        assert s.list_runs()[0]["rows_read"] == 5
        s.kv_set("delta:account", "tok")
        assert s.kv_get("delta:account") == "tok"
        s.kv_delete("delta:account")
        assert s.kv_get("delta:account") is None
