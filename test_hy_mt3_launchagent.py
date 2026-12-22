from pathlib import Path
import plistlib
import os
import subprocess
import tempfile
import unittest

OPS = Path(__file__).parent / "ops"
PLIST = OPS / "th.shem.hy-mt3-model.plist"
SCRIPT = OPS / "hy_mt3_launchagent.sh"


STUBS = {
    "launchctl": 'echo "launchctl $*" >> "$STUB_LOG"\n[ "$1" = print ] && [ -z "$LOADED" ] && exit 113\n[ "$1" = bootstrap ] && [ -n "$FAIL_BOOTSTRAP" ] && exit 5\nexit 0\n',
    "lsof": 'state=$(/bin/ps -p "$MODEL_PID" -o stat= 2>/dev/null)\ncase "$state" in ""|Z*) ;; *) echo "$MODEL_PID" ;; esac\nexit 0\n',
    "ps": 'echo llama-server\n',
    "nohup": 'echo "nohup $1" >> "$STUB_LOG"\n',
    "curl": '[ -n "$HEALTH_UP" ] || grep -q "^nohup" "$STUB_LOG" && printf 200 || printf 000\n',
}


def load():
    return plistlib.loads(PLIST.read_bytes())


class ModelLaunchAgentTest(unittest.TestCase):
    def test_restarts_on_boot_and_exit_without_a_crash_loop(self):
        agent = load()
        self.assertEqual(agent["Label"], "th.shem.hy-mt3-model")
        self.assertIs(agent["RunAtLoad"], True)
        self.assertIs(agent["KeepAlive"], True)
        self.assertGreaterEqual(agent["ThrottleInterval"], 10)

    def test_listens_only_on_loopback_with_a_key_file_and_no_ui(self):
        args = load()["ProgramArguments"]
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertEqual(args[args.index("--port") + 1], "51337")
        self.assertIn("--api-key-file", args)
        self.assertIn("--no-ui", args)
        self.assertNotIn("--api-key", args)
        self.assertEqual(args[args.index("--sleep-idle-seconds") + 1], "60")
        self.assertEqual(args[args.index("-np") + 1], "1")
        self.assertEqual(args[args.index("-c") + 1], "2048")

    def test_plist_holds_paths_only_never_the_key_itself(self):
        args = load()["ProgramArguments"]
        key_path = Path(args[args.index("--api-key-file") + 1])
        self.assertEqual(key_path.name, "api.key")
        self.assertNotIn("EnvironmentVariables", load())

    def test_logs_go_to_the_translator_log_folder(self):
        agent = load()
        for field in ("StandardOutPath", "StandardErrorPath"):
            self.assertIn("/Library/Logs/shem-translator/", agent[field])

    def test_script_is_valid_and_install_refuses_without_confirmation(self):
        self.assertEqual(subprocess.run(["zsh", "-n", str(SCRIPT)]).returncode, 0)
        result = subprocess.run([str(SCRIPT), "install"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--confirm", result.stdout)

    def test_script_check_passes_on_this_machine(self):
        result = subprocess.run([str(SCRIPT), "check"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class InstallRollbackTest(unittest.TestCase):
    def run_install(self, launch_agents=True, fail_bootstrap=False, healthy=False, stubborn=False, command=("install", "--confirm"), loaded=False):
        with tempfile.TemporaryDirectory() as home:
            stubs = Path(home) / "stubs"
            stubs.mkdir()
            for name, body in STUBS.items():
                (stubs / name).write_text("#!/bin/sh\n" + body)
                (stubs / name).chmod(0o755)
            if launch_agents:
                (Path(home) / "Library/LaunchAgents").mkdir(parents=True)
            log = Path(home) / "calls.log"
            log.write_text("")
            model = subprocess.Popen(["sh", "-c", 'trap "" TERM; while :; do sleep 1; done'] if stubborn else ["sleep", "120"])
            env = {**os.environ, "HOME": home, "PATH": f"{stubs}:{os.environ['PATH']}", "STUB_LOG": str(log), "MODEL_PID": str(model.pid), "HY_MT3_STOP_WAIT": "2"}
            if loaded:
                env["LOADED"] = "1"
            if fail_bootstrap:
                env["FAIL_BOOTSTRAP"] = "1"
            if healthy:
                env["HEALTH_UP"] = "1"
            try:
                result = subprocess.run([str(SCRIPT), *command], capture_output=True, text=True, env=env, timeout=120)
                try:
                    model.wait(timeout=2)
                    stopped = True
                except subprocess.TimeoutExpired:
                    stopped = False
                plist = Path(home) / "Library/LaunchAgents/th.shem.hy-mt3-model.plist"
                installed = plist.exists()
                self.mode = oct(plist.stat().st_mode & 0o777) if installed else None
                return result, log.read_text(), stopped, installed
            finally:
                model.kill()
                model.wait()

    def test_failed_bootstrap_after_the_manual_model_stopped_restores_it(self):
        result, calls, stopped, installed = self.run_install(fail_bootstrap=True)
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertTrue(stopped)
        self.assertIn("launchctl bootstrap", calls)
        self.assertIn("launchctl bootout", calls)
        self.assertIn("nohup", calls)
        self.assertFalse(installed)

    def test_failed_plist_copy_leaves_the_manual_model_running(self):
        result, calls, stopped, installed = self.run_install(launch_agents=False)
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertFalse(stopped)
        self.assertNotIn("nohup", calls)
        self.assertNotIn("bootstrap", calls)
        self.assertNotIn("bootout", calls)

    def test_successful_install_does_not_roll_back(self):
        result, calls, stopped, installed = self.run_install(healthy=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(stopped)
        self.assertTrue(installed)
        self.assertIn("launchctl bootstrap", calls)
        self.assertNotIn("bootout", calls)
        self.assertNotIn("nohup", calls)
        self.assertEqual(self.mode, "0o600")

    def test_manual_model_that_ignores_stop_is_left_running_and_not_duplicated(self):
        result, calls, stopped, installed = self.run_install(stubborn=True)
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertFalse(stopped)
        self.assertFalse(installed)
        self.assertNotIn("nohup", calls)
        self.assertNotIn("bootstrap", calls)

    def test_rollback_with_the_port_still_held_starts_nothing_and_fails(self):
        result, calls, stopped, installed = self.run_install(stubborn=True, command=("rollback",))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("nohup", calls)
        self.assertNotIn("restored", result.stdout)
        self.assertIn("still occupied", result.stdout)

    def test_install_refuses_when_the_job_is_already_loaded(self):
        result, calls, stopped, installed = self.run_install(loaded=True)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertFalse(stopped)
        self.assertNotIn("bootstrap", calls)


if __name__ == "__main__":
    unittest.main()
