"""Launch configured SSH transports. Remote device services manage their own lifetime."""
import re
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from contextlib import contextmanager
import json
import time
from urllib.parse import urlsplit

from process_owner import KillOnCloseJob, pid_alive, read_owner_record

# A launched adapter closes itself within a few seconds of its owner server
# stopping. A restarted server waits this long for that adapter before deciding.
ORPHAN_ADAPTER_WAIT_SECONDS = 15.0
_TRANSPORT_JOB = None


@contextmanager
def start_local_agv(settings, settings_path):
    """Own only the local adapter launched by this server. Startup never registers a position."""
    config = settings.get('AGV', {})
    url = urlsplit(config.get('base_url', ''))
    profile = Path(settings_path).with_name('agv-adapter.json')
    if (config.get('auto_start', True) is not True or url.scheme != 'http'
            or url.hostname != '127.0.0.1' or not url.port or not profile.is_file()):
        yield
        return
    process = None
    try:
        launch = not _listening(url.port)
        if not launch:
            record = _owner_record(profile)
            if record and record['owner_pid'] != os.getpid() and not pid_alive(record['owner_pid']):
                # Left by a server that is gone. It watches that server and closes
                # itself normally; wait for that instead of keeping a stale lease.
                print('AGV: adapter of a stopped server is closing; waiting before a fresh start', flush=True)
                launch = _wait_until_closed(url.port, ORPHAN_ADAPTER_WAIT_SECONDS)
                if not launch:
                    print('AGV: previous adapter did not close; retained without restart', flush=True)
            else:
                # A live owner, or an adapter started manually or by an older build.
                print('AGV: existing local adapter listener retained', flush=True)
        if launch:
            runner = Path(__file__).parent / 'scripts/run_live_agv.py'
            options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {}
            try:
                process = subprocess.Popen(
                    [sys.executable, '-B', str(runner), '--owner-pid', str(os.getpid()),
                     '--settings', str(settings_path)], **options)
                print('AGV: local adapter starting; readiness is reported by its status API', flush=True)
            except OSError:
                print('AGV: adapter could not start; inspect configuration and device state', flush=True)
        yield
    finally:
        if process is not None and process.poll() is None:
            try:
                if os.name == 'nt':
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                else:
                    process.kill()
                process.wait(timeout=5)


def _listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.25):
            return True
    except OSError:
        return False


def _wait_until_closed(port, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _listening(port):
            return True
        time.sleep(.25)
    return not _listening(port)


def _owner_record(profile):
    try:
        journal = json.loads(profile.read_text(encoding='utf-8-sig')).get('journal_path')
    except (OSError, ValueError, AttributeError):
        return None
    return read_owner_record(Path(journal)) if isinstance(journal, str) and journal else None


def _tie_to_server(process):
    global _TRANSPORT_JOB
    if _TRANSPORT_JOB is None:
        _TRANSPORT_JOB = KillOnCloseJob()
    try:
        _TRANSPORT_JOB.assign(process)
    except (OSError, AttributeError, ValueError):
        pass  # The tunnel still works; it is only not closed automatically.


@contextmanager
def start_transports(settings):
    children = []
    try:
        for device, config in settings.items():
            alias = config.get("ssh_tunnel_host")
            if not alias:
                continue
            url = urlsplit(config.get("base_url", ""))
            if (not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", alias)
                    or url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port):
                raise ValueError(f"{device}: SSH 호스트 별칭과 로컬 장비 포트를 확인하세요.")
            try:
                with socket.create_connection(("127.0.0.1", url.port), timeout=.25):
                    print(f"{device}: 기존 로컬 연결 사용", flush=True)
                    continue
            except OSError:
                pass
            try:
                process = subprocess.Popen([
                    "ssh", "-NT", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=5",
                    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", alias,
                ])
            except OSError:
                print(f"{device}: SSH 프로그램을 실행하지 못했습니다.", flush=True)
            else:
                # An SSH tunnel has no device state: end it with this server, even after a forced kill.
                _tie_to_server(process)
                children.append(process)
        yield
    finally:
        for process in children:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
