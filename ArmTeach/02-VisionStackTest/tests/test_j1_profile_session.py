"""Prepared J1 profile tests with fake servo registers; no hardware access."""
import importlib.util
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import Mock, MagicMock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'pi-recovery'))
from precise_jog import PreciseJog,frame
from framed_socket import FramedMyCobotSocket
from joint_encoder import encoder_angle
from robot import RobotAdapter


class Bus:
    def __init__(self):
        self.now=0.;self.positions=[2098,2014,2038,1995,1126,1553]
        self.moving=[0]*6;self.temps=[35]*6;self.enabled=[1]*6;self.status=[0]*6
        self.params={18:4,21:15,22:20,23:0,26:3,27:3,33:0,40:1,41:1,55:1,82:50,83:1}
        self.goal=2104;self.speed=50;self.writes=[];self.fail_p=None;self.fail_goal=False;self.fail_speed=False
        self.server=PreciseJog(Mock(),Mock());self.server.clock=lambda:self.now
        self.server.read=Mock(side_effect=self.read)
        self.server.transaction=Mock(side_effect=self.write)
        self.server.write_goal=Mock(side_effect=self.write_goal)
        self.client=object.__new__(FramedMyCobotSocket);self.client.lock=threading.Lock();self.requests=[]
        self.client._write=lambda request,method:self.requests.append(request)
        self.client._read=lambda op,method:self.server.handle(self.requests[-1])
    def read(self,j,a,n=1):
        if a==56 and n==15:
            raw=bytearray(15);raw[:2]=self.positions[j-1].to_bytes(2,'little')
            raw[7]=self.temps[j-1];raw[9]=self.status[j-1];raw[10]=self.moving[j-1]
            raw[11:13]=(self.goal if j==1 else self.positions[j-1]).to_bytes(2,'little')
            return bytes(raw)
        if a==56:return self.positions[j-1].to_bytes(2,'little')
        if a in (42,67):return self.goal.to_bytes(2,'little')
        if a==46:return self.speed.to_bytes(2,'little')
        if a==44:return bytes(n)
        if a==40:return bytes([self.enabled[j-1]])
        if a==66:return bytes([self.moving[j-1]])
        return self.params[a].to_bytes(n,'little')
    def write(self,j,op,data,count):
        assert (j,op,count)==(1,3,0)
        self.writes.append((j,bytes(data)))
        if data[0]==21:
            self.params[21]=data[1]
            if self.fail_p==data[1]:raise TimeoutError('P ACK lost')
        elif data==b'\x2e\x32\x00':
            self.speed=50
            if self.fail_speed:raise TimeoutError('Speed ACK lost')
        else:raise AssertionError(data)
    def write_goal(self,j,target,speed,acc):
        assert j==1 and acc==1
        self.goal=target;self.speed=speed
        self.writes.append(('goal',j,target,speed,acc))
        if self.fail_goal:
            self.fail_goal=False
            raise TimeoutError('Goal ACK lost')
    def ready(self):
        self.client.j1_profile_enable();self.now=3.1
        assert self.client.j1_profile_status()==3
    def move_plus(self):
        q=[encoder_angle(i,x) for i,x in enumerate(self.positions)]
        q[0]=encoder_angle(0,self.positions[0]-112)
        return self.client.manual_j1_profile_trial(q,2,joint_id=1,direction=1)


