import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from .crypto import SecretBox
from .db import Database
from .logging_utils import register_secret
from .models import AuditLog, Checkpoint, Secret, Setting

CHANNELS = ["dispatch", "call-updates", "completed-calls", "missed-calls", "dispatch-admin", "dispatch-errors"]
ADMIN_CHANNELS = {"dispatch-admin", "dispatch-errors"}
ADAPTERS = ["disabled", "mock", "towbook_session", "towbook_browser"]

DEFAULTS: dict[str, Any] = {
    "adapter": "disabled",
    "poll_interval_seconds": 10,
    "driver_commission_percent": "65",
    "timezone": "America/Chicago",
    "channels": {c: {"enabled": True} for c in CHANNELS},
    "single_channel_mode": False,
    "single_channel_audience": "driver",
    "initial_sync_post_window_minutes": 0,
    "retention_days": 90,
    "raw_retention_days": 14,
    "pumble_text_field": "text",
    "send_interval_seconds": 1.0,
    "max_send_attempts": 8,
    "error_alert_after_failures": 3,
    "mock_demo": True,
    "towbook_offer_paths": ["/api/callRequests/"],
    "towbook_call_paths": ["/api/calls/?view=board"],
    "towbook_company_id": "",
    "browser_pages": [],
    "browser_login_url": "",
    "browser_username_selector": "",
    "browser_password_selector": "",
    "browser_submit_selector": "",
    "browser_executable_path": "",
    "towbook_mapping": None,
    "history_date_format": "%m/%d/%Y",
    "history_window_days": 7,
    "history_split_threshold": 100,
    "history_pause_seconds": 2.0,
    "bookkeeping_start_date": "",
    "offer_capture": None,
}

SECRET_KEYS = {"towbook_cookie", "towbook_username", "towbook_password"} | {f"webhook:{c}" for c in CHANNELS} | {"webhook:single"}


def clamp_poll(value: Any) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = DEFAULTS["poll_interval_seconds"]
    return max(5, min(15, v))


class Store:
    def __init__(self, db: Database, box: SecretBox):
        self.db = db
        self.box = box

    def get(self, key: str) -> Any:
        with self.db.session() as s:
            row = s.get(Setting, key)
            if row is None:
                default = DEFAULTS.get(key)
                return json.loads(json.dumps(default))
            return json.loads(row.value)

    def all(self) -> dict[str, Any]:
        out = json.loads(json.dumps(DEFAULTS))
        with self.db.session() as s:
            for row in s.scalars(select(Setting)):
                out[row.key] = json.loads(row.value)
        return out

    def set(self, key: str, value: Any) -> None:
        if key not in DEFAULTS:
            raise KeyError(key)
        with self.db.session() as s:
            row = s.get(Setting, key)
            data = json.dumps(value)
            if row is None:
                s.add(Setting(key=key, value=data))
            else:
                row.value = data

    def get_secret(self, key: str) -> str | None:
        if key not in SECRET_KEYS:
            raise KeyError(key)
        with self.db.session() as s:
            row = s.get(Secret, key)
            if row is None:
                return None
            value = self.box.decrypt(row.ciphertext)
        register_secret(value)
        return value

    def has_secret(self, key: str) -> bool:
        with self.db.session() as s:
            return s.get(Secret, key) is not None

    def set_secret(self, key: str, value: str | None) -> None:
        if key not in SECRET_KEYS:
            raise KeyError(key)
        with self.db.session() as s:
            row = s.get(Secret, key)
            if not value:
                if row is not None:
                    s.delete(row)
                return
            register_secret(value)
            token = self.box.encrypt(value)
            if row is None:
                s.add(Secret(key=key, ciphertext=token))
            else:
                row.ciphertext = token

    def load_all_secrets_for_redaction(self) -> None:
        for key in SECRET_KEYS:
            try:
                self.get_secret(key)
            except ValueError:
                pass

    def checkpoint(self, key: str) -> str | None:
        with self.db.session() as s:
            row = s.get(Checkpoint, key)
            return row.value if row else None

    def set_checkpoint(self, key: str, value: str) -> None:
        with self.db.session() as s:
            row = s.get(Checkpoint, key)
            if row is None:
                s.add(Checkpoint(key=key, value=value))
            else:
                row.value = value
                row.updated_at = datetime.now(timezone.utc)

    def audit(self, username: str | None, action: str, detail: str = "") -> None:
        with self.db.session() as s:
            s.add(AuditLog(username=username, action=action, detail=detail[:2000]))
