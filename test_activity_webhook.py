import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ops.activity_monitor import ActivityState, relay_pending
from ops.activity_webhook import ObserverClaims, OpenBotTransport, consume_activity, signed_request


class ActivityWebhookTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1000
        self.clock = lambda: self.now
        self.state = ActivityState(Path(directory.name) / "activity.sqlite", self.clock)
        self.window = self.state.begin()
        self.event = self.state.pending_event()
        self.key = b"local-fixture-key"
        self.url = "https://signal.openbot.run/v1/webhooks/00000000-0000-4000-8000-000000000000"

    def test_signature_exact_bytes_and_fresh_timestamp(self):
        old_body, old = signed_request(self.event, self.key, self.clock)
        self.now += 301
        body, headers = signed_request(self.event, self.key, self.clock)
        self.assertEqual(json.loads(body), self.event)
        self.assertEqual(old_body, body)
        self.assertEqual(old["x-openbot-delivery-id"], headers["x-openbot-delivery-id"])
        self.assertEqual(int(headers["x-openbot-timestamp"]) - int(old["x-openbot-timestamp"]), 301)
        expected = hmac.new(self.key, f"{self.now}.{headers['x-openbot-delivery-id']}.".encode() + body,
                            hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-openbot-signature"], "sha256=" + expected)
        self.assertNotEqual(headers["x-openbot-signature"], old["x-openbot-signature"])
        with self.assertRaises(ValueError):
            signed_request({**self.event, "text": "not allowed"}, self.key, self.clock)

    def test_http_busy_timeout_and_restart_dedupe(self):
        for first in (Mock(status_code=503), TimeoutError("lost acceptance")):
            with self.subTest(first=type(first).__name__):
                post = Mock(side_effect=[first, Mock(status_code=200)])
                transport = OpenBotTransport(post, self.url, self.key, self.clock)
                self.assertEqual(relay_pending(self.state, transport), "unconfirmed")
                self.state.finish(self.window, failed=True)
                self.now += 1
                restarted = ActivityState(self.state.path, self.clock)
                self.assertEqual(relay_pending(restarted, transport), "acknowledged")
                self.assertEqual(relay_pending(restarted, transport), "skipped")
                a, b = [call.kwargs for call in post.call_args_list]
                self.assertEqual(a["headers"]["x-openbot-delivery-id"], b["headers"]["x-openbot-delivery-id"])
                self.assertNotEqual(a["headers"]["x-openbot-signature"], b["headers"]["x-openbot-signature"])
                self.assertFalse(a["allow_redirects"])
                self.assertEqual(a["timeout"], 5)
                self.window = self.state.begin()

    def test_acceptance_statuses_and_redirect(self):
        for code in (200, 202, 302, 400, 401, 404, 413, 503):
            response = Mock(status_code=code)
            post = Mock(return_value=response)
            self.assertEqual(OpenBotTransport(post, self.url, self.key, self.clock)(self.event),
                             code in (200, 202))
            response.close.assert_called_once()

    def test_claim_overlap_then_completed_duplicate_after_restart(self):
        claims = ObserverClaims(self.state, self.clock)
        other = ObserverClaims(ActivityState(self.state.path, self.clock), self.clock)

        def observe(*_):
            self.assertEqual(consume_activity(other, self.event, observe), {"status": "duplicate"})
            return {"status": "failure", "count": 1}

        self.assertEqual(consume_activity(claims, self.event, observe), {"status": "failure", "count": 1})
        next_observer = Mock()
        self.assertEqual(consume_activity(other, self.event, next_observer), {"status": "duplicate"})
        next_observer.assert_not_called()

    def test_claim_recovers_after_crash_only_while_active(self):
        claims = ObserverClaims(self.state, self.clock)
        with self.assertRaises(RuntimeError):
            consume_activity(claims, self.event, Mock(side_effect=RuntimeError("crash")))
        observe = Mock(return_value={"status": "deadline"})
        self.now += 149
        self.assertEqual(consume_activity(claims, self.event, observe), {"status": "duplicate"})
        self.now += 1
        self.assertEqual(consume_activity(claims, self.event, observe), {"status": "deadline"})
        self.now += 30
        self.assertEqual(consume_activity(claims, self.event, observe), {"status": "inactive"})
        observe.assert_called_once()

    def check_clock_crossing_at_lock(self, transaction, boundary):
        connect = self.state._connection
        lock_attempts = 0

        class Connection:
            def __init__(self):
                self.db = connect()

            def __enter__(self):
                self.db.__enter__()
                return self

            def __exit__(self, *args):
                return self.db.__exit__(*args)

            def close(self):
                self.db.close()

            def execute(self, sql, *args):
                nonlocal lock_attempts
                if sql == "BEGIN IMMEDIATE":
                    lock_attempts += 1
                    if lock_attempts == transaction:
                        self_outer.now += boundary
                return self.db.execute(sql, *args)

        self_outer = self
        observer = Mock(return_value={"status": "deadline"})
        claims = ObserverClaims(self.state, self.clock)
        with patch.object(self.state, "_connection", Connection):
            result = consume_activity(claims, self.event, observer)
        return result, observer

    def test_waiting_for_admission_lock_can_expire_window(self):
        result, observer = self.check_clock_crossing_at_lock(transaction=1, boundary=180)
        self.assertEqual(result, {"status": "inactive"})
        observer.assert_not_called()

    def test_waiting_for_completion_lock_can_expire_lease(self):
        result, observer = self.check_clock_crossing_at_lock(transaction=2, boundary=150)
        self.assertEqual(result, {"status": "lease_lost"})
        observer.assert_called_once()
        claims = ObserverClaims(self.state, self.clock)
        self.assertEqual(consume_activity(claims, self.event, observer), {"status": "deadline"})
        self.assertEqual(observer.call_count, 2)
