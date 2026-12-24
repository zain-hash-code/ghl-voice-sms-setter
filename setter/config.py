"""Settings from the environment. Everything has a safe default, so the demo runs with no accounts."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "data")))
    business: str = field(default_factory=lambda: _env("BUSINESS_NAME", "Northline Coaching"))
    timezone: str = field(default_factory=lambda: _env("BUSINESS_TIMEZONE", "America/New_York"))
    quiet_start: int = field(default_factory=lambda: int(_env("CALL_FROM_HOUR", "9")))
    quiet_end: int = field(default_factory=lambda: int(_env("CALL_UNTIL_HOUR", "20")))
    max_call_attempts: int = field(default_factory=lambda: int(_env("MAX_CALL_ATTEMPTS", "2")))

    # GoHighLevel. Without a token the app uses a local mock CRM.
    ghl_token: str = field(default_factory=lambda: _env("GHL_TOKEN"))
    ghl_location_id: str = field(default_factory=lambda: _env("GHL_LOCATION_ID"))
    ghl_calendar_id: str = field(default_factory=lambda: _env("GHL_CALENDAR_ID"))
    ghl_api_version: str = field(default_factory=lambda: _env("GHL_API_VERSION", "v4"))

    # Shared secret for callers that can't sign requests: n8n and GHL workflow webhooks.
    webhook_secret: str = field(default_factory=lambda: _env("WEBHOOK_SECRET"))
    dashboard_password: str = field(default_factory=lambda: _env("DASHBOARD_PASSWORD"))

    # Retell. Without a key, calls are simulated.
    retell_api_key: str = field(default_factory=lambda: _env("RETELL_API_KEY"))
    retell_agent_id: str = field(default_factory=lambda: _env("RETELL_AGENT_ID"))
    retell_from_number: str = field(default_factory=lambda: _env("RETELL_FROM_NUMBER"))
    retell_usd_per_minute: float = field(default_factory=lambda: float(_env("RETELL_USD_PER_MINUTE", "0.149")))

    # Claude answers the texts. Without a key, a labelled offline mock does.
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    anthropic_model: str = field(default_factory=lambda: _env("ANTHROPIC_MODEL", "claude-sonnet-5-6"))
    claude_in_per_mtok: float = field(default_factory=lambda: float(_env("CLAUDE_INPUT_USD_PER_MTOK", "2")))
    claude_out_per_mtok: float = field(default_factory=lambda: float(_env("CLAUDE_OUTPUT_USD_PER_MTOK", "10")))
    sms_usd_per_segment: float = field(default_factory=lambda: float(_env("SMS_USD_PER_SEGMENT", "0.0083")))

    slack_webhook_url: str = field(default_factory=lambda: _env("SLACK_WEBHOOK_URL"))

    @property
    def live_crm(self) -> bool:
        return bool(self.ghl_token)

    @property
    def live_voice(self) -> bool:
        return bool(self.retell_api_key)

    def problems(self) -> list[str]:
        """Anything that would make a live deployment unsafe. Checked at startup."""
        out = []
        if self.live_crm:
            for name in ("ghl_location_id", "ghl_calendar_id", "webhook_secret", "dashboard_password"):
                if not getattr(self, name):
                    out.append(f"{name.upper()} is required when GHL_TOKEN is set")
        if self.live_voice and not (self.retell_agent_id and self.retell_from_number):
            out.append("RETELL_AGENT_ID and RETELL_FROM_NUMBER are required when RETELL_API_KEY is set")
        if self.live_voice and not self.live_crm:
            out.append("RETELL_API_KEY without GHL_TOKEN would phone the mock contacts. Set both or neither")
        return out
