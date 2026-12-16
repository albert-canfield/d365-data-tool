from __future__ import annotations

import base64
import json

from d365tool.desktop.bridge import PAGE_JS, Api, banner_js, safe_filename, zoom_js


def test_save_download_writes_chosen_path(tmp_path):
    asked = []

    def ask(name):
        asked.append(name)
        return str(tmp_path / name)

    api = Api(ask_save_path=ask)
    out = api.save_download("../../etc/query.csv", base64.b64encode(b"a,b\n1,2\n").decode())
    assert asked == ["query.csv"]
    assert (tmp_path / "query.csv").read_bytes() == b"a,b\n1,2\n"
    assert out == str(tmp_path / "query.csv")


def test_save_download_cancelled(tmp_path):
    api = Api(ask_save_path=lambda n: None)
    assert api.save_download("x.csv", base64.b64encode(b"x").decode()) is None
    assert not any(tmp_path.iterdir())


def test_open_external_only_web_links():
    opened = []
    api = Api(ask_save_path=lambda n: None, open_url=opened.append)
    assert api.open_external("https://github.com/x")
    assert not api.open_external("file:///etc/passwd")
    assert not api.open_external("javascript:alert(1)")
    assert opened == ["https://github.com/x"]


def test_dismiss_and_errors_forwarded():
    seen = []
    api = Api(ask_save_path=lambda n: None, on_dismiss_update=seen.append, on_error=seen.append)
    api.dismiss_update("1.2.3")
    api.report_error("boom")
    assert seen == ["1.2.3", "boom"]


def test_safe_filename():
    assert safe_filename("a<b>:c?.csv") == "a_b__c_.csv"
    assert safe_filename("..") == "download"
    assert safe_filename(r"C:\x\y.xlsx") == "y.xlsx"


def test_scripts():
    js = banner_js("1.2.0", 'https://x/"quoted"')
    assert json.dumps({"version": "1.2.0", "url": 'https://x/"quoted"'}) in js
    assert zoom_js(1.1) == "document.documentElement.style.zoom = 1.1;"
    assert "save_download" in PAGE_JS and "open_external" in PAGE_JS


def test_api_has_no_public_attributes():
    api = Api(ask_save_path=lambda n: None)
    public = [k for k in vars(api) if not k.startswith("_")]
    assert public == []
