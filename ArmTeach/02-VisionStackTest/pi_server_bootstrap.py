"""Run on Pi via SSH stdin. Start the existing server, never restart/kill it."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SERVER = Path.home() / 'mycobot-test' / 'start_server.py'


def listener():
    result = subprocess.run(['ss','-H','-ltnp','sport = :9000'],
                            capture_output=True,text=True,check=True,timeout=2)
    if not result.stdout.strip(): return None
    pids = re.findall(r'pid=(\d+)',result.stdout)
    for pid in pids:
        try:
            command = Path('/proc',pid,'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        if str(SERVER).encode() in command:
            return int(pid)
    raise RuntimeError('9000 포트를 다른 프로그램이 사용 중입니다. 자동 종료하지 않았습니다.')


def ensure_server():
    pid=listener()
    if pid: return {'status':'already_running','pid':pid,'port':9000}
    if not SERVER.is_file():
        raise RuntimeError('Pi에 기존 서버 파일이 없습니다: '+str(SERVER))
    # The lock held by main serializes concurrent button presses from PCs.
    with (SERVER.parent/'tcp_server.log').open('ab',buffering=0) as log:
        child=subprocess.Popen([sys.executable,'-u',str(SERVER)],cwd=str(SERVER.parent),
                               stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                               start_new_session=True,close_fds=True)
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        pid=listener()
        if pid: return {'status':'started','pid':pid,'port':9000}
        code=child.poll()
        if code is not None:
            raise RuntimeError('Pi 서버 시작 실패 (종료 코드 %s). tcp_server.log를 확인하세요.' % code)
        time.sleep(.1)
    raise RuntimeError('서버 프로세스는 시작했으나 9000 포트 준비를 확인하지 못했습니다. PID %s' % child.pid)


def main():
    import fcntl
    lock_dir=Path.home()/'.cache'
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir/'mycobot-server-start.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result=ensure_server()
            print(json.dumps(result),flush=True)
        except Exception as exc:
            print(json.dumps({'status':'error','message':str(exc)}),flush=True)
            raise SystemExit(1)


if __name__=='__main__': main()
