"""Read-only guard shared by the live Towbook adapters.

Only GET is ever sent, only to app.towbook.com, and only to paths on this allowlist.
The paths come from the unofficial ZRApps/towbook-mcp project (observed browser XHR
names). They are not documented by Towbook and are treated as unverified until the
operator confirms them with the Probe tool.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

TOWBOOK_ORIGIN = "https://app.towbook.com"

READ_PATHS_EXACT = {
    "/api/callRequests/",
    "/api/calls/",
    "/api/calls/search",
    "/api/calls/completed",
    "/api/calls/cancelled",
    "/api/calls/Current",
    "/api/companydispatchstatuses",
    "/api/eventnotifications",
}
READ_PATHS_PATTERN = [
    re.compile(r"^/api/callRequests/\d+/details$"),
    re.compile(r"^/api/calls/\d+$"),
]

ALLOWED_METHODS = {"GET", "HEAD", "OPTIONS"}


class ReadOnlyViolation(RuntimeError):
    pass


def check_path(path: str) -> str:
    if not isinstance(path, str) or ".." in path or "\\" in path or "\x00" in path:
        raise ReadOnlyViolation("Refused path")
    clean = path.split("?", 1)[0]
    if clean in READ_PATHS_EXACT:
        return clean
    stripped = clean.rstrip("/")
    if any(p.match(stripped) for p in READ_PATHS_PATTERN):
        return stripped
    raise ReadOnlyViolation(f"Path {clean} is not on the read-only allowlist")


def check_request(method: str, url: str) -> None:
    if method.upper() not in ALLOWED_METHODS:
        raise ReadOnlyViolation(f"Method {method} refused: integration is read-only")
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != TOWBOOK_ORIGIN:
        raise ReadOnlyViolation("Host refused")
    check_path(parts.path)


def is_allowed_api_url(url: str) -> bool:
    try:
        check_request("GET", url)
        return True
    except ReadOnlyViolation:
        return False