class ProfileProtocolTests(unittest.TestCase):
    def test_capability_is_readonly_and_does_not_arm(self):
        b=Bus();self.assertEqual(b.client.j1_profile_version(),1)
        b.server.read.assert_not_called();self.assertEqual(b.writes,[])
    def test_prepare_is_explicit_P_only_and_waits_for_stability(self):
        b=Bus();self.assertEqual(b.client.j1_profile_enable(),1)
        self.assertEqual(b.client.j1_profile_status(),1)
        self.assertEqual(b.writes,[(1,b'\x15\x14')])
        b.now=3.1;self.assertEqual(b.client.j1_profile_status(),3)
        self.assertTrue(b.server.needs_watchdog);self.assertFalse(b.server.has_motion)
        b.client.j1_profile_disable()
        self.assertEqual(b.writes,[(1,b'\x15\x14'),(1,b'\x15\x0f')])
        self.assertFalse(b.server.needs_watchdog)
    def test_invalid_pose_or_temperature_never_writes_P(self):
        for problem in ('pose','temperature','torque','pid','moving'):
            b=Bus()
            if problem=='pose':b.positions[1]+=23
            if problem=='temperature':b.temps[2]=60
            if problem=='torque':b.enabled[3]=0
            if problem=='pid':b.params[21]=16
            if problem=='moving':b.moving[4]=1
            with self.assertRaises(RuntimeError):b.client.j1_profile_enable()
            self.assertEqual(b.writes,[])
    def test_enable_ACK_loss_restores_P_even_without_ready_response(self):
        b=Bus();b.fail_p=20
        with self.assertRaises(RuntimeError):b.client.j1_profile_enable()
        self.assertEqual(b.params[21],15);self.assertFalse(b.server.j1_profile.armed)
        self.assertEqual(b.writes,[(1,b'\x15\x14'),(1,b'\x15\x0f')])
    def test_premature_movement_is_rejected_and_restored(self):
        b=Bus();b.client.j1_profile_enable()
        with self.assertRaises(RuntimeError):b.move_plus()
        b.server.write_goal.assert_not_called();self.assertEqual(b.params[21],15)
    def test_reversal_has_single_matched_goal_and_single_tail_speed_write(self):
        b=Bus();b.ready();b.move_plus()
        b.server.write_goal.assert_called_once_with(1,1980,100,1)
        self.assertEqual(b.client.last_manual_goal['matched_bias_counts'],-6)
        b.moving[0]=1;b.positions[0]=2040
        self.assertEqual(b.client.j1_profile_advance(),3)
        b.positions[0]=2030
        self.assertEqual(b.client.j1_profile_advance(),7)
        b.client.j1_profile_advance()
        self.assertEqual(b.writes.count((1,b'\x2e\x32\x00')),1)
        self.assertEqual(b.server.write_goal.call_count,1)
        b.positions[0]=1986;b.moving[0]=0;b.client.precise_finish()
        self.assertEqual(b.params[21],20)
        b.server.disconnect();self.assertEqual(b.params[21],15)
        self.assertEqual(b.server.write_goal.call_count,1)
    def test_release_retains_directional_bias_and_leaves_session_ready(self):
        b=Bus();b.ready();b.move_plus();b.positions[0]=2068
        b.client.precise_stop()
        self.assertEqual(b.server.write_goal.call_args.args,(1,2062,100,1))
        self.assertTrue(b.server.j1_profile.ready);self.assertEqual(b.params[21],20)
        self.assertIsNone(b.server.active)
    def test_tail_ACK_loss_STOPS_with_reduced_speed_then_restores_P(self):
        b=Bus();b.ready();b.move_plus();b.positions[0]=2030;b.moving[0]=1;b.fail_speed=True
        with self.assertRaises(RuntimeError):b.client.j1_profile_advance()
        self.assertEqual(b.writes.count((1,b'\x2e\x32\x00')),1)
        self.assertEqual(b.server.write_goal.call_args.args,(1,2024,50,1))
        self.assertEqual(b.params[21],15);self.assertFalse(b.server.j1_profile.armed)
    def test_goal_ACK_loss_never_retries_the_movement(self):
        b=Bus();b.ready();b.fail_goal=True
        with self.assertRaises(RuntimeError):b.move_plus()
        self.assertEqual(b.server.write_goal.call_args_list[0].args,(1,1980,100,1))
        self.assertEqual(b.server.write_goal.call_args_list[1].args,(1,2092,100,1))
        self.assertEqual(b.server.write_goal.call_count,2) # one goal + one STOP
        self.assertEqual(b.params[21],15)
    def test_other_motion_mode_is_blocked_and_restores_P(self):
        b=Bus();b.ready()
        with self.assertRaises(RuntimeError):
            b.client.manual_smooth_trial([0.]*6,1,joint_id=2,direction=1)
        b.server.write_goal.assert_not_called();self.assertEqual(b.params[21],15)
    def test_wrong_travel_is_not_silently_expanded_to_ten_degrees(self):
        b=Bus();b.ready();q=[encoder_angle(i,e) for i,e in enumerate(b.positions)];q[0]+=1
        with self.assertRaises(RuntimeError):b.client.manual_j1_profile_trial(q,2,joint_id=1,direction=1)
        b.server.write_goal.assert_not_called();self.assertEqual(b.params[21],15)
    def test_other_axis_drift_or_bad_temperature_stops_and_restores(self):
        for fault in ('drift','heat'):
            b=Bus();b.ready();b.move_plus()
            if fault=='drift':b.positions[3]+=6
            else:b.temps[3]=70
            with self.assertRaises(RuntimeError):b.client.j1_profile_advance()
            self.assertEqual(b.params[21],15);self.assertIsNone(b.server.active)
    def test_restore_ACK_loss_remains_explicit_and_not_falsely_disarmed(self):
        b=Bus();b.ready();b.fail_p=15
        with self.assertRaisesRegex(RuntimeError,'restore failed'):b.client.j1_profile_disable()
        self.assertTrue(b.server.j1_profile.armed)
        b.fail_p=None;b.server.disconnect()
        self.assertFalse(b.server.j1_profile.armed);self.assertEqual(b.params[21],15)
    def test_client_rejects_malformed_or_inconsistent_goal_ACK(self):
        b=Bus();b.client._precise=Mock(return_value=b'\x00')
        with self.assertRaises(ConnectionError):b.client.manual_j1_profile_trial([0.]*6,2,joint_id=1,direction=1)
        b.client._precise.return_value=b''.join(v.to_bytes(2,'big') for v in (2160,2048,2166,2166,2054,100))
        with self.assertRaises(ConnectionError):b.client.manual_j1_profile_trial([0.]*6,2,joint_id=1,direction=1)


