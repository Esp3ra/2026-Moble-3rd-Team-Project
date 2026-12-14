"""python -m devices.mycobot_pi --config /private/arm.json [--check]."""
import argparse
import json
import logging
import secrets
import signal
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from flask import Flask, request
from werkzeug.serving import make_server, WSGIRequestHandler
from factory_v1.common import Fault, require, now
from factory_v1.devices import create_adapter_api
from .adapter import ArmAdapter
from .assembly import IDS, Profile
from factory_v1.assembly_parts import enabled_parts
from .driver import MyCobotDriver, VisionEvidence

LOG = logging.getLogger('mobot.arm')


class ProcessLock:
    def __init__(self, path):
        self.file = open(str(path)+'.lock', 'a+b')
        if __import__('os').name == 'nt':
            import msvcrt
            if self.file.tell() == 0: self.file.write(b'0'); self.file.flush()
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self): self.file.close()


def validate_config(config):
    require(config.get('execution_mode', 'cam2_cartesian_v1') in ('cam2_cartesian_v1', 'taught_joint_v1'),
            '명시한 ARM 실행 방식을 확인하세요.')
    for key in ('controller_token', 'device_token'):
        require(isinstance(config.get(key), str) and len(config[key]) >= 32, '32자 이상의 독립 인증키가 필요합니다: '+key)
    require(config['controller_token'] != config['device_token'], '제어·이벤트 키를 분리하세요.')
    require(type(config.get('controller_timeout_seconds')) in (int, float) and 1 <= config['controller_timeout_seconds'] <= 30, '제어 통신 감시 시간 오류')
    url = urlsplit(config.get('server_url', ''))
    require((url.scheme == 'https' or url.scheme == 'http' and url.hostname == '127.0.0.1') and url.hostname and not url.username and not url.password and not url.query and not url.fragment and url.path in ('', '/'), '서버는 내부 HTTPS 또는 로컬 터널 주소여야 합니다.')
    require(config.get('listen_host', '127.0.0.1') in ('127.0.0.1', '::1') or config.get('tls_certificate') and config.get('tls_private_key'), '원격 바인딩에는 TLS 설정이 필요합니다.')
    require(type(config.get('listen_port')) is int and 1 <= config['listen_port'] <= 65535, '포트 범위 오류')
    require(config.get('serial_port') and config.get('baudrate') == 1000000, '280 Pi 시리얼 포트·속도를 확인하세요.')


def create_app(adapter, config):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=32768, V1_ADAPTER_DEVICE='ARM', V1_CONTROLLER_TOKEN=config['controller_token'], V1_INTERNAL_NETWORKS=config['internal_networks'])
    app.extensions['factory_v1'] = SimpleNamespace(clients={'ARM': adapter})
    app.register_blueprint(create_adapter_api())

    @app.before_request
    def controller_seen():
        from factory_v1.api import internal_client
        if request.path.startswith('/device/v1/') and internal_client() and secrets.compare_digest(request.headers.get('Authorization', ''), 'Bearer '+config['controller_token']): adapter.touch()

    @app.errorhandler(Fault)
    def fault(error): return error.body, error.status

    @app.errorhandler(400)
    @app.errorhandler(413)
    def invalid(_): return Fault(400, 'BAD_REQUEST', '잘못된 요청 본문입니다.').body, 400

    @app.errorhandler(500)
    def failed(_): return Fault(503, 'DEVICE_UNAVAILABLE', '기록된 명령 결과와 현장을 확인하세요.', 'QUERY_FIRST').body, 503

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        return response
    return app


