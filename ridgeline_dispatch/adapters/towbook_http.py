"""Towbook session adapter (integration method 2: authorized read-only access).

Uses an existing Towbook web session cookie that the account owner copies from their
own logged-in browser, the method described by the unofficial ZRApps/towbook-mcp
project. Towbook does not document these endpoints; see docs/towbook-integration.md.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from ..logging_utils import register_secret
from ..sensitive import scrub
from .base import Adapter, AuthExpired, Kind, MappingError, Snapshot, SourceUnavailable
from .mapping import (
    FieldMapping, as_list, attribute_summary, describe_shape, distinct_values, payout_text_check, status_samples, to_record,
)
from .readonly import TOWBOOK_ORIGIN, check_path, check_request

log = logging.getLogger(__name__)

DEFAULT_OFFER_PATHS = ["/api/callRequests/"]
DEFAULT_CALL_PATHS = ["/api/calls/?view=board"]
CANDIDATE_PATHS = ["/api/calls/completed", "/api/calls/cancelled", "/api/calls/Current", "/api/companydispatchstatuses"]


def looks_like_login(text: str) -> bool:
    if not text:
        return False
    lowered = text[:20000].lower()
    return ("<form" in lowered and "login" in lowered) or 'type="password"' in lowered or "name=\"password\"" in lowered


class TowbookSessionAdapter(Adapter):
    name = "towbook_session"

    def __init__(
        self,
        cookie: str,
        mapping: FieldMapping,
        offer_paths: list[str] | None = None,
        call_paths: list[str] | None = None,
        company_id: str | None = None,
        history_date_format: str = "%m/%d/%Y",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not cookie or not cookie.strip():
            raise AuthExpired("No Towbook session cookie is configured")
        self._cookie = cookie.strip().removeprefix("Cookie:").strip()
        register_secret(self._cookie)
        for part in self._cookie.split(";"):
            if "=" in part:
                register_secret(part.split("=", 1)[1].strip())
        self.mapping = mapping
        self.offer_paths = offer_paths or DEFAULT_OFFER_PATHS
        self.call_paths = call_paths or DEFAULT_CALL_PATHS
        for p in self.offer_paths + self.call_paths:
            check_path(p)
        self.company_id = company_id
        self.offer_capture: dict[str, Any] | None = None
        self.history_date_format = history_date_format or "%m/%d/%Y"
        self._client = httpx.AsyncClient(
            base_url=TOWBOOK_ORIGIN,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={"Accept": "application/json, text/plain, */*", "X-Requested-With": "XMLHttpRequest"},
        )

    async def _get(self, path_with_query: str) -> Any:
        url = f"{TOWBOOK_ORIGIN}{path_with_query}"
        check_request("GET", url)
        headers = {"Cookie": self._cookie}
        if self.company_id:
            headers["X-Company"] = str(self.company_id)
        try:
            resp = await self._client.get(path_with_query, headers=headers)
        except httpx.TimeoutException:
            raise SourceUnavailable(f"Towbook timed out on {path_with_query.split('?')[0]}") from None
        except httpx.HTTPError:
            raise SourceUnavailable(f"Towbook request failed for {path_with_query.split('?')[0]}") from None
        path = path_with_query.split("?")[0]
        if 300 <= resp.status_code < 400:
            raise AuthExpired(f"Towbook redirected {path} ({resp.status_code}); the session has likely expired")
        if resp.status_code in (401, 403):
            raise AuthExpired(f"Towbook rejected {path} ({resp.status_code}); refresh the session cookie")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise SourceUnavailable(f"Towbook returned {resp.status_code} for {path}")
        if resp.status_code >= 400:
            raise SourceUnavailable(f"Towbook returned {resp.status_code} for {path}")
        text = resp.text
        if looks_like_login(text):
            raise AuthExpired(f"Towbook returned a login page for {path}; refresh the session cookie")
        if not text.strip():
            return None
        try:
            return scrub(json.loads(text))
        except ValueError:
            raise MappingError(f"Towbook {path} did not return JSON") from None

    async def _collect(self, kind: Kind, paths: list[str]) -> tuple[list, bool]:
        km = self.mapping.offer if kind == Kind.OFFER else self.mapping.call
        records = []
        complete = True
        seen = set()
        for path in paths:
            data = await self._get(path)
            items = as_list(data, km.list_keys)
            if kind == Kind.OFFER and (items or (items is None and data)):
                self._capture_offer(path, data, items)
            if items is None:
                complete = False
                log.warning("Towbook %s response had no list under the configured keys", path.split("?")[0])
                continue
            for item in items:
                rec = to_record(kind, item, self.mapping, self.name)
                if rec is None:
                    complete = False
                    continue
                if rec.source_id in seen:
                    continue
                seen.add(rec.source_id)
                records.append(rec)
        return records, complete

    def _capture_offer(self, path: str, data: Any, items: list | None) -> None:
        mapped = 0
        for item in items or []:
            if to_record(Kind.OFFER, item, self.mapping, self.name) is not None:
                mapped += 1
        self.offer_capture = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "endpoint": path,
            "items": len(items) if items is not None else None,
            "mapped": mapped,
            "shape": describe_shape(data, max_depth=6),
            "sample": items[0] if items else (data if isinstance(data, dict) else None),
        }

    async def fetch_snapshot(self) -> Snapshot:
        if not self.mapping.validated:
            raise MappingError("Towbook field mapping has not been validated. Run Probe and confirm the mapping first.")
        offers, offers_complete = await self._collect(Kind.OFFER, self.offer_paths)
        calls, calls_complete = await self._collect(Kind.CALL, self.call_paths)
        return Snapshot(offers=offers, calls=calls, offers_complete=offers_complete, calls_complete=calls_complete)

    def _search_path(self, start: date, end: date) -> str:
        query = urlencode({"startDate": start.strftime(self.history_date_format), "endDate": end.strftime(self.history_date_format)})
        return f"/api/calls/search?{query}"

    async def search_calls(self, start: date, end: date) -> tuple[list, int]:
        if not self.mapping.validated:
            raise MappingError("Towbook field mapping has not been validated. Run Probe and confirm the mapping first.")
        data = await self._get(self._search_path(start, end))
        items = as_list(data, self.mapping.call.list_keys)
        if items is None:
            raise MappingError("Towbook call search did not return a list under the configured call list keys")
        records = [r for r in (to_record(Kind.CALL, item, self.mapping, self.name) for item in items) if r is not None]
        return records, len(items)

    async def check_connection(self) -> dict[str, Any]:
        data = await self._get("/api/companydispatchstatuses")
        count = len(data) if isinstance(data, list) else None
        return {"ok": True, "detail": "Session accepted by Towbook", "dispatch_statuses": count}

    async def probe(self) -> list[dict[str, Any]]:
        results = []
        for kind, paths in ((Kind.OFFER, self.offer_paths), (Kind.CALL, self.call_paths)):
            km = self.mapping.offer if kind == Kind.OFFER else self.mapping.call
            for path in paths:
                entry: dict[str, Any] = {"endpoint": path, "kind": kind.value}
                try:
                    data = await self._get(path)
                    entry["ok"] = True
                    entry["shape"] = describe_shape(data)
                    items = as_list(data, km.list_keys) or []
                    entry["items"] = len(items)
                    entry["status_values"] = distinct_values(items, km.fields.get("status", []))
                    entry["status_samples"] = status_samples(
                        items, km.fields.get("status", []), km.fields.get("call_number", []) + km.fields.get("source_id", []))
                    entry["attribute_ids"] = attribute_summary(items)
                    if self.mapping.payout_from_text and km.fields.get("payout"):
                        entry["payout_text_check"] = payout_text_check(items, km.fields["payout"])
                except Exception as exc:
                    entry["ok"] = False
                    entry["error"] = str(exc)
                results.append(entry)
        today = date.today()
        formats = [self.history_date_format] + [f for f in ("%m/%d/%Y", "%Y-%m-%d") if f != self.history_date_format]
        for fmt in formats:
            entry = {"endpoint": "/api/calls/search", "kind": "history search (last 30 days)", "date_format": fmt,
                     "configured": fmt == self.history_date_format}
            try:
                saved, self.history_date_format = self.history_date_format, fmt
                try:
                    data = await self._get(self._search_path(today - timedelta(days=30), today))
                finally:
                    self.history_date_format = saved
                items = as_list(data, self.mapping.call.list_keys)
                entry["ok"] = True
                entry["items"] = len(items) if items is not None else None
                if items:
                    entry["status_samples"] = status_samples(
                        items, self.mapping.call.fields.get("status", []),
                        self.mapping.call.fields.get("call_number", []) + self.mapping.call.fields.get("source_id", []))
                    entry["received_at_parsed"] = sum(
                        1 for it in items if (rec := to_record(Kind.CALL, it, self.mapping, self.name)) and rec.received_at)
                else:
                    entry["shape"] = describe_shape(data, max_depth=2)
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            results.append(entry)
        configured = {p.split("?")[0] for p in self.offer_paths + self.call_paths}
        for path in CANDIDATE_PATHS:
            if path in configured:
                continue
            entry = {"endpoint": path, "kind": "candidate (not polled)"}
            try:
                data = await self._get(path)
                items = as_list(data, self.mapping.call.list_keys)
                entry["ok"] = True
                entry["items"] = len(items) if items is not None else None
                entry["shape"] = describe_shape(data, max_depth=4)
                if items and path.startswith("/api/calls/"):
                    entry["status_samples"] = status_samples(
                        items, self.mapping.call.fields.get("status", []),
                        self.mapping.call.fields.get("call_number", []) + self.mapping.call.fields.get("source_id", []))
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            results.append(entry)
        return results

    async def close(self) -> None:
        await self._client.aclose()

