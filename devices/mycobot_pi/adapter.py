"""Durable ARM command owner. Acknowledgement is never completion evidence."""
import copy
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from factory_v1 import contracts
from factory_v1.common import Fault, dump, identifier, now, require, uid
from .assembly import Assembly, Profile, SLOTS

ARM_MOTIONS = ('ASSEMBLE', contracts.REWORK_ACTION)


class ShutdownRequested(Fault):
    """A service stop request, distinct from a concurrent device failure."""
    def __init__(self):
        super().__init__(503, 'RECONCILE_REQUIRED', 'ARM 실행을 종료합니다.')


class ArmAdapter:
    def __init__(self, config, driver, profile):
        self.config, self.driver = config, driver
        self.taught = config.get('execution_mode', 'cam2_cartesian_v1') == 'taught_joint_v1'
        if self.taught:
            from .taught_profile import TaughtProfile
            self.profile = TaughtProfile(profile) if isinstance(profile, dict) else profile
        else:
            self.profile = Profile(profile)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.boot, self.online, self.paused = uid(), False, False
        self.last_controller, self.active, self.checkpoint = None, None, None
        self._gating = False
        self.worker = None
        self.db = sqlite3.connect(config['journal_path'], check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
          CREATE TABLE IF NOT EXISTS commands(command_id TEXT PRIMARY KEY,body TEXT NOT NULL,boot TEXT NOT NULL,state TEXT NOT NULL,result_event_id TEXT,error TEXT,updated_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY,boot TEXT NOT NULL,seq INTEGER NOT NULL,body TEXT NOT NULL,delivered INTEGER NOT NULL DEFAULT 0,UNIQUE(boot,seq));
          CREATE TABLE IF NOT EXISTS placements(checkpoint_id TEXT PRIMARY KEY,command_id TEXT NOT NULL,body TEXT);
          CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,command_id TEXT,kind TEXT NOT NULL,detail TEXT NOT NULL,recorded_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS recovery(id INTEGER PRIMARY KEY CHECK(id=1),reason TEXT NOT NULL);''')
        with self.transaction() as db:
            interrupted = db.execute("SELECT * FROM commands WHERE state IN ('ACCEPTED','RUNNING')").fetchall()
            for row in interrupted:
                self._fail(db, json.loads(row['body']), '재시작으로 실행 결과가 불확실합니다. 현장 대조 후 복구하세요.')
        self.fault = self.db.execute('SELECT 1 FROM recovery').fetchone() is not None
        if self.taught:
            self.driver.bind(self.gate, self.audit)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def configured(self):
        try:
            self.profile.validate()
            return True
        except (Fault, KeyError, TypeError, ValueError):
            return False

    def touch(self):
        with self.lock: self.last_controller = time.monotonic()

    def audit(self, kind, detail):
        with self.transaction() as db:
            db.execute('INSERT INTO audit(command_id,kind,detail,recorded_at) VALUES(?,?,?,?)',
                       (self.active['command_id'] if self.active else None, kind, dump(detail), now()))

    def _event(self, db, command, kind, data):
        seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM events WHERE boot=?', (self.boot,)).fetchone()[0]
        event = dict(event_id=uid(), device_id='ARM', boot_id=self.boot, event_seq=seq,
                     cycle_id=command['cycle_id'], command_id=command['command_id'], occurred_at=now(), kind=kind, data=data)
        contracts.event(event)
        db.execute('INSERT INTO events(event_id,boot,seq,body) VALUES(?,?,?,?)', (event['event_id'], self.boot, seq, dump(event)))
        return event['event_id']

    def _complete(self, command, kind, data):
        with self.transaction() as db:
            event = self._event(db, command, kind, data)
            db.execute("UPDATE commands SET state='COMPLETED',result_event_id=?,updated_at=? WHERE command_id=?", (event, now(), command['command_id']))

    def _fail(self, db, command, reason):
        error = Fault(503, 'RECONCILE_REQUIRED', reason[:400], 'OPERATOR').body
        event = self._event(db, command, 'DEVICE_FAILED', error)
        db.execute("UPDATE commands SET state='UNKNOWN',error=?,result_event_id=?,updated_at=? WHERE command_id=?",
                   (dump(error), event, now(), command['command_id']))
        db.execute('INSERT OR REPLACE INTO recovery VALUES(1,?)', (reason,))

    @staticmethod
    def result(row):
        command = json.loads(row['body'])
        return dict(command_id=row['command_id'], device_id='ARM', cycle_id=command['cycle_id'], state=row['state'],
                    updated_at=row['updated_at'], result_event_id=row['result_event_id'], error=json.loads(row['error']) if row['error'] else None)

    def submit(self, data, boot):
        contracts.command(data)
        require(data['device_id'] == 'ARM' and data['action'] in (*ARM_MOTIONS, 'PAUSE', 'RESUME'),
                'ARM 명령이 아닙니다.', 422, 'UNSUPPORTED_VERSION')
        with self.transaction() as db:
            require(boot == self.boot, '장비 부팅 세대가 바뀌었습니다.', 409, 'CONFLICT', 'QUERY_FIRST')
            previous = db.execute('SELECT * FROM commands WHERE command_id=?', (data['command_id'],)).fetchone()
            if previous:
                require(previous['body'] == dump(data), '동일 명령 ID의 내용이 다릅니다.', 409, 'CONFLICT')
                return self.result(previous)
            require(not self.stop.is_set(), 'ARM 실행을 종료합니다.', 503, 'DEVICE_UNAVAILABLE', 'OPERATOR')
            require(self.online, '로봇 연결과 좌표 기준을 확인하세요.', 503, 'DEVICE_UNAVAILABLE', 'OPERATOR')
            pending = db.execute("SELECT body FROM commands WHERE state IN ('ACCEPTED','RUNNING')").fetchall()
            commands = [json.loads(row[0]) for row in pending]
            require(not any(c['action'] not in ARM_MOTIONS for c in commands), '정지·재개 명령 처리 중입니다.', 409, 'CONFLICT')
            motions = [c for c in commands if c['action'] in ARM_MOTIONS]
            if motions: require(data['cycle_id'] == motions[0]['cycle_id'], '활성 회차가 다릅니다.', 409, 'STALE_CYCLE')
            if data['action'] in ARM_MOTIONS:
                require(not self.fault and not self.paused and not motions, 'ARM 작업·정지·복구 상태를 확인하세요.', 409, 'BAD_TRANSITION')
                require(not db.execute("SELECT 1 FROM commands WHERE json_extract(body,'$.cycle_id')=? "
                                       "AND json_extract(body,'$.action')=?",(data['cycle_id'],data['action'])).fetchone(),
                        '이미 해당 회차의 동작을 요청했습니다.',409,'STALE_CYCLE')
                if data['action']==contracts.REWORK_ACTION:
                    require(self.taught and self.profile.rework_enabled,'승인한 티칭 재작업 기능이 없습니다.',422,'UNSUPPORTED_VERSION')
                    self._require_rework_origin(db,data)
                self.profile.validate_command(data)
            elif data['action'] == 'RESUME':
                prior = db.execute('SELECT body,state,boot FROM commands WHERE command_id=?', (data['params']['pause_command_id'],)).fetchone()
                latest = db.execute("SELECT command_id FROM commands WHERE json_extract(body,'$.action')='PAUSE' AND state='COMPLETED' ORDER BY rowid DESC LIMIT 1").fetchone()
                require(not self.fault and self.paused and prior and latest and latest[0] == data['params']['pause_command_id'] and prior['state'] == 'COMPLETED' and prior['boot'] == self.boot and json.loads(prior['body'])['cycle_id'] == data['cycle_id'], '현재 정지 명령·회차를 대조하세요.', 409, 'BAD_TRANSITION')
            self.last_controller = time.monotonic()
            db.execute("INSERT INTO commands(command_id,body,boot,state,updated_at) VALUES(?,?,?,'ACCEPTED',?)", (data['command_id'], dump(data), self.boot, now()))
            return self.result(db.execute('SELECT * FROM commands WHERE command_id=?', (data['command_id'],)).fetchone())

    def _require_rework_origin(self, db, command):
        params = command['params']
        row = db.execute('SELECT * FROM commands WHERE command_id=?',(params['assembly_command_id'],)).fetchone()
        require(row and row['state']=='COMPLETED' and row['boot']==self.boot and row['result_event_id'],
                '같은 부팅의 조립 완료 증거가 필요합니다.',409,'STALE_CYCLE')
        assembly = json.loads(row['body'])
        require(assembly['action']=='ASSEMBLE' and assembly['cycle_id']==command['cycle_id']
                and all(assembly['params'].get(key)==params[key] for key in ('spec','route_id','route_sha256')),
                '이전 조립 회차·주문·경로와 다릅니다.',409,'STALE_CYCLE')
        latest = db.execute("SELECT command_id FROM commands WHERE boot=? "
                            "AND json_extract(body,'$.action') IN (?,?) ORDER BY rowid DESC LIMIT 1",
                            (self.boot,*ARM_MOTIONS)).fetchone()
        require(latest and latest['command_id']==row['command_id'],
                'ARM이 이미 다음 작업 회차로 진행했습니다.',409,'STALE_CYCLE')

    def placement(self, command_id, checkpoint_id, body, boot):
        require(not self.taught, '관절 경로 실행은 CAM2 장착 좌표를 사용하지 않습니다.',
                422, 'UNSUPPORTED_VERSION')
        contracts.placement(body)
        with self.transaction() as db:
            require(boot == self.boot, '부팅 세대 불일치', 409, 'CONFLICT')
            row = db.execute('SELECT * FROM placements WHERE checkpoint_id=?', (checkpoint_id,)).fetchone()
            require(row and row['command_id'] == command_id, '현재 장착 대기점이 아닙니다.', 409, 'BAD_TRANSITION')
            if row['body']:
                require(row['body'] == dump(body), '같은 대기점의 좌표가 다릅니다.', 409, 'CONFLICT')
                return  # Lost 204: acknowledge without another movement, even after advancing.
            require(not self.fault and not self.paused and self.active and self.checkpoint == checkpoint_id, '장착 대기 중이 아닙니다.', 409, 'BAD_TRANSITION')
            require(body['cycle_id'] == self.active['cycle_id'] and body['part'] == self.next_part, '장착 회차·부품 불일치', 409, 'STALE_CYCLE')
            point = self.profile.check_pose(body['place'])
            code = self.active['params']['initial_poses']['spec'][SLOTS[body['part']]]
            self.profile.paths(code, point)
            db.execute('UPDATE placements SET body=? WHERE checkpoint_id=?', (dump(body), checkpoint_id))

    def status(self):
        with self.lock:
            row = self.db.execute("SELECT * FROM commands WHERE state IN ('ACCEPTED','RUNNING') ORDER BY rowid LIMIT 1").fetchone()
            last = self.db.execute("SELECT command_id FROM commands WHERE state='COMPLETED' ORDER BY rowid DESC LIMIT 1").fetchone()
            capabilities = [contracts.TAUGHT_CAPABILITY if self.taught else contracts.REFRESH_CAPABILITY]
            if self.taught and self.profile.rework_enabled:
                capabilities.append(contracts.REWORK_CAPABILITY)
            return dict(device_id='ARM', boot_id=self.boot, mode='AUTO', state='FAULT' if self.fault else 'UNKNOWN' if not self.online or not self.configured() else 'PAUSED' if self.paused else 'BUSY' if row else 'IDLE',
                        cycle_id=json.loads(row['body'])['cycle_id'] if row else None, active_command_id=row['command_id'] if row else None,
                        last_completed_command_id=last[0] if last else None, observed_at=now(), online=self.online,
                        capabilities=capabilities)

    def command(self, command_id):
        identifier(command_id)
        with self.lock:
            row = self.db.execute('SELECT * FROM commands WHERE command_id=?', (command_id,)).fetchone()
            require(row is not None, '명령이 없습니다.', 404, 'NOT_FOUND')
            return self.result(row)

    def events(self, boot, after):
        with self.lock:
            require(boot == self.boot or self.db.execute('SELECT 1 FROM events WHERE boot=?', (boot,)).fetchone(), '부팅 세대가 없습니다.', 409, 'CONFLICT')
            return [json.loads(r[0]) for r in self.db.execute('SELECT body FROM events WHERE boot=? AND seq>? ORDER BY seq', (boot, after))]

    def gate(self):
        """Only the serial-owning worker handles controls, including while moving."""
        # A RESUME validation reads the controller, which itself checkpoints.
        # Do not process the still-accepted control twice through that callback.
        if self._gating:
            return False
        self._gating = True
        try:
            return self._gate()
        finally:
            self._gating = False

    def _gate(self):
        resumed = False
        while True:
            if self.stop.is_set():
                raise ShutdownRequested()
            if self.active:
                require(self.last_controller is not None and time.monotonic()-self.last_controller <= self.config['controller_timeout_seconds'], '제어 서버 통신이 끊겼습니다.', 503, 'RECONCILE_REQUIRED')
            with self.lock:
                row = self.db.execute("SELECT body FROM commands WHERE state='ACCEPTED' AND json_extract(body,'$.action') IN ('PAUSE','RESUME') ORDER BY rowid LIMIT 1").fetchone()
            if row:
                control = json.loads(row[0])
                if control['action'] == 'PAUSE':
                    self.driver.halt()
                    self.paused = True
                    self._complete(control, 'DEVICE_PAUSED', {'arm_motion_stopped': True})
                    require(not (self.taught and self.active),
                            '티칭 경로 실행 중 정지했습니다. 중간 명령을 재전송하지 않으며 현장 대조가 필요합니다.',
                            503, 'RECONCILE_REQUIRED', 'OPERATOR')
                else:
                    self.driver.resume_check()
                    self.paused = False
                    resumed = True
                    self._complete(control, 'DEVICE_RESUMED', {})
            if not self.paused: return resumed
            self.stop.wait(.05)

    def execute(self, command):
        self.active = copy.deepcopy(command)
        try:
            spec = self.profile.validate_command(command)
            with self.transaction() as db:
                db.execute("UPDATE commands SET state='RUNNING',updated_at=? WHERE command_id=?", (now(), command['command_id']))
            self.driver.begin(command)
            self.driver.at(self.profile.data['standby'])
            if self.taught:
                # run() acknowledges recorded controller steps, not the held
                # component or magnetic attachment. Keep a distinct event.
                params = command['params']
                rework = command['action']==contracts.REWORK_ACTION
                steps = self.profile.resolve_rework(spec,params['slot']) if rework else self.profile.resolve_order(spec)
                result = self.driver.execute_steps(steps)
                require(result.get('completed_steps') == len(steps)
                        and result.get('physical_assembly_verified') is False,
                        '티칭 동작 완료 응답이 불완전합니다.', 503, 'RECONCILE_REQUIRED', 'OPERATOR')
                self.gate()
                evidence = dict(route_id=self.profile.data['route_id'],route_sha256=self.profile.route_sha256,
                                **contracts.TAUGHT_EVIDENCE)
                if rework:
                    evidence.update(slot=params['slot'],previous_inspection_id=params['previous_inspection_id'])
                    self._complete(command,contracts.REWORK_COMPLETED,evidence)
                else:
                    evidence['completed_parts']=list(contracts.TAUGHT_PARTS)
                    self._complete(command,contracts.TAUGHT_COMPLETED,evidence)
                return
            done = []
            assembly = Assembly(self.profile, self.driver, self.audit)
            for part in command['params']['part_order']:
                self.gate()
                # Even the first part gets a frame taken after the clear-view checkpoint.
                self.next_part = part
                with self.transaction() as db:
                    self.checkpoint = self._event(db, command, 'ARM_PLACEMENT_REQUESTED', dict(completed_parts=done[:], next_part=part, gripper_clear=True))
                    db.execute('INSERT INTO placements(checkpoint_id,command_id) VALUES(?,?)', (self.checkpoint, command['command_id']))
                deadline = time.monotonic()+self.profile.data['placement_timeout_s']
                while True:
                    self.gate()
                    with self.lock: row = self.db.execute('SELECT body FROM placements WHERE checkpoint_id=?', (self.checkpoint,)).fetchone()
                    if row['body']: break
                    require(time.monotonic() < deadline, 'CAM2 장착 좌표 대기 시간이 지났습니다.', 503, 'RECONCILE_REQUIRED')
                    self.stop.wait(.05)
                place = json.loads(row['body'])['place']
                self.checkpoint = None
                assembly.part(spec, part, place, self.gate)
                done.append(part)
            self.driver.at(self.profile.data['standby'])
            self.gate()
            self._complete(command, 'ARM_STANDBY_AFTER_ASSEMBLY', dict(standby_verified=True, assembly_steps_verified=True))
        except Exception as error:
            try: self.driver.halt()
            except Exception: self.online = False
            self.fault = True
            with self.transaction() as db:
                self._fail(db, command, str(error))
                for row in db.execute("SELECT body FROM commands WHERE state='ACCEPTED'").fetchall():
                    self._fail(db, json.loads(row[0]), 'ARM 중단 후 현장 대조가 필요합니다.')
        finally:
            self.active, self.checkpoint = None, None

    def start(self):
        require(self.worker is None, 'ARM 실행자가 이미 있습니다.', 409, 'CONFLICT')
        require(not self.taught, '티칭 운영 모드는 메인 스레드에서 run()을 사용하세요.',
                503, 'DEVICE_UNAVAILABLE')
        self.worker = threading.Thread(target=self.run, name='arm-serial-owner', daemon=True)
        self.worker.start()

    def _record_shutdown(self):
        self.online = False
        with self.transaction() as db:
            pending = db.execute("SELECT body FROM commands WHERE state IN ('ACCEPTED','RUNNING')").fetchall()
            recovery = db.execute('SELECT reason FROM recovery WHERE id=1').fetchone()
            if pending or self.active:
                self.fault = True
                reason = recovery['reason'] if recovery else str(ShutdownRequested())
                db.execute('INSERT OR IGNORE INTO recovery VALUES(1,?)', (reason,))
                for row in pending:
                    self._fail(db, json.loads(row['body']), reason)
            elif recovery:
                self.fault = True
            db.execute('INSERT INTO audit(command_id,kind,detail,recorded_at) VALUES(?,?,?,?)',
                       (self.active['command_id'] if self.active else None, 'SERVICE_SHUTDOWN',
                        dump(dict(graceful=not self.fault, pending_commands=len(pending))), now()))

    def run(self):
        try:
            if not self.configured() or self.fault: return
            if self.stop.is_set(): raise ShutdownRequested()
            self.driver.connect()
            self.driver.at(self.profile.data['standby'])
            self.online = True
            while not self.stop.is_set():
                self.gate()
                with self.lock:
                    row = self.db.execute("SELECT body FROM commands WHERE state='ACCEPTED' "
                                          "AND json_extract(body,'$.action') IN (?,?) ORDER BY rowid LIMIT 1",ARM_MOTIONS).fetchone()
                if row: self.execute(json.loads(row[0]))
                if self.fault: break
                self.driver.health()
                self.stop.wait(.1)
        except ShutdownRequested:
            pass
        except Exception as error:
            self.online, self.fault = False, True
            with self.transaction() as db:
                db.execute('INSERT OR REPLACE INTO recovery VALUES(1,?)', (str(error),))
                for row in db.execute("SELECT body FROM commands WHERE state IN ('ACCEPTED','RUNNING')").fetchall():
                    self._fail(db, json.loads(row[0]), str(error))
        finally:
            self.online = False
            try: self.driver.close()
            except Exception as error:
                self.fault = True
                with self.transaction() as db:
                    previous = db.execute('SELECT reason FROM recovery WHERE id=1').fetchone()
                    reason = previous['reason'] if previous else str(error)
                    db.execute('INSERT OR IGNORE INTO recovery VALUES(1,?)', (reason,))
                    for row in db.execute("SELECT body FROM commands WHERE state IN ('ACCEPTED','RUNNING')").fetchall():
                        self._fail(db, json.loads(row['body']), reason)
                    db.execute('INSERT INTO audit(command_id,kind,detail,recorded_at) VALUES(NULL,?,?,?)',
                               ('SERVICE_CLOSE_FAILED', dump(dict(message=str(error), recovery_reason=reason)), now()))
            if self.stop.is_set(): self._record_shutdown()

    def close(self):
        self.stop.set()
        if self.worker: self.worker.join(timeout=5)
        # Never close SQLite under a still-running serial worker.
        if not self.worker or not self.worker.is_alive(): self.db.close()
