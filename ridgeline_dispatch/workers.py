"""Background loops: Towbook poller, Pumble outbox sender, retention cleanup."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, select, update

from .adapters.base import Adapter, AdapterError, AuthExpired, MappingError, SourceUnavailable
from .adapters.mapping import FieldMapping
from .engine import SyncEngine
from .models import AuditLog, Event, OutboxMessage, Record
from .notify.pumble import PumbleClient
from .store import Store, clamp_poll

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def build_adapter(store: Store, mock_singleton: dict) -> Adapter | None:
    kind = store.get("adapter")
    if kind == "disabled":
        return None
    if kind == "mock":
        from .adapters.mock import MockAdapter

        if "mock" not in mock_singleton:
            mock_singleton["mock"] = MockAdapter(demo=bool(store.get("mock_demo")))
        mock_singleton["mock"].demo = bool(store.get("mock_demo"))
        return mock_singleton["mock"]
    raw_mapping = store.get("towbook_mapping")
    if not raw_mapping:
        raise MappingError("No Towbook field mapping is configured")
    mapping = FieldMapping.from_dict(raw_mapping)
    if not mapping.naive_time_zone:
        mapping.naive_time_zone = store.get("timezone") or "America/Chicago"
    if kind == "towbook_session":
        from .adapters.towbook_http import TowbookSessionAdapter

        return TowbookSessionAdapter(
            cookie=store.get_secret("towbook_cookie") or "",
            mapping=mapping,
            offer_paths=store.get("towbook_offer_paths"),
            call_paths=store.get("towbook_call_paths"),
            company_id=store.get("towbook_company_id") or None,
            history_date_format=store.get("history_date_format") or "%m/%d/%Y",
        )
    if kind == "towbook_browser":
        from .adapters.towbook_browser import BrowserConfig, TowbookBrowserAdapter

        cfg = BrowserConfig(
            pages=store.get("browser_pages") or [],
            offer_paths=[p.split("?")[0] for p in store.get("towbook_offer_paths")],
            call_paths=[p.split("?")[0] for p in store.get("towbook_call_paths")],
            login_url=store.get("browser_login_url") or "",
            username_selector=store.get("browser_username_selector") or "",
            password_selector=store.get("browser_password_selector") or "",
            submit_selector=store.get("browser_submit_selector") or "",
            executable_path=store.get("browser_executable_path") or None,
        )
        return TowbookBrowserAdapter(cfg, mapping, cookie=store.get_secret("towbook_cookie"),
                                     username=store.get_secret("towbook_username"),
                                     password=store.get_secret("towbook_password"))
    raise MappingError(f"Unknown adapter {kind}")


ADAPTER_KEYS = ["adapter", "history_date_format", "towbook_mapping", "towbook_offer_paths", "towbook_call_paths", "towbook_company_id",
                "browser_pages", "browser_login_url", "browser_username_selector", "browser_password_selector",
                "browser_submit_selector", "browser_executable_path"]


class Poller:
    def __init__(self, store: Store, engine: SyncEngine, adapter_override: Adapter | None = None):
        self.store = store
        self.engine = engine
        self.adapter_override = adapter_override
        self._adapter: Adapter | None = None
        self._signature: str | None = None
        self._mock: dict = {}
        self.state = "idle"
        self.last_error: str | None = None
        self.last_poll_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.consecutive_failures = 0
        self.outage_id: str | None = None
        self._offer_capture_at: str | None = None
        self.alerted = False
        self.secret_version = 0
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()

    def _sig(self) -> str:
        values = {k: self.store.get(k) for k in ADAPTER_KEYS}
        values["_secrets"] = self.secret_version
        return json.dumps(values, sort_keys=True, default=str)

    async def current_adapter(self) -> Adapter | None:
        if self.adapter_override is not None:
            return self.adapter_override
        sig = self._sig()
        if sig != self._signature:
            if self._adapter is not None and self._adapter is not self._mock.get("mock"):
                await self._adapter.close()
            self._adapter = None
            self._signature = sig
            self._adapter = build_adapter(self.store, self._mock)
        return self._adapter

    def invalidate(self) -> None:
        self.secret_version += 1
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _begin_outage(self) -> None:
        if self.outage_id is None:
            self.outage_id = utcnow().strftime("%Y%m%dT%H%M%S%f")
            self.alerted = False

    def _save_offer_capture(self, adapter: Any) -> None:
        cap = getattr(adapter, "offer_capture", None)
        if not cap or cap.get("at") == self._offer_capture_at:
            return
        self._offer_capture_at = cap.get("at")
        try:
            self.store.set("offer_capture", cap)
        except Exception:
            log.exception("Could not save the offer capture")
        log.info("Towbook listed %s offer item(s) on %s; %s mapped", cap.get("items"), cap.get("endpoint"), cap.get("mapped"))

    async def poll_once(self) -> float:
        """Run one poll. Returns the number of seconds to wait before the next one."""
        interval = clamp_poll(self.store.get("poll_interval_seconds"))
        threshold = max(1, int(self.store.get("error_alert_after_failures") or 3))
        self.last_poll_at = utcnow()
        try:
            adapter = await self.current_adapter()
            if adapter is None:
                self.state = "disabled"
                return interval
            try:
                snap = await adapter.fetch_snapshot()
            finally:
                self._save_offer_capture(adapter)
            result = await asyncio.to_thread(self.engine.process, snap)
        except AuthExpired as exc:
            self.consecutive_failures += 1
            self.state = "auth_expired"
            self.last_error = str(exc)
            self._begin_outage()
            if not self.alerted:
                self.alerted = True
                self.engine.emit_system("integration_auth_expired", f"auth:{self.outage_id}", "Towbook sign-in needed",
                                        f"{exc}. Monitoring is paused until the session is renewed in the dashboard.")
            log.warning("Towbook authentication problem: %s", exc)
            return min(300.0, 30.0 * min(self.consecutive_failures, 10))
        except MappingError as exc:
            self.consecutive_failures += 1
            self.state = "config_error"
            self.last_error = str(exc)
            self._begin_outage()
            if not self.alerted:
                self.alerted = True
                self.engine.emit_system("integration_error", f"config:{self.outage_id}", "Integration configuration problem", str(exc))
            log.error("Integration configuration problem: %s", exc)
            return 60.0
        except (SourceUnavailable, AdapterError, OSError) as exc:
            self.consecutive_failures += 1
            self.state = "unavailable"
            self.last_error = str(exc)
            self._begin_outage()
            if self.consecutive_failures >= threshold and not self.alerted:
                self.alerted = True
                self.engine.emit_system("integration_unavailable", f"unavailable:{self.outage_id}", "Towbook unreachable",
                                        f"{self.consecutive_failures} polls in a row failed. Last error: {exc}. Retrying with backoff.")
            log.warning("Towbook poll failed (%d in a row): %s", self.consecutive_failures, exc)
            backoff = min(300.0, interval * (2 ** min(self.consecutive_failures - 1, 6)))
            return backoff + random.uniform(0, min(5.0, backoff / 4))
        except Exception as exc:
            self.consecutive_failures += 1
            self.state = "error"
            self.last_error = f"Unexpected error: {type(exc).__name__}"
            self._begin_outage()
            log.exception("Unexpected poll error")
            return min(300.0, interval * (2 ** min(self.consecutive_failures - 1, 6)))

        if self.outage_id is not None and self.alerted:
            self.engine.emit_system("integration_recovered", f"recovered:{self.outage_id}", "Towbook monitoring recovered",
                                    f"Polling is working again after {self.consecutive_failures} failed attempts.")
        self.outage_id = None
        self.alerted = False
        self.consecutive_failures = 0
        self.state = "ok"
        self.last_error = None
        self.last_success_at = utcnow()
        if result.events:
            log.info("Poll produced %d events", result.events)
        return float(interval)

    async def run(self) -> None:
        while not self._stop.is_set():
            delay = await self.poll_once()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake_or_stop(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _wake_or_stop(self):
        stop = asyncio.ensure_future(self._stop.wait())
        wake = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({stop, wake}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (stop, wake):
                t.cancel()

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        if self._adapter is not None:
            await self._adapter.close()


class OutboxSender:
    def __init__(self, store: Store, engine: SyncEngine, client: PumbleClient | None = None):
        self.store = store
        self.engine = engine
        self.client = client
        self._stop = asyncio.Event()
        self.last_error: str | None = None

    def _client(self) -> PumbleClient:
        field_name = self.store.get("pumble_text_field") or "text"
        if self.client is None or self.client.text_field != field_name:
            self.client = PumbleClient(text_field=field_name)
        return self.client

    @staticmethod
    def backoff(attempts: int) -> float:
        return min(900.0, 5.0 * (2 ** max(0, attempts - 1))) + random.uniform(0, 2.0)

    async def send_due(self, limit: int = 20) -> int:
        now = utcnow()
        max_attempts = int(self.store.get("max_send_attempts") or 8)
        spacing = float(self.store.get("send_interval_seconds") or 0)
        with self.store.db.session() as s:
            msgs = list(s.scalars(
                select(OutboxMessage).where(and_(OutboxMessage.status == "pending", OutboxMessage.next_attempt_at <= now))
                .order_by(OutboxMessage.id).limit(limit)))
        sent = 0
        client = self._client()
        for msg in msgs:
            if self._stop.is_set():
                break
            url = self.store.get_secret(f"webhook:{msg.channel}")
            if not url:
                result_ok, retryable, error, retry_after = False, True, "No webhook URL is configured for this channel", None
            else:
                res = await client.send(url, msg.text)
                result_ok, retryable, error, retry_after = res.ok, res.retryable, res.error, res.retry_after
            with self.store.db.session() as s:
                row = s.get(OutboxMessage, msg.id)
                if row is None or row.status != "pending":
                    continue
                row.attempts += 1
                if result_ok:
                    row.status = "sent"
                    row.sent_at = utcnow()
                    row.last_error = None
                    sent += 1
                else:
                    row.last_error = error
                    self.last_error = error
                    give_up = row.attempts >= max_attempts or (not retryable and row.attempts >= 3)
                    if give_up:
                        row.status = "dead"
                    else:
                        delay = max(retry_after or 0, self.backoff(row.attempts))
                        row.next_attempt_at = utcnow() + timedelta(seconds=delay)
                    dead_channel = row.channel if give_up else None
                    msg_id = row.id
            if not result_ok:
                log.warning("Pumble delivery to %s failed: %s", msg.channel, error)
                if dead_channel and dead_channel not in ("dispatch-errors",):
                    self.engine.emit_system("delivery_failed", f"dead:{msg_id}", "Pumble delivery failed",
                                            f"A message for #{dead_channel} could not be delivered after {max_attempts} attempts: {error}. "
                                            f"It can be retried from the dashboard.")
            if spacing:
                await asyncio.sleep(spacing)
        return sent

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.send_due()
            except Exception:
                log.exception("Outbox sender error")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()


def run_retention(store: Store, now: datetime | None = None) -> dict:
    now = now or utcnow()
    days = max(1, int(store.get("retention_days") or 90))
    raw_days = max(1, int(store.get("raw_retention_days") or 14))
    cutoff = now - timedelta(days=days)
    raw_cutoff = now - timedelta(days=raw_days)
    with store.db.session() as s:
        o = s.execute(delete(OutboxMessage).where(and_(OutboxMessage.created_at < cutoff, OutboxMessage.status.in_(["sent", "dead"])))).rowcount
        e = s.execute(delete(Event).where(and_(Event.created_at < cutoff, ~Event.id.in_(select(OutboxMessage.event_id))))).rowcount
        r = s.execute(delete(Record).where(and_(Record.kind == "offer", Record.last_seen_at < cutoff, Record.listed.is_(False)))).rowcount
        raw = s.execute(update(Record).where(and_(Record.last_seen_at < raw_cutoff, Record.raw_json.is_not(None))).values(raw_json=None)).rowcount
        a = s.execute(delete(AuditLog).where(AuditLog.created_at < now - timedelta(days=max(days, 365)))).rowcount
    return {"outbox": o, "events": e, "records": r, "raw_cleared": raw, "audit": a}


async def retention_loop(store: Store, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            result = await asyncio.to_thread(run_retention, store)
            log.info("Retention cleanup: %s", result)
        except Exception:
            log.exception("Retention cleanup failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=6 * 3600)
        except asyncio.TimeoutError:
            pass
