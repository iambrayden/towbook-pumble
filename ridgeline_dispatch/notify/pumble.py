"""Pumble incoming-webhook sender.

The request is a JSON POST with the message under a single text field ("text" by
default, configurable in Settings). This shape could not be checked against Pumble's
documentation from the build environment; confirm it with Integration > Send test
message before relying on it. Webhook URLs are secrets and are never logged.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from ..logging_utils import register_secret


@dataclass
class SendResult:
    ok: bool
    status: int | None
    retryable: bool
    error: str | None = None
    retry_after: float | None = None


def validate_webhook_url(url: str) -> str:
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError("Webhook URL must be an https:// URL")
    if any(ch.isspace() for ch in url):
        raise ValueError("Webhook URL must not contain spaces")
    return url


class PumbleClient:
    def __init__(self, text_field: str = "text", timeout: float = 15.0, transport: httpx.AsyncBaseTransport | None = None):
        self.text_field = text_field or "text"
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport)

    async def send(self, webhook_url: str, text: str) -> SendResult:
        register_secret(webhook_url)
        try:
            resp = await self._client.post(webhook_url, json={self.text_field: text}, headers={"Content-Type": "application/json"})
        except httpx.TimeoutException:
            return SendResult(False, None, True, "Timed out posting to Pumble")
        except httpx.HTTPError as exc:
            return SendResult(False, None, True, f"Network error posting to Pumble ({type(exc).__name__})")
        if 200 <= resp.status_code < 300:
            return SendResult(True, resp.status_code, False)
        retry_after = None
        if resp.headers.get("Retry-After"):
            try:
                retry_after = float(resp.headers["Retry-After"])
            except ValueError:
                retry_after = None
        retryable = resp.status_code == 429 or resp.status_code >= 500 or resp.status_code == 408
        return SendResult(False, resp.status_code, retryable, f"Pumble returned HTTP {resp.status_code}", retry_after)

    async def close(self) -> None:
        await self._client.aclose()
