"""SharePoint Online document libraries through Microsoft Graph, signed in with the
profile's Microsoft Entra credential (scope https://graph.microsoft.com/.default).

`sharepoint://contoso.sharepoint.com/sites/Finance/Documents/in/a.csv` names the host, the
site (`/sites/<name>` or `/teams/<name>`; the root site otherwise), the library and the
path. With a data connection (`site`, `library`) the path is relative to the library, and
`sharepoint://Finance/Documents/in/a.csv` takes the host from the connection.
"""

from __future__ import annotations

import posixpath
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx

from d365tool.connectors.storage import FileSystem, Location, StorageContext, StorageError

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
DEFAULT_LIBRARY = "Documents"


def split_site(site: str) -> tuple[str, str]:
    """`contoso.sharepoint.com/sites/Finance` -> (host, '/sites/Finance')."""
    site = site.removeprefix("https://").strip("/")
    host, _, rest = site.partition("/")
    return host, ("/" + rest if rest else "")


def split_url(host: str, path: str, default_host: str | None) -> tuple[str, str, str, str]:
    """(host, site path, library, path in the library) from a sharepoint:// URL."""
    parts = [p for p in path.split("/") if p]
    site = ""
    if "." not in host:
        # sharepoint://Finance/Documents/... : the site name, host from the connection
        if not default_host:
            raise StorageError("sharepoint: name the host (contoso.sharepoint.com) or a connection")
        site, host = f"/sites/{host}", default_host
    elif len(parts) >= 2 and parts[0].lower() in ("sites", "teams"):
        site = f"/{parts[0]}/{parts[1]}"
        parts = parts[2:]
    if not parts:
        raise StorageError("sharepoint: the URL needs a library, e.g. .../Documents/path")
    return host, site, parts[0], "/".join(parts[1:])


class SharePointFileSystem(FileSystem):
    scheme = "sharepoint"
    label = "SharePoint"

    def __init__(self, loc: Location, ctx: StorageContext):
        dc = loc.connection
        self.host = loc.host or ""
        self.site_path = ""
        self.library = DEFAULT_LIBRARY
        self.inner_path = loc.path
        if loc.connection is not None and dc is not None and dc.site and not loc.host:
            self.host, self.site_path = split_site(dc.site)
            self.library = dc.library or DEFAULT_LIBRARY
        elif loc.host is not None:
            default_host = split_site(dc.site)[0] if dc and dc.site else None
            self.host, self.site_path, self.library, self.inner_path = split_url(
                loc.host, loc.path, default_host
            )
        self.cred = ctx.credential(dc.profile if dc else None)
        self.http = httpx.Client(
            timeout=float(dc.timeout if dc else 60) * 2,
            transport=ctx.http_transport,
            follow_redirects=True,
        )
        self._token: tuple[str, float] | None = None
        self._drive: str | None = None

    def url(self, path: str) -> str:
        return f"sharepoint://{self.host}{self.site_path}/{self.library}/{path.lstrip('/')}"

    def _auth(self) -> dict[str, str]:
        if self._token is None or self._token[1] - 60 < time.time():
            tok = self.cred.get_token(GRAPH_SCOPE)
            self._token = (str(tok.token), float(getattr(tok, "expires_on", 0) or 0) or 1e12)
        return {"Authorization": f"Bearer {self._token[0]}"}

    def _req(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            headers = {**self._auth(), **kw.pop("headers", {})}
            resp = self.http.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as e:
            raise StorageError(f"sharepoint {method} {url}: {e}") from None
        return resp

    def _check(self, resp: httpx.Response, what: str) -> httpx.Response:
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("error", {}).get("message", "")
            except ValueError:
                msg = resp.text[:200]
            raise StorageError(f"{what}: HTTP {resp.status_code} {msg}".rstrip())
        return resp

    def drive(self) -> str:
        if self._drive is None:
            site = f"{GRAPH}/sites/{self.host}"
            if self.site_path:
                site += f":{self.site_path}:"
            sid = self._check(self._req("GET", site), f"site {self.host}{self.site_path}")
            site_id = sid.json()["id"]
            r = self._check(self._req("GET", f"{GRAPH}/sites/{site_id}/drives"), "drives")
            want = self.library.lower()
            for d in r.json().get("value", []):
                web = unquote(str(d.get("webUrl", "")).rstrip("/").rsplit("/", 1)[-1]).lower()
                if str(d.get("name", "")).lower() == want or web == want:
                    self._drive = str(d["id"])
                    break
            else:
                raise StorageError(f"sharepoint: no library '{self.library}' on {self.url('')}")
        return self._drive

    def _item(self, path: str) -> str:
        p = path.strip("/")
        base = f"{GRAPH}/drives/{self.drive()}/root"
        return f"{base}:/{quote(p)}:" if p else base

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        url: str | None = f"{self._item(folder)}/children"
        out: list[str] = []
        prefix = folder.strip("/")
        seen: set[str] = set()
        while url:
            resp = self._req("GET", url)
            if resp.status_code == 404:
                return []
            doc = self._check(resp, self.url(folder)).json()
            for it in doc.get("value", []):
                p = f"{prefix}/{it['name']}" if prefix else it["name"]
                if "folder" in it:
                    if recursive:
                        out += self.list(p, True)
                else:
                    out.append(p)
            nxt = doc.get("@odata.nextLink")
            url = nxt if nxt and nxt not in seen else None
            seen.add(str(nxt))
        return out

    def exists(self, path: str) -> bool:
        resp = self._req("GET", self._item(path))
        if resp.status_code == 404:
            return False
        self._check(resp, self.url(path))
        return True

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        resp = self._check(self._req("GET", f"{self._item(path)}/content"), self.url(path))
        local.write_bytes(resp.content)

    def upload(self, local: Path, path: str) -> None:
        # Simple upload; Graph accepts up to 250 MB this way.
        data = local.read_bytes()
        self._check(self._req("PUT", f"{self._item(path)}/content", content=data), self.url(path))

    def delete(self, path: str) -> None:
        self._check(self._req("DELETE", self._item(path)), self.url(path))

    def move(self, src: str, dst: str) -> None:
        folder, name = posixpath.split(dst.strip("/"))
        parent = f"/drives/{self.drive()}/root" + (f":/{folder}" if folder else "")
        body = {"name": name, "parentReference": {"path": parent}}
        resp = self._req("PATCH", self._item(src), json=body)
        self._check(resp, f"{self.url(src)} -> {dst}")

    def close(self) -> None:
        self.http.close()
