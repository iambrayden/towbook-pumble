"""Synthetic Towbook source for development, demos and tests.

Every name, address and vehicle here is invented. Nothing is read from Towbook.
"""
from __future__ import annotations

import asyncio
import copy
import itertools
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .base import (
    Adapter,
    AuthExpired,
    CallStatus,
    Kind,
    OfferStatus,
    Snapshot,
    SourceRecord,
    SourceUnavailable,
)

CLUBS = ["Synthetic Motor Club A", "Synthetic Motor Club B", "Synthetic Fleet Co", "Synthetic Insurance Roadside"]
SERVICES = ["Tow", "Jump Start", "Lockout", "Tire Change", "Winch Out", "Fuel Delivery"]
STREETS = ["100 Example Ave", "2200 Test Pkwy", "55 Sample Rd", "910 Demo Blvd", "4 Placeholder Ln"]
CITIES = ["Springfield", "Riverton", "Fairview", "Lakeside"]
VEHICLES = ["2018 Ford F-150 Blue", "2021 Toyota Camry White", "2015 Honda Civic Gray", "2020 Chevy Tahoe Black"]
DRIVERS = ["Driver One", "Driver Two", "Driver Three"]


class MockAdapter(Adapter):
    name = "mock"

    def __init__(self, seed: int = 7, demo: bool = False, demo_rate: float = 0.25):
        self._rng = random.Random(seed)
        self._offers: dict[str, SourceRecord] = {}
        self._calls: dict[str, SourceRecord] = {}
        self._ids = itertools.count(1000)
        self._call_numbers = itertools.count(5001)
        self.fail_auth = False
        self.fail_network = 0
        self.demo = demo
        self.demo_rate = demo_rate
        self.fetches = 0
        self.history_per_day = 3
        self._lock = asyncio.Lock()

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def add_offer(
        self,
        payout: Decimal | str | None = "125.00",
        account: str | None = None,
        service: str | None = None,
        source_id: str | None = None,
        status: OfferStatus = OfferStatus.PENDING,
        expires_in: int = 300,
    ) -> SourceRecord:
        sid = source_id or f"REQ-{next(self._ids)}"
        rec = SourceRecord(
            kind=Kind.OFFER,
            source_id=sid,
            status=status.value,
            raw_status=status.value.replace("_", " ").title(),
            source=self.name,
            account=account or self._rng.choice(CLUBS),
            service=service or self._rng.choice(SERVICES),
            pickup=f"{self._rng.choice(STREETS)}, {self._rng.choice(CITIES)}",
            destination=f"{self._rng.choice(STREETS)}, {self._rng.choice(CITIES)}",
            vehicle=self._rng.choice(VEHICLES),
            eta_minutes=self._rng.choice([30, 45, 60]),
            payout=Decimal(str(payout)) if payout is not None else None,
            received_at=self._now(),
            expires_at=self._now() + timedelta(seconds=expires_in),
        )
        self._offers[sid] = rec
        return rec

    def add_call(
        self,
        linked_offer: str | None = None,
        payout: Decimal | str | None = None,
        manual: bool | None = None,
        source_id: str | None = None,
        status: CallStatus = CallStatus.WAITING,
    ) -> SourceRecord:
        sid = source_id or f"CALL-{next(self._ids)}"
        base = self._offers.get(linked_offer) if linked_offer else None
        rec = SourceRecord(
            kind=Kind.CALL,
            source_id=sid,
            status=status.value,
            raw_status=status.value.replace("_", " ").title(),
            source=self.name,
            call_number=str(next(self._call_numbers)),
            account=base.account if base else (None if manual else self._rng.choice(CLUBS)),
            service=base.service if base else self._rng.choice(SERVICES),
            pickup=base.pickup if base else f"{self._rng.choice(STREETS)}, {self._rng.choice(CITIES)}",
            destination=base.destination if base else f"{self._rng.choice(STREETS)}, {self._rng.choice(CITIES)}",
            vehicle=base.vehicle if base else self._rng.choice(VEHICLES),
            payout=Decimal(str(payout)) if payout is not None else (base.payout if base else None),
            linked_id=linked_offer,
            is_manual=manual if manual is not None else (linked_offer is None),
            received_at=self._now(),
        )
        self._calls[sid] = rec
        return rec

    def set_offer_status(self, sid: str, status: OfferStatus) -> None:
        rec = self._offers[sid]
        rec.status = status.value
        rec.raw_status = status.value.replace("_", " ").title()

    def set_call_status(self, sid: str, status: CallStatus) -> None:
        rec = self._calls[sid]
        rec.status = status.value
        rec.raw_status = status.value.replace("_", " ").title()

    def set_payout(self, kind: Kind, sid: str, payout: Decimal | str | None) -> None:
        store = self._offers if kind == Kind.OFFER else self._calls
        store[sid].payout = Decimal(str(payout)) if payout is not None else None

    def assign_driver(self, sid: str, driver: str | None) -> None:
        self._calls[sid].driver = driver

    def remove_offer(self, sid: str) -> None:
        self._offers.pop(sid, None)

    def _demo_tick(self) -> None:
        r = self._rng.random()
        if r < self.demo_rate:
            self.add_offer(payout=self._rng.choice(["95.00", "125.50", "185.00", None, "240.75"]))
        for sid, rec in list(self._offers.items()):
            if rec.status == OfferStatus.PENDING.value:
                roll = self._rng.random()
                if roll < 0.15:
                    self.set_offer_status(sid, OfferStatus.ACCEPTED)
                elif roll < 0.22:
                    self.set_offer_status(sid, OfferStatus.EXPIRED)
                elif roll < 0.27:
                    self.set_offer_status(sid, OfferStatus.DECLINED)
            elif rec.status == OfferStatus.ACCEPTED.value:
                roll = self._rng.random()
                if roll < 0.3:
                    self.set_offer_status(sid, OfferStatus.AWARDED)
                    call = self.add_call(linked_offer=sid, manual=False)
                    call.driver = self._rng.choice(DRIVERS)
                elif roll < 0.4:
                    self.set_offer_status(sid, OfferStatus.NOT_AWARDED)
        order = [CallStatus.WAITING, CallStatus.DISPATCHED, CallStatus.ENROUTE, CallStatus.ON_SCENE, CallStatus.TOWING, CallStatus.COMPLETED]
        for sid, rec in list(self._calls.items()):
            if rec.status in (CallStatus.COMPLETED.value, CallStatus.CANCELLED.value):
                continue
            if self._rng.random() < 0.2:
                idx = [s.value for s in order].index(rec.status) if rec.status in [s.value for s in order] else 0
                self.set_call_status(sid, order[min(idx + 1, len(order) - 1)])
        if self._rng.random() < 0.03:
            call = self.add_call(manual=True)
            call.driver = self._rng.choice(DRIVERS)

    async def fetch_snapshot(self) -> Snapshot:
        async with self._lock:
            self.fetches += 1
            if self.fail_auth:
                raise AuthExpired("Mock session expired")
            if self.fail_network > 0:
                self.fail_network -= 1
                raise SourceUnavailable("Mock network interruption")
            if self.demo:
                self._demo_tick()
            return Snapshot(
                offers=[copy.deepcopy(r) for r in self._offers.values()],
                calls=[copy.deepcopy(r) for r in self._calls.values()],
            )

    async def search_calls(self, start, end):
        async with self._lock:
            if self.fail_auth:
                raise AuthExpired("Mock session expired")
            if self.fail_network > 0:
                self.fail_network -= 1
                raise SourceUnavailable("Mock network interruption")
        out = []
        day = start
        while day <= end:
            rng = random.Random(day.toordinal())
            for n in range(self.history_per_day):
                when = datetime(day.year, day.month, day.day, 8 + n, 0, tzinfo=timezone.utc)
                status = CallStatus.CANCELLED if rng.random() < 0.1 else CallStatus.COMPLETED
                out.append(SourceRecord(
                    kind=Kind.CALL, source_id=f"HIST-{day:%Y%m%d}-{n}", status=status.value,
                    raw_status=status.value.title(), source=self.name, call_number=f"H{day:%y%m%d}{n}",
                    account=rng.choice(CLUBS), service=rng.choice(SERVICES), pickup=f"{rng.choice(STREETS)}, {rng.choice(CITIES)}",
                    vehicle=rng.choice(VEHICLES), driver=rng.choice(DRIVERS),
                    payout=Decimal(rng.choice(["95.00", "125.50", "185.00"])) if rng.random() > 0.2 else None,
                    is_manual=rng.random() < 0.3, received_at=when))
            day += timedelta(days=1)
        return out, len(out)

    async def probe(self) -> list[dict]:
        return [{"endpoint": "mock", "ok": True, "shape": "synthetic SourceRecord list", "note": "Synthetic data only"}]
