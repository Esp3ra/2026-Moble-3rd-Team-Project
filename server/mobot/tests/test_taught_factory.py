"""Order orchestration tests use simulated devices, never a robot or UART."""
import json
import unittest
from contextlib import closing
from unittest.mock import patch

from orders import connect
from factory_v1 import contracts
from factory_v1.arm_execution import ArmExecution, LEGACY_MODE
from factory_v1.common import Fault, now, uid
from factory_v1.devices import SimDevice
from tests import test_factory_v1 as fixtures


SPEC = dict(target_head_id='H2', target_arm_l_id='L2', target_arm_r_id='R3')


def settings():
    return dict(arm=dict(execution_mode=contracts.TAUGHT_MODE, taught_route_id='tested-full41-v1',
                         taught_route_sha256='a'*64, enabled_parts=['H2','L2','R3'], allowed_specs=[SPEC.copy()]))


class TaughtContractTests(unittest.TestCase):
    def command(self):
        return dict(command_id=uid(),device_id='ARM',cycle_id=uid(),action='ASSEMBLE',
                    params=ArmExecution(settings()).params(SPEC))

    def test_exact_order_selection_and_required_configuration(self):
        execution=ArmExecution(settings())
        self.assertEqual(ArmExecution({}).mode,LEGACY_MODE)
        self.assertEqual(execution.params(SPEC)['part_order'],['BODY','HEAD','LEFT','RIGHT'])
        self.assertEqual(execution.params(SPEC)['spec'],SPEC)
        cases=[]
        for key in ('taught_route_id','taught_route_sha256','allowed_specs','enabled_parts'):
            value=settings();del value['arm'][key];cases.append(value)
        for field,value in [('taught_route_sha256','A'*64),('allowed_specs',[]),
                            ('allowed_specs',[SPEC,SPEC]),('execution_mode','typo'),
                            ('enabled_parts',['H1','L1','R1'])]:
            row=settings();row['arm'][field]=value;cases.append(row)
        for row in cases:
            with self.subTest(row=row),self.assertRaises(Fault):ArmExecution(row)

    def test_enabled_parts_do_not_approve_unverified_combinations(self):
        value=settings();value['arm']['enabled_parts']=['H1','H2','L1','L2','L3','R1','R2','R3']
        execution=ArmExecution(value)
        for head in ('H1','H2'):
            for left in ('L1','L2','L3'):
                for right in ('R1','R2','R3'):
                    candidate=dict(target_head_id=head,target_arm_l_id=left,target_arm_r_id=right)
                    if candidate==SPEC:self.assertEqual(execution.require_order(candidate),candidate)
                    else:
                        with self.assertRaises(Fault):execution.require_order(candidate)

    def test_taught_commands_reject_bad_route_order_and_mixed_coordinates(self):
        contracts.command(self.command())
        for fields in ({'part_order':['HEAD','LEFT','RIGHT']}, {'part_order':['HEAD','BODY','LEFT','RIGHT']},
                       {'route_sha256':'b'*63}, {'execution_mode':'unknown'}, {'initial_poses':{}},
                       {'spec':{**SPEC,'target_head_id':'H9'}}):
            cmd=self.command();cmd['params'].update(fields)
            with self.subTest(fields=fields),self.assertRaises(Fault):contracts.command(cmd)

    def test_runtime_rejects_invalid_settings_before_creating_database(self):
        import os
        import tempfile
        from pathlib import Path
        from app import create_app
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'untouched.sqlite3'
            invalid=settings();invalid['arm']['taught_route_sha256']='invalid'
            (path.parent/'factory-v1.json').write_text(json.dumps(invalid),encoding='utf-8')
            with patch.dict(os.environ,{'MOBOT_DB':str(path),'MOBOT_V1_MODE':'SIMULATION'}),self.assertRaises(Fault):
                create_app()
            self.assertFalse(path.exists())

    def test_simulator_advertises_only_selected_mode_and_rejects_cross_mode_commands(self):
        legacy=SimDevice('ARM')
        taught=SimDevice('ARM',execution_mode=contracts.TAUGHT_MODE)
        self.assertEqual(legacy.status()['capabilities'],[contracts.REFRESH_CAPABILITY])
        self.assertEqual(taught.status()['capabilities'],[contracts.TAUGHT_CAPABILITY])
        with self.assertRaises(Fault) as raised:legacy.submit(self.command(),legacy.boot)
        self.assertEqual(raised.exception.body['code'],'UNSUPPORTED_VERSION')
        pose=dict(frame='ROBOT_BASE',tool_frame='GRIP_CENTER',calibration_id='SIMULATION_ONLY',captured_at=now(),
                  x_mm=0,y_mm=0,z_mm=0,rx_deg=0,ry_deg=0,rz_deg=0)
        cmd=self.command()
        cmd['params']=dict(spec=SPEC,points={name:pose.copy() for name in
                           ('head_pick','head_place','left_pick','left_place','right_pick','right_place')})
        with self.assertRaises(Fault) as raised:taught.submit(cmd,taught.boot)
        self.assertEqual(raised.exception.body['code'],'UNSUPPORTED_VERSION')
        self.assertFalse(legacy.records)
        self.assertFalse(taught.records)

    def test_runtime_passes_selected_mode_to_simulated_arm(self):
        import os
        import tempfile
        from pathlib import Path
        from app import create_app
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'simulation.sqlite3'
            (path.parent/'factory-v1.json').write_text(json.dumps(settings()),encoding='utf-8')
            with patch.dict(os.environ,{'MOBOT_DB':str(path),'MOBOT_V1_MODE':'SIMULATION','MOBOT_V1_BACKGROUND':'0'}):
                app=create_app()
            engine=app.extensions['factory_v1']
            try:self.assertEqual(engine.clients['ARM'].status()['capabilities'],[contracts.TAUGHT_CAPABILITY])
            finally:engine.close()


