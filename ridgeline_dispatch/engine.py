"""Turns adapter snapshots into stored records, events and queued Pumble messages."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .adapters.mapping import is_placeholder_service
from .adapters.base import CALL_TERMINAL, OFFER_TERMINAL, CallStatus, Kind, OfferStatus, Snapshot, SourceRecord
from .commission import parse_percent, split_payout
from .sensitive import scrub
from .models import Event, OutboxMessage, Record
from .notify.format import render, status_label, targets_for
from .store import Store

log = logging.getLogger(__name__)

OFFER_EVENT = {
    OfferStatus.PENDING.value: "offer_received",
    OfferStatus.ACCEPTED.value: "offer_accepted",
    OfferStatus.AWARDED.value: "offer_awarded",
    OfferStatus.NOT_AWARDED.value: "offer_not_awarded",
    OfferStatus.DECLINED.value: "offer_declined",
    OfferStatus.EXPIRED.value: "offer_expired",
    OfferStatus.CANCELLED.value: "offer_cancelled",
    OfferStatus.UNKNOWN.value: "offer_status_changed",
}
OFFER_TERMINAL_VALUES = {s.value for s in OFFER_TERMINAL}
CALL_TERMINAL_VALUES = {s.value for s in CALL_TERMINAL}
TRACKED = ("call_number", "status", "raw_status", "account", "service", "pickup", "destination",
           "vehicle", "driver", "eta_minutes", "payout", "linked_id", "is_manual", "received_at", "expires_at")


def money_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def fingerprint(rec: SourceRecord) -> str:
    payload = {k: getattr(rec, k) for k in TRACKED}
    return hashlib.sha256(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()


def record_dict(row: Record) -> dict:
    return {c: getattr(row, c) for c in (
        "kind", "source_id", "call_number", "status", "raw_status", "account", "service", "pickup",
        "destination", "vehicle", "driver", "eta_minutes", "payout", "driver_pay", "company_share",
        "commission_rate", "linked_id", "is_manual", "received_at", "expires_at")}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class PollResult:
    new_records: int = 0
    events: int = 0
    baseline: bool = False
    event_types: list[str] = field(default_factory=list)


class SyncEngine:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    def _settings(self) -> dict:
        return self.store.all()

    def _has_webhook_fn(self):
        cache: dict[str, bool] = {}

        def has(channel: str) -> bool:
            if channel not in cache:
                cache[channel] = self.store.has_secret(f"webhook:{channel}")
            return cache[channel]

        return has

    def emit(self, s: Session, event_type: str, dedup_key: str, summary: str, row: Record | None = None,
             data: dict | None = None, settings: dict | None = None) -> Event | None:
        data = data or {}
        if s.scalar(select(Event.id).where(Event.dedup_key == dedup_key)) is not None:
            return None
        settings = settings or self._settings()
        ev = Event(dedup_key=dedup_key[:128], event_type=event_type, record_id=row.id if row else None,
                   summary=summary[:1000], data_json=json.dumps(data, default=str))
        try:
            with s.begin_nested():
                s.add(ev)
                s.flush()
        except IntegrityError:
            return None
        rec = record_dict(row) if row is not None else None
        tz = settings.get("timezone") or "America/Chicago"
        for target in targets_for(event_type, settings, self._has_webhook_fn()):
            text = render(event_type, rec, data, target.audience, tz)
            s.add(OutboxMessage(event_id=ev.id, channel=target.channel, audience=target.audience, text=text))
        return ev

    def emit_system(self, event_type: str, dedup_key: str, title: str, message: str) -> bool:
        with self.db.session() as s:
            return self.emit(s, event_type, dedup_key, f"{title}: {message}", None, {"title": title, "message": message}) is not None

    def process(self, snap: Snapshot, now: datetime | None = None) -> PollResult:
        now = now or datetime.now(timezone.utc)
        settings = self._settings()
        result = PollResult()
        rate = parse_percent(settings.get("driver_commission_percent", "65"))
        baseline_done = self.store.checkpoint("baseline_done") == "1"
        window = int(settings.get("initial_sync_post_window_minutes") or 0)

        with self.db.session() as s:
            incoming: list[SourceRecord] = list(snap.offers) + list(snap.calls)
            keys_by_kind: dict[str, set[str]] = {"offer": set(), "call": set()}
            for rec in incoming:
                keys_by_kind[rec.kind.value].add(rec.source_id)

            existing: dict[tuple[str, str], Record] = {}
            for kind, ids in keys_by_kind.items():
                id_list = list(ids)
                for i in range(0, len(id_list), 500):
                    chunk = id_list[i:i + 500]
                    for row in s.scalars(select(Record).where(and_(Record.kind == kind, Record.source_id.in_(chunk)))):
                        existing[(row.kind, row.source_id)] = row

            for rec in incoming:
                row = existing.get(rec.key())
                if row is None:
                    row = self._insert(s, rec, rate, now)
                    existing[rec.key()] = row
                    result.new_records += 1
                    if not baseline_done:
                        row.baseline = True
                        if window and self._within_window(rec, now, window) and not self._is_terminal(rec):
                            self._emit_new(s, row, rec, settings, result)
                    else:
                        self._emit_new(s, row, rec, settings, result)
                else:
                    self._update(s, row, rec, rate, now, settings, result, emit=baseline_done)

            for kind, complete in (("offer", snap.offers_complete), ("call", snap.calls_complete)):
                if not complete:
                    continue
                seen = keys_by_kind[kind]
                for row in s.scalars(select(Record).where(and_(Record.kind == kind, Record.listed.is_(True)))):
                    if row.source_id in seen:
                        continue
                    row.listed = False
                    row.last_changed_at = now
                    if baseline_done and kind == "offer" and row.status not in OFFER_TERMINAL_VALUES:
                        row.revision += 1
                        self._emit_row(s, "offer_unlisted", row, {"previous_status": status_label(row.status, row.raw_status)}, settings, result)

            if not baseline_done:
                offers = len(snap.offers)
                calls = len(snap.calls)
                msg = (f"Initial synchronization stored {offers} offers and {calls} calls already in Towbook. "
                       f"They were not posted to Pumble. New activity will be posted from now on.")
                self.emit(s, "initial_sync", f"initial_sync:{now.isoformat()}", msg, None,
                          {"title": "Initial synchronization complete", "message": msg}, settings)
                result.baseline = True
        if not baseline_done:
            self.store.set_checkpoint("baseline_done", "1")
        self.store.set_checkpoint("last_success_at", now.isoformat())
        return result

    @staticmethod
    def _is_terminal(rec: SourceRecord) -> bool:
        return rec.status in (OFFER_TERMINAL_VALUES if rec.kind == Kind.OFFER else CALL_TERMINAL_VALUES)

    @staticmethod
    def _within_window(rec: SourceRecord, now: datetime, minutes: int) -> bool:
        received = _aware(rec.received_at)
        return received is not None and received >= now - timedelta(minutes=minutes)

    def _apply_split(self, row: Record, payout: Decimal | None, rate: Decimal) -> None:
        split = split_payout(payout, rate)
        row.payout = money_str(payout)
        if split is None:
            row.driver_pay = row.company_share = row.commission_rate = None
        else:
            row.driver_pay = money_str(split.driver_pay)
            row.company_share = money_str(split.company_share)
            row.commission_rate = format(split.driver_percent, "f")

    def _copy_fields(self, row: Record, rec: SourceRecord) -> None:
        for k in ("call_number", "status", "raw_status", "account", "service", "pickup", "destination",
                  "vehicle", "driver", "eta_minutes", "linked_id", "is_manual", "received_at", "expires_at"):
            setattr(row, k, getattr(rec, k))
        row.source = rec.source
        row.raw_json = json.dumps(scrub(rec.raw), default=str)[:200000] if rec.raw is not None else None

    def _insert(self, s: Session, rec: SourceRecord, rate: Decimal, now: datetime) -> Record:
        row = Record(kind=rec.kind.value, source_id=rec.source_id, first_seen_at=now, last_seen_at=now,
                     last_changed_at=now, listed=True, fingerprint=fingerprint(rec), revision=0)
        self._copy_fields(row, rec)
        self._apply_split(row, rec.payout, rate)
        s.add(row)
        s.flush()
        return row

    def _emit_row(self, s, event_type, row, data, settings, result):
        key = f"{event_type}:{row.kind}:{row.source_id}:r{row.revision}"
        ident = row.call_number or row.source_id
        ev = self.emit(s, event_type, key, f"{event_type.replace('_', ' ')} {row.kind} {ident}", row, data, settings)
        if ev is not None:
            result.events += 1
            result.event_types.append(event_type)

    def _emit_new(self, s, row, rec, settings, result):
        if rec.kind == Kind.OFFER:
            event_type = OFFER_EVENT.get(rec.status, "offer_status_changed")
            data = {"first_seen_terminal": event_type != "offer_received"}
            if event_type == "offer_status_changed":
                event_type, data = "offer_received", {}
        else:
            if rec.status == CallStatus.COMPLETED.value:
                event_type, data = "call_completed", {"first_seen_terminal": True}
            elif rec.status == CallStatus.CANCELLED.value:
                event_type, data = "call_cancelled", {"first_seen_terminal": True}
            elif rec.is_manual is True:
                event_type, data = "manual_call_created", {}
            else:
                event_type, data = "call_created", {}
        self._emit_row(s, event_type, row, data, settings, result)

    def _update(self, s, row, rec, rate, now, settings, result, emit: bool):
        row.last_seen_at = now
        was_listed = row.listed
        row.listed = True
        fp = fingerprint(rec)
        if fp == row.fingerprint and was_listed:
            return
        old_status, old_raw = row.status, row.raw_status
        old_driver = row.driver
        old_payout, old_driver_pay = row.payout, row.driver_pay
        self._copy_fields(row, rec)
        row.fingerprint = fp
        row.last_changed_at = now
        new_payout = money_str(rec.payout)
        payout_changed = new_payout != old_payout
        if payout_changed:
            self._apply_split(row, rec.payout, rate)
        if not emit:
            return

        status_changed = rec.status != old_status or (rec.status == "unknown" and rec.raw_status != old_raw)
        if status_changed:
            row.revision += 1
            if rec.kind == Kind.OFFER:
                event_type = OFFER_EVENT.get(rec.status, "offer_status_changed")
                if event_type == "offer_received":
                    event_type = "offer_status_changed"
            else:
                if rec.status == CallStatus.COMPLETED.value:
                    event_type = "call_completed"
                elif rec.status == CallStatus.CANCELLED.value:
                    event_type = "call_cancelled"
                else:
                    event_type = "call_status_changed"
            self._emit_row(s, event_type, row, {"previous_status": status_label(old_status, old_raw)}, settings, result)

        if rec.kind == Kind.CALL and rec.driver and rec.driver != old_driver:
            row.revision += 1
            self._emit_row(s, "call_driver_assigned", row, {"previous_driver": old_driver}, settings, result)

        if payout_changed:
            row.revision += 1
            self._emit_row(s, "payout_changed", row,
                           {"previous_payout": old_payout, "previous_driver_pay": old_driver_pay}, settings, result)


def import_history(engine: "SyncEngine", records: list[SourceRecord], now: datetime | None = None) -> tuple[int, int]:
    """Store past calls without events or posts. Calls Ridgeline already has are left as they are, except
    that a missing payout, call date or 'See Notes' service is filled in when Towbook now has a better value."""
    now = now or datetime.now(timezone.utc)
    rate = parse_percent(engine.store.get("driver_commission_percent") or "65")
    inserted = skipped = 0
    with engine.db.session() as s:
        ids = list({r.source_id for r in records if r.kind == Kind.CALL})
        existing: set[str] = set()
        for i in range(0, len(ids), 500):
            existing |= set(s.scalars(select(Record.source_id).where(and_(Record.kind == "call", Record.source_id.in_(ids[i:i + 500])))))
        incomplete: dict[str, Record] = {}
        for i in range(0, len(ids), 500):
            q = select(Record).where(and_(Record.kind == "call", Record.source_id.in_(ids[i:i + 500]),
                                          or_(Record.payout.is_(None), Record.received_at.is_(None), Record.service.is_(None),
                                              Record.service.ilike("see notes%"))))
            for row in s.scalars(q):
                incomplete[row.source_id] = row
        for rec in records:
            row = incomplete.get(rec.source_id) if rec.kind == Kind.CALL else None
            if row is not None:
                if row.payout is None and rec.payout is not None:
                    engine._apply_split(row, rec.payout, rate)
                if row.received_at is None and rec.received_at is not None:
                    row.received_at = rec.received_at
                if rec.service and not is_placeholder_service(rec.service) and (row.service is None or is_placeholder_service(row.service)):
                    row.service = rec.service
                skipped += 1
                continue
            if rec.kind != Kind.CALL or rec.source_id in existing:
                skipped += 1
                continue
            row = engine._insert(s, rec, rate, now)
            row.imported = True
            row.baseline = True
            row.listed = False
            existing.add(rec.source_id)
            inserted += 1
    return inserted, skipped


def backfill_call_dates(store: Store) -> int:
    """Fills in the call date on stored calls that have none, from the Towbook data kept with them."""
    from .adapters.mapping import FieldMapping, to_record
    raw_mapping = store.get("towbook_mapping")
    if not raw_mapping:
        return 0
    try:
        mapping = FieldMapping.from_dict(raw_mapping)
    except (ValueError, TypeError):
        return 0
    if not mapping.naive_time_zone:
        mapping.naive_time_zone = store.get("timezone") or "America/Chicago"
    fixed = 0
    with store.db.session() as s:
        rows = s.scalars(select(Record).where(and_(Record.kind == "call", Record.received_at.is_(None), Record.raw_json.is_not(None))))
        for row in rows:
            try:
                item = json.loads(row.raw_json)
            except ValueError:
                continue
            rec = to_record(Kind.CALL, item, mapping, row.source) if isinstance(item, dict) else None
            if rec is not None and rec.received_at is not None:
                row.received_at = rec.received_at
                fixed += 1
    if fixed:
        log.info("Filled in the call date on %d stored calls", fixed)
    return fixed
