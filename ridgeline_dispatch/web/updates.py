"""Dashboard side of self-updates.

The web app never runs git or the installer itself: it runs as an unprivileged user with
a read-only view of the system. It writes a one-word request file into its data folder;
ridgeline-update.path (installed by deploy/install.sh) sees it and starts the root
ridgeline-update.service, which writes its status where the app can read it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from ..logging_utils import redact
from ..security import csrf_ok

RUNNING = {"checking", "updating"}
STALE_AFTER = timedelta(minutes=40)
LOG_LINES = 120


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        try:
            dt = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_status(update_dir: Path) -> dict[str, Any] | None:
    try:
        with open(update_dir / "status.json") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("at", "checked_at", "updated_at", "committed"):
        data[key] = parse_time(data.get(key))
    pending = data.get("pending")
    data["pending"] = [
        {"commit": str(p.get("commit", ""))[:12], "subject": str(p.get("subject", ""))[:200], "date": parse_time(p.get("date"))}
        for p in pending if isinstance(p, dict)
    ] if isinstance(pending, list) else []
    if data.get("state") in RUNNING and data["at"] and datetime.now(timezone.utc) - data["at"] > STALE_AFTER:
        data["state"] = "stale"
    return data


def read_log(update_dir: Path) -> str | None:
    try:
        with open(update_dir / "update.log", errors="replace") as f:
            lines = f.readlines()[-LOG_LINES:]
    except OSError:
        return None
    return redact("".join(lines)) if lines else None


def write_request(data_dir: Path, action: str) -> None:
    target = data_dir / "update-request"
    tmp = data_dir / "update-request.tmp"
    with open(tmp, "w") as f:
        f.write(action)
    os.replace(tmp, target)


def request_age(data_dir: Path) -> timedelta | None:
    try:
        mtime = (data_dir / "update-request").stat().st_mtime
    except OSError:
        return None
    return datetime.now(timezone.utc) - datetime.fromtimestamp(mtime, timezone.utc)


def register(app: FastAPI, h: SimpleNamespace) -> None:
    require = h.require
    update_dir: Path = h.settings.update_dir
    data_dir: Path = h.settings.data_dir

    @app.get("/updates", response_class=HTMLResponse)
    async def updates_page(request: Request, user=Depends(require("admin"))):
        status = read_status(update_dir)
        age = request_age(data_dir)
        waiting = age is not None
        no_service = waiting and age > timedelta(minutes=2)
        installed = update_dir.is_dir()
        running = waiting or bool(status and status.get("state") in RUNNING)
        return h.page(request, "updates.html", user, status=status, log=read_log(update_dir), installed=installed,
                      waiting=waiting and not no_service, no_service=no_service, running=running and not no_service)

    async def queue(request: Request, user, action: str):
        form = await request.form()
        if not csrf_ok(user.csrf, form.get("csrf")):
            raise HTTPException(status_code=403, detail="Form expired. Reload the page and try again.")
        status = read_status(update_dir)
        if status and status.get("state") in RUNNING:
            return h.back("/updates", err="An update job is already running. Wait for it to finish.")
        if request_age(data_dir) is not None:
            return h.back("/updates", err="A request is already waiting for the update service.")
        try:
            write_request(data_dir, action)
        except OSError:
            return h.back("/updates", err="Could not write the update request to the data folder.")
        h.services.store.audit(user.username, f"update_{action}_requested", "")
        msg = "Checking GitHub for updates" if action == "check" else "Update started. The dashboard restarts near the end; this page refreshes on its own."
        return h.back("/updates", msg=msg)

    @app.post("/updates/check")
    async def updates_check(request: Request, user=Depends(require("admin"))):
        return await queue(request, user, "check")

    @app.post("/updates/install")
    async def updates_install(request: Request, user=Depends(require("admin"))):
        return await queue(request, user, "update")