def deliver_once(adapter, config):
    with adapter.lock:
        rows = adapter.db.execute('SELECT body FROM events WHERE delivered=0 AND boot=? ORDER BY seq LIMIT 50', (adapter.boot,)).fetchall()
    for row in rows:
        event = json.loads(row[0])
        req = urllib.request.Request(config['server_url'].rstrip('/')+'/api/v1/device-events', data=row[0].encode(), headers={'Authorization': 'Bearer '+config['device_token'], 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=2) as response:
                ack = json.load(response)
                if response.status != 200 or ack.get('event_id') != event['event_id']: return
            with adapter.transaction() as db: db.execute('UPDATE events SET delivered=1 WHERE event_id=?', (event['event_id'],))
        except (OSError, ValueError): return


class QuietRequests(WSGIRequestHandler):
    def log_request(self, *args, **kwargs): pass


def main():
    parser = argparse.ArgumentParser(description='MOBOT order-driven myCobot ARM v1')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--init-config', action='store_true')
    parser.add_argument('--check', action='store_true', help='Validate files only; never connect or move')
    parser.add_argument('--reconcile', action='store_true', help='Offline recovery: read verified empty standby, retain old command results')
    args = parser.parse_args()
    path = args.config.resolve()
    if args.init_config:
        require(not path.exists(), '기존 설정을 덮어쓰지 않습니다.', 409, 'CONFLICT')
        data = json.loads(Path(__file__).with_name('config.example.json').read_text(encoding='utf-8'))
        data.update(controller_token=secrets.token_urlsafe(32), device_token=secrets.token_urlsafe(32))
        data['evidence']['token'] = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('x', encoding='utf-8') as output: json.dump(data, output, indent=2)
        path.chmod(0o600)
        print('비공개 설정을 만들었습니다. 부품 배치·실측 프로필을 등록하세요.')
        return
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    validate_config(config)
    taught = config.get('execution_mode', 'cam2_cartesian_v1') == 'taught_joint_v1'
    profile_path = Path(config['profile_path'])
    if not profile_path.is_absolute(): profile_path = path.parent/profile_path
    profile = json.loads(profile_path.read_text(encoding='utf-8-sig'))
    if taught:
        from .taught_profile import TaughtProfile
        from .taught_driver import TaughtDriver
        profile = TaughtProfile(profile)
        # Validate before opening UART, creating a journal or starting HTTP.
        profile.validate()
    if args.check:
        if taught:
            print(json.dumps(dict(execution_mode='taught_joint_v1',
                                  route_id=profile.data['route_id'], route_sha256=profile.route_sha256,
                                  approved_orders=[row['spec'] for row in profile.data['orders']],
                                  robot_connected=False), ensure_ascii=False))
            print('PASS: configuration and routes validated; hardware was not operated')
            return
        active = enabled_parts(profile)
        missing = [code for code in active if profile.get('parts', {}).get(code, {}).get('approved') is not True]
        print(json.dumps({'enabled_parts': active, 'unregistered_parts': missing,
                          'deferred_parts': [code for code in IDS if code not in active],
                          'robot_connected': False}, ensure_ascii=False))
        Profile(profile).validate()
        print('PASS: configuration and routes validated; hardware was not operated')
        return
    journal = Path(config['journal_path'])
    if not journal.is_absolute(): journal = path.parent/journal
    journal.parent.mkdir(parents=True, exist_ok=True)
    config['journal_path'] = str(journal)
    if taught:
        handoff_path = Path(profile.data['handoff']['teach_state_path'])
        if not handoff_path.is_absolute(): handoff_path = profile_path.parent/handoff_path
        config['teach_state_path'] = str(handoff_path.resolve())
        config['taught_journal_path'] = str(journal.with_suffix('.taught.jsonl'))
    ownership = ProcessLock(journal)
    if taught:
        driver = TaughtDriver(config, profile)
    else:
        evidence = VisionEvidence(config['evidence'], profile['calibration_id'])
        driver = MyCobotDriver(config, profile, evidence)
    adapter = ArmAdapter(config, driver, profile)
    if args.reconcile:
        try:
            if not taught: Profile(profile).validate()
            driver.connect()
            driver.at(profile.data['standby'] if taught else profile['standby'])
            observation = (dict(gripper=driver.empty(), controller_standby_verified=True,
                                physical_assembly_verified=False) if taught else evidence.check('EMPTY'))
            with adapter.transaction() as db:
                db.execute('INSERT INTO audit(command_id,kind,detail,recorded_at) VALUES(NULL,?,?,?)',
                           ('OPERATOR_RECONCILED', json.dumps(observation), now()))
                db.execute('DELETE FROM recovery WHERE id=1')
            print('빈 집게·대기 위치 관측으로 ARM 복구를 기록했습니다. 이전 UNKNOWN 결과는 유지했습니다. 서버 회차도 별도 대조하세요.')
        finally:
            driver.close()
            adapter.close()
            ownership.close()
        return
    events_stop = threading.Event()
    def events():
        while not events_stop.wait(.25):
            try: deliver_once(adapter, config)
            except Exception: LOG.exception('ARM event delivery deferred')
    sender = threading.Thread(target=events, daemon=True, name='arm-events')
    sender.start()
    tls = (config['tls_certificate'], config['tls_private_key']) if config.get('tls_certificate') and config.get('tls_private_key') else None
    server = make_server(config.get('listen_host', '127.0.0.1'), config['listen_port'], create_app(adapter, config), threaded=True, ssl_context=tls, request_handler=QuietRequests)
    def close(*_):
        adapter.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    for name in ('SIGINT', 'SIGTERM'): signal.signal(getattr(signal, name), close)
    http_worker = None
    try:
        if taught:
            # TeachController's SIGALRM timeout belongs to the main thread.
            # HTTP accepts/journals commands; it never operates the robot.
            http_worker = threading.Thread(target=server.serve_forever,
                                           name='arm-http', daemon=True)
            http_worker.start()
            adapter.run()
            # A fault closes UART, but HTTP and the durable event sender must
            # remain available for result queries and failure delivery. Never
            # reconnect/replay from this loop; recovery is an offline action.
            while not adapter.stop.wait(.1):
                pass
        else:
            adapter.start()
            server.serve_forever()
    finally:
        adapter.stop.set()
        if http_worker is not None:
            server.shutdown()
            http_worker.join(timeout=5)
        events_stop.set()
        sender.join(timeout=3)
        adapter.close()
        server.server_close()
        ownership.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
