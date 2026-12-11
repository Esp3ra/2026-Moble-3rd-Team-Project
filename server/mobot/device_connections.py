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
import threading
from urllib.parse import urlsplit

from process_owner import KillOnCloseJob, pid_alive, read_owner_record

# A launched adapter closes itself within a few seconds of its owner server
# stopping. A restarted server waits this long for that adapter before deciding.
ORPHAN_ADAPTER_WAIT_SECONDS = 15.0
_TRANSPORT_JOB = None
TUNNEL_POLL_SECONDS = 0.5
TUNNEL_RETRY_SECONDS = 1.0
TUNNEL_MAX_RETRY_SECONDS = 30.0
TUNNEL_STABLE_SECONDS = 60.0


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


class _SshTunnel:
    """Supervise one transport; never issue or replay device commands."""

    def __init__(self, device, alias, port):
        self.device, self.alias, self.port = device, alias, port
        self.process = None
        self.retry_at = 0.0
        self.delay = TUNNEL_RETRY_SECONDS
        self.started_at = 0.0
        self.port_busy = False

    def _retry(self, now):
        self.retry_at = now + self.delay
        self.delay = min(self.delay * 2, TUNNEL_MAX_RETRY_SECONDS)

    def tick(self, now):
        if self.process is not None:
            result = self.process.poll()
            if result is None:
                if now - self.started_at >= TUNNEL_STABLE_SECONDS:
                    self.delay = TUNNEL_RETRY_SECONDS
                return
            print(f"{self.device}: SSH 종료({result}) · 연결 재시도 대기", flush=True)
            self.process = None
            self._retry(now)
            return
        if now < self.retry_at:
            return
        # A listener may have appeared after our child exited. Never stop it
        # or race it for the port; retain it until it goes away itself.
        if _listening(self.port):
            if not self.port_busy:
                print(f"{self.device}: 다른 로컬 연결 사용 · SSH 재실행 대기", flush=True)
            self.port_busy = True
            self.retry_at = now + TUNNEL_MAX_RETRY_SECONDS
            return
        self.port_busy = False
        try:
            self.process = subprocess.Popen([
                "ssh", "-NT", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=5",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", self.alias,
            ])
        except OSError:
            print(f"{self.device}: SSH 실행 실패 · 연결 재시도 대기", flush=True)
            self._retry(now)
            return
        self.started_at = now
        _tie_to_server(self.process)
        print(f"{self.device}: SSH 연결 시도 시작 · 장비 상태 조회로 복구 확인", flush=True)

    def close(self):
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def start_transports(settings):
    """Restart server-owned SSH children; leave existing external listeners alone."""
    configured = []
    ports = set()
    for device, config in settings.items():
        alias = config.get("ssh_tunnel_host")
        if not alias:
            continue
        url = urlsplit(config.get("base_url", ""))
        if (not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", alias)
                or url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
                or url.port in ports):
            raise ValueError(f"{device}: SSH 호스트 별칭과 중복 없는 로컬 장비 포트를 확인하세요.")
        ports.add(url.port)
        configured.append((device, alias, url.port))

    tunnels = []
    stopped = threading.Event()
    worker = None

    def supervise():
        while not stopped.wait(TUNNEL_POLL_SECONDS):
            for tunnel in tunnels:
                if stopped.is_set():
                    return
                tunnel.tick(time.monotonic())

    try:
        for device, alias, port in configured:
            if _listening(port):
                print(f"{device}: 기존 로컬 연결 사용", flush=True)
                continue
            tunnel = _SshTunnel(device, alias, port)
            tunnels.append(tunnel)
            tunnel.tick(time.monotonic())
        if tunnels:
            worker = threading.Thread(target=supervise, name='mobot-ssh-transports', daemon=True)
            worker.start()
        yield
    finally:
        stopped.set()
        if worker is not None and worker.ident is not None:
            worker.join()
        for tunnel in tunnels:
            tunnel.close()
