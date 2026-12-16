from __future__ import annotations

import smtplib
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field

from d365tool.config import ConfigError, resolve_secret


class EmailSettings(BaseModel):
    smtp_host: str
    smtp_port: int = 587
    starttls: bool = True
    username: str | None = None
    password_ref: str | None = None  # keychain:<service>/<name>
    sender: str = Field(alias="from")
    to: list[str]

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class NotifyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: list[Literal["success", "failure"]] = ["failure"]
    webhook: str | None = None
    email: EmailSettings | None = None


def load_notify_config(path: Path) -> NotifyConfig:
    """Read a YAML/JSON file that is either a notify mapping or has a `notify:` key."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if isinstance(raw, dict) and "notify" in raw:
        raw = raw["notify"]
    if not raw:
        raise ConfigError(f"{path}: no notify settings")
    if isinstance(raw, dict) and True in raw:  # YAML 1.1 reads a bare `on:` as true
        raw = {("on" if k is True else k): v for k, v in raw.items()}
    try:
        return NotifyConfig.model_validate(raw)
    except ValueError as e:
        raise ConfigError(f"{path}: {e}") from e


def should_notify(cfg: NotifyConfig, ok: bool) -> bool:
    return ("success" if ok else "failure") in cfg.on


def _post_webhook(url: str, text: str) -> None:
    # `text` is understood by Slack and Teams incoming webhooks.
    httpx.post(url, json={"text": text}, timeout=15.0).raise_for_status()


def _send_email(cfg: EmailSettings, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(cfg.to)
    msg.set_content(body)
    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as smtp:
        if cfg.starttls:
            smtp.starttls()
        if cfg.username:
            password = resolve_secret(cfg.password_ref) if cfg.password_ref else ""
            smtp.login(cfg.username, password)
        smtp.send_message(msg)


def notify_run(
    cfg: NotifyConfig,
    *,
    title: str,
    ok: bool,
    summary: str,
    webhook: Callable[[str, str], None] | None = None,
    email: Callable[[EmailSettings, str, str], None] | None = None,
) -> list[str]:
    """Send the summary through each configured channel; returns delivery problems."""
    if not should_notify(cfg, ok):
        return []
    subject = f"[{'OK' if ok else 'FAILED'}] {title}"
    problems: list[str] = []
    channels: list[tuple[str, Callable[[], Any]]] = []
    if cfg.webhook:
        channels.append(
            (
                "webhook",
                lambda: (webhook or _post_webhook)(cfg.webhook or "", f"{subject}\n{summary}"),
            )
        )
    if cfg.email:
        channels.append(("email", lambda: (email or _send_email)(cfg.email, subject, summary)))  # type: ignore[arg-type]
    for label, send in channels:
        try:
            send()
        except Exception as e:
            problems.append(f"{label}: {e}")
    return problems
