"""Connections page: profiles (Dataverse, F&O, Business Central) and named data connections."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from d365tool import auth, runas
from d365tool.config import (
    KIND_LABELS,
    ConfigError,
    Profile,
    ProfileKind,
    delete_secret,
    load_data_connections,
    load_profiles,
    save_data_connections,
    save_profiles,
    secret_ref_for,
    skipped_data_connections,
)
from d365tool.ui import dataconn as dcf
from d365tool.ui import onboarding_profiles as op
from d365tool.ui.limits import remote
from d365tool.ui.shell import set_env_type, stored_env_type

if TYPE_CHECKING:
    from d365tool.ui.app import UI


def _local_next(url: str | None) -> str | None:
    """`url` if it is a page on this app's Environments section, else None."""
    page = r"(?!\.+/)[A-Za-z0-9._-]{1,64}/edit"
    if url and re.fullmatch(rf"/connections(/{page})?|/data-connections/{page}", url):
        return url
    return None


def _redirect_or_refresh(request: Request, url: str) -> Response:
    if request.headers.get("hx-request"):
        # Going to the page already shown (perhaps with another #fragment) wouldn't reload it.
        cur, to = urlsplit(request.headers.get("hx-current-url") or ""), urlsplit(url)
        if cur.path == to.path and cur.query == to.query:
            return Response("", headers={"HX-Refresh": "true"})
        return Response("", headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


class Connections:
    def __init__(self, ui: UI) -> None:
        self.ui = ui
        self.odata_factory: Callable[[Profile], Any] | None = None
        self.http_transport: Any = None

    def routes(self) -> list[Route]:
        return [
            Route("/connections", self.page),
            Route("/connections/new", self.new),
            Route("/connections/add", self.add, methods=["POST"]),
            Route("/connections/{name}/edit", self.edit, methods=["GET", "POST"]),
            Route("/connections/{name}/test", self.test, methods=["POST"]),
            Route("/connections/{name}/duplicate", self.duplicate, methods=["POST"]),
            Route("/connections/{name}/confirm-delete", self.confirm_delete),
            Route("/connections/{name}/delete", self.delete, methods=["POST"]),
            Route("/connections/{name}/writes/confirm", self.writes_confirm),
            Route("/connections/{name}/writes", self.writes, methods=["POST"]),
            Route("/connections/{name}/runas/access", self.runas_access),
            Route("/connections/{name}/runas/users", self.runas_users),
            Route("/connections/{name}/runas", self.runas_set, methods=["POST"]),
            Route("/connections/{name}/runas/clear", self.runas_set, methods=["POST"]),
            Route("/data-connections/new", self.dc_new),
            Route("/data-connections/save", self.dc_save, methods=["POST"]),
            Route("/data-connections/{name}/edit", self.dc_edit),
            Route("/data-connections/{name}/test", self.dc_test, methods=["POST"]),
            Route("/data-connections/{name}/duplicate", self.dc_duplicate, methods=["POST"]),
            Route("/data-connections/{name}/confirm-delete", self.dc_confirm_delete),
            Route("/data-connections/{name}/delete", self.dc_delete, methods=["POST"]),
            Route("/data-connections/{name}/writes/confirm", self.dc_writes_confirm),
            Route("/data-connections/{name}/writes", self.dc_writes, methods=["POST"]),
        ]

    # profiles

    def _profile(self, request: Request) -> tuple[str, Profile, dict[str, Profile]]:
        name = request.path_params["name"]
        profiles = load_profiles()
        if name not in profiles:
            raise HTTPException(404, f"No connection named '{name}'")
        return name, profiles[name], profiles

    async def page(self, request: Request) -> Response:
        error = None
        try:
            profiles = load_profiles()
        except ConfigError as e:
            profiles, error = {}, str(e)
        groups: list[tuple[str, list[dict[str, Any]]]] = []
        for kind in ProfileKind:
            rows = [
                {
                    "name": n,
                    "p": p,
                    "last": None if p.from_env else op.last_test(n),
                    "log": [] if p.from_env else op.writes_log(n)[-1:],
                }
                for n, p in profiles.items()
                if p.kind == kind
            ]
            if rows:
                groups.append((KIND_LABELS[kind], rows))
        try:
            dcs = load_data_connections()
            skipped = skipped_data_connections()
        except ConfigError as e:
            dcs, skipped, error = {}, {}, str(e)
        if skipped and not error:
            names = ", ".join(sorted(skipped))
            error = (
                f"Not shown: {names}. This version can't read "
                f"{'it' if len(skipped) == 1 else 'them'} ({next(iter(skipped.values()))}); "
                "update the app. They stay in the file as they are."
            )
        from d365tool.connectors.secrets import redact

        return self.ui.render(
            request,
            "connections.html",
            groups=groups,
            default=self.ui.default_name(),
            auth_labels=op.AUTH_LABELS,
            data_connections=dcs,
            dc_rows=[
                {"name": n, "c": c, "summary": dcf.summary(c), "kind": dcf.KINDS.get(c.kind.value)}
                for n, c in dcs.items()
            ],
            dc_tests=dcf.last_tests(),
            kind_groups=dcf.KIND_GROUPS,
            dc_auth=dcf.AUTH_LABELS,
            redact=redact,
            error=error or request.query_params.get("error"),
        )

    def _form_page(
        self,
        request: Request,
        *,
        name: str | None,
        form: dict[str, Any],
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        profiles = load_profiles()
        return self.ui.render(
            request,
            "connection_form.html",
            status=status,
            editing=name,
            form=form,
            error=error,
            kinds=[(k.value, KIND_LABELS[k]) for k in ProfileKind],
            auth_labels=op.AUTH_LABELS,
            others=[n for n in profiles if n != name],
            accounts=auth.list_accounts(),
            default_client_id=auth.DEFAULT_PUBLIC_CLIENT_ID,
            ra_log=runas.change_log(name)[-1:] if name else [],
        )

    async def new(self, request: Request) -> Response:
        kind = request.query_params.get("kind", "dataverse")
        if kind not in {k.value for k in ProfileKind}:
            kind = "dataverse"
        accounts = auth.list_accounts()
        form = {
            "kind": kind,
            "auth": "browser",
            "retention_days": 90,
            "account": accounts[0]["username"] if accounts else "",
            "multiplex": [],
        }
        return self._form_page(request, name=None, form=form)

    def _form_echo(self, form: Any) -> dict[str, Any]:
        out = {k: v for k, v in form.items() if k not in ("csrf", "client_secret", "cert_password")}
        out["multiplex"] = list(form.getlist("multiplex")) if hasattr(form, "getlist") else []
        return out

    async def add(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        form = await request.form()
        from d365tool.ui.app import NAME_RE

        name = str(form.get("name", "")).strip()
        try:
            if not NAME_RE.match(name):
                raise ValueError("Name must be 1-64 letters, digits, '.', '_' or '-'.")
            profiles = load_profiles()
            if name in profiles:
                raise ValueError(f"Profile '{name}' already exists.")
            prof, secrets_ = op.profile_from_form(
                form, name=name, existing=None, others=list(profiles)
            )
            op.save_secrets(secrets_)
            profiles[name] = prof
            save_profiles(profiles)
            set_env_type(name, str(form.get("env_type") or ""))
        except (ValueError, ConfigError) as e:
            return self._form_page(
                request, name=None, form=self._form_echo(form), error=_msg(e), status=400
            )
        return RedirectResponse("/connections", status_code=303)

    async def edit(self, request: Request) -> Response:
        name, prof, profiles = self._profile(request)
        if prof.from_env:
            raise HTTPException(400, "This connection comes from environment variables")
        if request.method == "GET":
            values = {**op.profile_form_values(prof), "env_type": stored_env_type(name) or ""}
            return self._form_page(request, name=name, form=values)
        await self.ui.check_csrf(request)
        form = await request.form()
        try:
            new, secrets_ = op.profile_from_form(
                form, name=name, existing=prof, others=list(profiles)
            )
            op.save_secrets(secrets_)
            profiles[name] = new
            save_profiles(profiles)
            set_env_type(name, str(form.get("env_type") or ""))
        except (ValueError, ConfigError) as e:
            echo = self._form_echo(form)
            echo["secret_stored"] = bool(prof.secret_ref)
            echo["cert_password_stored"] = bool(prof.cert_password_ref)
            return self._form_page(request, name=name, form=echo, error=_msg(e), status=400)
        return RedirectResponse("/connections", status_code=303)

    async def test(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        from d365tool.ui.app import describe_error, whoami_info

        try:
            name, prof = self.ui.resolve(request.path_params["name"])
        except Exception as e:
            return self.ui.error(request, describe_error(e))
        try:
            if prof.kind == ProfileKind.DATAVERSE:
                info = await whoami_info(self.ui.client_factory, prof)
                msg = f"Connected as {info.get('fullname') or info.get('user_id') or '?'}"
            else:
                info = None
                msg = await remote(self._odata_probe(prof))
        except Exception as e:
            err = describe_error(e)
            if not prof.from_env:
                op.record_test(name, False, err)
            return self.ui.error(request, err)
        if not prof.from_env:
            op.record_test(name, True, msg)
        if info is None:
            return self.ui.render(request, "_test_msg.html", ok=True, message=msg)
        return self.ui.render(request, "_test_result.html", info=info, name=name)

    async def _odata_probe(self, prof: Profile) -> str:
        from d365tool.connectors.odata import open_client

        factory = self.odata_factory or open_client
        async with factory(prof) as client:
            if prof.kind == ProfileKind.BC:
                data = await client.get("companies", {"$select": "name"})
                names = [str(c.get("name")) for c in data.get("value", [])]
                return f"Connected; companies: {', '.join(names) or 'none'}"
            await client.get("DataAreas", {"$top": "1", "$select": "DataAreaId"})
            return "Connected to Finance & Operations"

    async def duplicate(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        name, prof, profiles = self._profile(request)
        new = op.unique_name(f"{name}-copy", set(profiles))
        profiles[new] = prof.model_copy(update={"allow_writes": False, "from_env": False})
        save_profiles(profiles)
        return _redirect_or_refresh(request, f"/connections/{new}/edit")

    async def confirm_delete(self, request: Request) -> Response:
        name, _, _ = self._profile(request)
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Delete the connection '{name}'? Its run history stays on disk.",
            action=f"/connections/{name}/delete",
            label="Delete",
        )

    async def delete(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        name, prof, profiles = self._profile(request)
        if prof.from_env:
            return self.ui.error(request, "This connection comes from environment variables.")
        try:
            op.check_deletable(name, profiles)
        except ConfigError as e:
            return self.ui.error(request, str(e))
        del profiles[name]
        save_profiles(profiles)
        set_env_type(name, None)
        for ref in (prof.secret_ref, prof.cert_password_ref):
            if ref and ref.startswith(secret_ref_for(f"profile-{name}")):
                in_use = any(ref in (p.secret_ref, p.cert_password_ref) for p in profiles.values())
                if not in_use:
                    try:
                        delete_secret(ref)
                    except Exception:
                        pass
        return _redirect_or_refresh(request, "/connections")

    async def writes_confirm(self, request: Request) -> Response:
        name, _, _ = self._profile(request)
        return self.ui.render(
            request,
            "_writes_confirm.html",
            name=name,
            error=None,
            next=_local_next(request.query_params.get("next")),
        )

    async def writes(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        name, prof, profiles = self._profile(request)
        if prof.from_env:
            return self.ui.error(request, "This connection comes from environment variables.")
        turn_on = str(form.get("state", "")) == "on"
        if turn_on:
            if str(form.get("confirm_name", "")).strip() != name:
                return self.ui.render(
                    request,
                    "_writes_confirm.html",
                    name=name,
                    error="The name you typed doesn't match. Writes stay off.",
                    next=_local_next(str(form.get("next") or "")),
                )
        if prof.allow_writes != turn_on:
            profiles[name] = prof.model_copy(update={"allow_writes": turn_on})
            save_profiles(profiles)
            op.record_writes(name, turn_on, prof.account)
        return _redirect_or_refresh(
            request, _local_next(str(form.get("next") or "")) or "/connections"
        )

    # Run as (connection-level impersonation)

    def _runas_profile(self, request: Request) -> tuple[str, Profile, dict[str, Profile]]:
        name, prof, profiles = self._profile(request)
        if prof.kind != ProfileKind.DATAVERSE:
            raise HTTPException(400, "Run as applies to Dataverse environments only")
        return name, prof, profiles

    def _runas_section(
        self,
        request: Request,
        name: str,
        prof: Profile,
        *,
        me: runas.SignedIn | None = None,
        error: str | None = None,
        notice: str | None = None,
    ) -> Response:
        return self.ui.render(
            request,
            "_runas.html",
            n=name,
            p=prof,
            ra_me=me,
            ra_error=error,
            ra_notice=notice,
            ra_log=runas.change_log(name)[-1:],
        )

    async def _signed_in(self, prof: Profile) -> runas.SignedIn:
        async with self.ui.client_factory(runas.plain_profile(prof)) as client:
            return await runas.signed_in(client)

    async def runas_access(self, request: Request) -> Response:
        """Whether the signed-in user may change Run as (System Administrator)."""
        name, prof, _ = self._runas_profile(request)
        try:
            me = await remote(self._signed_in(prof))
        except Exception as e:
            return self.ui.render(
                request, "_runas_controls.html", n=name, p=prof, ra_me=None, check_error=_msg(e)
            )
        return self.ui.render(
            request, "_runas_controls.html", n=name, p=prof, ra_me=me, check_error=None
        )

    async def runas_users(self, request: Request) -> Response:
        name, prof, _ = self._runas_profile(request)
        q = request.query_params.get("q", "").strip()[:100]

        async def search() -> list[dict[str, Any]]:
            async with self.ui.client_factory(runas.plain_profile(prof)) as client:
                return await runas.search_users(client, q)

        try:
            users = await remote(search())
        except Exception as e:
            return self.ui.error(request, f"Couldn't list the users: {_msg(e)}")
        return self.ui.render(
            request,
            "_runas_users.html",
            n=name,
            users=users,
            q=q,
            top=runas.SEARCH_TOP,
            current=prof.impersonate,
        )

    async def _admin_change(self, prof: Profile, user: str | None) -> tuple[runas.SignedIn, Any]:
        async with self.ui.client_factory(runas.plain_profile(prof)) as client:
            me = await runas.require_admin(client)
            if user is None:
                return me, None
            if not user:
                raise runas.RunAsError("Pick a user first.")
            return me, await runas.find_user(client, user)

    async def runas_set(self, request: Request) -> Response:
        """Set or clear Run as; the System Administrator check is made again here."""
        form = await self.ui.check_csrf(request)
        name, prof, profiles = self._runas_profile(request)
        if prof.from_env:
            return self._runas_section(
                request,
                name,
                prof,
                error="This connection comes from environment variables; set "
                "D365TOOL_PROFILE_<NAME>_IMPERSONATE there.",
            )
        clear = request.url.path.endswith("/clear")
        try:
            me, user = await remote(
                self._admin_change(prof, None if clear else str(form.get("user") or "").strip())
            )
        except Exception as e:
            return self._runas_section(request, name, prof, error=_msg(e))
        profiles[name] = prof.model_copy(update={"impersonate": user})
        save_profiles(profiles)
        runas.record_change(name, user, me)
        notice = (
            f"Requests now act on behalf of {user.label}."
            if user
            else "Requests run as the signed-in user again."
        )
        return self._runas_section(request, name, profiles[name], me=me, notice=notice)

    # data connections

    def _dc_page(
        self,
        request: Request,
        *,
        name: str | None,
        form: dict[str, Any],
        error: str | None = None,
        status: int = 200,
    ) -> Response:
        kind = str(form.get("kind") or "sqlserver")
        if kind not in dcf.KINDS:
            kind = "sqlserver"
        form = {**form, "kind": kind}
        try:
            dc_conn = load_data_connections().get(name) if name else None
        except ConfigError:
            dc_conn = None
        return self.ui.render(
            request,
            "data_connection_form.html",
            status=status,
            editing=name,
            dc_conn=dc_conn,
            form=form,
            error=error,
            kinds=dcf.KINDS,
            sections=dcf.sections(kind),
            auth_name=dcf.auth_field(kind),
            example=_example(kind, name or "name"),
        )

    async def dc_new(self, request: Request) -> Response:
        kind = request.query_params.get("kind", "")
        if kind not in dcf.KINDS:
            return self.ui.render(
                request, "data_connection_kinds.html", kind_groups=dcf.KIND_GROUPS
            )
        from d365tool.config import DATA_CONNECTION_AUTH

        return self._dc_page(
            request,
            name=None,
            form={"kind": kind, dcf.auth_field(kind): DATA_CONNECTION_AUTH[kind][0]},
        )

    async def dc_edit(self, request: Request) -> Response:
        name = request.path_params["name"]
        conns = load_data_connections()
        if name not in conns:
            raise HTTPException(404, f"No data connection named '{name}'")
        return self._dc_page(request, name=name, form=dcf.form_values(conns[name]))

    async def dc_save(self, request: Request) -> Response:
        form = await self.ui.check_csrf(request)
        from d365tool.ui.app import NAME_RE

        name = str(form.get("name", "")).strip()
        editing = str(form.get("editing") or "").strip() or None
        conns: dict[str, Any] = {}
        try:
            conns = load_data_connections()
            if not NAME_RE.match(name):
                raise ValueError("Name must be 1-64 letters, digits, '.', '_' or '-'.")
            if editing is None and name in conns:
                raise ValueError(f"A data connection named '{name}' already exists.")
            if editing is not None and editing != name:
                raise ValueError("Renaming isn't supported; create a new connection instead.")
            conn, secrets_ = dcf.from_form(form, name=name, existing=conns.get(name))
            op.save_secrets(secrets_)
            conns[name] = conn
            save_data_connections(conns)
        except (ValueError, ConfigError) as e:
            echo = {
                k: v
                for k, v in form.items()
                if k not in ("csrf", "secret", "passphrase", "refresh")
            }
            existing = conns.get(editing or "")
            if existing is not None:
                for attr, (field, _) in dcf.SECRETS.items():
                    echo[field + "_stored"] = bool(getattr(existing, attr, None))
            return self._dc_page(request, name=editing, form=echo, error=_msg(e), status=400)
        return RedirectResponse("/connections#data", status_code=303)

    async def dc_test(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        name = request.path_params["name"]
        from d365tool.connectors.datacon import test_data_connection

        try:
            if name not in load_data_connections():
                raise ConfigError(f"No data connection named '{name}'")
            msg = await remote(
                test_data_connection(name, transport=self.http_transport),
                "The connection",
                seconds=90,
            )
        except Exception as e:
            message = _msg(e)
            dcf.record_test(name, False, message)
            return self.ui.render(request, "_dc_test.html", ok=False, message=message, name=name)
        dcf.record_test(name, True, msg)
        return self.ui.render(request, "_dc_test.html", ok=True, message=msg, name=name)

    async def dc_duplicate(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        name = request.path_params["name"]
        conns = load_data_connections()
        if name not in conns:
            raise HTTPException(404, f"No data connection named '{name}'")
        new = op.unique_name(f"{name}-copy", list(conns))
        conns[new] = conns[name].model_copy(update={"allow_writes": False})
        save_data_connections(conns)
        return _redirect_or_refresh(request, f"/data-connections/{new}/edit")

    async def dc_writes_confirm(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in load_data_connections():
            raise HTTPException(404, f"No data connection named '{name}'")
        return self.ui.render(
            request,
            "_writes_confirm.html",
            name=name,
            wbase="/data-connections",
            error=None,
            next=_local_next(request.query_params.get("next")),
        )

    async def dc_writes(self, request: Request) -> Response:
        """The data connection's writes switch: on only after its name is typed."""
        form = await self.ui.check_csrf(request)
        name = request.path_params["name"]
        conns = load_data_connections()
        if name not in conns:
            raise HTTPException(404, f"No data connection named '{name}'")
        turn_on = str(form.get("state", "")) == "on"
        nxt = _local_next(str(form.get("next") or ""))
        if turn_on and str(form.get("confirm_name", "")).strip() != name:
            return self.ui.render(
                request,
                "_writes_confirm.html",
                name=name,
                wbase="/data-connections",
                error="The name you typed doesn't match. Writes stay off.",
                next=nxt,
            )
        if conns[name].allow_writes != turn_on:
            conns[name] = conns[name].model_copy(update={"allow_writes": turn_on})
            save_data_connections(conns)
        return _redirect_or_refresh(request, nxt or "/connections#data")

    async def dc_confirm_delete(self, request: Request) -> Response:
        name = request.path_params["name"]
        return self.ui.render(
            request,
            "_confirm.html",
            message=f"Delete the data connection '{name}'? Jobs that use it will stop working.",
            action=f"/data-connections/{name}/delete",
            label="Delete",
        )

    async def dc_delete(self, request: Request) -> Response:
        await self.ui.check_csrf(request)
        name = request.path_params["name"]
        conns = load_data_connections()
        conn = conns.pop(name, None)
        if conn is None:
            raise HTTPException(404, f"No data connection named '{name}'")
        save_data_connections(conns)
        dcf.forget_test(name)
        for attr, (_, suffix) in dcf.SECRETS.items():
            ref = getattr(conn, attr, None)
            if ref and ref == secret_ref_for(f"conn-{name}{suffix}"):
                in_use = any(ref == getattr(c, attr, None) for c in conns.values())
                if not in_use:
                    try:
                        delete_secret(ref)
                    except Exception:
                        pass
        return _redirect_or_refresh(request, "/connections#data")


def _msg(e: BaseException) -> str:
    from pydantic import ValidationError

    if isinstance(e, ValidationError):
        return "; ".join(
            str(err.get("msg", "")).removeprefix("Value error, ") for err in e.errors()
        )
    from d365tool.ui.app import describe_error

    return describe_error(e)


def _example(kind: str, name: str) -> str:
    if kind in ("sftp", "ftp", "azure_blob", "adls", "s3", "sharepoint"):
        lines = ["sources:", "  orders:", "    type: csv", f"    connection: {name}",
                 "    path: inbox/orders.csv", "post:", "- action: move",
                 f"  connection: {name}", "  from: inbox/orders.csv", "  to: archive/"]  # fmt: skip
    elif kind == "sqlserver":
        lines = ["sources:", "  customers:", "    type: sqlserver", f"    connection: {name}",
                 "    query: SELECT * FROM dbo.Customers"]  # fmt: skip
    elif kind in ("postgres", "mysql", "oracle"):
        lines = ["sources:", "  customers:", f"    type: {kind}", f"    connection: {name}",
                 "    query: SELECT * FROM customers"]  # fmt: skip
    elif kind == "smtp":
        lines = ["destinations:", "- type: email", f"  connection: {name}", "  from: failed",
                 "  to: ops@contoso.com"]  # fmt: skip
    else:
        lines = ["sources:", "  api:", "    type: http", f"    url: connection:{name}/orders"]
    return "\n".join(lines)
