"""Field mapping from raw Towbook JSON to SourceRecord.

Towbook publishes no schema for these responses. The mapping is data the operator
confirms against their own account with the dashboard's Probe tool. Each field lists
candidate dotted paths; the first one present wins. A field with no match is None.

Status mapping is explicit: only raw status strings listed under offer_status or
call_status are translated. Anything else becomes "unknown". No status string maps
to "awarded" unless the operator has put it there after seeing Towbook report an award.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..commission import parse_money
from .base import CallStatus, Kind, OfferStatus, SourceRecord

SAFE_FIELDS = (
    "source_id", "call_number", "status", "account", "service", "pickup", "destination",
    "vehicle", "driver", "eta_minutes", "payout", "linked_id", "is_manual", "received_at", "expires_at",
)


@dataclass
class KindMapping:
    list_keys: list[str] = field(default_factory=list)
    fields: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class FieldMapping:
    validated: bool = False
    offer: KindMapping = field(default_factory=KindMapping)
    call: KindMapping = field(default_factory=KindMapping)
    offer_status: dict[str, str] = field(default_factory=dict)
    call_status: dict[str, str] = field(default_factory=dict)
    payout_zero_is_missing: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldMapping":
        def km(d: dict | None) -> KindMapping:
            d = d or {}
            fields = {k: list(v) if isinstance(v, list) else [v] for k, v in (d.get("fields") or {}).items() if k in SAFE_FIELDS}
            return KindMapping(list_keys=list(d.get("list_keys") or []), fields=fields)

        offer_status = {str(k).strip().lower(): str(v) for k, v in (data.get("offer_status") or {}).items()}
        call_status = {str(k).strip().lower(): str(v) for k, v in (data.get("call_status") or {}).items()}
        valid_offer = {s.value for s in OfferStatus}
        valid_call = {s.value for s in CallStatus}
        for k, v in offer_status.items():
            if v not in valid_offer:
                raise ValueError(f"offer_status '{k}' maps to unknown value '{v}'")
        for k, v in call_status.items():
            if v not in valid_call:
                raise ValueError(f"call_status '{k}' maps to unknown value '{v}'")
        return cls(
            validated=bool(data.get("validated", False)),
            offer=km(data.get("offer")),
            call=km(data.get("call")),
            offer_status=offer_status,
            call_status=call_status,
            payout_zero_is_missing=bool(data.get("payout_zero_is_missing", True)),
        )

    @classmethod
    def load(cls, path: Path) -> "FieldMapping":
        return cls.from_dict(json.loads(path.read_text()))


def dig(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            if idx >= len(cur):
                return None
            cur = cur[idx]
        else:
            return None
    return cur


def first(obj: Any, paths: list[str]) -> Any:
    for p in paths:
        val = dig(obj, p)
        if val is not None and val != "":
            return val
    return None


def as_list(data: Any, list_keys: list[str]) -> list[dict] | None:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in list_keys:
            val = dig(data, key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return None


def _text(value: Any, limit: int = 500) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        for k in ("name", "display", "text", "address", "value"):
            if isinstance(value.get(k), (str, int, float)):
                return str(value[k])[:limit]
        return None
    if isinstance(value, (list, tuple)):
        return None
    text = str(value).strip()
    return text[:limit] or None


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def _dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def map_status(kind: Kind, raw: str | None, mapping: FieldMapping) -> str:
    if raw is None:
        return OfferStatus.UNKNOWN.value if kind == Kind.OFFER else CallStatus.UNKNOWN.value
    table = mapping.offer_status if kind == Kind.OFFER else mapping.call_status
    return table.get(raw.strip().lower(), "unknown")


def to_record(kind: Kind, item: dict, mapping: FieldMapping, source: str) -> SourceRecord | None:
    km = mapping.offer if kind == Kind.OFFER else mapping.call
    f = km.fields
    sid = _text(first(item, f.get("source_id", [])), 64)
    if not sid:
        return None
    raw_status = _text(first(item, f.get("status", [])), 128)
    payout = parse_money(first(item, f.get("payout", [])))
    if payout is not None and payout == 0 and mapping.payout_zero_is_missing:
        payout = None
    rec = SourceRecord(
        kind=kind,
        source_id=sid,
        status=map_status(kind, raw_status, mapping),
        raw_status=raw_status,
        source=source,
        call_number=_text(first(item, f.get("call_number", [])), 64),
        account=_text(first(item, f.get("account", []))),
        service=_text(first(item, f.get("service", []))),
        pickup=_text(first(item, f.get("pickup", []))),
        destination=_text(first(item, f.get("destination", []))),
        vehicle=_text(first(item, f.get("vehicle", []))),
        driver=_text(first(item, f.get("driver", []))),
        eta_minutes=_int(first(item, f.get("eta_minutes", []))),
        payout=payout,
        linked_id=_text(first(item, f.get("linked_id", [])), 64),
        is_manual=_bool(first(item, f.get("is_manual", []))),
        received_at=_dt(first(item, f.get("received_at", []))),
        expires_at=_dt(first(item, f.get("expires_at", []))),
        raw=item,
    )
    return rec


def describe_shape(data: Any, depth: int = 0, max_depth: int = 6) -> Any:
    """Key names and value types only. No values, so the output is safe to show in the dashboard."""
    if depth >= max_depth:
        return type(data).__name__
    if isinstance(data, dict):
        return {k: describe_shape(v, depth + 1, max_depth) for k, v in list(data.items())[:60]}
    if isinstance(data, list):
        if not data:
            return ["(empty list)"]
        return [describe_shape(data[0], depth + 1, max_depth), f"... {len(data)} items"]
    return type(data).__name__


def distinct_values(items: list[dict], paths: list[str], limit: int = 50) -> list[str]:
    seen: list[str] = []
    for item in items:
        val = _text(first(item, paths), 128)
        if val and val not in seen:
            seen.append(val)
        if len(seen) >= limit:
            break
    return seen


def status_samples(items: list[dict], status_paths: list[str], id_paths: list[str], per_status: int = 3) -> list[dict]:
    """Each distinct raw status with its count and a few example call or request numbers, for matching against the Towbook screen."""
    out: dict[str, dict] = {}
    for item in items:
        status = _text(first(item, status_paths), 128) or "(none)"
        entry = out.setdefault(status, {"status": status, "count": 0, "examples": []})
        entry["count"] += 1
        ident = _text(first(item, id_paths), 64)
        if ident and len(entry["examples"]) < per_status:
            entry["examples"].append(ident)
    return sorted(out.values(), key=lambda e: -e["count"])
