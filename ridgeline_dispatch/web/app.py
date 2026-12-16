from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, available_timezones

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, or_, select, update

from .. import __version__
from ..adapters.base import Adapter, Kind, OfferStatus, CallStatus
from ..adapters.mapping import FieldMapping
from ..commission import CommissionError, fmt_money, fmt_percent, parse_percent
from ..config import Settings, get_settings
from ..crypto import SecretBox, derive_key
from ..db import Database
from ..engine import SyncEngine
from ..logging_utils import redact
from ..metrics import overview
from ..migrations import migrate
from ..models import AuditLog, Event, OutboxMessage, Record, User
from ..notify.format import clean, status_label
from ..notify.pumble import PumbleClient, validate_webhook_url
from ..security import (
    ROLES, SESSION_COOKIE, SESSION_MAX_AGE, LoginThrottle, SessionSigner, authenticate, can, create_user,
    csrf_ok, hash_password, new_csrf, sees_financials, user_count, validate_password,
)
from ..store import ADAPTERS, CHANNELS, Store, clamp_poll
from ..history import HistoryImporter
from ..workers import OutboxSender, Poller, retention_loop

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
FINANCIAL_FIELDS = ("payout", "company_share", "commission_rate")


@dataclass
class CurrentUser:
    id: int
    username: str
    role: str
    csrf: str


class Services:
    def __init__(self, settings: Settings, db: Database, box: SecretBox, adapter_override: Adapter | None = None):
        self.settings = settings
        self.db = db
        self.box = box
        self.store = Store(db, box)
        self.engine = SyncEngine(self.store)
        self.poller = Poller(self.store, self.engine, adapter_override)
        self.sender = OutboxSender(self.store, self.engine)
        self.history = HistoryImporter(self.store, self.engine, self.poller)
        self.signer = SessionSigner(derive_key(box, "session"))
        self.throttle = LoginThrottle()
        self.stop = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.started_at = datetime.now(timezone.utc)


