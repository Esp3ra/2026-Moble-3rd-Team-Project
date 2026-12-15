import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from robot import RobotAdapter, Step, _FakeRobot, run_plan
from smooth_approach import ApproachPath, follow
from test_thermal_feedback import ConnectedClient, make_bridge, native, wire
from thermal_feedback import ARM_STOP


class Bench:
    def __init__(self):
        self.time = 0.
        self.q = np.zeros(6)
        self.goal = self.q.copy()
        self.sent = []
        self.moving_checks = []
        self.stalled = False

    @staticmethod
    def fk(q):
        return [100 + q[0], 40 + q[1], 200 + q[2], 0., 0., 0.]

    def sleep(self, dt):
        self.time += dt
        if not self.stalled:
            delta=self.goal-self.q
            self.q += delta*min(1.,12*dt/max(.0001,max(abs(delta))))

    def send(self, q, speed):
        self.sent.append((self.time, q, speed))
        self.goal = np.array(q)
        return 1

    def run(self, guard=lambda: None):
        end = [24., -12., 6., 0., 0., 0.]
        path = ApproachPath([[0.]*6, end], self.fk, [50,150,0,65,100,250], [0,0,0])
        def moving():
            self.moving_checks.append(self.goal.tolist())
            return int(max(abs(self.goal - self.q)) > .05)
        return follow(path, 7, lambda:self.q.tolist()+self.fk(self.q), lambda:self.send(end,7),
                      lambda:None, moving, guard, lambda:self.time, self.sleep)


class LinearController(_FakeRobot):
    """Real adapter entry points, with a deterministic controller in place of the socket."""
    connected = True

    def __init__(self, drift_after_stop=0.):
        super().__init__()
        self.drift_after_stop = drift_after_stop
        self.c = Bench.fk(self.q)
        self.sessions = []

    def get_fresh_mode(self):
        return 1

    def angles_to_coords(self, q):
        return Bench.fk(q)

    def solve_inv_kinematics(self, coords, seed):
        return [coords[0] - 100, coords[1] - 40, coords[2] - 200, *seed[3:]]

    def get_angles_coords(self):
        return self.q + self.c

    def smooth_session(self, enabled):
        self.sessions.append(enabled)
        if not enabled:
            self.q[0] += self.drift_after_stop
            self.c = self.angles_to_coords(self.q)

    def send_coords(self, coords, speed, mode):
        super().send_coords(coords, speed, mode)
        self.q = self.solve_inv_kinematics(coords, self.q)
        return 1


