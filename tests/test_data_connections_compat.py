"""A connections file with an entry this version can't read (say, made by a newer version):
the others still load, and saving keeps the unreadable entry as it is."""

from __future__ import annotations

import yaml

from d365tool.config import (
    DataConnection,
    DataConnectionKind,
    load_data_connections,
    save_data_connections,
    skipped_data_connections,
)

FILE = """
connections:
  contoso_api:
    kind: http
    base_url: https://api.contoso.com/v1/
  from_newer_version:
    kind: http
    base_url: https://billing.contoso.com/api/
    auth: some_future_sign_in
    password: keychain:d365tool/future
"""


def test_an_unreadable_entry_is_skipped_not_fatal(tmp_path):
    path = tmp_path / "connections.yaml"
    path.write_text(FILE, encoding="utf-8")
    assert list(load_data_connections(path)) == ["contoso_api"]
    skipped = skipped_data_connections(path)
    assert (
        list(skipped) == ["from_newer_version"] and "auth must be" in skipped["from_newer_version"]
    )


def test_saving_keeps_the_unreadable_entry(tmp_path):
    path = tmp_path / "connections.yaml"
    path.write_text(FILE, encoding="utf-8")
    conns = load_data_connections(path)
    conns["fabrikam_api"] = DataConnection(
        kind=DataConnectionKind.HTTP, base_url="https://api.fabrikam.com/"
    )
    save_data_connections(conns, path)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["connections"]
    assert set(saved) == {"contoso_api", "fabrikam_api", "from_newer_version"}
    assert saved["from_newer_version"]["auth"] == "some_future_sign_in"
