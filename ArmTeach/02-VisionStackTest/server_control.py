"""Explicit SSH server start; no robot socket or motion commands."""
import ipaddress
import json
from pathlib import Path
import shutil
import subprocess


def start_pi_server(host):
    try:
        address=str(ipaddress.IPv4Address(host.strip()))
    except (ValueError,AttributeError) as exc:
        raise ValueError('Pi IP를 올바른 IPv4 주소로 입력하세요.') from exc
    ssh=shutil.which('ssh')
    if not ssh: raise RuntimeError('Windows OpenSSH 클라이언트를 찾지 못했습니다.')
    script=Path(__file__).with_name('pi_server_bootstrap.py').read_text(encoding='utf-8')
    command=[ssh,'-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
             '-o','ConnectTimeout=5','-o','HostName='+address,
             'mycobot','python3','-u','-']
    try:
        result=subprocess.run(command,input=script,capture_output=True,text=True,
                              encoding='utf-8',errors='replace',timeout=15,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError('Pi SSH 응답 시간 초과. Pi 전원·IP·네트워크를 확인하세요. 자동 재시도하지 않았습니다.') from exc
    try:
        data=json.loads(result.stdout.strip())
    except (ValueError,TypeError):
        detail=(result.stderr.strip() or result.stdout.strip())[-1200:]
        raise RuntimeError('Pi SSH 연결 실패. 기존 mycobot SSH 키·호스트 등록을 확인하세요. '+detail)
    if result.returncode or data.get('status') not in ('started','already_running'):
        raise RuntimeError(data.get('message','Pi 서버 시작 응답을 확인하지 못했습니다.'))
    return data
