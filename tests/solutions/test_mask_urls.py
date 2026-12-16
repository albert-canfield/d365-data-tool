from __future__ import annotations

from d365tool.solutions.api import mask_signed_urls


def test_flow_trigger_signature_is_hidden():
    url = (
        "https://prod-01.example.invalid/workflows/abc/triggers/manual/paths/invoke"
        "?api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=AbC123secret"
    )
    out = mask_signed_urls(url)
    assert "AbC123secret" not in out
    assert "api-version=2016-06-01" in out
    assert "sig=***" in out


def test_json_value_and_plain_text():
    value = '{"flowUrl": "https://x.example.invalid/run?code=k3y&x=1"}'
    assert mask_signed_urls(value) == '{"flowUrl": "https://x.example.invalid/run?code=***&x=1"}'
    assert mask_signed_urls("plain text") == "plain text"
    assert mask_signed_urls(None) is None
