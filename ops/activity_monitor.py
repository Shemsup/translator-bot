"""Local metadata for activity-driven monitoring. No transport or idle polling."""

import hashlib
import os
import threading
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

WINDOW_SECONDS = 180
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
            db.execute("""CREATE TABLE IF NOT EXISTS activity (
                slot INTEGER PRIMARY KEY CHECK(slot=1), window TEXT,
                expires INTEGER, processing INTEGER, failures INTEGER, notified INTEGER)""")
            db.execute("""INSERT INTO activity VALUES(1,?,?,1,0,0)
                ON CONFLICT(slot) DO UPDATE SET
                window=CASE WHEN activity.expires<=? THEN excluded.window ELSE activity.window END,
                processing=CASE WHEN activity.expires<=? THEN 1 ELSE activity.processing+1 END,
                failures=CASE WHEN activity.expires<=? THEN 0 ELSE activity.failures END,
                notified=CASE WHEN activity.expires<=? THEN 0 ELSE activity.notified END,
                expires=excluded.expires""", (window, expires, now, now, now, now))
            return db.execute("SELECT window FROM activity WHERE slot=1").fetchone()["window"]

    def finish(self, window, failed=False):
        with closing(self._connection()) as db, db:
            db.execute("""UPDATE activity SET processing=MAX(0,processing-1), failures=failures+?
                          WHERE slot=1 AND window=? AND expires>?""",
                       (int(failed), window, int(self.clock())))

    def snapshot(self):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT window,expires,processing,failures,notified FROM activity WHERE expires>?",
                             (int(self.clock()),)).fetchone()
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


def observe_window(state, window, *, clock=time.monotonic, sleep=time.sleep, budget=120):
    if not isinstance(window, str) or len(window) != 32 or any(c not in "0123456789abcdef" for c in window):
        raise ValueError("Invalid activity window")
    deadline = clock() + budget
    while True:
        snapshot = state.snapshot()
        if not snapshot or snapshot["window"] != window:
            return {"status":"inactive"}
        if snapshot["failures"] > 0:
            return {"status":"failure","count":snapshot["failures"]}
        if snapshot["processing"] == 0:
            return {"status":"drained"}
        remaining = deadline - clock()
        if remaining <= 0:
            return {"status":"processing","count":snapshot["processing"]}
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
