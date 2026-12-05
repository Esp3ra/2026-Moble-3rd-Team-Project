"""Offline teaching UI checks. Neither SSH nor a robot is opened."""
import json
import queue
import threading
from pathlib import Path
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.teach_app import RemoteClient, TeachApp, ssh_command


class CommandTests(unittest.TestCase):
    def test_remote_arguments_are_quoted_and_do_not_start_a_shell_locally(self):
        command = ssh_command('mycobot', '/private/space dir/teach_worker.py')
        self.assertEqual(command[0], 'ssh')
        self.assertEqual(command[-2], 'mycobot')
        self.assertIn("'/private/space dir/teach_worker.py'", command[-1])
        self.assertIn("'/private/space dir/events.jsonl'", command[-1])

    def test_invalid_host_and_relative_remote_are_rejected(self):
        for host, remote in [('-oProxyCommand=x', '/x.py'), ('a;whoami', '/x.py'), ('mycobot', 'relative.py')]:
            with self.subTest(host=host, remote=remote):
                with self.assertRaises(ValueError):
                    ssh_command(host, remote)

    def test_ssh_cleanup_never_blocks_the_ui_and_stops_process_before_closing_pipe(self):
        client = RemoteClient.__new__(RemoteClient)
        client.closed, client.order, client.commands = False, 0, queue.PriorityQueue()
        client.generation, client.send_lock = 0, threading.Lock()
        client.process = Mock()
        client.process.poll.return_value = None
        actions = []
        client.process.terminate.side_effect = lambda: actions.append('terminate')
        client.process.wait.side_effect = lambda **kwargs: actions.append('wait')
        client.process.stdin.close.side_effect = lambda: actions.append('close')
        with patch('devices.mycobot_pi.teach_app.threading.Thread') as thread:
            client.close()
            self.assertEqual(actions, [])
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
            shutdown = thread.call_args.kwargs['target']
            client.close()
            thread.assert_called_once()  # Idempotent cleanup on a second EOF.
            shutdown()
        self.assertEqual(actions, ['terminate', 'wait', 'close'])

    def client_without_process(self, commands=None):
        client = RemoteClient.__new__(RemoteClient)
        client.events, client.token = queue.Queue(), 'offline-test'
        client.closed, client.order, client.generation = False, 0, 0
        client.send_lock = threading.Lock()
        client.commands = commands if commands is not None else queue.PriorityQueue()
        client.process = Mock()
        return client

    def test_stop_discards_queued_hold_and_reports_each_cancelled_id(self):
        client = self.client_without_process()
        client.send({'id': 'hold-1', 'op': 'hold', 'supported': True})
        client.send({'id': 'capture-1', 'op': 'capture'})
        client.send({'id': 'ping-1', 'op': 'ping'})
        client.send({'id': 'stop-1', 'op': 'stop'})
        queued = client.commands.get_nowait()
        self.assertEqual(queued[3], {'id': 'stop-1', 'op': 'stop'})
        self.assertTrue(client.commands.empty())
        events = [client.events.get_nowait()[1] for _ in range(2)]
        self.assertEqual({e['id'] for e in events}, {'hold-1', 'capture-1'})
        self.assertTrue(all(e['data']['cancelled_before_send'] for e in events))
        self.assertTrue(client.events.empty())  # No bogus ping error in the UI.

    def test_stop_between_dequeue_and_write_cancels_the_dequeued_hold(self):
        class HookQueue(queue.PriorityQueue):
            hook = None
            fired = False
            def get(self, *args, **kwargs):
                item = super().get(*args, **kwargs)
                if self.hook and not self.fired and item[3] and item[3]['op'] == 'hold':
                    self.fired = True
                    self.hook()
                return item
        commands = HookQueue()
        client = self.client_without_process(commands)
        client.send({'id': 'hold-1', 'op': 'hold', 'supported': True})
        commands.put((9, 99, 0, None))
        commands.hook = lambda: client.send({'id': 'stop-1', 'op': 'stop'})
        client._write()
        writes = [json.loads(call.args[0]) for call in client.process.stdin.write.call_args_list]
        self.assertEqual(writes, [{'id': 'stop-1', 'op': 'stop'}])
        event = client.events.get_nowait()[1]
        self.assertEqual(event['id'], 'hold-1')
        self.assertTrue(event['data']['cancelled_before_send'])


