"""Towbook browser adapter (integration method 3: browser monitoring).

Opens the operator's Towbook pages in headless Chromium and records the JSON responses
those pages already request. It does not click anything inside the app. Every request
the page tries to make with a method other than GET/HEAD/OPTIONS is aborted at the
network layer, so a stray script or UI handler cannot accept, decline, bid on, modify,
assign or cancel a call. The one exception is the login form submit, allowed only to
the configured login URL and only during the login step.

Page URLs and login selectors are configuration because Towbook does not document its
interface. Confirm them with Integration > Test connection before enabling the adapter.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..logging_utils import register_secret
from ..sensitive import scrub
from .base import Adapter, AuthExpired, Kind, MappingError, Snapshot, SourceUnavailable
from .mapping import FieldMapping, as_list, describe_shape, to_record
from .readonly import ALLOWED_METHODS, TOWBOOK_ORIGIN, check_path

log = logging.getLogger(__name__)


@dataclass
class BrowserConfig:
    pages: list[str] = field(default_factory=list)
    offer_paths: list[str] = field(default_factory=lambda: ["/api/callRequests/"])
    call_paths: list[str] = field(default_factory=lambda: ["/api/calls/"])
    login_url: str = ""
    username_selector: str = ""
    password_selector: str = ""
    submit_selector: str = ""
    settle_seconds: float = 4.0
    executable_path: str | None = None


def guard_decision(method: str, url: str, login_phase: bool, login_url: str) -> bool:
    """True when the browser may send this request."""
    if method.upper() in ALLOWED_METHODS:
        return True
    if login_phase and login_url and method.upper() == "POST":
        a, b = urlsplit(url), urlsplit(login_url)
        return (a.scheme, a.netloc, a.path.rstrip("/")) == (b.scheme, b.netloc, b.path.rstrip("/"))
    return False


class TowbookBrowserAdapter(Adapter):
    name = "towbook_browser"

    def __init__(
        self,
        config: BrowserConfig,
        mapping: FieldMapping,
        cookie: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ):
        for p in config.offer_paths + config.call_paths:
            check_path(p)
        for page in config.pages:
            if not page.startswith(TOWBOOK_ORIGIN + "/"):
                raise ValueError("Monitored pages must be on app.towbook.com")
        self.config = config
        self.mapping = mapping
        self._cookie = cookie
        self._username = username
        self._password = password
        for s in (cookie, password):
            register_secret(s)
        self._pw = None
        self._browser = None
        self._context = None
        self._login_phase = False
        self.blocked_requests = 0

    async def _ensure_browser(self):
        if self._context is not None:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise SourceUnavailable("Playwright is not installed; install the 'browser' extra") from exc
        self._pw = await async_playwright().start()
        kwargs: dict[str, Any] = {"headless": True, "args": ["--no-sandbox"]}
        if self.config.executable_path:
            kwargs["executable_path"] = self.config.executable_path
        self._browser = await self._pw.chromium.launch(**kwargs)
        self._context = await self._browser.new_context()
        await self._context.route("**/*", self._route)
        if self._cookie:
            cookies = []
            for part in self._cookie.removeprefix("Cookie:").split(";"):
                if "=" in part:
                    name, value = part.split("=", 1)
                    cookies.append({"name": name.strip(), "value": value.strip(), "domain": "app.towbook.com", "path": "/", "secure": True})
            await self._context.add_cookies(cookies)

    async def _route(self, route, request):
        if guard_decision(request.method, request.url, self._login_phase, self.config.login_url):
            await route.continue_()
        else:
            self.blocked_requests += 1
            log.warning("Blocked %s request from Towbook page (read-only mode)", request.method)
            await route.abort()

    async def _login(self, page) -> None:
        c = self.config
        if not (self._username and self._password and c.login_url and c.username_selector and c.password_selector and c.submit_selector):
            raise AuthExpired("Towbook session expired and browser login is not fully configured")
        self._login_phase = True
        try:
            await page.goto(c.login_url, wait_until="domcontentloaded")
            await page.fill(c.username_selector, self._username)
            await page.fill(c.password_selector, self._password)
            await page.click(c.submit_selector)
            await page.wait_for_load_state("networkidle", timeout=30000)
        finally:
            self._login_phase = False
        if await page.locator(c.password_selector).count() > 0:
            raise AuthExpired("Towbook login was not accepted")

    async def _capture(self) -> dict[str, list[Any]]:
        await self._ensure_browser()
        captured: dict[str, list[Any]] = {}
        page = await self._context.new_page()

        async def on_response(response):
            try:
                if response.request.method != "GET":
                    return
                parts = urlsplit(response.url)
                if f"{parts.scheme}://{parts.netloc}" != TOWBOOK_ORIGIN:
                    return
                try:
                    path = check_path(parts.path)
                except Exception:
                    return
                if response.status in (401, 403):
                    captured.setdefault("__auth__", []).append(response.status)
                    return
                if "json" not in (response.headers.get("content-type") or ""):
                    return
                captured.setdefault(path, []).append(scrub(json.loads(await response.text())))
            except Exception:
                return

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
        try:
            for url in self.config.pages:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                if self.config.password_selector and await page.locator(self.config.password_selector).count() > 0:
                    await self._login(page)
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(int(self.config.settle_seconds * 1000))
        except AuthExpired:
            raise
        except Exception as exc:
            raise SourceUnavailable(f"Browser could not load Towbook: {type(exc).__name__}") from None
        finally:
            await page.close()
        if "__auth__" in captured:
            raise AuthExpired("Towbook rejected the browser session")
        return captured

    def _records(self, kind: Kind, captured: dict[str, list[Any]], paths: list[str]):
        km = self.mapping.offer if kind == Kind.OFFER else self.mapping.call
        out, seen, complete = [], set(), True
        any_seen = False
        for p in paths:
            for payload in captured.get(p.split("?")[0], [])[-1:]:
                any_seen = True
                items = as_list(payload, km.list_keys)
                if items is None:
                    complete = False
                    continue
                for item in items:
                    rec = to_record(kind, item, self.mapping, self.name)
                    if rec is None:
                        complete = False
                    elif rec.source_id not in seen:
                        seen.add(rec.source_id)
                        out.append(rec)
        return out, complete and any_seen

    async def fetch_snapshot(self) -> Snapshot:
        if not self.mapping.validated:
            raise MappingError("Towbook field mapping has not been validated. Run Probe and confirm the mapping first.")
        if not self.config.pages:
            raise MappingError("No Towbook pages are configured for browser monitoring")
        captured = await self._capture()
        offers, oc = self._records(Kind.OFFER, captured, self.config.offer_paths)
        calls, cc = self._records(Kind.CALL, captured, self.config.call_paths)
        return Snapshot(offers=offers, calls=calls, offers_complete=oc, calls_complete=cc)

    async def probe(self) -> list[dict[str, Any]]:
        captured = await self._capture()
        return [
            {"endpoint": path, "ok": True, "responses": len(bodies), "shape": describe_shape(bodies[-1])}
            for path, bodies in captured.items()
        ] or [{"endpoint": "(none)", "ok": False, "error": "The configured pages made no allowlisted JSON requests"}]

    async def check_connection(self) -> dict[str, Any]:
        captured = await self._capture()
        return {"ok": True, "detail": f"Captured {sum(len(v) for v in captured.values())} allowlisted responses", "blocked_writes": self.blocked_requests}

    async def close(self) -> None:
        for obj, method in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass
        self._context = self._browser = self._pw = None
