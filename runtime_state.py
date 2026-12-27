"""Small thread-safe state primitives used by the kiosk runtime."""

import threading
from contextlib import contextmanager


class UploadClaims:
    """Exclusive ownership of session uploads across foreground and retries."""

    def __init__(self):
        self._session_ids = set()
        self._lock = threading.Lock()

    def claim(self, session_id):
        with self._lock:
            if session_id in self._session_ids:
                return False
            self._session_ids.add(session_id)
            return True

    def release(self, session_id):
        with self._lock:
            self._session_ids.discard(session_id)

    def contains(self, session_id):
        with self._lock:
            return session_id in self._session_ids


@contextmanager
def claimed_current_record(session_id, claims, load_records):
    """Claim a retry candidate and re-read it after ownership is acquired.

    The caller's original queue snapshot may be stale because a foreground
    upload completed while the retry thread waited. Yielding ``None`` in that
    case prevents a duplicate upload. Ownership is released on every exit.
    """
    if not claims.claim(session_id):
        yield None
        return
    try:
        current = next(
            (record for record in load_records() if record["session_id"] == session_id),
            None,
        )
        yield current
    finally:
        claims.release(session_id)


class StickyAlert:
    """Accumulate unresolved operator warnings without replacing earlier ones."""

    def __init__(self):
        self._values = []
        self._lock = threading.Lock()

    def set(self, message):
        message = str(message)
        with self._lock:
            if message not in self._values:
                self._values.append(message)

    def get(self):
        with self._lock:
            return " | ".join(self._values) if self._values else None

    def clear(self):
        with self._lock:
            self._values.clear()
