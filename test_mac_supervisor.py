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
