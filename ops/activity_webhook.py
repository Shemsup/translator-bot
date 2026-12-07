"""SHE-18 signed delivery and durable observer claim. Nothing runs on import."""

import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

EVENT_TYPE = "translator.activity.opened"


def event_window(event):
    if not isinstance(event, dict) or set(event) != {"type", "data"} or event["type"] != EVENT_TYPE:
        raise ValueError("Invalid activity event")
    data = event["data"]
    if not isinstance(data, dict) or set(data) != {"window"}:
        raise ValueError("Invalid activity data")
    window = data["window"]
    if not isinstance(window, str) or not re.fullmatch(r"[0-9a-f]{32}", window):
        raise ValueError("Invalid activity window")
    return window


def signed_request(event, key, clock=time.time):
    window = event_window(event)
    if not key:
        raise ValueError("Missing webhook signing key")
    delivery_id = f"translator.activity.{window}"
    timestamp = str(int(clock()))
    body = json.dumps(event, separators=(",", ":")).encode()
    signed = f"{timestamp}.{delivery_id}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).hexdigest()
    return body, {
        "content-type": "application/json",
        "x-openbot-timestamp": timestamp,
        "x-openbot-delivery-id": delivery_id,
        "x-openbot-signature": f"sha256={digest}",
    }


class OpenBotTransport:
    def __init__(self, post, endpoint, key, clock=time.time):
        if not re.fullmatch(r"https://signal\.openbot\.run/v1/webhooks/[0-9a-f-]{36}", endpoint):
            raise ValueError("Invalid OpenBot endpoint")
        self.post = post
        self.endpoint = endpoint
        self.key = key
        self.clock = clock

    def __call__(self, event):
        body, headers = signed_request(event, self.key, self.clock)
        response = self.post(self.endpoint, data=body, headers=headers, timeout=5,
                             allow_redirects=False, stream=True)
        try:
            return response.status_code in (200, 202)
        finally:
            response.close()


class ObserverClaims:
    def __init__(self, state, clock=time.time):
        self.state = state
        self.clock = clock

    def run(self, event, observe):
        window = event_window(event)
        owner = uuid4().hex
        if not self.state.path.is_file():
            return {"status": "inactive"}
        with closing(self.state._connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(self.clock())
            current = db.execute("SELECT expires, processing, failures FROM activity WHERE window=?",
                                 (window,)).fetchone()
            if not current or now >= current["expires"]:
                return {"status": "inactive"}
            if current["processing"] == 0 and current["failures"] == 0:
                return {"status": "drained"}
            db.execute("""CREATE TABLE IF NOT EXISTS observer_claims (
                window TEXT PRIMARY KEY, owner TEXT NOT NULL, lease INTEGER NOT NULL,
                completed INTEGER NOT NULL, retain_until INTEGER NOT NULL)""")
            db.execute("DELETE FROM observer_claims WHERE retain_until<=?", (now,))
            claimed = db.execute("""INSERT INTO observer_claims VALUES(?,?,?,0,?)
                ON CONFLICT(window) DO UPDATE SET owner=excluded.owner, lease=excluded.lease,
                    retain_until=excluded.retain_until
                WHERE completed=0 AND lease<=?""",
                (window, owner, now + 150, current["expires"] + 600, now)).rowcount
        if not claimed:
            return {"status": "duplicate"}

        result = observe(self.state, window)
        with closing(self.state._connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(self.clock())
            completed = db.execute("""UPDATE observer_claims SET completed=1
                WHERE window=? AND owner=? AND completed=0 AND lease>?""",
                (window, owner, now)).rowcount
        return result if completed else {"status": "lease_lost"}


def consume_activity(claims, event, observe):
    try:
        return claims.run(event, observe)
    except (OSError, sqlite3.Error):
        return {"status": "unavailable"}


if __name__ == "__main__":
    import argparse
    import os
    from pathlib import Path

    from ops.activity_monitor import ActivityState, observe_window

    parser = argparse.ArgumentParser(description="Claim and observe one known activity window")
    parser.add_argument("window")
    args = parser.parse_args()
    path = Path(os.environ.get("LINE_ACTIVITY_STATE", ""))
    if not path.is_absolute():
        parser.error("An absolute local activity-state path is required")
    event = {"type": EVENT_TYPE, "data": {"window": args.window}}
    try:
        result = consume_activity(ObserverClaims(ActivityState(path)), event, observe_window)
    except ValueError:
        parser.error("Invalid activity window")
    print(json.dumps(result))