class FailureDetailTests(unittest.TestCase):
    def grip_failure(self):
        return dict(step_context=dict(index=19, total=41, label='머리 집게 열기', kind='grip'),
                    gripper_observation=dict(
                        phase='monitoring', requested=100, actual=None, moving=None,
                        elapsed_seconds=.3, anchor_angles=[20., -80., 40., 50., -10., 15.],
                        angles=[20., -80., 40., 46.75, -10., 15.],
                        joint_delta_deg=[0., 0., 0., -3.25, 0., 0.], arm_delta_deg=3.25,
                        changed_joints=[4], arm_moving=0, guard_reason='arm_pose_changed',
                        arm_change_limit_deg=2))

    def test_nested_and_direct_failure_show_offending_joint_and_unknown_grip_reading(self):
        evidence = self.grip_failure()
        for payload in (evidence, dict(message='중단', last_result=evidence)):
            with self.subTest(nested='last_result' in payload):
                text = '\n'.join(TeachApp._failure_details(payload))
                self.assertIn('중단 단계 19/41 · 머리 집게 열기', text)
                self.assertIn('요청 100 · 읽힘 미확인', text)
                self.assertIn('J4 -3.25° (50.00°→46.75°)', text)
                self.assertNotIn('J1 ', text)
                self.assertIn('중단 기준 2.00°', text)
                self.assertIn('미확정', text)

    def test_partial_motion_flag_does_not_invent_angles_or_grip_reading(self):
        evidence = self.grip_failure()
        evidence['step_context'].update(index=None, total=None)
        evidence['gripper_observation'].update(
            angles=None, joint_delta_deg=None, arm_delta_deg=None,
            changed_joints=[], arm_moving=1, guard_reason='arm_moving')
        text = '\n'.join(TeachApp._failure_details(dict(last_result=evidence)))
        self.assertIn('중단 동작 · 머리 집게 열기', text)
        self.assertIn('팔 이동 응답: 1', text)
        self.assertIn('관절별 변화는 미확인', text)
        self.assertIn('읽힘 미확인', text)
        self.assertNotIn('J4', text)
        self.assertNotIn('중단 기준', text)

    def test_incomplete_baseline_and_invalid_fields_render_without_numeric_fallbacks(self):
        for actual in (None, True, 150, float('nan'), '52'):
            with self.subTest(actual=actual):
                text = '\n'.join(TeachApp._failure_details(dict(gripper_observation=dict(
                    phase='before_command', requested=100, actual=actual,
                    anchor_angles=[0.]*6, angles=[float('nan')]*6, joint_delta_deg=[0.]*6,
                    elapsed_seconds=float('nan')))))
                self.assertIn('집게 명령 전 마지막 관측', text)
                self.assertIn('읽힘 미확인', text)
                self.assertIn('관절별 변화는 미확인', text)
                self.assertNotIn('nan', text)
                self.assertNotIn('J1', text)

    def test_nested_motion_observation_remains_visible_without_gripper_details(self):
        text = '\n'.join(TeachApp._failure_details(dict(last_result=dict(observation=dict(
            joint_error_deg=1.4, position_error_mm=3.8, angle_error_deg=1.4)))))
        self.assertIn('정지 전 마지막 읽힘', text)
        self.assertIn('3.80mm', text)
        self.assertNotIn('집게', text)
        for payload in (None, {}, {'last_result': None}, {'gripper_observation': 'invalid'}):
            self.assertEqual(TeachApp._failure_details(payload), [])


class DemoUiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest('Tk display unavailable: '+str(exc))
        self.root.withdraw()
        self.addCleanup(self.destroy_root)
        self.network = patch('devices.mycobot_pi.teach_app.subprocess.Popen', side_effect=AssertionError('No live connection in tests'))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.app = TeachApp(self.root, Path(self.temporary.name)/'parts.json', demo=True)
        self.messages = []
        self.app.fail = lambda exc: self.messages.append(str(exc))

    def destroy_root(self):
        for ident in self.root.tk.call('after', 'info'):
            self.root.after_cancel(ident)
        self.root.destroy()

    def pump(self):
        self.app._poll()
        self.root.update_idletasks()

    def connect(self):
        self.app.connect()
        self.pump()
        self.assertTrue(self.app.connected)
        self.assertEqual(self.app.mode, 'holding')

    def capture(self, name='몸통_시작'):
        self.app.pose_name.set(name)
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.capture()
        self.pump()
        return next(iter(self.app.data['poses']))

    def test_startup_has_ten_empty_sequences_no_connection_and_separate_demo_file(self):
        self.assertEqual(len(self.app.data['sequences']), 10)
        self.assertTrue(all(not s['steps'] for s in self.app.data['sequences'].values()))
        self.assertIsNone(self.app.client)
        self.assertFalse(self.app.connected)
        self.assertTrue(self.app.data['simulation'])
        self.assertEqual(self.app.path.name, 'parts.demo.json')
        self.assertFalse(self.app.path.exists())
        self.assertEqual(str(self.app.controls['run_sequence']['state']), 'disabled')
        self.assertEqual(str(self.app.controls['home']['state']), 'disabled')

    def test_minimum_window_preserves_usable_pose_and_step_lists(self):
        self.root.attributes('-alpha', 0)
        self.root.geometry('1100x820')
        self.root.deiconify()
        self.root.update()
        self.assertEqual(self.root.minsize(), (1100, 820))
        self.assertGreaterEqual(self.app.poses.winfo_height(), 100)
        self.assertGreaterEqual(self.app.steps.winfo_height(), 100)
        for key in ['home', 'capture', 'joint_controls']:
            button = self.app.controls[key]
            self.assertGreater(button.winfo_width(), 30)
            self.assertGreater(button.winfo_height(), 15)
            self.assertLessEqual(button.winfo_rooty()+button.winfo_height(), self.app.progress.winfo_rooty())
        self.app.joints_window.attributes('-alpha', 0)
        self.app.show_joint_controls()
        self.root.update()
        for joint in range(1, 7):
            for op in ('release_joint', 'hold_joint'):
                button = self.app.controls[op+'_'+str(joint)]
                self.assertTrue(button.winfo_viewable())
                self.assertGreaterEqual(button.winfo_width(), 40)
                self.assertLessEqual(button.winfo_rootx()+button.winfo_width(),
                                     self.app.joints_window.winfo_rootx()+self.app.joints_window.winfo_width())

    def test_each_joint_button_targets_its_own_axis_and_cancel_sends_nothing(self):
        self.connect()
        with patch.object(self.app, 'send') as send:
            with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=False):
                for joint in range(1, 7):
                    self.app.controls['release_joint_'+str(joint)].invoke()
                    self.app.controls['hold_joint_'+str(joint)].invoke()
            send.assert_not_called()
            with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
                for joint in range(1, 7):
                    for op in ('release_joint', 'hold_joint'):
                        self.app.controls[op+'_'+str(joint)].invoke()
                        send.assert_called_with(op, joint=joint, supported=True, simulation=True)
            self.assertEqual(send.call_count, 12)

    def test_partial_joint_hold_keeps_movement_and_capture_locked_until_all_held(self):
        self.connect()
        self.capture()
        before = self.app.path.read_bytes()
        grip = self.app.client.state['gripper']
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.controls['release_joint_2'].invoke()
            self.pump()
            self.app.controls['release_joint_4'].invoke()
            self.pump()
            self.app.controls['hold_joint_2'].invoke()
            self.pump()
            self.assertEqual(self.app.client.joint_states, [1, 1, 1, 0, 1, 1])
            self.assertEqual(self.app.mode, 'released')
            self.assertIn('J4 계속 받치세요', self.app.progress_text.get())
            for key in ('capture', 'home', 'test_pose', 'test_grip', 'test_step', 'run_sequence', 'run_assembly'):
                self.assertEqual(str(self.app.controls[key]['state']), 'disabled', key)
            self.app.controls['hold_joint_4'].invoke()
            self.pump()
        self.assertEqual(self.app.mode, 'holding')
        self.assertEqual(str(self.app.controls['capture']['state']), 'normal')
        self.assertIn('별도 저장 필요', self.app.progress_text.get())
        self.assertEqual(self.app.path.read_bytes(), before)
        self.assertEqual(self.app.client.state['gripper'], grip)

    def test_individual_joint_controls_disable_when_disconnected_or_busy(self):
        keys = [op+'_'+str(j) for j in range(1, 7) for op in ('release_joint', 'hold_joint')]
        for key in keys:
            self.assertEqual(str(self.app.controls[key]['state']), 'disabled')
        self.connect()
        self.app.pending['pending-move'] = {'op': 'move'}
        self.app._update_controls()
        for key in keys:
            self.assertEqual(str(self.app.controls[key]['state']), 'disabled')
        self.app.pending.clear()
        self.app.mode = 'blocked'
        self.app._update_controls()
        for joint in range(1, 7):
            self.assertEqual(str(self.app.controls['release_joint_'+str(joint)]['state']), 'disabled')
            self.assertEqual(str(self.app.controls['hold_joint_'+str(joint)]['state']), 'normal')

    def test_unconfirmed_individual_hold_keeps_controls_locked(self):
        self.connect()
        self.app.pending['joint-hold'] = {'op': 'hold_joint'}
        self.app.events.put((self.app.client.token, dict(event='error', id='joint-hold', ok=False,
            data={'message': '고정 응답 미확인'})))
        self.pump()
        self.assertEqual(self.app.mode, 'blocked')
        self.assertEqual(str(self.app.controls['capture']['state']), 'disabled')
        self.assertFalse(self.app.path.exists())

    def test_demo_capture_persists_joint_pose_and_simulation_tag(self):
        self.connect()
        key = self.capture()
        stored = json.loads(self.app.path.read_text(encoding='utf-8'))
        self.assertTrue(stored['simulation'])
        self.assertEqual(stored['poses'][key]['name'], '몸통_시작')
        self.assertEqual(len(stored['poses'][key]['angles']), 6)
        self.assertEqual(len(stored['poses'][key]['coords']), 6)
        self.assertEqual(self.messages, [])

    def test_position_diagnostics_are_read_only_and_preserve_project(self):
        self.connect()
        self.capture()
        before = self.app.path.read_bytes()
        sent = []
        self.app.client.send = sent.append
        self.app.diagnose_position()
        self.assertEqual([m['op'] for m in sent], ['position_diagnostics'])
        self.app.events.put((self.app.client.token, dict(event='result', id=sent[0]['id'], ok=True,
            data=dict(snapshot=self.app.client.state, servo_position_register23=[0,4,0,4,0,0], consistent=True))))
        self.pump()
        self.assertIn('[0, 4, 0, 4, 0, 0]', self.app.progress_text.get())
        self.assertIn('J1 부드러운 동작(0)', self.app.log.get('1.0','end'))
        self.assertIn('J2 정밀 보정(4)', self.app.log.get('1.0','end'))
        self.assertEqual(self.app.path.read_bytes(), before)
        self.assertEqual(len(sent), 1)

    def test_inconsistent_position_diagnostics_are_not_shown_as_confirmed(self):
        self.connect()
        sent = []
        self.app.client.send = sent.append
        self.app.diagnose_position()
        self.app.events.put((self.app.client.token, dict(event='result', id=sent[0]['id'], ok=True,
            data=dict(snapshot=self.app.client.state, servo_position_register23=[0,4,0,4,0,0], consistent=False))))
        self.pump()
        self.assertTrue(any('일치하지 않거나' in message for message in self.messages))
        self.assertNotIn('조회 완료', self.app.progress_text.get())

    def test_capture_cancel_sends_nothing_and_preserves_existing_pose(self):
        self.connect()
        self.capture()
        before = self.app.path.read_bytes()
        with patch.object(self.app.client, 'send') as send:
            with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=False) as prompt:
                self.app.capture()
            send.assert_not_called()
        self.assertIn('그대로 지지', prompt.call_args.args[1])
        self.assertIn('저장 목표를 자동 변경하지 않습니다', prompt.call_args.args[1])
        self.assertIn('모든 시퀀스', prompt.call_args.args[1])
        self.assertEqual(self.app.path.read_bytes(), before)

    def test_capture_keeps_file_until_success_and_failure_cannot_overwrite(self):
        self.connect()
        self.capture()
        before = self.app.path.read_bytes()
        sent = []
        self.app.client.send = sent.append
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.capture()
        self.assertEqual([message['op'] for message in sent], ['capture'])
        self.assertTrue(self.app.busy)
        self.assertEqual(self.app.path.read_bytes(), before)
        self.app.events.put((self.app.client.token, dict(event='error', id=sent[0]['id'], ok=False,
            data={'message': '자세가 계속 변해 저장하지 않았습니다.', 'mode': 'holding'})))
        self.pump()
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.path.read_bytes(), before)

    def test_hold_does_not_capture_or_claim_support_release_was_verified(self):
        self.connect()
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.hold()
        self.pump()
        self.assertFalse(self.app.path.exists())
        self.assertEqual(self.app.data['poses'], {})
        self.assertIn('별도 저장 필요', self.app.progress_text.get())
        self.assertIn('아직 저장하지 않았습니다', self.app.log.get('1.0', 'end'))

    def test_pose_write_failure_preserves_memory_file_and_unsaved_sequence_edits(self):
        self.connect()
        key = self.capture()
        before_file = self.app.path.read_bytes()
        self.app.poses.selection_set(key)
        self.app.add_move()
        before_data = json.dumps(self.app.data, sort_keys=True)
        self.assertTrue(self.app.dirty)
        self.app.client.state['angles'] = [1.] * 6
        with patch('devices.mycobot_pi.teach_app.save_project', side_effect=OSError('disk full')):
            with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
                self.app.capture()
            self.pump()
        self.assertEqual(json.dumps(self.app.data, sort_keys=True), before_data)
        self.assertEqual(self.app.path.read_bytes(), before_file)
        self.assertTrue(self.app.dirty)
        self.assertIn('disk full', self.messages[-1])
        self.assertIn('기존 자세 유지', self.app.progress_text.get())
        self.assertTrue(self.app.save_file(quiet=True))
        stored = json.loads(self.app.path.read_text(encoding='utf-8'))
        self.assertEqual(stored['poses'][key]['angles'], [0.] * 6)
        self.assertEqual(len(stored['sequences']['BODY']['steps']), 1)

    def test_refresh_reports_sag_without_motion_or_changing_taught_target(self):
        self.connect()
        key = self.capture()
        self.app.poses.selection_set(key)
        before_data = json.dumps(self.app.data, sort_keys=True)
        before_file = self.app.path.read_bytes()
        self.app.client.state['angles'][1] = -1.4
        self.app.client.state['coords'][2] -= 6.4
        sent = []
        original = self.app.client.send
        self.app.client.send = lambda message: (sent.append(message), original(message))
        self.app.refresh()
        self.pump()
        self.assertEqual([message['op'] for message in sent], ['snapshot'])
        self.assertIn('6.40mm', self.app.progress_text.get())
        self.assertIn('J2 -1.40°', self.app.log.get('1.0', 'end'))
        self.assertIn('저장 목표 변경 없음', self.app.log.get('1.0', 'end'))
        self.assertEqual(json.dumps(self.app.data, sort_keys=True), before_data)
        self.assertEqual(self.app.path.read_bytes(), before_file)
        self.assertFalse(self.app.dirty)

    def test_demo_project_cannot_be_loaded_into_live_mode(self):
        self.connect(); self.capture()
        with self.assertRaisesRegex(ValueError, '연습 파일'):
            TeachApp(self.root, self.app.path, demo=False)

    def test_editor_adds_moves_grips_waits_and_reorders_without_motion(self):
        self.connect()
        key = self.capture()
        self.app.poses.selection_set(key)
        self.app.add_move()
        self.app.add_grip()
        self.app.add_wait()
        rows = self.app.data['sequences']['BODY']['steps']
        self.assertEqual([s['kind'] for s in rows], ['move', 'grip', 'wait'])
        self.app.steps.selection_set('2')
        self.app.reorder(-1)
        self.assertEqual([s['kind'] for s in rows], ['move', 'wait', 'grip'])
        self.assertEqual(self.app.snapshot_data['gripper'], 90)
        self.assertFalse(self.app.busy)

    def test_referenced_pose_is_not_silently_deleted(self):
        self.connect()
        key = self.capture()
        self.app.poses.selection_set(key); self.app.add_move(); self.app.delete_pose()
        self.assertIn(key, self.app.data['poses'])
        self.assertIn('사용 중', self.messages[-1])

    def test_run_busy_and_stop_are_handled_without_blocking_the_ui(self):
        self.connect()
        key = self.capture()
        self.app.poses.selection_set(key); self.app.add_move()
        callbacks = []
        self.app.client.schedule = lambda delay, action: callbacks.append(action)
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.run_sequence()
        self.assertTrue(self.app.busy)
        self.assertEqual(str(self.app.controls['release']['state']), 'disabled')
        self.assertEqual(str(self.app.stop_button['state']), 'normal')
        self.app.stop(); self.pump()
        while callbacks:
            callbacks.pop(0)()
        self.pump()
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.mode, 'blocked')
        self.assertEqual(str(self.app.controls['run_sequence']['state']), 'disabled')
        self.assertEqual(str(self.app.controls['recover']['state']), 'normal')

    def test_home_requires_explicit_confirmation_and_uses_distinct_operation(self):
        self.connect()
        calls = []
        original = self.app.client.send
        self.app.client.send = lambda message: (calls.append(message), original(message))
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=False):
            self.app.home()
        self.assertEqual(calls, [])
        with patch('devices.mycobot_pi.teach_app.messagebox.askokcancel', return_value=True):
            self.app.home()
        self.pump()
        self.assertEqual(calls[0]['op'], 'home')
        self.assertTrue(calls[0]['confirmed'])
        self.assertTrue(calls[0]['simulation'])
        self.assertNotIn('coords', calls[0])

    def test_heartbeat_does_not_make_ui_busy(self):
        self.connect()
        self.app._heartbeat(); self.pump()
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.pending, {})

    def test_partial_grip_result_updates_range_and_preserves_other_observations(self):
        self.connect()
        old_angles = list(self.app.snapshot_data['angles'])
        self.app._live({'gripper': 53, 'requested': 48, 'physical_grasp_verified': False})
        self.app.use_grip_reading()
        self.assertEqual(self.app.snapshot_data['gripper'], 53)
        self.assertEqual(self.app.grip_low.get(), '50')
        self.assertEqual(self.app.grip_high.get(), '56')
        self.assertEqual(self.app.snapshot_data['angles'], old_angles)
        self.assertIn('집게 53', self.app.live_detail.get())
        self.assertIn('[25, 25, 25, 25, 25, 25]', self.app.live_detail.get())

    def test_partial_move_and_run_results_merge_latest_values_by_field(self):
        self.connect()
        move = {'angles': [1.]*6, 'coords': [100., 20., 180., -50., 30., 15.]}
        self.app._live(move)
        self.assertIn('집게 90', self.app.live_detail.get())
        self.assertIn('[25, 25, 25, 25, 25, 25]', self.app.live_detail.get())
        self.app._live({'completed_steps': 3, 'results': [move, {'gripper': 51, 'requested': 48}, {'waited_seconds': .5}]})
        self.assertEqual(self.app.snapshot_data['angles'], [1.]*6)
        self.assertEqual(self.app.snapshot_data['gripper'], 51)
        self.app.use_grip_reading()
        self.assertEqual((self.app.grip_low.get(), self.app.grip_high.get()), ('48', '54'))

    def test_arrival_observation_updates_feedback_without_completing_or_unlocking(self):
        self.connect()
        self.app.pending['moving'] = {'op': 'move', 'callback': None}
        observation = dict(angles=[1.]*6, coords=[100., 20., 180., -50., 30., 15.],
                           joint_error_deg=1.2, position_error_mm=3.4,
                           angle_error_deg=2., settled_samples=0)
        self.app.events.put((self.app.client.token, dict(
            id='moving', event='motion_observation', data=observation)))
        self.pump()
        self.assertTrue(self.app.busy)
        self.assertEqual(str(self.app.controls['test_pose']['state']), 'disabled')
        self.assertEqual(self.app.snapshot_data['coords'], observation['coords'])
        self.assertEqual(self.app.snapshot_data['gripper'], 90)
        self.assertIn('3.40mm', self.app.progress_text.get())
        self.assertIn('0/3', self.app.progress_text.get())

        # A stopped controller can still be settling. The stable-window update
        # must remain a progress event, not unlock controls or finish the move.
        observation.update(arrival_policy='controller_stopped_and_pose_stable',
                           stable_seconds=.6, required_stable_seconds=1.,
                           stable_samples=3, pose_stable=False)
        self.app.events.put((self.app.client.token, dict(
            id='moving', event='motion_observation', data=observation)))
        self.pump()
        self.assertTrue(self.app.busy)
        self.assertIn('moving', self.app.pending)
        self.assertEqual(str(self.app.controls['test_pose']['state']), 'disabled')
        self.assertIn('0.6/1.0초', self.app.progress_text.get())
        self.assertIn('관측 3회', self.app.progress_text.get())

    def test_failed_arrival_shows_last_observation_and_remains_blocked(self):
        self.connect()
        self.app.pending['moving'] = {'op': 'move', 'callback': None}
        observation = dict(angles=[2.]*6, coords=[101., 22., 180., -50., 30., 15.],
                           joint_error_deg=1.4, position_error_mm=3.8, angle_error_deg=1.4)
        self.app.events.put((self.app.client.token, dict(
            id='moving', event='error', ok=False,
            data=dict(message='도착 오차 지속', mode='blocked', observation=observation))))
        self.pump()
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.mode, 'blocked')
        self.assertEqual(self.app.snapshot_data['angles'], observation['angles'])
        self.assertEqual(str(self.app.controls['test_pose']['state']), 'disabled')
        self.assertIn('정지 전 마지막 읽힘', self.app.log.get('1.0', 'end'))
        self.assertIn('3.80mm', self.app.log.get('1.0', 'end'))

    def test_partial_failure_observation_refreshes_gripper_without_losing_pose(self):
        self.connect()
        angles = self.app.snapshot_data['angles'][:]
        self.app._live(dict(mode='blocked', observation=dict(gripper=52)))
        self.app.use_grip_reading()
        self.assertEqual(self.app.snapshot_data['angles'], angles)
        self.assertEqual((self.app.grip_low.get(), self.app.grip_high.get()), ('49', '55'))

    def test_nested_grip_failure_reports_step_and_joint_without_sending_commands(self):
        self.connect()
        original_gripper = self.app.snapshot_data['gripper']
        self.app.pending['assembly'] = {'op': 'run', 'callback': None}
        self.app.events.put((self.app.client.token, dict(
            id='assembly', event='error', ok=False,
            data=dict(message='집게 동작 중 팔 자세가 달라졌습니다.', mode='blocked',
                      last_result=FailureDetailTests().grip_failure()))))
        with patch.object(self.app.client, 'send') as send:
            self.pump()
            send.assert_not_called()
        log = self.app.log.get('1.0', 'end')
        self.assertIn('중단 단계 19/41 · 머리 집게 열기', log)
        self.assertIn('J4 -3.25° (50.00°→46.75°)', log)
        self.assertIn('요청 100 · 읽힘 미확인', log)
        self.assertEqual(self.app.snapshot_data['gripper'], original_gripper)
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.mode, 'blocked')
        self.assertEqual(str(self.app.controls['run_sequence']['state']), 'disabled')

    def test_waiting_stop_reply_disables_hold_and_does_not_leave_cancelled_pending(self):
        self.connect()
        requests = []
        self.app.client.send = requests.append
        self.app.send('hold', supported=True)
        hold_id = requests[-1]['id']
        self.app.stop()
        stop_id = requests[-1]['id']
        self.assertTrue(self.app.busy)
        self.assertEqual(str(self.app.controls['hold']['state']), 'disabled')
        self.app.events.put((self.app.client.token, dict(event='error', id=hold_id, ok=False,
            data={'message': 'cancelled before send', 'mode': 'blocked', 'cancelled_before_send': True})))
        self.pump()
        self.assertNotIn(hold_id, self.app.pending)
        self.assertTrue(self.app.busy)
        self.app.events.put((self.app.client.token, dict(event='result', id=stop_id, ok=True,
            data={'mode': 'blocked'})))
        self.pump()
        self.assertFalse(self.app.busy)
        self.assertEqual(self.app.pending, {})


if __name__ == '__main__':
    unittest.main()
