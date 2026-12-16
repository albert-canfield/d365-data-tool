from __future__ import annotations

from azure.core.exceptions import ClientAuthenticationError

from d365tool.ui.app import describe_error


def test_inner_error_is_shown():
    try:
        try:
            raise RuntimeError("AADSTS700082: The refresh token has expired due to inactivity")
        except RuntimeError as inner:
            raise ClientAuthenticationError("Authentication failed: ") from inner
    except ClientAuthenticationError as e:
        msg = describe_error(e)
    assert "AADSTS700082" in msg
    assert "Sign in again" in msg


def test_plain_azure_error_keeps_its_message():
    msg = describe_error(ClientAuthenticationError("token request was refused"))
    assert "token request was refused" in msg
