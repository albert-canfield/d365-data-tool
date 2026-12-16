"""Run notifications: webhook (Teams/Slack incoming webhooks) and SMTP email."""

from d365tool.notify.core import (
    EmailSettings,
    NotifyConfig,
    load_notify_config,
    notify_run,
    should_notify,
)

__all__ = ["EmailSettings", "NotifyConfig", "load_notify_config", "notify_run", "should_notify"]
