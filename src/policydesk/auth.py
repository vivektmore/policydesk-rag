"""API keys for write endpoints and in-memory limits per caller and per day."""

import hashlib
import math
import secrets
import threading
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from policydesk.db import ApiKey
from policydesk.errors import ConflictError

KEY_PREFIX = "pdk_"
WINDOW_SECONDS = 60.0


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def parse_bearer(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


def create_api_key(
    session: Session,
    name: str,
    now: datetime,
    key: str | None = None,
) -> str:
    """Store SHA-256 hash of a new API key and return the plaintext once."""
    plain = key if key is not None else generate_key()
    digest = hash_key(plain)
    existing = session.scalars(select(ApiKey).where(ApiKey.key_hash == digest)).first()
    if existing is not None:
        if existing.name != name:
            raise ConflictError("this API key is already registered under a different name")
        return plain
    session.add(ApiKey(name=name, key_hash=digest, created_at=now))
    session.flush()
    return plain


def verify_api_key(session: Session, presented: str) -> str | None:
    """Return the key's actor name if active, or None if unknown/revoked."""
    row = session.scalars(
        select(ApiKey).where(ApiKey.key_hash == hash_key(presented), ApiKey.revoked_at.is_(None))
    ).first()
    return row.name if row is not None else None


class RateLimiter:
    """Fixed 60s window rate limiter per client key (matches single-replica deployment)."""

    def __init__(self, limit_per_minute: int) -> None:
        self._limit = limit_per_minute
        self._windows: dict[str, tuple[float, int]] = {}
        # Sync routes run on the threadpool, so concurrent requests share this state.
        self._lock = threading.Lock()

    def allow(self, key: str, now: float) -> bool:
        with self._lock:
            self._prune_expired(now)
            start, count = self._windows.get(key, (now, 0))
            if now - start >= WINDOW_SECONDS:
                start, count = now, 0
            if count >= self._limit:
                self._windows[key] = (start, count)
                return False
            self._windows[key] = (start, count + 1)
            return True

    def retry_after(self, key: str, now: float) -> int:
        with self._lock:
            start, _ = self._windows.get(key, (now, 0))
        return max(1, math.ceil(start + WINDOW_SECONDS - now))

    def _prune_expired(self, now: float) -> None:
        if len(self._windows) > 1024:
            expired = [
                k for k, (start, _) in self._windows.items() if now - start >= WINDOW_SECONDS
            ]
            for k in expired:
                self._windows.pop(k, None)


class DailyLimit:
    """Counts questions from every caller together; starts again at 00:00 UTC or on restart."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._day: date | None = None
        self._count = 0
        self._lock = threading.Lock()

    def allow(self, now: datetime) -> bool:
        today = now.astimezone(UTC).date()
        with self._lock:
            if self._day != today:
                self._day, self._count = today, 0
            if self._count >= self._limit:
                return False
            self._count += 1
            return True

    @staticmethod
    def retry_after(now: datetime) -> int:
        utc = now.astimezone(UTC)
        midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return max(1, math.ceil((midnight - utc).total_seconds()))