class TaughtFactoryTests(unittest.TestCase):
    tick=fixtures.FactoryTests.tick
    order=fixtures.FactoryTests.order
    accept=fixtures.FactoryTests.accept
    start=fixtures.FactoryTests.start

    def setUp(self):
        fixtures.FactoryTests.setUp(self)
        self.engine.arm_execution=ArmExecution(settings())
        self.app.config['V1_SETTINGS'].update(settings())
        self.engine.clients['ARM']=SimDevice('ARM',clock=lambda:self.now,execution_mode=contracts.TAUGHT_MODE)
        self.tick()

    def prepare(self):
        order,_=self.order(head='H2',left='L2',right='R3')
        self.accept(order)
        return order

    def assembling(self):
        self.engine.clients['ARM'].delay=1000
        self.prepare();self.start()
        for _ in range(30):
            self.tick()
            command=self.engine.clients['ARM'].active
            if command:return command
        self.fail('ARM command was not issued')

    def completion(self,command):
        arm=self.engine.clients['ARM']
        return dict(event_id=uid(),device_id='ARM',boot_id=arm.boot,event_seq=len(arm.log)+1,
                    cycle_id=command['cycle_id'],command_id=command['command_id'],occurred_at=now(),
                    kind=contracts.TAUGHT_COMPLETED,
                    data=dict(route_id=command['params']['route_id'],route_sha256=command['params']['route_sha256'],
                              completed_parts=list(contracts.TAUGHT_PARTS),standby_verified=True,
                              controller_execution_completed=True,physical_assembly_verified=False))

    def device_event(self,command_id,kind,data):
        with closing(connect(self.path)) as db:
            command=db.execute('SELECT * FROM V1_COMMANDS WHERE command_id=?',(command_id,)).fetchone()
            device=db.execute('SELECT * FROM V1_DEVICES WHERE device_id=?',(command['device_id'],)).fetchone()
        return dict(event_id=uid(),device_id=command['device_id'],boot_id=command['expected_boot_id'],
                    event_seq=device['last_seq']+1,cycle_id=command['cycle_id'],command_id=command_id,
                    occurred_at=now(),kind=kind,data=data)

    def controls(self,action):
        request_id=uid()
        response=self.client.post('/api/v1/plant/actions',json=dict(request_id=request_id,action=action),headers=self.auth)
        self.assertEqual(response.status_code,202,response.json)
        self.tick()  # Deliver the outbox; simulated control responses are not due yet.
        with closing(connect(self.path)) as db:
            commands={row['device_id']:row['command_id'] for row in db.execute(
                'SELECT device_id,command_id FROM V1_COMMANDS WHERE ticket_id=?',(request_id,))}
        self.assertEqual(set(commands),{'ARM','LINE','AGV'})
        return request_id,commands

    def assert_recovery(self,ticket):
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT state FROM V1_PLANT').fetchone()[0],'RECOVERY_REQUIRED')
            self.assertEqual(db.execute('SELECT state FROM V1_TICKETS WHERE request_id=?',(ticket,)).fetchone()[0],'UNKNOWN')
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0],0)

    def test_late_pause_acknowledgements_cannot_clear_assembly_recovery(self):
        assembly=self.assembling()
        ticket,commands=self.controls('PAUSE')
        event=self.device_event(commands['ARM'],'DEVICE_PAUSED',contracts.PAUSED['ARM'])
        self.assertEqual(self.engine.record(event)['disposition'],'RECORDED')
        failure=self.device_event(assembly['command_id'],'DEVICE_FAILED',
                                  Fault(503,'RECONCILE_REQUIRED','티칭 정지 후 실행 결과 불확실','OPERATOR').body)
        self.assertEqual(self.engine.record(failure)['disposition'],'RECORDED')
        self.assert_recovery(ticket)
        for device in ('LINE','AGV'):
            event=self.device_event(commands[device],'DEVICE_PAUSED',contracts.PAUSED[device])
            self.assertEqual(self.engine.record(event)['disposition'],'RECORDED')
            self.assert_recovery(ticket)
        self.assertEqual(self.engine.record(event)['disposition'],'DUPLICATE')
        response=self.client.post('/api/v1/plant/actions',json=dict(request_id=uid(),action='RESUME'),headers=self.auth)
        self.assertEqual(response.status_code,409,response.json)
        self.assert_recovery(ticket)

    def test_late_resume_acknowledgements_cannot_clear_assembly_recovery(self):
        assembly=self.assembling()
        # Model a command accepted but not yet started by the UART owner: only
        # this idle pause may resume. Pausing active taught motion faults below.
        self.engine.clients['ARM'].active=None
        self.controls('PAUSE');self.tick(4)
        self.assertEqual(self.client.get('/api/v1/plant',headers=self.auth).json['state'],'PAUSED')
        ticket,commands=self.controls('RESUME')
        event=self.device_event(commands['ARM'],'DEVICE_RESUMED',{})
        self.assertEqual(self.engine.record(event)['disposition'],'RECORDED')
        failure=self.device_event(assembly['command_id'],'DEVICE_FAILED',
                                  Fault(503,'RECONCILE_REQUIRED','재개 중 실행 결과 불확실','OPERATOR').body)
        self.assertEqual(self.engine.record(failure)['disposition'],'RECORDED')
        self.assert_recovery(ticket)
        for device in ('AGV','LINE'):
            event=self.device_event(commands[device],'DEVICE_RESUMED',{})
            self.assertEqual(self.engine.record(event)['disposition'],'RECORDED')
            self.assert_recovery(ticket)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE ticket_id=? AND state='COMPLETED'",(ticket,)).fetchone()[0],3)

    def test_active_taught_pause_faults_simulator_and_cannot_resume_or_complete(self):
        assembly=self.assembling()
        ticket,_=self.controls('PAUSE');self.tick(4)
        self.assert_recovery(ticket)
        arm=self.engine.clients['ARM']
        self.assertEqual(arm.command(assembly['command_id'])['state'],'UNKNOWN')
        self.assertEqual([event['kind'] for event in arm.log],['DEVICE_PAUSED','DEVICE_FAILED'])
        self.assertEqual(arm.status()['state'],'FAULT')
        self.assertFalse(arm.status()['online'])
        response=self.client.post('/api/v1/plant/actions',json=dict(request_id=uid(),action='RESUME'),headers=self.auth)
        self.assertEqual(response.status_code,409,response.json)
        pause_id=arm.log[0]['command_id']
        resume=dict(command_id=uid(),device_id='ARM',cycle_id=assembly['cycle_id'],action='RESUME',
                    params={'pause_command_id':pause_id})
        with self.assertRaises(Fault):arm.submit(resume,arm.boot)
        self.now+=2000;self.tick(5)
        self.assertNotIn(contracts.TAUGHT_COMPLETED,[event['kind'] for event in arm.log])
        self.assert_recovery(ticket)

    def test_unapproved_next_order_stops_auto_dispatch_without_recovery_dead_end(self):
        completed=self.prepare()
        blocked,_=self.order();self.accept(blocked)
        later=self.prepare()
        self.start();self.tick(80)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT factory_status FROM V1_ORDERS WHERE order_id=?',
                                        (completed['order_id'],)).fetchone()[0],'COMPLETED')
            plant=db.execute('SELECT * FROM V1_PLANT').fetchone()
            self.assertEqual(plant['state'],'READY')
            self.assertEqual(plant['auto_enabled'],0)
            self.assertIsNone(plant['cycle_id'])
            self.assertEqual(db.execute('SELECT count(*) FROM V1_CYCLES WHERE closed=0').fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_HISTORY WHERE order_id=? AND kind='ORDER_ROUTE_UNAVAILABLE'",
                                        (blocked['order_id'],)).fetchone()[0],1)
        rejected=self.client.post('/api/v1/plant/actions',json=dict(request_id=uid(),action='START'),headers=self.auth)
        self.assertEqual(rejected.status_code,422,rejected.json)
        cancelled=self.client.post('/api/v1/orders/'+blocked['order_id']+'/cancel',
                                   json={'request_id':uid()},headers=self.auth)
        self.assertEqual(cancelled.status_code,200,cancelled.json)
        self.tick(5)  # Cancelling the queue head must not restart motion implicitly.
        self.assertEqual(self.client.get('/api/v1/orders/'+later['order_id'],headers=self.auth).json['factory_status'],'QUEUED')
        self.start();self.tick(80)
        self.assertEqual(self.client.get('/api/v1/orders/'+later['order_id'],headers=self.auth).json['factory_status'],'COMPLETED')

    def test_not_executed_taught_reconciliation_records_observation_without_replay(self):
        assembly=self.assembling()
        self.engine.hold('Synthetic interrupted taught route','ARM',assembly['command_id'])
        devices=[dict(device.status(),online=True,state='IDLE',active_command_id=None)
                 for device in self.engine.clients.values()]
        for state in ('UNKNOWN','FAILED'):
            with self.subTest(state=state):
                with closing(connect(self.path)) as db,db:
                    db.execute('UPDATE V1_COMMANDS SET state=? WHERE command_id=?',(state,assembly['command_id']))
                    commands=db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0]
                    tickets=db.execute('SELECT count(*) FROM V1_TICKETS').fetchone()[0]
                    audit_count=db.execute("SELECT count(*) FROM V1_AUDIT WHERE action='RECONCILE'").fetchone()[0]
                payload=dict(request_id=uid(),observation='NOT_EXECUTED',reason='Operator observed no execution',
                             evidence_ref='test-only-observation')
                url='/api/v1/commands/'+assembly['command_id']+'/reconcile'
                # Exercise the available-device branch. Offline devices alone
                # would already prevent the old, incorrect automatic retry.
                with patch.object(self.engine,'device_states',return_value=devices):
                    response=self.client.post(url,json=payload,headers=self.auth)
                    duplicate=self.client.post(url,json=payload,headers=self.auth)
                self.assertEqual(response.status_code,200,response.json)
                self.assertEqual(duplicate.json,response.json)
                self.assertEqual(set(response.json),{'command_id','resolution','requires_review','recorded_at'})
                self.assertEqual(response.json['resolution'],'NOT_EXECUTED')
                self.assertTrue(response.json['requires_review'])
                with closing(connect(self.path)) as db:
                    self.assertEqual(db.execute('SELECT state FROM V1_COMMANDS WHERE command_id=?',
                                                (assembly['command_id'],)).fetchone()[0],state)
                    self.assertEqual(db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0],commands)
                    self.assertEqual(db.execute('SELECT count(*) FROM V1_TICKETS').fetchone()[0],tickets)
                    self.assertEqual(db.execute('SELECT state FROM V1_PLANT').fetchone()[0],'RECOVERY_REQUIRED')
                    audits=db.execute("SELECT body FROM V1_AUDIT WHERE action='RECONCILE' ORDER BY rowid").fetchall()
                    self.assertEqual(len(audits),audit_count+1)
                    self.assertEqual(json.loads(audits[-1][0]),dict(command_id=assembly['command_id'],**payload))

    def test_not_executed_legacy_reconciliation_keeps_existing_queue_behavior(self):
        self.engine.arm_execution=ArmExecution({})
        self.engine.clients['ARM']=SimDevice('ARM',clock=lambda:self.now)
        self.tick()
        assembly=self.assembling()
        self.assertFalse(contracts.is_taught(assembly['params']))
        self.engine.hold('Synthetic legacy interruption','ARM',assembly['command_id'])
        with closing(connect(self.path)) as db,db:
            db.execute("UPDATE V1_COMMANDS SET state='UNKNOWN' WHERE command_id=?",(assembly['command_id'],))
            commands=db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0]
        devices=[dict(device.status(),online=True,state='IDLE',active_command_id=None)
                 for device in self.engine.clients.values()]
        with patch.object(self.engine,'device_states',return_value=devices):
            response=self.client.post('/api/v1/commands/'+assembly['command_id']+'/reconcile',headers=self.auth,
                                      json=dict(request_id=uid(),observation='NOT_EXECUTED',reason='Legacy contract regression'))
        self.assertEqual(response.status_code,200,response.json)
        self.assertFalse(response.json['requires_review'])
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT state FROM V1_COMMANDS WHERE command_id=?',
                                        (assembly['command_id'],)).fetchone()[0],'STOPPED')
            self.assertEqual(db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0],commands+4)
            self.assertEqual(db.execute('SELECT state FROM V1_PLANT').fetchone()[0],'PAUSING')

    def test_full_taught_cycle_uses_exact_order_without_cam2_or_cam4(self):
        cameras=dict(cam1=True,cam2=False,cam3=True,cam4=False)
        with patch.object(self.engine.vision,'ready',return_value=cameras),\
             patch.object(self.engine.vision,'assembly_ready',side_effect=AssertionError('CAM2 must not be used')),\
             patch.object(self.engine.vision,'locate_assembly',side_effect=AssertionError('No fake poses')):
            order=self.prepare();self.start();self.tick(80)
        result=self.client.get('/api/v1/orders/'+order['order_id'],headers=self.auth).json
        self.assertEqual(result['factory_status'],'COMPLETED',result)
        with closing(connect(self.path)) as db:
            commands=db.execute("SELECT params FROM V1_COMMANDS WHERE action='ASSEMBLE'").fetchall()
            self.assertEqual(len(commands),1)
            self.assertEqual(json.loads(commands[0][0]),self.engine.arm_execution.params(SPEC))
            self.assertEqual(db.execute('SELECT count(*) FROM V1_ARM_CHECKPOINTS').fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_VISION_JOBS WHERE action='LOCATE'").fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],1)
        events=self.engine.clients['ARM'].log
        self.assertEqual([e['kind'] for e in events],[contracts.TAUGHT_COMPLETED])
        self.assertFalse(events[0]['data']['physical_assembly_verified'])

    def test_taught_capability_and_inspection_camera_remain_required(self):
        status=self.engine.clients['ARM'].status();status['capabilities']=[contracts.REFRESH_CAPABILITY]
        with patch.object(self.engine.clients['ARM'],'status',return_value=status):
            self.tick()
            with self.app.app_context(),closing(connect(self.path)) as db:self.assertFalse(self.engine.ready(db))
        self.tick()
        for cameras in (dict(cam1=False,cam3=True),dict(cam1=True,cam3=False)):
            with patch.object(self.engine.vision,'ready',return_value=cameras),self.app.app_context(),closing(connect(self.path)) as db:
                self.assertFalse(self.engine.ready(db))
        with patch.object(self.engine.vision,'inspection_ready',return_value=False),self.app.app_context(),closing(connect(self.path)) as db:
            self.assertFalse(self.engine.ready(db))

    def test_unapproved_order_is_rejected_before_pallet_dispense(self):
        order,_=self.order();self.accept(order)
        response=self.client.post('/api/v1/plant/actions',json=dict(request_id=uid(),action='START'),headers=self.auth)
        self.assertEqual(response.status_code,422,response.json)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_CYCLES').fetchone()[0],0)

    def test_completion_only_starts_inspection_and_duplicate_does_not_repeat(self):
        command=self.assembling();event=self.completion(command)
        self.assertEqual(self.engine.record(event)['disposition'],'RECORDED')
        self.assertEqual(self.engine.record(event)['disposition'],'DUPLICATE')
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT stage FROM V1_CYCLES').fetchone()[0],'INSPECTING')
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_ARM_CHECKPOINTS").fetchone()[0],0)

    def test_wrong_route_completion_holds_without_inspection(self):
        command=self.assembling();event=self.completion(command);event['data']['route_sha256']='b'*64
        self.assertEqual(self.engine.record(event)['disposition'],'HELD_FOR_REVIEW')
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT state FROM V1_PLANT').fetchone()[0],'RECOVERY_REQUIRED')
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],0)

    def test_taught_completion_cannot_skip_legacy_cam2_checkpoints(self):
        self.engine.arm_execution=ArmExecution({})
        self.engine.clients['ARM']=SimDevice('ARM',clock=lambda:self.now)
        self.tick()
        self.engine.clients['ARM'].delay=1000
        order,_=self.order();self.accept(order);self.start()
        for _ in range(30):
            self.tick()
            command=self.engine.clients['ARM'].active
            if command:break
        self.assertIsNotNone(command)
        arm=self.engine.clients['ARM']
        event=dict(event_id=uid(),device_id='ARM',boot_id=arm.boot,event_seq=len(arm.log)+1,
                   cycle_id=command['cycle_id'],command_id=command['command_id'],occurred_at=now(),kind=contracts.TAUGHT_COMPLETED,
                   data=dict(route_id='tested-full41-v1',route_sha256='a'*64,completed_parts=list(contracts.TAUGHT_PARTS),
                             standby_verified=True,controller_execution_completed=True,physical_assembly_verified=False))
        self.assertEqual(self.engine.record(event)['disposition'],'HELD_FOR_REVIEW')
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],0)

    def test_legacy_success_or_cam2_checkpoint_cannot_complete_taught_command(self):
        command=self.assembling();event=self.completion(command)
        event.update(kind='ARM_STANDBY_AFTER_ASSEMBLY',data=dict(standby_verified=True,assembly_steps_verified=True))
        self.assertEqual(self.engine.record(event)['disposition'],'HELD_FOR_REVIEW')
        checkpoint=self.completion(command);checkpoint['event_seq']+=1
        checkpoint.update(kind='ARM_PLACEMENT_REQUESTED',data=dict(completed_parts=[],next_part='HEAD',gripper_clear=True))
        self.assertEqual(self.engine.record(checkpoint)['disposition'],'HELD_FOR_REVIEW')
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM V1_ARM_CHECKPOINTS').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0],0)

    def test_claimed_physical_verification_or_incomplete_execution_is_invalid(self):
        command=self.assembling()
        for fields in ({'physical_assembly_verified':True},{'controller_execution_completed':False},
                       {'completed_parts':['HEAD','LEFT','RIGHT']},{'standby_verified':False}):
            event=self.completion(command);event['data'].update(fields)
            with self.subTest(fields=fields),self.assertRaises(Fault):self.engine.record(event)

    def test_missing_final_inspection_never_starts_belt(self):
        self.prepare();self.start()
        with patch.object(self.engine.vision,'inspect_product',return_value=None):self.tick(35)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='ASSEMBLE'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_VISION_JOBS WHERE action='LOCATE'").fetchone()[0],0)

    def allow_left_rework(self):
        configured=settings()
        configured['arm']['allowed_rework']=[{'spec':SPEC,'slot':'LEFT'}]
        self.engine.arm_execution=ArmExecution(configured)
        self.engine.clients['ARM'].rework_enabled=True

    @staticmethod
    def missing_left(data):
        data['left']=dict(observation='MISSING',observed_id=None,confidence=None)

    def test_missing_unapproved_part_stays_at_inspection(self):
        self.engine.vision.inspection_override=self.missing_left
        self.prepare();self.start();self.tick(40)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT json_extract(body,'$.verdict') FROM V1_INSPECTIONS").fetchone()[0],
                             'PART_MISSING')
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone())

    def test_missing_with_unreadable_qr_does_not_start_rework(self):
        self.allow_left_rework()
        def inspect(data):
            self.missing_left(data)
            data['qr_read']=None
        self.engine.vision.inspection_override=inspect
        self.prepare();self.start();self.tick(40)
        with closing(connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone())

    def test_missing_with_other_unknown_slot_does_not_start_rework(self):
        self.allow_left_rework()
        def inspect(data):
            self.missing_left(data)
            data['right']=dict(observation='UNKNOWN',observed_id=None,confidence=None)
        self.engine.vision.inspection_override=inspect
        self.prepare();self.start();self.tick(40)
        with closing(connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone())

    def test_missing_without_spare_part_does_not_start_rework(self):
        self.allow_left_rework()
        self.engine.vision.inspection_override=self.missing_left
        self.prepare()
        with closing(connect(self.path)) as db,db:
            db.execute("UPDATE V1_STOCK SET available_units=0 WHERE stock_key='ARM_2'")
        self.start();self.tick(40)
        with closing(connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM V1_HISTORY WHERE kind='REWORK_OUT_OF_STOCK'").fetchone())

    def run_with_rework_submit_error(self,error):
        self.allow_left_rework()
        self.engine.vision.inspection_override=self.missing_left
        arm=self.engine.clients['ARM']
        original=arm.submit
        submissions=[]
        def submit(command,boot):
            if command['action']!=contracts.REWORK_ACTION:return original(command,boot)
            submissions.append(command['command_id'])
            raise error
        with patch.object(arm,'submit',side_effect=submit):
            self.prepare();self.start();self.tick(45)
        self.assertEqual(len(submissions),1)
        self.assertNotIn(submissions[0],arm.records)
        with closing(connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone())
            command=db.execute('SELECT * FROM V1_COMMANDS WHERE command_id=?',(submissions[0],)).fetchone()
            self.assertEqual(command['action'],contracts.REWORK_ACTION)
            return command

    def test_rework_submit_refusal_releases_its_reservation_exactly_once(self):
        error=Fault(422,'STALE_CALIBRATION','ARM profile differs')
        command=self.run_with_rework_submit_error(error)
        self.assertEqual(command['state'],'FAILED')
        with self.app.app_context():
            self.engine.reject_unaccepted_command(command,error,release_rework=True)
        with closing(connect(self.path)) as db:
            stock=db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0]
            reservation=db.execute('SELECT stock_key,released_at FROM V1_REWORK_STOCK WHERE command_id=?',
                                   (command['command_id'],)).fetchone()
            self.assertEqual(stock,7)
            self.assertEqual(reservation['stock_key'],'ARM_2')
            self.assertIsNotNone(reservation['released_at'])

    def test_rework_submit_timeout_keeps_the_reservation_for_reconciliation(self):
        command=self.run_with_rework_submit_error(TimeoutError('ARM reply was lost'))
        self.assertEqual(command['state'],'UNKNOWN')
        with closing(connect(self.path)) as db:
            stock=db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0]
            reservation=db.execute('SELECT stock_key,released_at FROM V1_REWORK_STOCK WHERE command_id=?',
                                   (command['command_id'],)).fetchone()
            self.assertEqual(stock,6)
            self.assertEqual(reservation['stock_key'],'ARM_2')
            self.assertIsNone(reservation['released_at'])

    def test_second_missing_result_holds_after_one_rework(self):
        self.allow_left_rework()
        self.engine.vision.inspection_override=self.missing_left
        self.prepare();self.start();self.tick(70)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='REWORK_PART'").fetchone()[0],1)
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone())
            results=db.execute("SELECT json_extract(body,'$.verdict') FROM V1_INSPECTIONS ORDER BY attempt_number").fetchall()
            self.assertEqual([row[0] for row in results],['PART_MISSING','PART_MISSING'])

    def use_csharp_inspector(self,observations):
        """Simulated cycle, but the verdict comes from CSharpInspector's multi-frame/empty-photo checks."""
        import tempfile
        from pathlib import Path
        from assembly_vision.csharp_inspector import CSharpInspector
        from tests.test_csharp_inspection import FakeRunner,distinct_frames,install_inspector_files,write_empty,write_profile
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        folder=Path(temp.name)
        exe=install_inspector_files(folder);write_profile(folder);write_empty(folder)
        self.csharp_runner=FakeRunner(observations)
        inspector=CSharpInspector(exe,folder/'yolo-regions.json',90,15,runner=self.csharp_runner,empty_path=folder/'empty.jpg')
        frames=distinct_frames()
        def inspect(data):
            result=inspector.inspect_product(cycle_id=data['cycle_id'],inspection_id=data['inspection_id'],frame=frames[0],
                frame_id=data['frame_id'],captured_at=data['captured_at'],qr_read=data['qr_read'],spec=SPEC,
                extra_frames=frames[1:])
            data.update({key:result[key] for key in ('model_version','calibration_id','head','left','right')})
        self.engine.vision.inspection_override=inspect

    def test_csharp_missing_part_triggers_one_rework_and_pickup_after_saved_pass(self):
        self.allow_left_rework()
        def observations(call):
            left=dict(observation='MISSING',observed_id=None,confidence=None) if call==1 else \
                dict(observation='SEEN',observed_id='L2',confidence=0.9)
            return {'head':dict(observation='SEEN',observed_id='H2',confidence=0.9),'left':left,
                    'right':dict(observation='SEEN',observed_id='R3',confidence=0.9)}
        self.use_csharp_inspector(observations)
        self.prepare();self.start();self.tick(90)
        self.assertTrue(all(call['photos']==3 and call['empty'] for call in self.csharp_runner.calls))
        with closing(connect(self.path)) as db:
            results=db.execute("SELECT attempt_number,json_extract(body,'$.verdict') FROM V1_INSPECTIONS ORDER BY attempt_number").fetchall()
            self.assertEqual([tuple(row) for row in results],[(1,'PART_MISSING'),(2,'PASS')])
            rework=db.execute("SELECT * FROM V1_COMMANDS WHERE action='REWORK_PART'").fetchall()
            self.assertEqual(len(rework),1)
            self.assertEqual(json.loads(rework[0]['params'])['slot'],'LEFT')
            order=[row[0] for row in db.execute(
                "SELECT action FROM V1_COMMANDS WHERE action IN ('ASSEMBLE','REWORK_PART','MOVE_TO_PICKUP') ORDER BY rowid")]
            self.assertEqual(order,['ASSEMBLE','REWORK_PART','MOVE_TO_PICKUP'])

    def test_csharp_uncertain_slot_never_starts_rework(self):
        self.allow_left_rework()
        self.use_csharp_inspector({'head':dict(observation='SEEN',observed_id='H2',confidence=0.9),
                                   'left':dict(observation='UNKNOWN',observed_id=None,confidence=None),
                                   'right':dict(observation='SEEN',observed_id='R3',confidence=0.9)})
        self.prepare();self.start();self.tick(60)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT json_extract(body,'$.verdict') FROM V1_INSPECTIONS").fetchone()[0],'INDETERMINATE')
            self.assertFalse(db.execute("SELECT 1 FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone())


if __name__=='__main__':unittest.main()