class ProfileServerLifecycleTests(unittest.TestCase):
    def load_bridge(self):
        vendor=types.ModuleType('Server_280');vendor.MycobotServer=object
        vendor.GPIO=Mock();vendor.get_logger=Mock()
        spec=importlib.util.spec_from_file_location('profile_test_bridge',ROOT/'pi-recovery/safe_bridge.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'Server_280':vendor}):spec.loader.exec_module(module)
        return module.SafeMycobotServer
    def run_disconnect(self,incoming):
        cls=self.load_bridge();b=Bus();b.ready()
        server=cls.__new__(cls);server.precise=b.server;server.logger=Mock();server.mc=Mock()
        from thermal_feedback import TemperatureFeedback
        from contextlib import nullcontext
        server.feedback=TemperatureFeedback(server.logger);server.native_stops=set();server.thermal_stop_attempted=False
        server.mc.guard_request=lambda enabled:nullcontext()
        server.wait_input=Mock()  # No OS serial file descriptor in this transport fixture.
        conn=MagicMock();conn.recv.side_effect=incoming
        server.s=Mock();server.s.accept.side_effect=[(conn,('test',1)),EOFError('end fixture')]
        server.write=Mock();server.read=Mock(return_value=b'')
        with self.assertRaises(EOFError):server.connect()
        return b,server,conn
    def test_idle_prepared_session_has_watchdog_and_EOF_restores_P(self):
        b,server,conn=self.run_disconnect([frame(0),b''])
        self.assertIn(unittest.mock.call(.8),conn.settimeout.call_args_list)
        self.assertEqual(b.params[21],15);b.server.write_goal.assert_not_called()
    def test_timeout_restores_prepared_P(self):
        b,server,conn=self.run_disconnect([TimeoutError('network lost')])
        self.assertEqual(b.params[21],15)
    def test_native_write_is_not_forwarded_while_profile_is_active(self):
        b,server,conn=self.run_disconnect([bytes.fromhex('fe fe 03 22 01 fa')])
        server.write.assert_not_called();self.assertEqual(b.params[21],15)


class ProfileAdapterTests(unittest.TestCase):
    def setUp(self):
        self.a=RobotAdapter();self.a.connect();self.a.hold();self.a.reset_stop()
    def tearDown(self):self.a.disconnect()
    def test_connection_and_normal_jog_never_enable_profile(self):
        self.assertFalse(self.a.j1_profile_enabled)
        self.assertFalse(any(x[0]=='j1_profile_enable' for x in self.a.actions))
    def test_explicit_prepare_then_stop_monitor_restores_profile(self):
        self.a.prepare_j1_profile();self.assertTrue(self.a.j1_profile_enabled)
        self.assertFalse(any(x[0] in ('manual_step','j1_profile_goal') for x in self.a.actions))
        self.a.stop_fine_jog(wait=True)
        self.assertFalse(self.a.j1_profile_enabled)
        self.assertEqual(sum(x[0]=='j1_profile_disable' for x in self.a.actions),1)
    def test_single_click_uses_profile_once_and_records_mode(self):
        self.a.prepare_j1_profile()
        self.a.jog_smooth_trial(0,1,None,lambda:True,lambda:True,travel_limit=10.,speed_level=2,j1_profile=True)
        self.assertEqual(sum(x[0]=='j1_profile_goal' for x in self.a.actions),1)
        self.assertTrue(self.a.last_smooth_trace['j1_direction_matched_tail_profile'])
        self.assertTrue(self.a.last_smooth_trace['completed'])
    def test_small_steps_and_other_axes_do_not_use_unvalidated_profile(self):
        self.a.prepare_j1_profile()
        for axis,step in ((0,1.),(1,10.)):
            with self.assertRaises(ValueError):
                self.a.jog_smooth_trial(axis,1,None,lambda:True,lambda:True,travel_limit=step,speed_level=2,j1_profile=True)
        self.assertFalse(any(x[0]=='j1_profile_goal' for x in self.a.actions))


if __name__=='__main__':unittest.main()
