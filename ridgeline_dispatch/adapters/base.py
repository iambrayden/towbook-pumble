"""Adapter contract.

Adapters turn whatever Towbook exposes into SourceRecord objects. They are read-only by
construction: the interface has no method that could accept, decline, bid on, modify,
assign or cancel anything.

Rules every adapter must follow:
  * A field the source did not provide stays None. Adapters never fill gaps.
  * OfferStatus.AWARDED is set only when the source explicitly reports the award.
    An accepted offer stays ACCEPTED until then.
  * A status the adapter cannot map is UNKNOWN, with the source text kept in raw_status.
"""
from __future__ import annotations

import abc
import enum
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any


class Kind(str, enum.Enum):
    OFFER = "offer"
    CALL = "call"


class OfferStatus(str, enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    AWARDED = "awarded"
    NOT_AWARDED = "not_awarded"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class CallStatus(str, enum.Enum):
    WAITING = "waiting"
    DISPATCHED = "dispatched"
    ENROUTE = "enroute"
    ON_SCENE = "on_scene"
    TOWING = "towing"
    DESTINATION = "destination"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


OFFER_TERMINAL = {
    OfferStatus.AWARDED,
    OfferStatus.NOT_AWARDED,
    OfferStatus.DECLINED,
    OfferStatus.EXPIRED,
    OfferStatus.CANCELLED,
}
CALL_TERMINAL = {CallStatus.COMPLETED, CallStatus.CANCELLED}


@dataclass
class SourceRecord:
    kind: Kind
    source_id: str
    status: str
    source: str
    raw_status: str | None = None
    call_number: str | None = None
    account: str | None = None
    service: str | None = None
    pickup: str | None = None
    destination: str | None = None
    vehicle: str | None = None
    driver: str | None = None
    eta_minutes: int | None = None
    payout: Decimal | None = None
    linked_id: str | None = None
    is_manual: bool | None = None
    received_at: datetime | None = None
    expires_at: datetime | None = None
    raw: dict[str, Any] | None = field(default=None, repr=False)

    def key(self) -> tuple[str, str]:
        return (self.kind.value, self.source_id)


@dataclass
class Snapshot:
    offers: list[SourceRecord]
    calls: list[SourceRecord]
    offers_complete: bool = True
    calls_complete: bool = True


class AdapterError(Exception):
    """Base class. Messages must never contain credentials."""


class AuthExpired(AdapterError):
    pass


class SourceUnavailable(AdapterError):
    pass


class MappingError(AdapterError):
    pass


class Adapter(abc.ABC):
    name: str = "base"

    @abc.abstractmethod
    async def fetch_snapshot(self) -> Snapshot: ...

    async def check_connection(self) -> dict[str, Any]:
        snap = await self.fetch_snapshot()
        return {"ok": True, "offers": len(snap.offers), "calls": len(snap.calls)}

    async def probe(self) -> list[dict[str, Any]]:
        return []

    async def search_calls(self, start: date, end: date) -> tuple[list[SourceRecord], int]:
        """Calls Towbook lists for a date range, and how many items the response held. Read-only."""
        raise AdapterError("History import is not available with this integration method")

    async def close(self) -> None:
        return None
