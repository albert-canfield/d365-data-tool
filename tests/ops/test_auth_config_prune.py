from __future__ import annotations

import asyncio
import time

import pytest
from typer.testing import CliRunner

from d365tool import auth
from d365tool.cli import app
from d365tool.config import AuthMode, ConfigError, Profile, load_profiles, save_profiles
from d365tool.notify import NotifyConfig, notify_run
from d365tool.store import open_store

runner = CliRunner()
URL = "https://contoso.crm.dynamics.com"


def test_env_profiles(monkeypatch):
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_URL", URL)
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_AUTH", "service-principal")
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_CLIENT_ID", "cid")
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_TENANT", "tid")
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_CLIENT_SECRET", "s3cret")
    p = load_profiles()["prod"]
    assert p.auth is AuthMode.SERVICE_PRINCIPAL and p.from_env
    assert p.client_secret.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(p) and "client_secret" not in p.model_dump()


def test_env_secret_never_written(monkeypatch, home):
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_URL", URL)
    monkeypatch.setenv("D365TOOL_PROFILE_PROD_CLIENT_SECRET", "s3cret")
    profiles = load_profiles()
    profiles["dev"] = Profile(url=URL)
    save_profiles(profiles)
    text = (home / "profiles.yaml").read_text()
    assert "s3cret" not in text and "prod" not in text and "dev" in text


def test_secret_from_env_used_for_credential(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        "azure.identity.ClientSecretCredential", lambda **kw: seen.update(kw) or object()
    )
    p = Profile(
        url=URL, auth=AuthMode.SERVICE_PRINCIPAL, tenant="t", client_id="c", client_secret="abc"
    )
    auth.build_credential(p)
    assert seen["client_secret"] == "abc"


def test_certificate_credential(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(
        "azure.identity.CertificateCredential", lambda **kw: seen.update(kw) or object()
    )
    monkeypatch.setattr(auth, "resolve_secret", lambda ref: "pfxpw")
    p = Profile(
        url=URL,
        auth=AuthMode.CERTIFICATE,
        tenant="t",
        client_id="c",
        cert_path="~/x.pfx",
        cert_password_ref="keychain:d365tool/cert",
    )
    auth.build_credential(p)
    assert seen["password"] == "pfxpw" and seen["certificate_path"].endswith("x.pfx")
    with pytest.raises(ConfigError):
        auth.build_credential(Profile(url=URL, auth=AuthMode.CERTIFICATE, tenant="t"))


def test_workload_identity(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        "azure.identity.WorkloadIdentityCredential", lambda **kw: seen.update(kw) or object()
    )
    auth.build_credential(
        Profile(
            url=URL,
            auth=AuthMode.WORKLOAD_IDENTITY,
            tenant="t",
            client_id="c",
            federated_token_file="/var/run/token",
        )
    )
    assert seen["token_file_path"] == "/var/run/token"
    monkeypatch.setenv("OIDC_TOKEN", "jwt")
    captured = {}
    monkeypatch.setattr(
        "azure.identity.ClientAssertionCredential", lambda **kw: captured.update(kw) or object()
    )
    auth.build_credential(
        Profile(
            url=URL,
            auth=AuthMode.WORKLOAD_IDENTITY,
            tenant="t",
            client_id="c",
            federated_token_env="OIDC_TOKEN",
        )
    )
    assert captured["func"]() == "jwt"


def test_managed_identity_client_id(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        "azure.identity.ManagedIdentityCredential", lambda **kw: seen.update(kw) or object()
    )
    auth.build_credential(Profile(url=URL, auth=AuthMode.MANAGED_IDENTITY, client_id="uami"))
    assert seen == {"client_id": "uami"}


class Tok:
    def __init__(self, v):
        self.v, self.invalidated = v, 0

    async def get_token(self):
        return self.v

    def invalidate(self):
        self.invalidated += 1

    async def close(self):
        pass


def test_pool_round_robin_and_invalidate():
    a, b, c = Tok("a"), Tok("b"), Tok("c")
    pool = auth.TokenPool([a, b, c])
    got = [asyncio.run(pool.get_token()) for _ in range(5)]
    assert got == ["a", "b", "c", "a", "b"]
    pool.invalidate()
    assert (a.invalidated, b.invalidated) == (0, 1)


def test_build_token_provider_multiplex():
    profiles = {
        "main": Profile(url=URL, multiplex=["app2", "app3"]),
        "app2": Profile(url="https://other.crm.dynamics.com", client_id="2"),
        "app3": Profile(url=URL, client_id="3"),
    }
    pool = auth.build_token_provider(profiles["main"], profiles)
    assert isinstance(pool, auth.TokenPool) and len(pool) == 3
    assert pool._providers[1]._scope == f"{URL}/.default"
    assert isinstance(auth.build_token_provider(Profile(url=URL)), auth.TokenProvider)
    with pytest.raises(ConfigError):
        auth.build_token_provider(Profile(url=URL, multiplex=["missing"]), profiles)


def test_notify_run_channels():
    sent = []
    cfg = NotifyConfig(on=["failure"], webhook="https://hooks.contoso.test/x")
    assert (
        notify_run(cfg, title="t", ok=True, summary="s", webhook=lambda u, t: sent.append(t)) == []
    )
    assert sent == []
    notify_run(cfg, title="t", ok=False, summary="details", webhook=lambda u, t: sent.append(t))
    assert "FAILED" in sent[0] and "details" in sent[0]

    def bad(u, t):
        raise RuntimeError("down")

    assert "webhook: down" in notify_run(cfg, title="t", ok=False, summary="s", webhook=bad)[0]


def test_notify_email():
    cfg = NotifyConfig.model_validate(
        {
            "on": ["success", "failure"],
            "email": {
                "smtp_host": "smtp.contoso.test",
                "from": "a@contoso.test",
                "to": ["b@contoso.test"],
            },
        }
    )
    got = []
    notify_run(
        cfg, title="t", ok=True, summary="s", email=lambda e, subj, body: got.append((e.to, subj))
    )
    assert got == [(["b@contoso.test"], "[OK] t")]


def test_prune(tmp_path):
    r = runner.invoke(app, ["profile", "add", "dev", "--url", URL, "--retention-days", "30"])
    assert r.exit_code == 0, r.output
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    import json

    with open_store("dev") as s:
        ids = []
        for d, age in ((old_dir, 100), (new_dir, 5)):
            rid = s.start_run("job", "x")
            s.finish_run(rid, "ok", detail=json.dumps({"log_dir": str(d)}))
            with s.tx() as c:
                c.execute(
                    "UPDATE runs SET started_at=? WHERE id=?", (time.time() - age * 86400, rid)
                )
            ids.append(rid)
    r = runner.invoke(app, ["runs", "prune", "--profile", "dev", "--dry-run"])
    assert "Would delete 1 run(s) older than 30 days and 1 log folder(s)" in r.output
    assert old_dir.exists()
    r = runner.invoke(app, ["runs", "prune", "--profile", "dev"])
    assert r.exit_code == 0 and not old_dir.exists() and new_dir.exists()
    with open_store("dev") as s:
        assert s.get_run(ids[0]) is None and s.get_run(ids[1]) is not None
    r = runner.invoke(app, ["runs", "--profile", "dev"])
    assert r.exit_code == 0 and "Runs (dev)" in r.output
    r = runner.invoke(app, ["runs", str(ids[1]), "--profile", "dev"])
    assert r.exit_code == 0 and f"Run {ids[1]}" in r.output
