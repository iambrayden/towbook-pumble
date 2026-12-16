"""One-off import of past Towbook calls into the call history. Nothing is posted to Pumble."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone

from .adapters.base import AdapterError, AuthExpired, MappingError, SourceUnavailable
from .engine import import_history

log = logging.getLogger(__name__)
CHECKPOINT = "history_import"
MAX_RANGE_DAYS = 3660


def plan_windows(start: date, end: date, days: int) -> list[list[str]]:
    """Windows overlap by one day, so a search whose end date is exclusive still covers every day."""
    out = []
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=days), end)
        out.append([cur.isoformat(), stop.isoformat()])
        if stop >= end:
            break
        cur = stop
    return out


class HistoryImporter:
    def __init__(self, store, engine, poller):
        self.store = store
        self.engine = engine
        self.poller = poller
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    def state(self) -> dict:
        raw = self.store.checkpoint(CHECKPOINT)
        return json.loads(raw) if raw else {"status": "idle"}

    def _save(self, st: dict) -> None:
        st["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.store.set_checkpoint(CHECKPOINT, json.dumps(st))

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def mark_interrupted(self) -> None:
        st = self.state()
        if st.get("status") == "running":
            st["status"] = "interrupted"
            st["message"] = "The service restarted during the import. Press Resume to continue where it stopped."
            self._save(st)

    def start(self, start: date, end: date) -> None:
        if self.running:
            raise ValueError("An import is already running")
        if end < start:
            raise ValueError("End date is before start date")
        if (end - start).days > MAX_RANGE_DAYS:
            raise ValueError("Import at most ten years at a time")
        days = max(1, min(int(self.store.get("history_window_days") or 7), 31))
        st = {"status": "running", "start": start.isoformat(), "end": end.isoformat(),
              "pending": plan_windows(start, end, days), "done_windows": 0, "inserted": 0, "skipped": 0,
              "items_seen": 0, "splits": 0, "recent": [], "message": ""}
        self._save(st)
        self._launch()

    def resume(self) -> None:
        if self.running:
            raise ValueError("An import is already running")
        st = self.state()
        if not st.get("pending"):
            raise ValueError("There is nothing to resume")
        st["status"] = "running"
        st["message"] = ""
        self._save(st)
        self._launch()

    def stop(self) -> None:
        self._stop.set()

    def _launch(self) -> None:
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="history-import")

    async def _run(self) -> None:
        st = self.state()
        threshold = max(10, int(self.store.get("history_split_threshold") or 100))
        pause = max(0.0, float(self.store.get("history_pause_seconds") or 0))
        failures = 0
        while st["pending"]:
            if self._stop.is_set():
                st["status"] = "stopped"
                st["message"] = "Stopped by an admin. Press Resume to continue."
                self._save(st)
                return
            a, b = (date.fromisoformat(x) for x in st["pending"][0])
            try:
                adapter = await self.poller.current_adapter()
                if adapter is None:
                    raise MappingError("The integration is disabled")
                records, count = await adapter.search_calls(a, b)
            except AuthExpired as exc:
                st["status"] = "paused"
                st["message"] = f"Towbook sign-in needed: {exc}. Renew the session, then press Resume."
                self._save(st)
                return
            except (SourceUnavailable, OSError) as exc:
                failures += 1
                if failures >= 5:
                    st["status"] = "paused"
                    st["message"] = f"Towbook kept failing: {exc}. Press Resume to try again."
                    self._save(st)
                    return
                await self._sleep(min(120.0, 5.0 * 2 ** failures))
                continue
            except (MappingError, AdapterError) as exc:
                st["status"] = "failed"
                st["message"] = str(exc)
                self._save(st)
                return
            except Exception:
                log.exception("History import failed")
                st["status"] = "failed"
                st["message"] = "Unexpected error; see the service log"
                self._save(st)
                return
            failures = 0
            if count >= threshold and b > a:
                mid = a + (b - a) // 2
                st["pending"][0:1] = [[a.isoformat(), mid.isoformat()], [mid.isoformat(), b.isoformat()]]
                st["splits"] += 1
                self._save(st)
                continue
            inserted, skipped = await asyncio.to_thread(import_history, self.engine, records)
            st["pending"].pop(0)
            st["done_windows"] += 1
            st["inserted"] += inserted
            st["skipped"] += skipped
            st["items_seen"] += count
            note = {"from": a.isoformat(), "to": b.isoformat(), "items": count, "new": inserted}
            if count >= threshold:
                note["warning"] = "single day at or above the split threshold; Towbook may have capped the results"
            st["recent"] = ([note] + st["recent"])[:15]
            self._save(st)
            await self._sleep(pause)
        st["status"] = "finished"
        st["message"] = f"Imported {st['inserted']} calls from {st['start']} to {st['end']}."
        self._save(st)
        log.info("History import finished: %s new, %s already known", st["inserted"], st["skipped"])

    async def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def shutdown(self) -> None:
        if self.running:
            self._stop.set()
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()