def create_app(settings: Settings | None = None, db: Database | None = None, box: SecretBox | None = None,
               adapter_override: Adapter | None = None, start_workers: bool | None = None) -> FastAPI:
    settings = settings or get_settings()
    if db is None:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        db = Database(settings.resolved_database_url())
    box = box or SecretBox.from_file(settings.resolved_key_file())
    services = Services(settings, db, box, adapter_override)
    run_workers = settings.start_workers if start_workers is None else start_workers

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        migrate(db.engine)
        services.store.load_all_secrets_for_redaction()
        services.history.mark_interrupted()
        if settings.bootstrap_admin_user and settings.bootstrap_admin_password and user_count(db) == 0:
            create_user(db, settings.bootstrap_admin_user, settings.bootstrap_admin_password, "admin")
            log.info("Created bootstrap admin account %s", settings.bootstrap_admin_user)
        if run_workers:
            services.tasks = [
                asyncio.create_task(services.poller.run(), name="poller"),
                asyncio.create_task(services.sender.run(), name="outbox"),
                asyncio.create_task(retention_loop(services.store, services.stop), name="retention"),
            ]
        log.info("Ridgeline Dispatch %s started", __version__)
        try:
            yield
        finally:
            log.info("Shutting down")
            await services.history.shutdown()
            services.poller.stop()
            services.sender.stop()
            services.stop.set()
            if services.tasks:
                done, pending = await asyncio.wait(services.tasks, timeout=20)
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            await services.poller.close()
            await services.sender.close()
            db.dispose()

    app = FastAPI(title="Ridgeline Dispatch", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = services
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    def tzname() -> str:
        return services.store.get("timezone") or settings.timezone

    def localtime(dt, fmt="%Y-%m-%d %I:%M:%S %p %Z"):
        if dt is None:
            return "—"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(tzname())).strftime(fmt)

    templates.env.filters["lt"] = localtime
    templates.env.filters["money"] = fmt_money
    templates.env.filters["pct"] = fmt_percent
    templates.env.globals["version"] = __version__
    templates.env.globals["status_label"] = status_label

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin:
                o = urlsplit(origin)
                if o.netloc and o.netloc != request.headers.get("host"):
                    return JSONResponse({"detail": "Cross-origin request refused"}, status_code=403)
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'; form-action 'self'"
        response.headers["Cache-Control"] = "no-store"
        return response

    def current_user(request: Request) -> CurrentUser | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        data = services.signer.loads(token)
        if not data:
            return None
        with db.session() as s:
            user = s.get(User, data.get("u"))
            if not user or not user.active or user.session_version != data.get("v"):
                return None
            return CurrentUser(user.id, user.username, user.role, data.get("c", ""))

    class LoginRequired(Exception):
        pass

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        return RedirectResponse("/login", status_code=303)

    def require(role: str):
        def dep(request: Request) -> CurrentUser:
            user = current_user(request)
            if user is None:
                raise LoginRequired()
            if not can(user.role, role):
                raise HTTPException(status_code=403, detail="Your role does not allow this")
            return user
        return dep

    async def form_with_csrf(request: Request, user: CurrentUser) -> dict:
        form = await request.form()
        if not csrf_ok(user.csrf, form.get("csrf")):
            raise HTTPException(status_code=403, detail="Form expired. Reload the page and try again.")
        return dict(form)

    def page(request: Request, name: str, user: CurrentUser | None, **ctx) -> HTMLResponse:
        flash = request.query_params.get("msg")
        error = request.query_params.get("err")
        return templates.TemplateResponse(request, name, {
            "user": user, "fin": bool(user and sees_financials(user.role)), "is_admin": bool(user and user.role == "admin"),
            "flash": clean(flash, 300) if flash else None, "error": clean(error, 300) if error else None,
            "poller": services.poller, **ctx})

    def back(path: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
        from urllib.parse import urlencode
        q = {}
        if msg:
            q["msg"] = msg
        if err:
            q["err"] = err
        return RedirectResponse(path + ("?" + urlencode(q) if q else ""), status_code=303)


    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        db_ok = db.ping()
        p = services.poller
        interval = clamp_poll(services.store.get("poll_interval_seconds")) if db_ok else 10
        stale = False
        if run_workers and p.state != "disabled":
            ref = p.last_poll_at or services.started_at
            stale = datetime.now(timezone.utc) - ref > timedelta(seconds=max(330, interval * 4))
        body = {"database": "ok" if db_ok else "down", "integration": p.state, "poller_stale": stale,
                "consecutive_failures": p.consecutive_failures,
                "last_success_at": p.last_success_at.isoformat() if p.last_success_at else None}
        ready = db_ok and not stale
        body["status"] = "ready" if ready and p.state in ("ok", "disabled", "idle") else ("degraded" if ready else "not_ready")
        return JSONResponse(body, status_code=200 if ready else 503)


    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        return page(request, "login.html", None, no_users=user_count(db) == 0)

    @app.post("/login")
    async def login(request: Request, username: str = Form(""), password: str = Form("")):
        ip = request.client.host if request.client else "unknown"
        key = f"{ip}:{username.strip().lower()}"
        if services.throttle.blocked(key) or services.throttle.blocked(ip):
            return back("/login", err="Too many attempts. Wait a few minutes and try again.")
        user = await asyncio.to_thread(authenticate, db, username, password)
        if user is None:
            services.throttle.fail(key)
            services.throttle.fail(ip)
            services.store.audit(username[:64], "login_failed", f"from {ip}")
            return back("/login", err="Invalid username or password")
        services.throttle.reset(key)
        services.store.audit(user.username, "login", f"from {ip}")
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(SESSION_COOKIE, services.signer.dumps(user.id, user.session_version, new_csrf()),
                        max_age=SESSION_MAX_AGE, httponly=True, samesite="strict", secure=settings.cookie_secure)
        return resp

    @app.post("/logout")
    async def logout(request: Request, user: CurrentUser = Depends(require("viewer"))):
        await form_with_csrf(request, user)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp


    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, user: CurrentUser = Depends(require("viewer"))):
        fin = sees_financials(user.role)
        m = await asyncio.to_thread(overview, db, tzname(), fin)
        with db.session() as s:
            recent = list(s.scalars(select(Event).order_by(Event.id.desc()).limit(15)))
        return page(request, "overview.html", user, m=m, recent=recent, adapter=services.store.get("adapter"),
                    checkpoint=services.store.checkpoint("last_success_at"))

    def scrub(row: Record, fin: bool) -> dict:
        d = {c.name: getattr(row, c.name) for c in Record.__table__.columns}
        if not fin:
            for f in FINANCIAL_FIELDS + ("raw_json",):
                d[f] = None
        return d

    @app.get("/calls", response_class=HTMLResponse)
    async def calls(request: Request, q: str = "", kind: str = "", status: str = "", days: int = 7, page_no: int = 1, imported: str = "",
                    user: CurrentUser = Depends(require("viewer"))):
        fin = sees_financials(user.role)
        q = q.strip()[:100]
        days = max(1, min(int(days or 7), 3650))
        page_no = max(1, int(page_no or 1))
        per = 50
        when = func.coalesce(Record.received_at, Record.first_seen_at)
        conds = [when >= datetime.now(timezone.utc) - timedelta(days=days)]
        if imported == "only":
            conds.append(Record.imported.is_(True))
        elif imported == "hide":
            conds.append(Record.imported.is_(False))
        if kind in ("offer", "call"):
            conds.append(Record.kind == kind)
        if status:
            conds.append(Record.status == status[:32])
        if q:
            like = f"%{q.replace('%', '').replace('_', '')}%"
            conds.append(or_(Record.source_id.ilike(like), Record.call_number.ilike(like), Record.account.ilike(like),
                             Record.pickup.ilike(like), Record.destination.ilike(like), Record.vehicle.ilike(like),
                             Record.driver.ilike(like), Record.service.ilike(like)))
        with db.session() as s:
            total = s.scalar(select(func.count(Record.id)).where(and_(*conds))) or 0
            rows = list(s.scalars(select(Record).where(and_(*conds)).order_by(when.desc()).offset((page_no - 1) * per).limit(per)))
        statuses = sorted({s.value for s in OfferStatus} | {s.value for s in CallStatus})
        return page(request, "calls.html", user, rows=[scrub(r, fin) for r in rows], total=total, q=q, kind=kind,
                    status=status, days=days, page_no=page_no, imported=imported, pages=max(1, (total + per - 1) // per), statuses=statuses)

    @app.get("/calls/{rid}", response_class=HTMLResponse)
    async def call_detail(request: Request, rid: int, user: CurrentUser = Depends(require("viewer"))):
        fin = sees_financials(user.role)
        with db.session() as s:
            row = s.get(Record, rid)
            if row is None:
                raise HTTPException(404, "Not found")
            events = list(s.scalars(select(Event).where(Event.record_id == rid).order_by(Event.id)))
            msgs = list(s.scalars(select(OutboxMessage).where(OutboxMessage.event_id.in_([e.id for e in events])).order_by(OutboxMessage.id))) if events else []
        if not fin:
            msgs = [m for m in msgs if m.audience != "admin"]
        raw = None
        if fin and row.raw_json:
            try:
                raw = json.dumps(json.loads(row.raw_json), indent=2)[:50000]
            except ValueError:
                raw = None
        return page(request, "call_detail.html", user, r=scrub(row, fin), events=events, msgs=msgs, raw=raw)

    @app.get("/events", response_class=HTMLResponse)
    async def events_page(request: Request, status: str = "", user: CurrentUser = Depends(require("dispatcher"))):
        fin = sees_financials(user.role)
        with db.session() as s:
            qry = select(OutboxMessage).order_by(OutboxMessage.id.desc()).limit(200)
            if status in ("pending", "sent", "dead"):
                qry = qry.where(OutboxMessage.status == status)
            if not fin:
                qry = qry.where(OutboxMessage.audience != "admin")
            msgs = list(s.scalars(qry))
            evs = list(s.scalars(select(Event).order_by(Event.id.desc()).limit(100)))
        return page(request, "events.html", user, msgs=msgs, evs=evs, status=status)

    @app.post("/outbox/{mid}/retry")
    async def retry_one(request: Request, mid: int, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        with db.session() as s:
            s.execute(update(OutboxMessage).where(and_(OutboxMessage.id == mid, OutboxMessage.status == "dead"))
                      .values(status="pending", attempts=0, next_attempt_at=datetime.now(timezone.utc)))
        services.store.audit(user.username, "outbox_retry", str(mid))
        return back("/events", msg="Message queued for retry")

    @app.post("/outbox/retry-dead")
    async def retry_dead(request: Request, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        with db.session() as s:
            n = s.execute(update(OutboxMessage).where(OutboxMessage.status == "dead")
                          .values(status="pending", attempts=0, next_attempt_at=datetime.now(timezone.utc))).rowcount
        services.store.audit(user.username, "outbox_retry_all", str(n))
        return back("/events", msg=f"{n} messages queued for retry")


    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, user: CurrentUser = Depends(require("admin"))):
        cfg = services.store.all()
        hooks = {c: services.store.has_secret(f"webhook:{c}") for c in CHANNELS + ["single"]}
        return page(request, "settings.html", user, cfg=cfg, channels=CHANNELS, hooks=hooks)

    @app.post("/settings")
    async def settings_save(request: Request, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        st = services.store
        try:
            pct = parse_percent(form.get("driver_commission_percent", "65"))
        except CommissionError as exc:
            return back("/settings", err=str(exc))
        tz = (form.get("timezone") or "America/Chicago").strip()
        if tz not in available_timezones():
            return back("/settings", err="Unknown timezone")
        try:
            poll = int(form.get("poll_interval_seconds", 10))
            retention = int(form.get("retention_days", 90))
            raw_ret = int(form.get("raw_retention_days", 14))
            window = int(form.get("initial_sync_post_window_minutes", 0))
            attempts = int(form.get("max_send_attempts", 8))
            spacing = float(form.get("send_interval_seconds", 1.0))
        except ValueError:
            return back("/settings", err="Numeric settings must be numbers")
        if not (5 <= poll <= 15):
            return back("/settings", err="Polling interval must be between 5 and 15 seconds")
        if not (1 <= retention <= 3650 and 1 <= raw_ret <= 3650 and 0 <= window <= 1440 and 1 <= attempts <= 50 and 0 <= spacing <= 30):
            return back("/settings", err="A setting is out of range")
        field_name = (form.get("pumble_text_field") or "text").strip()
        if not field_name.isidentifier():
            return back("/settings", err="Pumble text field must be a simple field name")
        old_pct = st.get("driver_commission_percent")
        st.set("driver_commission_percent", format(pct.normalize(), "f"))
        st.set("timezone", tz)
        st.set("poll_interval_seconds", poll)
        st.set("retention_days", retention)
        st.set("raw_retention_days", raw_ret)
        st.set("initial_sync_post_window_minutes", window)
        st.set("max_send_attempts", attempts)
        st.set("send_interval_seconds", spacing)
        st.set("pumble_text_field", field_name)
        st.set("single_channel_mode", form.get("single_channel_mode") == "on")
        st.set("single_channel_audience", "admin" if form.get("single_channel_audience") == "admin" else "driver")
        st.set("channels", {c: {"enabled": form.get(f"enabled_{c}") == "on"} for c in CHANNELS})
        services.store.audit(user.username, "settings_saved", f"driver_commission_percent {old_pct} -> {format(pct.normalize(), 'f')}")
        services.poller.wake()
        return back("/settings", msg="Settings saved")

    @app.post("/settings/webhooks")
    async def webhooks_save(request: Request, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        changed = []
        for c in CHANNELS + ["single"]:
            value = (form.get(f"webhook_{c}") or "").strip()
            if form.get(f"clear_{c}") == "on":
                services.store.set_secret(f"webhook:{c}", None)
                changed.append(f"cleared {c}")
            elif value:
                try:
                    validate_webhook_url(value)
                except ValueError as exc:
                    return back("/settings", err=f"#{c}: {exc}")
                services.store.set_secret(f"webhook:{c}", value)
                changed.append(f"set {c}")
        services.store.audit(user.username, "webhooks_saved", ", ".join(changed))
        return back("/settings", msg="Webhooks saved" if changed else "No webhook changes")


    @app.get("/integration", response_class=HTMLResponse)
    async def integration_page(request: Request, user: CurrentUser = Depends(require("admin"))):
        cfg = services.store.all()
        mapping = cfg.get("towbook_mapping")
        example = Path(__file__).resolve().parents[1] / "adapters" / "mapping_template.json"
        mapping_text = json.dumps(mapping, indent=2) if mapping else (example.read_text() if example.exists() else "{}")
        creds = {k: services.store.has_secret(k) for k in ("towbook_cookie", "towbook_username", "towbook_password")}
        probe = getattr(request.app.state, "last_probe", None)
        return page(request, "integration.html", user, cfg=cfg, adapters=ADAPTERS, mapping_text=mapping_text,
                    creds=creds, probe=probe, channels=CHANNELS + ["single"], is_mock=cfg.get("adapter") == "mock",
                    history=services.history.state(), history_running=services.history.running)

    @app.post("/integration")
    async def integration_save(request: Request, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        st = services.store
        adapter = form.get("adapter", "disabled")
        if adapter not in ADAPTERS:
            return back("/integration", err="Unknown integration method")
        mapping_raw = (form.get("towbook_mapping") or "").strip()
        if mapping_raw:
            try:
                parsed = json.loads(mapping_raw)
                FieldMapping.from_dict(parsed)
            except (ValueError, TypeError) as exc:
                return back("/integration", err=f"Mapping is not valid: {exc}")
            st.set("towbook_mapping", parsed)

        def lines(name):
            return [ln.strip() for ln in (form.get(name) or "").splitlines() if ln.strip()]

        from ..adapters.readonly import ReadOnlyViolation, check_path
        try:
            offer_paths = lines("towbook_offer_paths") or ["/api/callRequests/"]
            call_paths = lines("towbook_call_paths") or ["/api/calls/?view=board"]
            for p in offer_paths + call_paths:
                check_path(p)
        except ReadOnlyViolation as exc:
            return back("/integration", err=str(exc))
        pages = lines("browser_pages")
        if any(not p.startswith("https://app.towbook.com/") for p in pages):
            return back("/integration", err="Browser pages must be https://app.towbook.com/ URLs")
        company = (form.get("towbook_company_id") or "").strip()
        if company and not company.isdigit():
            return back("/integration", err="Company id must be numeric")
        st.set("adapter", adapter)
        st.set("towbook_offer_paths", offer_paths)
        st.set("towbook_call_paths", call_paths)
        st.set("towbook_company_id", company)
        st.set("browser_pages", pages)
        login_url = (form.get("browser_login_url") or "").strip()
        if login_url and not login_url.startswith("https://"):
            return back("/integration", err="Login URL must be https")
        st.set("browser_login_url", login_url)
        for k in ("browser_username_selector", "browser_password_selector", "browser_submit_selector", "browser_executable_path"):
            st.set(k, (form.get(k) or "").strip()[:300])
        st.set("mock_demo", form.get("mock_demo") == "on")
        changed = []
        for k in ("towbook_cookie", "towbook_username", "towbook_password"):
            v = form.get(k) or ""
            if form.get(f"clear_{k}") == "on":
                st.set_secret(k, None)
                changed.append(f"cleared {k}")
            elif v.strip():
                st.set_secret(k, v.strip())
                changed.append(f"set {k}")
        services.store.audit(user.username, "integration_saved", f"adapter={adapter}; {', '.join(changed)}")
        services.poller.invalidate()
        return back("/integration", msg="Integration settings saved")

    async def _with_adapter(fn):
        adapter = await services.poller.current_adapter()
        if adapter is None:
            raise ValueError("Integration is disabled")
        return await fn(adapter)

    @app.post("/integration/test")
    async def integration_test(request: Request, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        try:
            result = await _with_adapter(lambda a: a.check_connection())
            msg = f"Connection OK: {redact(json.dumps(result, default=str))}"
            return back("/integration", msg=msg)
        except Exception as exc:
            return back("/integration", err=f"Connection test failed: {redact(str(exc))}")

    @app.post("/integration/probe")
    async def integration_probe(request: Request, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        try:
            result = await _with_adapter(lambda a: a.probe())
            request.app.state.last_probe = redact(json.dumps(result, indent=2, default=str))
            return back("/integration", msg="Probe finished; results are below")
        except Exception as exc:
            return back("/integration", err=f"Probe failed: {redact(str(exc))}")

    @app.post("/integration/poll-now")
    async def poll_now(request: Request, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        services.poller.wake()
        return back("/integration", msg="Poll requested")

    @app.post("/integration/test-webhook")
    async def test_webhook(request: Request, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        channel = form.get("channel", "")
        if channel not in CHANNELS + ["single"]:
            return back("/integration", err="Unknown channel")
        url = services.store.get_secret(f"webhook:{channel}")
        if not url:
            return back("/integration", err=f"No webhook configured for {channel}")
        client = PumbleClient(text_field=services.store.get("pumble_text_field") or "text")
        try:
            res = await client.send(url, f"[Ridgeline Dispatch] Test message for #{channel}. No action is needed.")
        finally:
            await client.close()
        services.store.audit(user.username, "webhook_test", f"{channel}: {res.status}")
        if res.ok:
            return back("/integration", msg=f"Pumble accepted the test message for {channel} (HTTP {res.status}). Check the channel.")
        return back("/integration", err=f"Test message for {channel} failed: {res.error}")

    @app.post("/integration/history/{action}")
    async def history_action(request: Request, action: str, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        st = services.store
        try:
            if action == "start":
                start = date.fromisoformat(form.get("history_start", ""))
                end = date.fromisoformat(form.get("history_end", ""))
                fmt = (form.get("history_date_format") or "%m/%d/%Y").strip()
                try:
                    sample = date(2026, 1, 31).strftime(fmt)
                except ValueError:
                    sample = ""
                if "%" not in fmt or not sample or len(fmt) > 20:
                    return back("/integration", err="Date format must be a strftime pattern such as %m/%d/%Y")
                window = int(form.get("history_window_days") or 7)
                threshold = int(form.get("history_split_threshold") or 100)
                if not (1 <= window <= 31 and 10 <= threshold <= 100000):
                    return back("/integration", err="Window must be 1-31 days and the split threshold at least 10")
                st.set("history_date_format", fmt)
                st.set("history_window_days", window)
                st.set("history_split_threshold", threshold)
                await services.poller.current_adapter()
                services.history.start(start, end)
                services.store.audit(user.username, "history_import_started", f"{start} to {end}")
                return back("/integration", msg="History import started. Calls are stored without posting to Pumble.")
            if action == "resume":
                services.history.resume()
                return back("/integration", msg="History import resumed")
            if action == "stop":
                services.history.stop()
                return back("/integration", msg="Stopping the history import after the current request")
        except ValueError as exc:
            return back("/integration", err=str(exc))
        except Exception as exc:
            return back("/integration", err=f"Could not start the import: {redact(str(exc))}")
        return back("/integration", err="Unknown action")

    @app.post("/integration/mock/{action}")
    async def mock_action(request: Request, action: str, user: CurrentUser = Depends(require("admin"))):
        await form_with_csrf(request, user)
        adapter = await services.poller.current_adapter()
        from ..adapters.mock import MockAdapter
        if not isinstance(adapter, MockAdapter):
            return back("/integration", err="Mock controls work only with the mock adapter")
        offers = [r for r in adapter._offers.values()]
        latest = offers[-1] if offers else None
        if action == "add_offer":
            adapter.add_offer()
        elif action == "add_offer_no_payout":
            adapter.add_offer(payout=None)
        elif action in ("accept", "award", "not_award", "decline", "expire") and latest:
            status = {"accept": OfferStatus.ACCEPTED, "award": OfferStatus.AWARDED, "not_award": OfferStatus.NOT_AWARDED,
                      "decline": OfferStatus.DECLINED, "expire": OfferStatus.EXPIRED}[action]
            adapter.set_offer_status(latest.source_id, status)
            if action == "award":
                adapter.add_call(linked_offer=latest.source_id, manual=False)
        elif action == "payout_change" and latest:
            from decimal import Decimal
            current = latest.payout or Decimal("100.00")
            adapter.set_payout(Kind.OFFER, latest.source_id, current + Decimal("15.25"))
        elif action == "manual_call":
            adapter.add_call(manual=True)
        elif action == "toggle_auth":
            adapter.fail_auth = not adapter.fail_auth
        elif action == "network_blip":
            adapter.fail_network = 4
        else:
            return back("/integration", err="Nothing to act on")
        services.poller.wake()
        return back("/integration", msg=f"Mock action '{action}' applied")


    @app.get("/users", response_class=HTMLResponse)
    async def users_page(request: Request, user: CurrentUser = Depends(require("admin"))):
        with db.session() as s:
            users = list(s.scalars(select(User).order_by(User.username)))
            audit = list(s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(50)))
        return page(request, "users.html", user, users=users, roles=ROLES, audit=audit)

    @app.post("/users")
    async def users_create(request: Request, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        try:
            await asyncio.to_thread(create_user, db, form.get("username", ""), form.get("password", ""), form.get("role", "viewer"))
        except ValueError as exc:
            return back("/users", err=str(exc))
        services.store.audit(user.username, "user_created", f"{form.get('username')} ({form.get('role')})")
        return back("/users", msg="User created")

    @app.post("/users/{uid}")
    async def users_update(request: Request, uid: int, user: CurrentUser = Depends(require("admin"))):
        form = await form_with_csrf(request, user)
        role = form.get("role")
        with db.session() as s:
            target = s.get(User, uid)
            if target is None:
                raise HTTPException(404)
            if role in ROLES:
                if target.id == user.id and role != "admin":
                    return back("/users", err="You cannot remove your own admin role")
                target.role = role
            active = form.get("active") == "on"
            if target.id == user.id and not active:
                return back("/users", err="You cannot deactivate yourself")
            target.active = active
            pw = form.get("new_password") or ""
            if pw:
                try:
                    target.password_hash = hash_password(pw)
                except ValueError as exc:
                    return back("/users", err=str(exc))
            target.session_version += 1
            name = target.username
        services.store.audit(user.username, "user_updated", name)
        return back("/users", msg="User updated")

    @app.get("/account", response_class=HTMLResponse)
    async def account_page(request: Request, user: CurrentUser = Depends(require("viewer"))):
        return page(request, "account.html", user)

    @app.post("/account")
    async def account_save(request: Request, user: CurrentUser = Depends(require("viewer"))):
        form = await form_with_csrf(request, user)
        if not await asyncio.to_thread(authenticate, db, user.username, form.get("current_password", "")):
            return back("/account", err="Current password is incorrect")
        try:
            validate_password(form.get("new_password", ""))
        except ValueError as exc:
            return back("/account", err=str(exc))
        with db.session() as s:
            u = s.get(User, user.id)
            u.password_hash = hash_password(form["new_password"])
            u.session_version += 1
        services.store.audit(user.username, "password_changed", "")
        return back("/login", msg="Password changed. Sign in again.")

    @app.get("/api/overview")
    async def api_overview(user: CurrentUser = Depends(require("viewer"))):
        m = await asyncio.to_thread(overview, db, tzname(), sees_financials(user.role))
        out: dict[str, Any] = {k: (format(v, "f") if hasattr(v, "quantize") else v) for k, v in m.items()}
        out["integration"] = services.poller.state
        return out

    return app
