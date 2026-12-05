"""Prototype of a private, expiring Sheets outbox. The LINE runtime does not enable it."""

import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from contextlib import closing, contextmanager


MAX_ROWS = 100
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
TTL_SECONDS = 24 * 60 * 60


def delivery_key(secret, channel, event_id):
    if not secret or not channel or not event_id:
        raise ValueError("A channel, webhook event ID and dedicated secret are required")
    identity = json.dumps([channel, event_id], separators=(",", ":")).encode()
    return hmac.new(secret, identity, hashlib.sha256).hexdigest()


class SheetsOutbox:
    def __init__(self, directory, *, secret, channel, clock=time.time):
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=False, exist_ok=True)
        self._require_private(directory, stat.S_ISDIR, 0o700)
        self.path = directory / "pending.sqlite3"
        try:
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        self._require_private(self.path, stat.S_ISREG, 0o600)
        self.secret, self.channel, self.clock = secret, channel, clock
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS outbox(
                key TEXT PRIMARY KEY, expires REAL NOT NULL,
                payload BLOB, payload_bytes INTEGER NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0,
                eligible_at REAL NOT NULL DEFAULT 0
            )""")
            columns = {column[1] for column in db.execute("PRAGMA table_info(outbox)")}
            if "blocked" not in columns:
                db.execute("ALTER TABLE outbox ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0")
            if "eligible_at" not in columns:
                db.execute("ALTER TABLE outbox ADD COLUMN eligible_at REAL NOT NULL DEFAULT 0")
            self._expire(db, self.clock())

    @staticmethod
    def _require_private(path, kind, permissions):
        info = path.lstat()
        if not kind(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != permissions:
            raise PermissionError("Outbox requires owner-only storage")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _expire(db, now):
        return sum(row[0] for row in db.execute(
            "DELETE FROM outbox WHERE expires <= ? RETURNING payload IS NOT NULL", (now,)
        ))

    def purge_expired(self):
        with self._transaction() as db:
            return self._expire(db, self.clock())

    def enqueue(self, *, event_id, event_time_ms, raw_text, translated_text, mode):
        key = delivery_key(self.secret, self.channel, event_id)
        if type(event_time_ms) is not int:
            raise ValueError("A LINE event timestamp in milliseconds is required")
        if mode not in ("translate", "explain") or not all(
            isinstance(text, str) and text for text in (raw_text, translated_text)
        ):
            raise ValueError("A translation and supported mode are required")
        event_time = event_time_ms / 1000
        payload = json.dumps({
            "timestamp_ms": event_time_ms, "mode": mode,
            "raw_text": raw_text, "translated_text": translated_text,
        }, ensure_ascii=False, separators=(",", ":")).encode()

        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            if event_time > now + 60:
                raise ValueError("LINE event time is in the future")
            expires = min(now, event_time) + TTL_SECONDS
            if expires <= now:
                return "expired"
            if db.execute("SELECT 1 FROM outbox WHERE key = ?", (key,)).fetchone():
                return "duplicate"
            rows, size = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM outbox WHERE payload IS NOT NULL"
            ).fetchone()
            if rows >= MAX_ROWS or size + len(payload) > MAX_PAYLOAD_BYTES:
                return "full"
            db.execute("INSERT INTO outbox(key, expires, payload, payload_bytes) VALUES (?, ?, ?, ?)", (key, expires, payload, len(payload)))
        return "queued"

    def defer(self, key, seconds):
        with self._transaction() as db:
            now = self.clock()
            self._expire(db, now)
            db.execute("""UPDATE outbox SET eligible_at=MAX(eligible_at, ?)
                WHERE key=? AND payload IS NOT NULL AND blocked=0""", (now + seconds, key))

    def deliver_one(self, receiver, *, delivery_key=None):
        with self._transaction() as db:
            now = self.clock()
            expired = self._expire(db, now)
            query = "SELECT key, payload, expires FROM outbox WHERE payload IS NOT NULL AND blocked=0 AND eligible_at<=?"
            if delivery_key is None:
                row = db.execute(query + " ORDER BY rowid LIMIT 1", (now,)).fetchone()
            else:
                row = db.execute(query + " AND key=?", (now, delivery_key)).fetchone()
        if row is None:
            return "expired" if expired else "empty"

        key, payload, expires = row
        if expires <= self.clock():
            with self._transaction() as db:
                self._expire(db, self.clock())
            return "expired"
        try:
            ack = receiver({"action": "log_chat_idempotent", "key": key, "entry": json.loads(payload)})
        except OSError:
            return "unconfirmed"
        if expires <= self.clock():
            self.purge_expired()
            return "expired"
        if not isinstance(ack, dict) or ack.get("key") != key:
            return "unconfirmed"
        if ack.get("status") == "conflict":
            with self._transaction() as db:
                self._expire(db, self.clock())
                db.execute("UPDATE outbox SET blocked=1 WHERE key=? AND expires=? AND payload IS NOT NULL",
                           (key, expires))
            return "conflict"
        if ack.get("status") not in ("saved", "duplicate"):
            return "unconfirmed"

        with self._transaction() as db:
            # Keep only the key to reject a duplicate LINE event for the rest of its window.
            now = self.clock()
            self._expire(db, now)
            if expires <= now:
                return "expired"
            changed = db.execute(
                "UPDATE outbox SET payload=NULL, payload_bytes=0 WHERE key=? AND expires=? AND payload IS NOT NULL AND blocked=0",
                (key, expires),
            ).rowcount
        return "confirmed" if changed else "already_settled"


def delivery_tick(outbox, receiver, *, sleep=time.sleep):
    """Fixture scheduler entry point. Call even when no messages have arrived."""
    key = None

    def remember_key(request):
        nonlocal key
        key = request["key"]
        return receiver(request)

    for delay in (1, 2, None):
        result = outbox.deliver_one(remember_key, delivery_key=key)
        if result != "unconfirmed":
            return result
        if delay is None:
            outbox.defer(key, 30)
            return result
        sleep(delay)
