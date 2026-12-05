import concurrent.futures
import contextlib
import io
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from ops.sheets_outbox import MAX_PAYLOAD_BYTES, MAX_ROWS, TTL_SECONDS, SheetsOutbox, delivery_tick


class RaceSafeReceiver:
    """Contract fixture for checking and appending a key in one script lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}
        self.lose_ack = False

    def __call__(self, request):
        key = request["key"]
        if request["action"] != "log_chat_idempotent":
            raise ValueError("Unsupported fixture action")
        with self.lock:
            existed = key in self.rows
            if existed and self.rows[key] != request["entry"]:
                return {"key": key, "status": "conflict"}
            if not existed:
                self.rows[key] = request["entry"]
            if self.lose_ack:
                raise TimeoutError("fixture")
        return {"key": key, "status": "duplicate" if existed else "saved"}


class SheetsOutboxTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "private"
        self.now = 1_800_000_000
        self.outbox = self.reopen()

    def reopen(self):
        return SheetsOutbox(self.root, secret=b"fixture-secret", channel="fixture-channel", clock=lambda: self.now)

    def enqueue(self, event_id, text="ข้อความสมมติ", event_time=None):
        return self.outbox.enqueue(
            event_id=event_id, event_time_ms=int((event_time if event_time is not None else self.now) * 1000),
            raw_text=text, translated_text="测试", mode="translate",
        )

    def stored_rows(self):
        with contextlib.closing(sqlite3.connect(self.outbox.path)) as db:
            return db.execute("SELECT payload, payload_bytes FROM outbox ORDER BY rowid").fetchall()

    def test_ack_loss_and_line_redelivery_across_process_lifetime(self):
        receiver = RaceSafeReceiver()
        receiver.lose_ack = True
        first_event_time = self.now
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.enqueue("fixture-event"), "queued")
            self.assertEqual(self.outbox.deliver_one(receiver), "unconfirmed")
            self.assertEqual(len(receiver.rows), 1)
            self.assertIsNotNone(self.stored_rows()[0][0])

            self.outbox = self.reopen()
            self.assertEqual(self.enqueue("fixture-event", event_time=first_event_time), "duplicate")
            receiver.lose_ack = False
            self.assertEqual(self.outbox.deliver_one(receiver), "confirmed")
            self.assertEqual(self.stored_rows(), [(None, 0)])
            self.assertEqual(self.outbox.deliver_one(receiver), "empty")
            self.assertEqual(len(receiver.rows), 1)
        self.assertEqual(out.getvalue(), "")

    def test_expiry_and_wrong_ack_cannot_confirm_or_replay_expired_row(self):
        event_time = self.now
        self.assertEqual(self.enqueue("fixture-event"), "queued")
        self.assertEqual(self.outbox.deliver_one(lambda _request: {"key": "wrong", "status": "saved"}), "unconfirmed")
        self.now += TTL_SECONDS
        self.outbox = self.reopen()
        self.assertEqual(self.stored_rows(), [])
        self.assertEqual(self.enqueue("fixture-event", event_time=event_time), "expired")
        self.assertEqual(self.outbox.deliver_one(lambda _request: self.fail("Expired row sent")), "empty")

    def test_row_and_byte_limits_with_concurrent_enqueues(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.enqueue(f"event-{i}"), range(MAX_ROWS + 3)))
        self.assertEqual(results.count("queued"), MAX_ROWS)
        self.assertEqual(results.count("full"), 3)

    def test_byte_limit_rejects_oversize_and_aggregate_overflow(self):
        self.assertEqual(self.enqueue("oversize", "x" * MAX_PAYLOAD_BYTES), "full")
        self.assertEqual(self.enqueue("first", "ก" * (MAX_PAYLOAD_BYTES // 4)), "queued")
        self.assertEqual(self.enqueue("second", "x" * (MAX_PAYLOAD_BYTES // 2)), "full")
        self.assertEqual(len(self.stored_rows()), 1)

    def test_concurrent_delivery_is_idempotent_at_receiver(self):
        self.assertEqual(self.enqueue("same-event"), "queued")
        receiver = RaceSafeReceiver()
        barrier = threading.Barrier(2, timeout=4)
        def simultaneous(request):
            barrier.wait()
            return receiver(request)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.reopen().deliver_one(simultaneous), range(2)))
        self.assertCountEqual(results, ["confirmed", "already_settled"])
        self.assertEqual(len(receiver.rows), 1)
        self.assertEqual(self.stored_rows(), [(None, 0)])

    def test_idle_tick_and_startup_after_24_hours_purge_without_new_messages(self):
        self.assertEqual(self.enqueue("idle"), "queued")
        self.now += TTL_SECONDS
        no_send = lambda _: self.fail("Expired payload sent")
        self.assertEqual(delivery_tick(self.outbox, no_send), "expired")
        self.assertEqual(self.stored_rows(), [])
        self.assertEqual(self.enqueue("shutdown"), "queued")
        self.now += TTL_SECONDS + 1
        self.outbox = self.reopen()
        self.assertEqual(self.stored_rows(), [])
        self.assertEqual(delivery_tick(self.outbox, no_send), "empty")

    def test_retry_has_a_ceiling_and_retains_the_same_key(self):
        self.assertEqual(self.enqueue("timeout"), "queued")
        attempts, delays = [], []
        def timeout(request):
            attempts.append(request["key"])
            raise TimeoutError("fixture")
        self.assertEqual(delivery_tick(self.outbox, timeout, sleep=delays.append), "unconfirmed")
        self.assertEqual(delays, [1, 2])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)

    def test_expiry_stops_retry_and_late_ack_does_not_restore_payload(self):
        self.assertEqual(self.enqueue("next-to-expire"), "queued")
        self.now += TTL_SECONDS - 1
        self.assertEqual(self.enqueue("fresh"), "queued")
        attempts = []
        def timeout(request):
            attempts.append(request["key"])
            raise TimeoutError("fixture")
        def advance(seconds):
            self.now += seconds
        self.assertEqual(delivery_tick(self.outbox, timeout, sleep=advance), "expired")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(self.stored_rows()), 1)

        self.now += TTL_SECONDS - 2
        def late_ack(request):
            self.now += 1
            return {"key": request["key"], "status": "saved"}
        self.assertEqual(delivery_tick(self.outbox, late_ack), "expired")
        self.assertEqual(self.stored_rows(), [])

    def test_failed_row_waits_across_ticks_and_reopen_without_holding_up_others(self):
        self.assertEqual(self.enqueue("first"), "queued")
        self.assertEqual(self.enqueue("second"), "queued")
        attempts = []
        def timeout(request):
            attempts.append(request["key"])
            raise TimeoutError("fixture")
        self.assertEqual(delivery_tick(self.outbox, timeout, sleep=lambda _: None), "unconfirmed")
        self.outbox = self.reopen()
        receiver = RaceSafeReceiver()
        self.assertEqual(delivery_tick(self.outbox, receiver), "confirmed")
        self.assertNotIn(attempts[0], receiver.rows)
        self.assertEqual(delivery_tick(self.outbox, receiver), "empty")
        self.now += 30
        self.assertEqual(delivery_tick(self.outbox, receiver), "confirmed")
        self.assertIn(attempts[0], receiver.rows)

    def test_conflict_is_quarantined_without_blocking_later_rows(self):
        self.assertEqual(self.enqueue("conflict"), "queued")
        self.assertEqual(self.enqueue("next"), "queued")
        def conflict(request):
            return {"key": request["key"], "status": "conflict"}
        self.assertEqual(delivery_tick(self.outbox, conflict), "conflict")
        self.outbox = self.reopen()
        receiver = RaceSafeReceiver()
        self.assertEqual(delivery_tick(self.outbox, receiver), "confirmed")
        self.assertEqual(len(receiver.rows), 1)
        self.assertCountEqual([blob is None for blob, _ in self.stored_rows()], [False, True])
        self.assertEqual(delivery_tick(self.outbox, receiver), "empty")

    def test_admission_rechecks_expiry_after_acquiring_transaction(self):
        transaction = self.outbox._transaction
        @contextlib.contextmanager
        def blocked_transaction():
            self.now += 1
            with transaction() as db:
                yield db
        event_time = self.now - TTL_SECONDS + 1
        self.outbox._transaction = blocked_transaction
        self.assertEqual(self.enqueue("while-waiting", event_time=event_time), "expired")
        self.assertEqual(self.stored_rows(), [])

    def test_owner_only_storage(self):
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.outbox.path.stat().st_mode & 0o777, 0o600)
        self.outbox.path.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.reopen()
