"""Durable upload queue for captured photo sessions.

Every completed or partially completed session is queued before upload and
removed only after S3 confirms it. Writes are atomic and power-loss durable;
a last-known-good backup is retained so a malformed primary queue does not
silently abandon every waiting session.
"""

import errno
import hashlib
import json
import os
import tempfile
import threading

DEFAULT_PATH = "pics/pending_uploads.json"

_lock = threading.RLock()


class PendingQueueError(RuntimeError):
    """The pending queue could not be read or written safely."""


class PendingQueueCorruptError(PendingQueueError):
    """Neither the primary queue nor its backup could be recovered."""


def _valid_records(records):
    return isinstance(records, list) and all(
        isinstance(record, dict)
        and isinstance(record.get("session_id"), str)
        and isinstance(record.get("event_slug"), str)
        and isinstance(record.get("files"), list)
        and bool(record["files"])
        and all(isinstance(path, str) for path in record["files"])
        and (
            "captured_at" not in record
            or type(record["captured_at"]) in (int, float)
        )
        for record in records
    )


def _fsync_directory(directory):
    """Persist directory-entry changes where the platform supports it."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            # Some development filesystems do not support directory fsync.
            # Raspberry Pi OS/ext4 does, which is the durability target.
            if exc.errno not in (errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL)):
                raise
    finally:
        os.close(fd)


def _atomic_write(records, path):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory, text=True
    )
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(records, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_directory(directory)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _read_records(path):
    with open(path) as handle:
        records = json.load(handle)
    if not _valid_records(records):
        raise ValueError("invalid pending queue structure")
    return records


def _quarantine(path):
    """Copy a malformed queue aside without removing the sticky primary.

    Keeping the primary in place until backup restoration succeeds means a
    failed restore continues to raise on every later load instead of looking
    like a brand-new empty queue.
    """
    directory = os.path.dirname(path) or "."
    with open(path, "rb") as source:
        data = source.read()
    digest = hashlib.sha256(data).hexdigest()[:16]
    corrupt_path = f"{path}.corrupt-{digest}"
    if os.path.exists(corrupt_path):
        return corrupt_path
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(corrupt_path)}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, corrupt_path)
        _fsync_directory(directory)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return corrupt_path


def _recover_corrupt_queue(path, cause):
    backup_path = path + ".bak"
    try:
        records = _read_records(backup_path)
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, ValueError, OSError) as backup_error:
        # Leave the malformed primary in place. Every later load will continue
        # to fail visibly instead of treating its absence as an empty queue.
        raise PendingQueueCorruptError(
            f"upload queue is corrupt and no usable backup exists at {backup_path}"
        ) from backup_error

    corrupt_path = _quarantine(path)
    _atomic_write(records, path)
    return records


def load(path=DEFAULT_PATH):
    with _lock:
        try:
            return _read_records(path)
        except FileNotFoundError:
            return []
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            try:
                return _recover_corrupt_queue(path, exc)
            except PendingQueueError:
                raise
            except OSError as recovery_error:
                raise PendingQueueError(f"could not recover upload queue {path}: {recovery_error}") from recovery_error
        except OSError as exc:
            raise PendingQueueError(f"could not read upload queue {path}: {exc}") from exc


def save(records, path=DEFAULT_PATH):
    if not _valid_records(records):
        raise ValueError("refusing to save an invalid pending queue")

    with _lock:
        try:
            # Commit the primary first, then mirror the same generation to the
            # backup. A crash between the writes leaves a valid newest primary;
            # later primary corruption can recover every committed session.
            _atomic_write(records, path)
            _atomic_write(records, path + ".bak")
        except OSError as exc:
            raise PendingQueueError(f"could not save upload queue {path}: {exc}") from exc


def add(session_id, event_slug, files, captured_at=None, path=DEFAULT_PATH):
    if not files:
        raise ValueError("cannot queue a session without photo files")
    with _lock:
        records = [record for record in load(path) if record["session_id"] != session_id]
        record = {"session_id": session_id, "event_slug": event_slug, "files": list(files)}
        if captured_at is not None:
            record["captured_at"] = float(captured_at)
        records.append(record)
        save(records, path)


def remove(session_id, path=DEFAULT_PATH):
    with _lock:
        save([record for record in load(path) if record["session_id"] != session_id], path)
