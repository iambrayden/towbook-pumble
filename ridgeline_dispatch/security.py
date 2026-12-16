from __future__ import annotations

import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func, select

from .db import Database
from .models import User

ROLES = ("admin", "dispatcher", "viewer")
ROLE_RANK = {"viewer": 0, "dispatcher": 1, "admin": 2}
SESSION_COOKIE = "rd_session"
SESSION_MAX_AGE = 12 * 3600

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("not-a-real-password")


def hash_password(password: str) -> str:
    validate_password(password)
    return _hasher.hash(password)


def validate_password(password: str) -> None:
    if not password or len(password) < 12:
        raise ValueError("Passwords must be at least 12 characters")
    if len(password) > 256:
        raise ValueError("Password is too long")


def verify_password(stored: str | None, password: str) -> bool:
    try:
        return _hasher.verify(stored or _DUMMY_HASH, password) and stored is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def can(role: str, needed: str) -> bool:
    return ROLE_RANK.get(role, -1) >= ROLE_RANK[needed]


def sees_financials(role: str) -> bool:
    return role == "admin"


class SessionSigner:
    def __init__(self, secret: str):
        self._s = URLSafeTimedSerializer(secret, salt="ridgeline-session")

    def dumps(self, user_id: int, version: int, csrf: str) -> str:
        return self._s.dumps({"u": user_id, "v": version, "c": csrf})

    def loads(self, token: str) -> dict | None:
        try:
            return self._s.loads(token, max_age=SESSION_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None


def new_csrf() -> str:
    return secrets.token_urlsafe(32)


def csrf_ok(expected: str | None, provided: str | None) -> bool:
    return bool(expected and provided and hmac.compare_digest(expected, provided))


class LoginThrottle:
    def __init__(self, max_attempts: int = 5, window: int = 300):
        self.max_attempts = max_attempts
        self.window = window
        self._hits: dict[str, deque] = defaultdict(deque)

    def blocked(self, key: str) -> bool:
        q = self._hits[key]
        now = time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        return len(q) >= self.max_attempts

    def fail(self, key: str) -> None:
        self._hits[key].append(time.monotonic())

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


def create_user(db: Database, username: str, password: str, role: str) -> User:
    username = (username or "").strip()
    if not username or len(username) > 64 or not all(ch.isalnum() or ch in "._-@" for ch in username):
        raise ValueError("Usernames may use letters, digits and . _ - @ (up to 64 characters)")
    if role not in ROLES:
        raise ValueError("Unknown role")
    with db.session() as s:
        if s.scalar(select(User).where(func.lower(User.username) == username.lower())):
            raise ValueError("That username already exists")
        user = User(username=username, password_hash=hash_password(password), role=role, active=True)
        s.add(user)
        s.flush()
        return user


def authenticate(db: Database, username: str, password: str) -> User | None:
    with db.session() as s:
        user = s.scalar(select(User).where(func.lower(User.username) == (username or "").strip().lower()))
        ok = verify_password(user.password_hash if user else None, password or "")
        if not user or not ok or not user.active:
            return None
        user.last_login_at = datetime.now(timezone.utc)
        return user


def user_count(db: Database) -> int:
    with db.session() as s:
        return s.scalar(select(func.count(User.id))) or 0
