"""Email through SMTP (stdlib smtplib): STARTTLS (default), implicit TLS or plain, with
a password from a secret reference. Messages are built here and sent in one session."""

from __future__ import annotations

import smtplib
import ssl
import string
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any

from d365tool.config import get_data_connection, resolve_secret


class EmailError(Exception):
    pass


@dataclass
class SmtpSettings:
    host: str
    port: int
    tls: str = "starttls"
    user: str | None = None
    password: str | None = None
    sender: str | None = None
    timeout: int = 30


def smtp_settings(connection: str) -> SmtpSettings:
    dc = get_data_connection(connection)
    if dc.kind.value != "smtp":
        raise EmailError(f"data connection '{connection}' is not an smtp connection")
    tls = (dc.tls or "starttls").lower()
    if tls not in ("starttls", "ssl", "none"):
        raise EmailError(f"{connection}: tls must be starttls, ssl or none")
    port = dc.port or (465 if tls == "ssl" else 587)
    return SmtpSettings(
        host=str(dc.host),
        port=port,
        tls=tls,
        user=dc.user if dc.auth == "password" else None,
        password=dc.password if dc.auth == "password" else None,
        sender=dc.from_address or dc.user,
        timeout=dc.timeout,
    )


def open_session(s: SmtpSettings) -> smtplib.SMTP:
    """Connected, EHLO'd, upgraded to TLS and logged in."""
    ctx = ssl.create_default_context()
    try:
        if s.tls == "ssl":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(s.host, s.port, timeout=s.timeout, context=ctx)
        else:
            smtp = smtplib.SMTP(s.host, s.port, timeout=s.timeout)
        smtp.ehlo()
        if s.tls == "starttls":
            smtp.starttls(context=ctx)
            smtp.ehlo()
        if s.user and s.password:
            smtp.login(s.user, resolve_secret(s.password))
    except (TimeoutError, smtplib.SMTPException, OSError) as e:
        raise EmailError(f"smtp {s.host}:{s.port}: {e}") from None
    return smtp


def test_connection(s: SmtpSettings) -> str:
    """EHLO (+ STARTTLS + login) without sending anything."""
    smtp = open_session(s)
    try:
        smtp.quit()
    except smtplib.SMTPException:
        pass
    how = {"starttls": "STARTTLS", "ssl": "TLS", "none": "no TLS"}[s.tls]
    return f"SMTP {s.host}:{s.port} ({how}" + (", logged in)" if s.user else ")")


class _Fields(dict[str, Any]):
    """Placeholder values; names match regardless of case."""

    def __missing__(self, key: str) -> Any:
        low = key.lower()
        for k, v in self.items():
            if k.lower() == low:
                return v
        raise KeyError(key)


def placeholders(template: str) -> list[str]:
    """Field names used by a {placeholder} template."""
    try:
        return [f for _, f, _, _ in string.Formatter().parse(template) if f]
    except ValueError as e:
        raise EmailError(f"template {template!r}: {e}") from None


def render(template: str, values: dict[str, Any]) -> str:
    fields = _Fields({k: ("" if v is None else v) for k, v in values.items()})
    try:
        return string.Formatter().vformat(template, (), fields)
    except KeyError as e:
        raise EmailError(f"no value for placeholder {e} in {template!r}") from None
    except (ValueError, IndexError) as e:
        raise EmailError(f"template {template!r}: {e}") from None


@dataclass
class Message:
    to: list[str]
    subject: str
    body: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    html: bool = False
    attachments: list[tuple[str, bytes, str]] = field(default_factory=list)

    def recipients(self) -> list[str]:
        return [*self.to, *self.cc, *self.bcc]

    def build(self, sender: str) -> EmailMessage:
        m = EmailMessage()
        m["From"] = sender
        m["To"] = ", ".join(self.to)
        if self.cc:
            m["Cc"] = ", ".join(self.cc)
        m["Subject"] = self.subject
        if self.html:
            m.set_content("This message is HTML; open it in a mail program that shows HTML.")
            m.add_alternative(self.body, subtype="html")
        else:
            m.set_content(self.body)
        for name, data, mime in self.attachments:
            main, _, sub = mime.partition("/")
            m.add_attachment(data, maintype=main, subtype=sub, filename=name)
        return m


def send(
    s: SmtpSettings, sender: str, messages: list[Message], *, stop_on_error: bool = True
) -> list[str | None]:
    """Send each message; returns None (sent) or the error, per message."""
    out: list[str | None] = [None] * len(messages)
    smtp = open_session(s)
    try:
        for i, msg in enumerate(messages):
            try:
                smtp.send_message(msg.build(sender), from_addr=sender, to_addrs=msg.recipients())
            except (smtplib.SMTPException, OSError) as e:
                out[i] = str(e) or type(e).__name__
                if stop_on_error:
                    for j in range(i + 1, len(messages)):
                        out[j] = "not sent (an earlier message failed)"
                    break
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            pass
    return out
