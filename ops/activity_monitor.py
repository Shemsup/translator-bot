"""Local metadata for activity-driven monitoring. No transport or idle polling."""

import hashlib
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

WINDOW_SECONDS = 180
MAX_DELIVERY_ATTEMPTS = 2
_seen = {}
_seen_lock = threading.Lock()


def eligible(event, groups, now):
    group = getattr(getattr(event, "source", None), "group_id", None)
    delivery = getattr(event, "delivery_context", None)
    timestamp = getattr(event, "timestamp", None)
    event_id = getattr(event, "webhook_event_id", None)
    if (group not in groups or getattr(event, "mode", None) != "active"
            or getattr(delivery, "is_redelivery", None) is not False
            or not isinstance(event_id, str) or not 1 <= len(event_id) <= 128
            or type(timestamp) is not int or not now - 60 <= timestamp / 1000 <= now + 5):
        return False
    digest = hashlib.sha256(event_id.encode()).digest()
    with _seen_lock:
        for old, expires in tuple(_seen.items()):
            if now >= expires:
                del _seen[old]
        if digest in _seen or len(_seen) >= 4096:
            return False
        _seen[digest] = now + 65
        return True



class ActivityState:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=0.1)
        connection.row_factory = sqlite3.Row
        return connection

    def begin(self):
        now = int(self.clock())
        expires = now + WINDOW_SECONDS
        window = uuid4().hex
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(self._connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS activity (
                slot INTEGER PRIMARY KEY CHECK(slot=1), window TEXT,
                expires INTEGER, processing INTEGER, failures INTEGER, notified INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS activity_delivery (
                slot INTEGER PRIMARY KEY CHECK(slot=1), window TEXT NOT NULL, attempts INTEGER NOT NULL)""")
            current = db.execute("""SELECT activity.window FROM activity
                LEFT JOIN activity_delivery ON activity_delivery.window=activity.window
                WHERE activity.slot=1 AND activity.expires>? AND (
                    activity.processing>0 OR (activity.notified=0 AND activity_delivery.window IS NULL)
                )""", (now,)).fetchone()
            if current is not None:
                db.execute("UPDATE activity SET processing=processing+1, expires=? WHERE slot=1", (expires,))
                return current["window"]
            db.execute("INSERT OR REPLACE INTO activity VALUES(1,?,?,1,0,0)", (window, expires))
            return window

    def finish(self, window, failed=False):
        with closing(self._connection()) as db, db:
            db.execute("""UPDATE activity SET processing=MAX(0,processing-1), failures=failures+?
                          WHERE slot=1 AND window=? AND expires>?""",
                       (int(failed), window, int(self.clock())))

    def snapshot(self, *, include_expired=False):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT window,expires,processing,failures,notified FROM activity WHERE (? OR expires>?)",
                             (include_expired, int(self.clock()))).fetchone()
            return dict(row) if row else None

    def pending_event(self):
        state = self.snapshot()
        if state and not state["notified"]:
            return {"type":"translator.activity.opened","data":{"window":state["window"]}}
        return None

    def acknowledge(self, window):
        with closing(self._connection()) as db, db:
            return db.execute("""UPDATE activity SET notified=1 WHERE slot=1 AND window=?
                AND notified=0 AND expires>?""", (window, int(self.clock()))).rowcount == 1


    def reserve_delivery(self):
        event = self.pending_event()
        if not event:
            return None
        window = event["data"]["window"]
        with closing(self._connection()) as db, db:
            reserved = db.execute("""INSERT INTO activity_delivery
                SELECT 1,window,1 FROM activity
                WHERE slot=1 AND window=? AND expires>? AND notified=0
                    AND (processing>0 OR failures>0)
                ON CONFLICT(slot) DO UPDATE SET window=excluded.window,
                    attempts=CASE WHEN activity_delivery.window=excluded.window
                        THEN activity_delivery.attempts+1 ELSE 1 END
                WHERE activity_delivery.window<>excluded.window OR activity_delivery.attempts<?""",
                (window, int(self.clock()), MAX_DELIVERY_ATTEMPTS)).rowcount
        return event if reserved else None


def relay_pending(state, transport):
    try:
        event = state.reserve_delivery()
    except (OSError, sqlite3.Error):
        return "unavailable"
    if event is None:
        return "skipped"
    window = event["data"]["window"]
    try:
        accepted = transport(event)
    except Exception:
        return "unconfirmed"
    if accepted is not True:
        return "unconfirmed"
    try:
        return "acknowledged" if state.acknowledge(window) else "accepted"
    except (OSError, sqlite3.Error):
        return "accepted_unrecorded"


def observe_window(state, window, *, clock=time.monotonic, sleep=time.sleep, budget=120):
    if not isinstance(window, str) or len(window) != 32 or any(c not in "0123456789abcdef" for c in window):
        raise ValueError("Invalid activity window")
    deadline = clock() + budget
    while True:
        snapshot = state.snapshot(include_expired=True)
        if not snapshot or snapshot["window"] != window:
            return {"status":"inactive"}
        if snapshot["failures"] > 0 and (
                snapshot["processing"] == 0 or snapshot["expires"] <= int(state.clock())):
            return {"status": "failure", "count": snapshot["failures"],
                    "processing": snapshot["processing"]}
        if snapshot["expires"] <= int(state.clock()):
            return {"status": "expired", "processing": snapshot["processing"]}
        if snapshot["processing"] == 0:
            return {"status":"drained"}
        remaining = deadline - clock()
        if remaining <= 0:
            return {"status": "deadline", "processing": snapshot["processing"],
                    "failures": snapshot["failures"]}
        sleep(min(5,remaining))


if __name__ == "__main__":
    import argparse
    import json

    parser=argparse.ArgumentParser(description="Observe one known translator activity window")
    parser.add_argument("window")
    args=parser.parse_args()
    configured=os.environ.get("LINE_ACTIVITY_STATE","")
    if not configured or not Path(configured).is_absolute():
        parser.error("An absolute local activity-state path is required")
    print(json.dumps(observe_window(ActivityState(configured),args.window)))
