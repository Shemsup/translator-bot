import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ops import mac_supervisor as supervisor


class SupervisorTest(unittest.TestCase):
    def test_worker_inherits_only_explicit_delayed_reply_opt_in(self):
        fixture = dict.fromkeys(supervisor.SECRET_NAMES, "synthetic")
        fixture["ALLOWED_USER_ID"] = "C" + "1" * 32
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            for name, value in fixture.items():
                (vault / name).write_text(value)
            model_key = vault / "model-key"

            for parent_value in (None, "0", "1", "true"):
                with self.subTest(parent_value=parent_value):
                    parent = {"UNRELATED_PARENT_VALUE": "synthetic"}
                    if parent_value is not None:
                        parent["HY_MT3_DELAYED_REPLY"] = parent_value
                        parent["HY_MT3_VERIFY_TRANSLATIONS"] = parent_value
                    with patch.dict(os.environ, parent, clear=True):
                        env = supervisor.worker_env(vault, model_key, "synthetic-ready")
                    for name, value in fixture.items():
                        self.assertEqual(env[name], value)
                    self.assertNotIn("UNRELATED_PARENT_VALUE", env)
                    self.assertEqual(env["TRANSLATION_PROVIDER"], "hy_mt3_local")
                    self.assertEqual(env["LINE_LOCAL_READINESS_KEY"], "synthetic-ready")
                    self.assertEqual(env["HY_MT3_API_KEY_FILE"], str(model_key))
                    self.assertEqual(env["HY_MT3_API_BASE_URL"], "http://127.0.0.1:51337/v1/chat/completions")
                    worker = subprocess.run(
                        [sys.executable, "-c", "import translator_bot; print(int(translator_bot.HY_MT3_DELAYED_REPLY), int(translator_bot.HY_MT3_VERIFY_TRANSLATIONS))"],
                        cwd=supervisor.ROOT, env={**env, "DISABLE_BACKGROUND_WORKERS": "1"},
                        capture_output=True, text=True, check=True, timeout=10,
                    )
                    self.assertEqual(worker.stdout.splitlines()[-1], "1 1" if parent_value == "1" else "0 0")

    def test_event_log_keeps_only_metadata_lines_and_rotates(self):
        safe = [b"event=line_reply status=failed method=reply category=403\n",
                b"event=message status=blocked reason=unauthorized source=group\n"]
        unsafe = [b"Traceback (most recent call last):\n", b"\xe2\x9c\x85 private chat text\n",
                  b"event=message status=ok text=hello world\n",
                  b"event=line_reply status=failed token=" + b"U" * 60 + b"\n",
                  b"event=x status=ok C" + b"1" * 32 + b"\n",
                  b"GET /callback HTTP/1.1 secret\n"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "events.log"
            supervisor.drain_events(iter(unsafe[:3] + safe + unsafe[3:]), path)
            lines = path.read_text().splitlines()
            self.assertEqual([line.split(" ", 1)[1] for line in lines], [line.decode().strip() for line in safe])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text = path.read_text()
            for secret in ("Traceback", "private", "hello", "U" * 60, "1" * 32, "secret"):
                self.assertNotIn(secret, text)
            supervisor.drain_events(iter(safe * 4), path, limit=100)
            self.assertTrue(Path(str(path) + ".1").exists())
            self.assertLess(path.stat().st_size, 400)

    def test_event_log_drains_everything_even_when_file_cannot_open(self):
        consumed = []
        supervisor.drain_events((consumed.append(i) or b"noise\n" for i in range(50)), Path("/nonexistent-folder/events.log"))
        self.assertEqual(len(consumed), 50)

    def test_event_log_key_allowlist_matches_every_worker_event_print(self):
        import re
        source = (supervisor.ROOT / "translator_bot.py").read_text()
        keys = set()
        for text in re.findall(r'print\(f?"(event=[^"]*)"', source):
            keys.update(re.findall(r'(?:^| )([a-z_]+)=', re.sub(r'\{[^}]*\}', 'x', text)))
        keys.discard("event")
        keys.update(re.findall(r'fields\.append\(f"([a-z_]+)=', source))
        self.assertTrue(keys)
        self.assertLessEqual(keys, set(supervisor.EVENT_KEYS))
        for line in ("event=webhook status=received type=text", "event=gas_upload status=attempt_failed attempt=1/4",
                     "event=line_reply status=failed method=reply category=http_403 elapsed_s=12"):
            self.assertEqual(supervisor.keep_event_line(line), line)

    def test_event_log_drops_unlisted_key_names(self):
        for line in (b"event=x token=Uabc12345\n", b"event=message status=ok userid=abc\n",
                     b"event=message status=ok text=short\n"):
            self.assertIsNone(supervisor.keep_event_line(line))

    def test_event_log_tightens_existing_permissions_and_refuses_symlink(self):
        safe = [b"event=session status=ready\n"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "events.log"
            path.write_text("old\n")
            path.chmod(0o644)
            supervisor.drain_events(iter(safe), path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn("event=session status=ready", path.read_text())
            target = Path(folder) / "target.txt"
            target.write_text("keep")
            link = Path(folder) / "link.log"
            link.symlink_to(target)
            supervisor.drain_events(iter(safe), link)
            self.assertEqual(target.read_text(), "keep")

    def test_event_log_rotation_failure_never_reuses_or_double_closes_fd(self):
        safe = [b"event=session status=ready\n"] * 3
        with TemporaryDirectory() as folder:
            path = Path(folder) / "events.log"
            Path(str(path) + ".1").mkdir()  # os.replace onto a directory fails
            path.write_text("x" * 200)
            owned = set()
            bad = []
            real_open, real_close = os.open, os.close

            def spy_open(*args, **kwargs):
                fd = real_open(*args, **kwargs)
                owned.add(fd)
                return fd

            def spy_close(fd):
                if fd not in owned:
                    bad.append(fd)  # closing an fd this code no longer owns
                owned.discard(fd)
                return real_close(fd)

            with patch.object(supervisor.os, "open", side_effect=spy_open), \
                 patch.object(supervisor.os, "close", side_effect=spy_close):
                supervisor.drain_events(iter(safe), path, limit=100)  # must not raise
            self.assertEqual(bad, [])
            self.assertEqual(owned, set())  # nothing leaked
            probe = os.open(os.devnull, os.O_RDONLY)  # fds are still sane
            os.close(probe)

    def test_start_pipes_worker_output_only_when_event_log_is_configured(self):
        with patch.object(supervisor.subprocess, "Popen") as popen, patch.object(supervisor.threading, "Thread") as thread:
            supervisor.start(["worker"])
            self.assertIs(popen.call_args.kwargs["stdout"], supervisor.subprocess.DEVNULL)
            thread.assert_not_called()
            supervisor.start(["worker"], event_log=Path("/tmp/events.log"))
            self.assertIs(popen.call_args.kwargs["stdout"], supervisor.subprocess.PIPE)
            self.assertIs(popen.call_args.kwargs["stderr"], supervisor.subprocess.STDOUT)
            self.assertIs(thread.call_args.kwargs["target"], supervisor.drain_events)
            thread.return_value.start.assert_called_once()

    def test_worker_environment_is_unbuffered_for_event_capture(self):
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            for name in supervisor.SECRET_NAMES:
                (vault / name).write_text("C" + "1" * 32 if name == "ALLOWED_USER_ID" else "synthetic")
            self.assertEqual(supervisor.worker_env(vault, vault / "k", "r")["PYTHONUNBUFFERED"], "1")

    def test_waits_after_spawn_failure_and_closes_tunnel_when_model_stops_responding(self):
        handlers = {}
        events = []
        model_failure_checks = []
        tunnel_attempts = 0
        worker_key = None

        def health(port, readiness_key=None):
            if port == 5051:
                self.assertTrue(readiness_key is None or readiness_key == worker_key)
                return readiness_key is not None
            if tunnel_attempts > 1:
                model_failure_checks.append(port)
                return False
            return True

        def start(command, env=None):
            nonlocal tunnel_attempts, worker_key
            name = Path(command[0]).name
            events.append('start ' + name)
            if name == 'gunicorn':
                worker_key = env['key']
            if name == 'ngrok':
                tunnel_attempts += 1
                if tunnel_attempts == 1:
                    raise OSError('fixture spawn failure')
            process = Mock(name=name)
            process.poll.return_value = None
            process.terminate.side_effect = lambda: events.append('stop ' + name)
            return process

        def sleep(seconds):
            if seconds == 5:
                events.append('backoff')
                if events.count('backoff') == 2:
                    handlers[signal.SIGTERM](None, None)

        model_key = Mock()
        model_key.is_file.return_value = True
        with patch.object(supervisor.signal, 'signal', side_effect=lambda sig, fn: handlers.update({sig: fn})), \
             patch.object(supervisor, 'health', side_effect=health), \
             patch.object(supervisor, 'worker_env', side_effect=lambda _vault, _path, key: {'key': key}), \
             patch.object(supervisor, 'start', side_effect=start), \
             patch.object(supervisor, 'on_ac_power', return_value=True), \
             patch.object(supervisor.time, 'sleep', side_effect=sleep):
            supervisor.run(None, model_key)

        self.assertEqual(model_failure_checks, [51337, 51337])
        self.assertEqual(events, [
            'start gunicorn', 'start ngrok', 'stop gunicorn', 'backoff',
            'start gunicorn', 'start ngrok', 'start caffeinate',
            'stop ngrok', 'stop gunicorn', 'stop caffeinate', 'backoff',
        ])
