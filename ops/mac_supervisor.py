"""Keep one local translator worker and its restricted public tunnel together."""

import argparse
from contextlib import suppress
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from urllib.error import URLError
from urllib.request import urlopen


SECRET_NAMES = ('CHANNEL_ACCESS_TOKEN', 'CHANNEL_SECRET', 'ALLOWED_USER_ID',
                'GAS_WEBAPP_URL', 'DRIVE_FOLDER_ID')
ROOT = Path(__file__).resolve().parent.parent


def worker_env(vault, model_key):
    values = {name: (vault / name).read_text().strip() for name in SECRET_NAMES}
    if not all(values.values()) or not re.fullmatch(r'C[0-9a-fA-F]{32}', values['ALLOWED_USER_ID']):
        raise ValueError('Expected the configured LINE credentials and one permitted group')
    return {
        'PATH': '/opt/homebrew/bin:/usr/bin:/bin',
        'HOME': str(Path.home()),
        **values,
        'PYTHONDONTWRITEBYTECODE': '1',
        'TRANSLATION_PROVIDER': 'hy_mt3_local',
        'HY_MT3_API_KEY_FILE': str(model_key),
        'HY_MT3_API_BASE_URL': 'http://127.0.0.1:51337/v1/chat/completions',
    }


def health(port):
    with suppress(OSError, URLError):
        with urlopen(f'http://127.0.0.1:{port}/health', timeout=2) as response:
            return response.status == 200
    return False


def on_ac_power():
    status = subprocess.check_output(['/usr/bin/pmset', '-g', 'ps'], text=True)
    return "'AC Power'" in status.splitlines()[0]


def start(command, env=None):
    return subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def close(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(vault, model_key):
    running = True

    def stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    while running:
        worker = tunnel = guard = None
        try:
            if model_key.is_file() and health(51337) and not health(5051):
                worker = start(['/opt/homebrew/bin/gunicorn', '--workers', '1', '--threads', '4',
                                '--bind', '127.0.0.1:5051', 'translator_bot:app'],
                               worker_env(vault, model_key))
                for _ in range(40):
                    if not running or worker.poll() is not None or health(5051):
                        break
                    time.sleep(.25)
                if running and worker.poll() is None and health(5051):
                    tunnel = start(['/opt/homebrew/bin/ngrok', 'http', '127.0.0.1:5051',
                                    '--url', 'https://tycoon-expulsion-subtype.ngrok-free.dev',
                                    '--inspect=false', '--traffic-policy-file',
                                    str(ROOT / 'ops/ngrok-callback-only.yml')])
                    while running and worker.poll() is None and tunnel.poll() is None:
                        if on_ac_power():
                            if guard is None or guard.poll() is not None:
                                guard = start(['/usr/bin/caffeinate', '-i', '-s', '-w', str(os.getpid())])
                        else:
                            close(guard)
                            guard = None
                        time.sleep(2)
        finally:
            close(tunnel)
            close(worker)
            close(guard)
        if running:
            time.sleep(5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vault', type=Path, required=True)
    parser.add_argument('--model-key-file', type=Path, required=True)
    options = parser.parse_args()
    run(options.vault, options.model_key_file)