class SmoothApproachTests(unittest.TestCase):
    def test_one_continuous_move_and_one_final_target(self):
        bench = Bench()
        result = bench.run()
        self.assertGreater(result['moving_updates'], 10)
        self.assertEqual(result['goals'], 1)
        self.assertTrue(all(q[0] == 24 for q in bench.moving_checks))
        self.assertEqual(len(bench.sent), 1)
        self.assertLess(result['longest_mid_feedback_interval_s'], .1)

    def test_no_backlog_when_axis_stalls(self):
        bench = Bench()
        bench.stalled = True
        with self.assertRaisesRegex(RuntimeError, '미도착'):
            bench.run()
        self.assertEqual(len(bench.sent), 1)

    def test_stop_interrupts_midmove(self):
        bench = Bench()
        def guard():
            if bench.time >= 1.3:
                raise RuntimeError('operator stop')
        with self.assertRaisesRegex(RuntimeError, 'operator stop'):
            bench.run(guard)
        self.assertTrue(bench.sent)
        self.assertLess(bench.sent[-1][0], 1.3)
        self.assertEqual(len(bench.sent), 1)
        self.assertLess(bench.q[0], 24)

    def test_pick_approach_sends_one_linear_goal(self):
        adapter = RobotAdapter(simulate=False)
        controller = adapter.robot = LinearController()
        target = [124., 28., 206., 0., 0., 0.]
        step = Step('move_coords', target, '상공 접근', 'approach', 5, (50,150,0,65,100,250))
        result = run_plan(adapter, [step], tool_offset=(0,0,100))
        self.assertEqual(result['steps_completed'], 1)
        self.assertEqual(controller.sessions, [True, False])
        self.assertEqual(controller.actions, [('hold',), ('move_coords', target, 5, 1)])

    def test_drift_after_stop_blocks_next_gripper_command(self):
        adapter = RobotAdapter(simulate=False)
        controller = adapter.robot = LinearController(drift_after_stop=3.)
        workspace = (50,150,0,65,100,250)
        target = [115., 40., 200., 0., 0., 0.]
        steps = [Step('move_coords', target, '상공 접근', 'approach', 5, workspace),
                 Step('gripper', 25, '집게 닫기', 'grasp_commit', 5, workspace)]
        with self.assertRaisesRegex(RuntimeError, '정지 후 실측'):
            run_plan(adapter, steps)
        self.assertEqual(controller.sessions, [True, False])
        self.assertEqual([action for action in controller.actions if action[0] == 'move_coords'],
                         [('move_coords', target, 5, 1)])
        self.assertFalse(any(action[0] == 'gripper' for action in controller.actions))

    def test_real_start_end_handshake_and_disconnect_stops_after_idle_report(self):
        bridge = make_bridge()
        client = ConnectedClient(bridge)
        try:
            client.client.smooth_session(True)
            self.assertTrue(bridge.smooth_session)
            bridge.dispatch(native(0x25, bytes(14)))
            with self.assertRaisesRegex(RuntimeError, 'Only one'):
                bridge.dispatch(native(0x25, bytes(14)))
            bridge.dispatch(native(0x2b))
            self.assertTrue(bridge.smooth_goal_active)
            before = bridge.mc.port.sent.count(ARM_STOP)
            bridge.end_smooth_session()
            self.assertEqual(bridge.mc.port.sent.count(ARM_STOP), before + 1)
            client.client.smooth_session(False)
            self.assertFalse(bridge.smooth_session)
            self.assertEqual(bridge.mc.port.sent.count(ARM_STOP), before + 1)
        finally:
            client.client.close()
            client.peer.close()

    def test_damaged_pose_uses_fresh_measured_angles_and_fk_without_replaying_the_goal(self):
        bridge = make_bridge()
        line = bridge.mc.port
        normal_write = line.write
        q = bytes.fromhex('00 64 ff 9c 00 c8 00 32 ff 38 00 14')
        xyz = bytes.fromhex('01 23 01 67 03 21 00 64 ff 74 00 00')
        pose_query = native(0xd5)
        late_pose = native(0xd5, bytes([1])*24)
        broken_pose = native(0xd5, q + xyz)[:-1] + wire(254, 0x83, bytes(30))

        def serial_write(request):
            if request == pose_query:
                data = broken_pose
            elif request == native(0x20):
                data = late_pose + native(0x20, q)
            elif request == native(0x23, q):
                data = native(0x23, xyz)
            else:
                return normal_write(request)
            line.sent.append(request)
            line.buffer.extend(data)
            return len(request)

        line.write = serial_write
        bridge.dispatch(native(0xfe, b'PJ1' + bytes([26, 1])))
        goal = native(0x25, bytes(14))
        bridge.dispatch(goal)
        for _ in range(2):
            self.assertEqual(bridge.dispatch(pose_query), native(0xd5, q+xyz))
        self.assertEqual(line.sent, [goal, pose_query, native(0x20), native(0x23, q),
                                    native(0x20), native(0x23, q)])
        bridge.end_smooth_session()
        self.assertEqual(line.sent.count(ARM_STOP), 1)

    def test_missing_replacement_angles_causes_stop_without_guessing_or_replaying(self):
        bridge = make_bridge()
        line = bridge.mc.port
        normal_write = line.write
        pose_query = native(0xd5)
        def serial_write(request):
            if request in (pose_query, native(0x20)):
                line.sent.append(request)
                line.buffer.extend(native(request[3], b'\x00'))
                return len(request)
            return normal_write(request)
        line.write = serial_write
        bridge.dispatch(native(0xfe, b'PJ1' + bytes([26, 1])))
        goal = native(0x25, bytes(14))
        bridge.dispatch(goal)
        with self.assertRaisesRegex(ValueError, 'sample length'):
            bridge.dispatch(pose_query)
        bridge.end_smooth_session()
        self.assertEqual(line.sent, [goal, pose_query, native(0x20), ARM_STOP])
