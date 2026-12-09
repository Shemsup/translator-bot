"""Keep one local translator worker and its restricted public tunnel together."""

import argparse
import os
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import re
import secrets
import sys
import signal
import subprocess
import threading
import time


SECRET_NAMES = ('CHANNEL_ACCESS_TOKEN', 'CHANNEL_SECRET', 'ALLOWED_USER_ID',
                'GAS_WEBAPP_URL', 'DRIVE_FOLDER_ID')
ROOT = Path(__file__).resolve().parent.parent
# Only fixed "event=name key=value" metadata lines are kept. Anything else
# (tracebacks, chat text, IDs, tokens) is discarded unread.
# Key names are an allowlist matching every event= print in translator_bot.py;
# a line carrying any other key (for example token=...) is discarded.
EVENT_KEYS = ('status', 'method', 'category', 'reason', 'source', 'mode',
              'fallback', 'count', 'index', 'attempt', 'elapsed_s', 'type', 'http')
EVENT_LINE = re.compile(r'event=[a-z_]+(?: (?:%s)=[A-Za-z0-9_.:/-]{1,40}){0,8}' % '|'.join(EVENT_KEYS))
EVENT_LOG_BYTES = 256 * 1024


def keep_event_line(raw):
    line = raw.decode('utf-8', 'ignore').strip() if isinstance(raw, bytes) else str(raw).strip()
    return line if len(line) <= 400 and EVENT_LINE.fullmatch(line) else None


def open_log(path):
    """Open the log for append, never through a symlink, and force 0600."""
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(handle, 0o600)
    except OSError:
        os.close(handle)
        raise
    return handle


def drain_events(stream, path, limit=EVENT_LOG_BYTES):
    """Copy safe metadata lines to a rotating 0600 file; always empty the pipe."""
    handle = None
    try:
        if path is not None:
            try:
                handle = open_log(path)
            except OSError:
                handle = None
        for raw in stream:
            line = keep_event_line(raw)
            if line is None:
                continue
            try:
                if handle is None:
                    # an earlier rotation failed; try to reopen rather than stay silent
                    if path is None:
                        continue
                    handle = open_log(path)
                if os.fstat(handle).st_size >= limit:
                    old, handle = handle, None  # never keep a closed fd
                    os.close(old)
                    os.replace(path, str(path) + '.1')
                    handle = open_log(path)
                stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                os.write(handle, f'{stamp} {line}\n'.encode())
            except OSError:
                continue
    finally:
        if handle is not None:
            try:
                os.close(handle)
            except OSError:
                pass


def worker_env(vault, model_key, readiness_key):
    values = {name: (vault / name).read_text().strip() for name in SECRET_NAMES}
    if not all(values.values()) or not re.fullmatch(r'C[0-9a-fA-F]{32}', values['ALLOWED_USER_ID']):
        raise ValueError('Expected the configured LINE credentials and one permitted group')
    return {
        'PATH': '/opt/homebrew/bin:/usr/bin:/bin',
        'HOME': str(Path.home()),
        **values,
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONUNBUFFERED': '1',
        'TRANSLATION_PROVIDER': 'hy_mt3_local',
        'LINE_LOCAL_READINESS_KEY': readiness_key,
        'HY_MT3_VERIFY_TRANSLATIONS': '1' if os.environ.get('HY_MT3_VERIFY_TRANSLATIONS') == '1' else '0',
        'HY_MT3_DELAYED_REPLY': '1' if os.environ.get('HY_MT3_DELAYED_REPLY') == '1' else '0',
        'HY_MT3_API_KEY_FILE': str(model_key),
        'HY_MT3_API_BASE_URL': 'http://127.0.0.1:51337/v1/chat/completions',
    }


def health(port, readiness_key=None):
    headers = {'X-Local-Readiness': readiness_key} if readiness_key else {}
    connection = HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        connection.request('GET', '/health', headers=headers)
        response = connection.getresponse()
        return response.status == 200 and (not readiness_key or response.read(16) == b'ready')
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def on_ac_power():
    status = subprocess.check_output(['/usr/bin/pmset', '-g', 'ps'], text=True)
    return "'AC Power'" in status.splitlines()[0]


def start(command, env=None, event_log=None):
    if event_log is None:
        return subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    process = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    threading.Thread(target=drain_events, args=(process.stdout, event_log), daemon=True).start()
    return process


def close(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(vault, model_key, event_log=None):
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
                readiness_key = secrets.token_hex(32)
                worker = start(['/opt/homebrew/bin/gunicorn', '--workers', '1', '--threads', '4',
                                '--bind', '127.0.0.1:5051', 'translator_bot:app'],
                               worker_env(vault, model_key, readiness_key),
                               **({'event_log': event_log} if event_log else {}))
                for _ in range(40):
                    if not running or worker.poll() is not None or health(5051, readiness_key):
                        break
                    time.sleep(.25)
                if running and worker.poll() is None and health(5051, readiness_key) and health(51337):
                    tunnel = start(['/opt/homebrew/bin/ngrok', 'http', '127.0.0.1:5051',
                                    '--url', 'https://tycoon-expulsion-subtype.ngrok-free.dev',
                                    '--inspect=false', '--traffic-policy-file',
                                    str(ROOT / 'ops/ngrok-callback-only.yml')])
                    consecutive_failures = 0
                    while running and worker.poll() is None and tunnel.poll() is None:
                        ready = health(51337) and health(5051, readiness_key)
                        consecutive_failures = 0 if ready else consecutive_failures + 1
                        if consecutive_failures >= 2:
                            break
                        if on_ac_power():
                            if guard is None or guard.poll() is not None:
                                guard = start(['/usr/bin/caffeinate', '-i', '-s', '-w', str(os.getpid())])
                        else:
                            close(guard)
                            guard = None
                        time.sleep(2)
        except OSError:
            print('event=supervisor status=retry_after_os_error', file=sys.stderr, flush=True)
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
    parser.add_argument('--event-log', type=Path, help='rotating metadata-only worker event log (primary operator triage channel); '
                        'use a path inside a 0700 folder outside the git release, e.g. ~/Library/Logs/shem-translator/events.log')
    options = parser.parse_args()
    run(options.vault, options.model_key_file, options.event_log)
