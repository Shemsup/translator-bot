from pathlib import Path
import plistlib
import subprocess
import unittest

OPS = Path(__file__).parent / "ops"
PLIST = OPS / "th.shem.hy-mt3-model.plist"
SCRIPT = OPS / "hy_mt3_launchagent.sh"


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


if __name__ == "__main__":
    unittest.main()
