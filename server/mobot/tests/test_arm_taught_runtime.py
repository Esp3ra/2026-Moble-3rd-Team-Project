"""Fake-SDK production joint routes. No SSH, camera or physical robot access."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.adapter import ArmAdapter
from devices.mycobot_pi.__main__ import create_app
from devices.mycobot_pi.taught_driver import TaughtDriver
from devices.mycobot_pi.taught_profile import TaughtProfile, export_bundle
from devices.mycobot_pi.teach_model import new_project, save_pose
from factory_v1 import contracts
from factory_v1.common import Fault, uid
from tests.test_arm_teach_worker import FakeSdk, ANGLES, COORDS


SPEC = dict(target_head_id='H2', target_arm_l_id='L2', target_arm_r_id='R3')


def bundle(state_path):
    data = new_project()
    snap = dict(angles=list(ANGLES), coords=list(COORDS), gripper=98)
    standby = save_pose(data, 'fictional standby', snap)
    snap['angles'][0] += 5
    snap['coords'][0] += 5
    other = save_pose(data, 'fictional mount', snap)
    data['sequences']['FULL_TEST'] = dict(name='Fake full route', part=None, side=None, steps=[
        dict(kind='move', pose=standby, speed=75),
        dict(kind='move', pose=other, speed=20),
        dict(kind='grip', label='closed', value=25, speed=75, expect_min=20, expect_max=31),
        dict(kind='wait', label='settle', seconds=.3),
        dict(kind='grip', label='open', value=100, speed=75, expect_min=90, expect_max=100),
        dict(kind='move', pose=standby, speed=75)])
    return export_bundle(json.dumps(data).encode(), [dict(spec=SPEC, sequence_id='FULL_TEST')],
                         'fake-route', 'fake-layout', str(state_path), approved_by='test fixture',
                         valid_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),
                         evidence='Synthetic fake SDK, not physical acceptance')


class Sdk(FakeSdk):
    def __init__(self):
        super().__init__()
        self.jaw = 98

    def set_gripper_value(self, value, speed):
        self.jaw = 98 if value == 100 else 29
        return self.reply('set_gripper_value', (value, speed), 1)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_path = self.root/'teach.state.json'
        self.state_path.write_text(json.dumps(dict(needs_hold=False, active=False,
                                                   blocked=True, mode='blocked')))
        self.profile = TaughtProfile(bundle(self.state_path))
        self.sdk = Sdk()
        self.now = 0.
        self.config = dict(execution_mode='taught_joint_v1', serial_port='FAKE',
                           journal_path=str(self.root/'production.sqlite3'),
                           controller_timeout_seconds=5, controller_token='t'*40,
                           internal_networks=['127.0.0.0/8'])
        self.driver = TaughtDriver(self.config, self.profile, sdk=self.sdk,
                                  clock=lambda: self.now, sleep=self.sleep)
        self.arm = ArmAdapter(self.config, self.driver, self.profile)
        self.addCleanup(self.arm.close)

    def sleep(self, seconds):
        self.now += seconds

    def connect(self):
        self.driver.connect()
        self.arm.online = True

    def command(self):
        return dict(command_id=uid(), device_id='ARM', cycle_id=uid(), action='ASSEMBLE',
                    params=dict(execution_mode='taught_joint_v1', route_id=self.profile.data['route_id'],
                                route_sha256=self.profile.route_sha256, spec=deepcopy(SPEC),
                                part_order=list(contracts.TAUGHT_PARTS)))

    def writes(self):
        return [(name, args) for name, args in self.sdk.calls if not name.startswith(('get_', 'is_'))]

    def events(self):
        return self.arm.events(self.arm.boot, 0)

    def run_command(self):
        cmd = self.command()
        self.arm.submit(cmd, self.arm.boot)
        self.arm.execute(cmd)
        return cmd

    def test_startup_checks_all_joints_and_handoff_without_motion_or_focus(self):
        self.connect()
        self.assertEqual(self.writes(), [])
        self.assertEqual({args[0] for name, args in self.sdk.calls if name == 'is_servo_enable'}, set(range(1, 7)))
        self.assertEqual(self.arm.status()['capabilities'], [contracts.TAUGHT_CAPABILITY])

    def test_missing_released_active_handoff_refuses_before_sdk_access(self):
        for state in (None, dict(needs_hold=True, active=False), dict(needs_hold=False, active=True), {}):
            with self.subTest(state=state):
                if state is None: self.state_path.unlink(missing_ok=True)
                else: self.state_path.write_text(json.dumps(state))
                with self.assertRaises((Fault, RuntimeError)): self.driver.connect()
                self.assertEqual(self.sdk.calls, [])

    def test_startup_rejects_frame_disabled_joint_wrong_standby_or_nonempty_readback(self):
        for kind in ('frame', 'joint', 'standby', 'grip'):
            with self.subTest(kind=kind):
                self.sdk = Sdk()
                if kind == 'frame': self.sdk.responses['get_end_type'].extend([1, 1])
                if kind == 'joint':
                    self.sdk.joints[3] = 0
                    self.sdk.responses['is_all_servo_enable'].extend([1]*20)
                if kind == 'standby': self.sdk.angles[0] += 10
                if kind == 'grip': self.sdk.jaw = 29
                driver = TaughtDriver(self.config, self.profile, sdk=self.sdk)
                with self.assertRaises((Fault, RuntimeError)): driver.connect()
                self.assertEqual(self.writes(), [])

    def test_main_thread_ownership_is_required_before_sdk_access(self):
        errors = []
        def attempt():
            try: self.driver.connect()
            except Exception as exc: errors.append(exc)
        thread = threading.Thread(target=attempt)
        thread.start(); thread.join(timeout=2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], Fault)
        self.assertEqual(self.sdk.calls, [])
        with self.assertRaises(Fault): self.arm.start()

    def test_http_acceptance_never_moves_and_completion_is_distinct_exactly_once(self):
        self.connect()
        cmd = self.command()
        client = create_app(self.arm, self.config).test_client()
        headers = {'Authorization': 'Bearer '+self.config['controller_token'],
                   'X-Expected-Boot-Id': self.arm.boot}
        self.assertEqual(client.post('/device/v1/commands', json=cmd, headers=headers).status_code, 202)
        self.assertEqual(self.writes(), [])
        self.arm.execute(cmd)
        result = self.arm.command(cmd['command_id'])
        self.assertEqual(result['state'], 'COMPLETED', result)
        self.assertEqual(client.post('/device/v1/commands', json=cmd, headers=headers).json['state'], 'COMPLETED')
        events = self.events()
        self.assertEqual([e['kind'] for e in events], [contracts.TAUGHT_COMPLETED])
        event = events[0]
        self.assertFalse(event['data']['physical_assembly_verified'])
        self.assertTrue(event['data']['controller_execution_completed'])
        self.assertEqual(event['data']['route_sha256'], self.profile.route_sha256)
        self.assertEqual([args[1] for name, args in self.writes() if name == 'send_angles'], [75, 20, 75])
        self.assertEqual([args[0] for name, args in self.writes() if name == 'set_gripper_value'], [25, 100])
        self.assertFalse(any(name in ('send_coords', 'release_servo', 'focus_servo') for name, _ in self.writes()))
        changed = deepcopy(cmd); changed['command_id'] = uid()
        with self.assertRaises(Fault): self.arm.submit(changed, self.arm.boot)

    def test_wrong_route_pin_and_cam2_placement_rejected_without_motion(self):
        self.connect()
        cmd = self.command(); cmd['params']['route_sha256'] = 'f'*64
        with self.assertRaises(Fault): self.arm.submit(cmd, self.arm.boot)
        with self.assertRaises(Fault): self.arm.placement(uid(), uid(), {}, self.arm.boot)
        self.assertEqual(self.writes(), [])

    def test_grip_failed_readback_prevents_later_moves_and_completion(self):
        self.connect()
        self.sdk.responses['get_gripper_value'].extend([98, 98, 98, 50, 50, 50])
        cmd = self.run_command()
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertEqual([e['kind'] for e in self.events()], ['DEVICE_FAILED'])
        self.assertTrue(self.arm.fault)
        self.assertTrue(self.driver.last_halt['verified_idle'])
        self.assertLessEqual(len([x for x in self.writes() if x[0] == 'send_angles']), 2)

    def test_active_pause_stops_once_never_replays_and_requires_reconciliation(self):
        self.connect()
        cmd = self.command()
        pause = dict(command_id=uid(), device_id='ARM', cycle_id=cmd['cycle_id'], action='PAUSE', params={})
        fired = []
        def pause_during_move(sdk, *_):
            if not fired:
                fired.append(True)
                self.arm.submit(pause, self.arm.boot)
        self.sdk.hooks['send_angles'] = pause_during_move
        self.arm.submit(cmd, self.arm.boot)
        self.arm.execute(cmd)
        self.assertEqual(self.arm.command(pause['command_id'])['state'], 'COMPLETED')
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertEqual([e['kind'] for e in self.events()], ['DEVICE_PAUSED', 'DEVICE_FAILED'])
        self.assertEqual(sum(name == 'send_angles' for name, _ in self.writes()), 1)
        resume = dict(command_id=uid(), device_id='ARM', cycle_id=cmd['cycle_id'], action='RESUME',
                      params={'pause_command_id': pause['command_id']})
        with self.assertRaises(Fault): self.arm.submit(resume, self.arm.boot)

    def test_pause_with_unverified_halt_does_not_publish_paused_success(self):
        self.connect()
        cmd = self.command()
        pause = dict(command_id=uid(), device_id='ARM', cycle_id=cmd['cycle_id'], action='PAUSE', params={})
        self.sdk.hooks['send_angles'] = lambda *_: self.arm.submit(pause, self.arm.boot)
        self.sdk.responses['stop'].extend([0]*10)
        self.arm.submit(cmd, self.arm.boot); self.arm.execute(cmd)
        self.assertEqual(self.arm.command(pause['command_id'])['state'], 'UNKNOWN')
        self.assertNotIn('DEVICE_PAUSED', [e['kind'] for e in self.events()])

    def test_idle_pause_resume_does_not_recurse_or_send_move(self):
        self.connect()
        pause = dict(command_id=uid(), device_id='ARM', cycle_id=None, action='PAUSE', params={})
        self.arm.submit(pause, self.arm.boot)
        errors = []
        def resume_request():
            try:
                until = time.monotonic()+2
                while not self.arm.paused and time.monotonic() < until: time.sleep(.005)
                resume = dict(command_id=uid(), device_id='ARM', cycle_id=None, action='RESUME',
                              params={'pause_command_id': pause['command_id']})
                self.arm.submit(resume, self.arm.boot)
            except Exception as exc:
                errors.append(exc); self.arm.stop.set()
        thread = threading.Thread(target=resume_request)
        thread.start()
        # The actor also enters gate directly, outside a controller callback.
        self.arm.gate()
        thread.join(timeout=3)
        self.assertEqual(errors, [])
        self.assertFalse(self.arm.paused)
        self.assertEqual([e['kind'] for e in self.events()], ['DEVICE_PAUSED', 'DEVICE_RESUMED'])
        self.assertFalse(any(name in ('send_angles', 'set_gripper_value') for name, _ in self.writes()))

    def test_controller_loss_during_query_stops_without_repeating_target(self):
        self.connect()
        self.sdk.hooks['send_angles'] = lambda *_: setattr(self.arm, 'last_controller', time.monotonic()-60)
        cmd = self.run_command()
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertEqual(sum(name == 'send_angles' for name, _ in self.writes()), 1)
        self.assertEqual([e['kind'] for e in self.events()], ['DEVICE_FAILED'])

    def test_cycle_deadline_in_wait_stops_without_following_grip(self):
        self.connect()
        steps = self.profile.resolve_order(SPEC)
        # A wait is cancellable too; no 30-second uninterruptible sleep.
        steps = [steps[0], dict(kind='wait', label='long wait', seconds=30), steps[-1]]
        self.driver.profile._data['cycle_timeout_seconds'] = 3
        with self.assertRaises(Fault): self.driver.execute_steps(steps)
        self.assertEqual(self.driver.controller.step_context['kind'], 'wait')
        self.assertEqual(sum(name == 'send_angles' for name, _ in self.writes()), 1)
        self.assertTrue(self.driver.controller.blocked)

    def test_controller_loss_during_grip_blocks_open_and_later_movement(self):
        self.connect()
        self.sdk.hooks['set_gripper_value'] = lambda *_: setattr(self.arm, 'last_controller', time.monotonic()-60)
        cmd = self.run_command()
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertEqual([args[0] for name, args in self.writes() if name == 'set_gripper_value'], [25])
        self.assertEqual(sum(name == 'send_angles' for name, _ in self.writes()), 2)

    def test_shutdown_requested_in_wait_prevents_next_step_and_completion(self):
        self.connect()
        def stop_on_wait(event, data):
            if event == 'progress' and data['label'] == 'settle': self.arm.stop.set()
        self.driver.controller.emit = stop_on_wait
        cmd = self.run_command()
        self.assertEqual(self.arm.command(cmd['command_id'])['state'], 'UNKNOWN')
        self.assertEqual(self.driver.controller.step_context['kind'], 'wait')
        self.assertEqual([args[0] for name, args in self.writes() if name == 'set_gripper_value'], [25])
        self.assertEqual([e['kind'] for e in self.events()], ['DEVICE_FAILED'])
        self.assertEqual(self.arm.command(cmd['command_id'])['error']['message'], 'ARM 실행을 종료합니다.')
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0], 'ARM 실행을 종료합니다.')

    def assert_idle_shutdown_is_durable(self, callback):
        with patch.object(self.driver, 'health', side_effect=callback):
            self.arm.run()
        self.assertFalse(self.arm.fault)
        self.assertFalse(self.arm.online)
        self.assertEqual(self.arm.db.execute('SELECT count(*) FROM recovery').fetchone()[0], 0)
        self.assertEqual(self.events(), [])
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_SHUTDOWN'").fetchone()
        self.assertEqual(json.loads(row['detail']), dict(graceful=True, pending_commands=0))
        self.assertFalse(any(name in ('send_angles', 'send_coords', 'set_gripper_value', 'focus_servo', 'release_servo')
                             for name, _ in self.writes()))
        restarted_sdk = Sdk()
        restarted_driver = TaughtDriver(self.config, self.profile, sdk=restarted_sdk)
        restarted = ArmAdapter(self.config, restarted_driver, self.profile)
        try:
            self.assertFalse(restarted.fault)
            restarted_driver.connect()
            self.assertFalse(any(name in ('send_angles', 'send_coords', 'set_gripper_value')
                                 for name, _ in restarted_sdk.calls))
        finally:
            restarted_driver.close()
            restarted.close()

    def test_idle_shutdown_during_gate_does_not_poison_next_service_boot(self):
        def shutdown_during_health():
            self.arm.stop.set()
            self.arm.gate()
        self.assert_idle_shutdown_is_durable(shutdown_during_health)

    def test_idle_shutdown_between_checks_records_audit_without_recovery(self):
        self.assert_idle_shutdown_is_durable(self.arm.stop.set)

    def assert_pending_shutdown_requires_recovery(self, state):
        self.connect()
        command = self.command()
        self.arm.submit(command, self.arm.boot)
        with self.arm.transaction() as db:
            db.execute('UPDATE commands SET state=? WHERE command_id=?', (state, command['command_id']))
        self.arm.stop.set()
        self.arm.run()
        result = self.arm.command(command['command_id'])
        self.assertEqual(result['state'], 'UNKNOWN')
        self.assertEqual(result['error']['message'], 'ARM 실행을 종료합니다.')
        self.assertTrue(self.arm.fault)
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0], 'ARM 실행을 종료합니다.')
        self.assertEqual([event['kind'] for event in self.events()], ['DEVICE_FAILED'])
        self.assertFalse(any(name in ('send_angles', 'send_coords', 'set_gripper_value') for name, _ in self.writes()))
        restarted = ArmAdapter(self.config, TaughtDriver(self.config, self.profile, sdk=Sdk()), self.profile)
        try:
            self.assertTrue(restarted.fault)
            self.assertEqual(restarted.command(command['command_id'])['state'], 'UNKNOWN')
        finally:
            restarted.close()

    def test_shutdown_before_accepted_command_executes_retains_unknown_result(self):
        self.assert_pending_shutdown_requires_recovery('ACCEPTED')

    def test_shutdown_with_running_journal_command_requires_reconciliation(self):
        self.assert_pending_shutdown_requires_recovery('RUNNING')

    def test_health_failure_racing_shutdown_is_not_reclassified_as_idle_exit(self):
        def failing_health():
            self.arm.stop.set()
            raise RuntimeError('FAKE get_angles health failure')
        with patch.object(self.driver, 'health', side_effect=failing_health):
            self.arm.run()
        self.assertTrue(self.arm.fault)
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0],
                         'FAKE get_angles health failure')
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_SHUTDOWN'").fetchone()
        self.assertFalse(json.loads(row['detail'])['graceful'])

    def test_shutdown_after_execution_fault_preserves_original_failure(self):
        self.connect()
        command = self.command()
        self.arm.submit(command, self.arm.boot)
        def failing_route(_):
            self.arm.stop.set()
            raise RuntimeError('FAKE route read failure')
        with patch.object(self.driver, 'execute_steps', side_effect=failing_route):
            self.arm.run()
        self.assertTrue(self.arm.fault)
        self.assertEqual(self.arm.command(command['command_id'])['state'], 'UNKNOWN')
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0], 'FAKE route read failure')
        self.assertEqual([event['kind'] for event in self.events()], ['DEVICE_FAILED'])
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_SHUTDOWN'").fetchone()
        self.assertFalse(json.loads(row['detail'])['graceful'])

    def test_stop_request_rejects_new_command_before_serial_owner_exits(self):
        self.connect()
        command = self.command()
        self.arm.stop.set()
        with self.assertRaises(Fault) as raised:
            self.arm.submit(command, self.arm.boot)
        self.assertEqual(raised.exception.body['code'], 'DEVICE_UNAVAILABLE')
        self.assertEqual(self.arm.db.execute('SELECT count(*) FROM commands').fetchone()[0], 0)
        self.assertEqual(self.writes(), [])

    def test_idle_close_failure_is_durable_and_not_a_graceful_shutdown(self):
        with patch.object(self.driver, 'health', side_effect=self.arm.stop.set), \
                patch.object(self.driver, 'close', side_effect=RuntimeError('FAKE stop reply missing')):
            self.arm.run()
        self.assertTrue(self.arm.fault)
        self.assertFalse(self.arm.online)
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0], 'FAKE stop reply missing')
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_SHUTDOWN'").fetchone()
        self.assertFalse(json.loads(row['detail'])['graceful'])
        self.assertEqual(self.arm.db.execute("SELECT count(*) FROM audit WHERE kind='SERVICE_CLOSE_FAILED'").fetchone()[0], 1)
        restarted = ArmAdapter(self.config, TaughtDriver(self.config, self.profile, sdk=Sdk()), self.profile)
        try:
            self.assertTrue(restarted.fault)
        finally:
            restarted.close()

    def test_close_failure_preserves_original_health_failure_reason(self):
        def failing_health():
            self.arm.stop.set()
            raise RuntimeError('FAKE original read failure')
        with patch.object(self.driver, 'health', side_effect=failing_health), \
                patch.object(self.driver, 'close', side_effect=RuntimeError('FAKE close failure')):
            self.arm.run()
        self.assertEqual(self.arm.db.execute('SELECT reason FROM recovery').fetchone()[0], 'FAKE original read failure')
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_CLOSE_FAILED'").fetchone()
        self.assertEqual(json.loads(row['detail']), dict(message='FAKE close failure', recovery_reason='FAKE original read failure'))
        row = self.arm.db.execute("SELECT detail FROM audit WHERE kind='SERVICE_SHUTDOWN'").fetchone()
        self.assertFalse(json.loads(row['detail'])['graceful'])

    def test_restart_marks_accepted_command_unknown_without_replay(self):
        self.connect()
        cmd = self.command(); self.arm.submit(cmd, self.arm.boot)
        other_driver = TaughtDriver(self.config, self.profile, sdk=Sdk())
        other = ArmAdapter(self.config, other_driver, self.profile)
        try:
            self.assertTrue(other.fault)
            self.assertEqual(other.command(cmd['command_id'])['state'], 'UNKNOWN')
            self.assertEqual(other_driver.sdk.calls, [])
        finally: other.close()


class PackagedRuntimeTests(unittest.TestCase):
    def test_packaged_taught_check_never_opens_uart_or_creates_journal(self):
        from scripts.package_arm import build
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = build(root/'arm.zip')
            with zipfile.ZipFile(archive) as zipped:
                self.assertIn('devices/mycobot_pi/taught_driver.py', zipped.namelist())
                zipped.extractall(root/'bundle')
            profile = root/'profile.json'
            profile.write_text(json.dumps(bundle(root/'missing-teach-state.json')), encoding='utf-8')
            config = dict(execution_mode='taught_joint_v1', serial_port='MUST_NOT_OPEN', baudrate=1000000,
                          listen_host='127.0.0.1', listen_port=8102, internal_networks=['127.0.0.0/8'],
                          controller_token='c'*40, device_token='d'*40, server_url='http://127.0.0.1:8100',
                          controller_timeout_seconds=5, journal_path=str(root/'private.sqlite3'),
                          profile_path=str(profile))
            path = root/'config.json'; path.write_text(json.dumps(config))
            env = dict(os.environ); env.pop('PYTHONPATH', None)
            def check():
                return subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'devices.mycobot_pi',
                                       '--config', str(path), '--check'], cwd=root/'bundle', env=env,
                                      capture_output=True, text=True, encoding='utf-8', timeout=15)
            result = check()
            self.assertEqual(result.returncode, 0, result.stderr)
            metadata = json.loads(result.stdout.splitlines()[0])
            self.assertEqual(metadata['execution_mode'], 'taught_joint_v1')
            self.assertFalse(metadata['robot_connected'])
            self.assertFalse((root/'private.sqlite3').exists())
            config['execution_mode'] = 'unknown'; path.write_text(json.dumps(config))
            self.assertNotEqual(check().returncode, 0)
            self.assertFalse((root/'private.sqlite3').exists())

    def test_service_runs_uart_actor_on_main_and_http_in_background(self):
        from devices.mycobot_pi import __main__ as service
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root/'profile.json'; profile.write_text(json.dumps(bundle(root/'state.json')))
            config = dict(execution_mode='taught_joint_v1', serial_port='MUST_NOT_OPEN', baudrate=1000000,
                          listen_host='127.0.0.1', listen_port=8102, internal_networks=['127.0.0.0/8'],
                          controller_token='c'*40, device_token='d'*40, server_url='http://127.0.0.1:8100',
                          controller_timeout_seconds=5, journal_path=str(root/'private.sqlite3'),
                          profile_path=str(profile))
            path = root/'config.json'; path.write_text(json.dumps(config))
            calls = []; stopped = threading.Event(); started = threading.Event()
            actor_finished = threading.Event(); actors = []
            class Actor:
                def __init__(self, *_):
                    self.stop = threading.Event(); actors.append(self)
                def start(self): raise AssertionError('Cannot start UART actor on a thread')
                def run(self):
                    self_thread = threading.current_thread()
                    calls.append(('actor', self_thread is threading.main_thread()))
                    if not started.wait(2): raise AssertionError('HTTP did not start')
                    actor_finished.set()  # Simulate a fault ending only the actor.
                def close(self): calls.append(('actor_closed', True))
            class Server:
                def serve_forever(self):
                    calls.append(('http', threading.current_thread() is threading.main_thread()))
                    started.set()
                    if not actor_finished.wait(2): raise AssertionError('Actor did not return')
                    # Give the service time to keep serving the durable failure.
                    if stopped.wait(.15): calls.append(('premature_shutdown', True))
                    actors[0].stop.set()
                    stopped.wait(3)
                def shutdown(self): stopped.set()
                def server_close(self): calls.append(('server_closed', True))
            with patch.object(sys, 'argv', ['arm', '--config', str(path)]), \
                    patch.object(service, 'ArmAdapter', Actor), \
                    patch.object(service, 'make_server', return_value=Server()), \
                    patch.object(service, 'create_app', return_value=object()), \
                    patch.object(service.signal, 'signal'), \
                    patch('devices.mycobot_pi.taught_driver.TaughtDriver') as driver:
                service.main()
            self.assertIn(('actor', True), calls)
            self.assertIn(('http', False), calls)
            self.assertIn(('actor_closed', True), calls)
            self.assertIn(('server_closed', True), calls)
            self.assertNotIn(('premature_shutdown', True), calls)
            driver.assert_called_once()


if __name__ == '__main__': unittest.main()
