"""Recorded idle controls preserve rework origins; no hardware or live DB is used."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from factory_v1 import contracts
from factory_v1.common import Fault, dump, uid
from factory_v1.vision import INSPECTION_PENDING
from orders import connect
from tests import test_taught_factory as taught


class ReworkIdleControlTests(unittest.TestCase):
    setUp = taught.TaughtFactoryTests.setUp
    tick = taught.TaughtFactoryTests.tick
    order = taught.TaughtFactoryTests.order
    accept = taught.TaughtFactoryTests.accept
    start = taught.TaughtFactoryTests.start
    prepare = taught.TaughtFactoryTests.prepare
    allow_left_rework = taught.TaughtFactoryTests.allow_left_rework

    def at_first_inspection(self):
        self.allow_left_rework()
        self.order_value = self.prepare()
        with patch.object(self.engine.vision, 'run_inspection', return_value=INSPECTION_PENDING):
            self.start()
            for _ in range(40):
                self.tick()
                with closing(connect(self.path)) as db:
                    cycle = self.engine.cycle(db)
                    if cycle and cycle['stage'] == 'INSPECTING':
                        self.cycle_id = cycle['cycle_id']
                        inspection = db.execute('SELECT * FROM V1_INSPECTIONS WHERE inspection_id=?',
                                                (cycle['inspection_id'],)).fetchone()
                        self.assembly_id = inspection['source_command_id']
                        self.params = self.engine.arm_execution.rework_params(
                            taught.SPEC, 'LEFT', inspection['inspection_id'], self.assembly_id)
                        self.stock_before = db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0]
                        self.assertIsNone(inspection['body'])
                        return
        self.fail('Initial assembly did not reach its pending inspection')

    def idle_pause_resume(self):
        with patch.object(self.engine.vision, 'run_inspection', return_value=INSPECTION_PENDING):
            for action, wanted in (('PAUSE', 'PAUSED'), ('RESUME', 'RUNNING')):
                response = self.client.post('/api/v1/plant/actions', headers=self.auth,
                                            json=dict(request_id=uid(), action=action))
                self.assertEqual(response.status_code, 202, response.json)
                for _ in range(15):
                    self.tick()
                    if self.client.get('/api/v1/plant', headers=self.auth).json['state'] == wanted:
                        break
                else:
                    self.fail('Plant did not reach '+wanted)
        with closing(connect(self.path)) as db:
            for device in ('LINE', 'ARM'):
                status = json.loads(db.execute('SELECT status FROM V1_DEVICES WHERE device_id=?', (device,)).fetchone()[0])
                last = db.execute('SELECT action FROM V1_COMMANDS WHERE command_id=?',
                                  (status['last_completed_command_id'],)).fetchone()
                self.assertEqual(last['action'], 'RESUME')
                self.assertEqual(status['state'], 'IDLE')

    def finish_missing_then_pass(self):
        inspected = []
        def observe(data):
            inspected.append(data['inspection_id'])
            if len(inspected) == 1:
                data['left'] = dict(observation='MISSING', observed_id=None, confidence=None)
            else:
                with closing(connect(self.path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='MOVE_TO_PICKUP'").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='REWORK_PART' AND state='COMPLETED'").fetchone()[0], 1)
        self.engine.vision.inspection_override = observe
        self.tick(70)
        with closing(connect(self.path)) as db:
            inspections = db.execute('SELECT * FROM V1_INSPECTIONS ORDER BY attempt_number').fetchall()
            self.assertEqual([json.loads(row['body'])['verdict'] for row in inspections], ['PART_MISSING', 'PASS'])
            self.assertEqual([row['attempt_number'] for row in inspections], [1, 2])
            self.assertNotEqual(inspections[0]['inspection_id'], inspections[1]['inspection_id'])
            self.assertNotEqual(json.loads(inspections[0]['body'])['frame_id'], json.loads(inspections[1]['body'])['frame_id'])
            motions = db.execute("SELECT * FROM V1_COMMANDS WHERE action IN ('ASSEMBLE','REWORK_PART','MOVE_TO_PICKUP') ORDER BY rowid").fetchall()
            self.assertEqual([row['action'] for row in motions], ['ASSEMBLE', 'REWORK_PART', 'MOVE_TO_PICKUP'])
            rework = motions[1]
            self.assertEqual(rework['state'], 'COMPLETED')
            self.assertEqual(json.loads(rework['params'])['assembly_command_id'], self.assembly_id)
            self.assertEqual(inspections[1]['rework_command_id'], rework['command_id'])
            self.assertEqual(inspections[1]['previous_inspection_id'], inspections[0]['inspection_id'])
            self.assertEqual(db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0],
                             self.stock_before - 1)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_REWORK_STOCK').fetchone()[0], 1)

    def test_original_motion_without_controls_still_reworks_once(self):
        self.at_first_inspection()
        self.finish_missing_then_pass()

    def test_idle_pause_resume_keeps_origins_and_reinspects_before_pickup(self):
        self.at_first_inspection()
        self.idle_pause_resume()
        self.idle_pause_resume()  # A second verified pair does not hide a physical command.
        self.finish_missing_then_pass()

    def test_unreadable_inspection_qr_records_reason_without_motion(self):
        self.at_first_inspection()
        def missing(data):
            data['qr_read']=None
            data['left']=dict(observation='MISSING',observed_id=None,confidence=None)
        self.engine.vision.inspection_override=missing
        self.tick(5)
        with closing(connect(self.path)) as db:
            row=db.execute("SELECT inspection_id,message FROM V1_HISTORY WHERE cycle_id=? AND kind='INSPECTION_QR_UNREADABLE'",
                           (self.cycle_id,)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row['inspection_id'],self.params['previous_inspection_id'])
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone()[0],0)
        response=self.client.get(f"/api/v1/orders/{self.order_value['order_id']}/history",headers=self.auth)
        self.assertEqual(response.status_code,200)
        self.assertTrue(any(row['kind']=='INSPECTION_QR_UNREADABLE' for row in response.json['events']))

    def test_missing_part_with_wrong_qr_records_reason_without_motion(self):
        self.at_first_inspection()
        def missing(data):
            data['qr_read']='PALLET-08' if data['qr_read']!='PALLET-08' else 'PALLET-07'
            data['left']=dict(observation='MISSING',observed_id=None,confidence=None)
        self.engine.vision.inspection_override=missing
        self.tick(5)
        response=self.client.get(f"/api/v1/orders/{self.order_value['order_id']}/history",headers=self.auth)
        self.assertEqual(response.status_code,200)
        rows=[row for row in response.json['events'] if row['kind']=='INSPECTION_QR_MISMATCH']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['inspection_id'],self.params['previous_inspection_id'])
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action IN ('REWORK_PART','MOVE_TO_PICKUP')").fetchone()[0],0)

    def ready(self, db, candidate_id=None):
        return self.engine.rework_at_ir1(db, self.engine.cycle(db), self.params, candidate_id)

    def test_unverified_controls_status_or_origins_cannot_authorize_rework(self):
        self.at_first_inspection()
        self.idle_pause_resume()
        with closing(connect(self.path)) as db:
            self.assertTrue(self.ready(db))
            for device in ('LINE', 'ARM'):
                status = json.loads(db.execute('SELECT status FROM V1_DEVICES WHERE device_id=?', (device,)).fetchone()[0])
                resume = db.execute('SELECT * FROM V1_COMMANDS WHERE command_id=?',
                                    (status['last_completed_command_id'],)).fetchone()
                pause_id = json.loads(resume['params'])['pause_command_id']
                origin = db.execute("SELECT * FROM V1_COMMANDS WHERE device_id=? AND action NOT IN ('PAUSE','RESUME') ORDER BY rowid DESC LIMIT 1",
                                    (device,)).fetchone()
                cases = [
                    ("unknown control", "UPDATE V1_COMMANDS SET state='UNKNOWN' WHERE command_id=?", (resume['command_id'],)),
                    ("unacknowledged control", 'UPDATE V1_COMMANDS SET result_event_id=NULL WHERE command_id=?', (resume['command_id'],)),
                    ("unprocessed event", 'UPDATE V1_EVENTS SET processed=0 WHERE event_id=?', (resume['result_event_id'],)),
                    ("held event", "UPDATE V1_EVENTS SET disposition='HELD_FOR_REVIEW' WHERE event_id=?", (resume['result_event_id'],)),
                    ("wrong event kind", "UPDATE V1_EVENTS SET body=json_set(body,'$.kind','DEVICE_PAUSED') WHERE event_id=?", (resume['result_event_id'],)),
                    ("wrong event command", "UPDATE V1_EVENTS SET body=json_set(body,'$.command_id',?) WHERE event_id=?", (uid(), resume['result_event_id'])),
                    ("control from other boot", 'UPDATE V1_COMMANDS SET expected_boot_id=? WHERE command_id=?', (uid(), resume['command_id'])),
                    ("control from other cycle", 'UPDATE V1_COMMANDS SET cycle_id=? WHERE command_id=?', (uid(), resume['command_id'])),
                    ("wrong pause pair", 'UPDATE V1_COMMANDS SET params=? WHERE command_id=?', (dump(dict(pause_command_id=uid())), resume['command_id'])),
                    ("unknown preceding pause", "UPDATE V1_COMMANDS SET state='UNKNOWN' WHERE command_id=?", (pause_id,)),
                    ("missing origin event", 'DELETE FROM V1_EVENTS WHERE event_id=?', (origin['result_event_id'],)),
                    ("unknown origin", "UPDATE V1_COMMANDS SET state='UNKNOWN' WHERE command_id=?", (origin['command_id'],)),
                    ("origin from other cycle", 'UPDATE V1_COMMANDS SET cycle_id=? WHERE command_id=?', (uid(), origin['command_id'])),
                    ("origin from other boot", 'UPDATE V1_COMMANDS SET expected_boot_id=? WHERE command_id=?', (uid(), origin['command_id'])),
                ]
                for label, query, values in cases:
                    with self.subTest(device=device, case=label):
                        db.execute('SAVEPOINT rejected')
                        try:
                            db.execute(query, values)
                            self.assertFalse(self.ready(db))
                        finally:
                            db.execute('ROLLBACK TO rejected'); db.execute('RELEASE rejected')
                for fields in ({'last_completed_command_id': uid()},
                               {'last_completed_command_id': origin['command_id']},
                               {'cycle_id': uid()}, {'boot_id': uid()}, {'state': 'UNKNOWN'}, {'online': False}):
                    with self.subTest(device=device, status=fields):
                        db.execute('SAVEPOINT rejected')
                        try:
                            db.execute('UPDATE V1_DEVICES SET status=? WHERE device_id=?', (dump({**status, **fields}), device))
                            self.assertFalse(self.ready(db))
                        finally:
                            db.execute('ROLLBACK TO rejected'); db.execute('RELEASE rejected')

    def test_new_physical_command_is_not_hidden_by_completed_controls(self):
        self.at_first_inspection()
        self.idle_pause_resume()
        with self.app.app_context(), closing(connect(self.path)) as db:
            for device, action, params in (('LINE', 'MOVE_TO_PICKUP', {}),
                                           ('ARM', 'ASSEMBLE', self.engine.arm_execution.params(taught.SPEC))):
                for state in ('ACCEPTED', 'UNKNOWN', 'COMPLETED'):
                    with self.subTest(device=device, state=state):
                        db.execute('SAVEPOINT rejected')
                        try:
                            later = self.engine.queue(db, device, self.cycle_id, action, params)
                            db.execute('UPDATE V1_COMMANDS SET state=? WHERE command_id=?', (state, later))
                            self.assertFalse(self.ready(db))
                            self.assertFalse(self.ready(db, later))  # Only this reservation's REWORK may be excluded.
                        finally:
                            db.execute('ROLLBACK TO rejected'); db.execute('RELEASE rejected')

    def test_reservation_excludes_only_its_own_uncompleted_candidate(self):
        self.at_first_inspection()
        self.idle_pause_resume()
        with self.app.app_context(), closing(connect(self.path)) as db, db:
            self.engine.stage(db, self.engine.cycle(db), 'ASSEMBLING')
            own = self.engine.queue(db, 'ARM', self.cycle_id, contracts.REWORK_ACTION, self.params)
            db.execute('UPDATE V1_COMMANDS SET attempted=1 WHERE command_id=?', (own,))
            command = db.execute('SELECT * FROM V1_COMMANDS WHERE command_id=?', (own,)).fetchone()
            self.assertFalse(self.ready(db))
            self.assertTrue(self.ready(db, own))
            for query, values in (
                ("UPDATE V1_COMMANDS SET state='UNKNOWN' WHERE command_id=?", (own,)),
                ('UPDATE V1_COMMANDS SET result_event_id=? WHERE command_id=?', (uid(), own)),
                ('UPDATE V1_COMMANDS SET cycle_id=? WHERE command_id=?', (uid(), own)),
                ('UPDATE V1_COMMANDS SET expected_boot_id=? WHERE command_id=?', (uid(), own)),
                ("UPDATE V1_COMMANDS SET params=json_set(params,'$.slot','RIGHT') WHERE command_id=?", (own,)),
            ):
                with self.subTest(candidate=query):
                    db.execute('SAVEPOINT invalid_candidate')
                    try:
                        db.execute(query, values)
                        self.assertFalse(self.ready(db, own))
                    finally:
                        db.execute('ROLLBACK TO invalid_candidate'); db.execute('RELEASE invalid_candidate')
            db.execute('SAVEPOINT another')
            try:
                other = self.engine.queue(db, 'ARM', self.cycle_id, contracts.REWORK_ACTION, self.params)
                self.assertFalse(self.ready(db, own))
                self.assertFalse(self.ready(db, other))
                with self.assertRaises(Fault): self.engine.reserve_rework_part(db, command)
                self.assertEqual(db.execute('SELECT count(*) FROM V1_REWORK_STOCK').fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0], self.stock_before)
            finally:
                db.execute('ROLLBACK TO another'); db.execute('RELEASE another')
            self.engine.reserve_rework_part(db, command)
            self.assertEqual(db.execute('SELECT command_id FROM V1_REWORK_STOCK').fetchone()[0], own)
            self.assertEqual(db.execute("SELECT available_units FROM V1_STOCK WHERE stock_key='ARM_2'").fetchone()[0], self.stock_before - 1)


if __name__ == '__main__':
    unittest.main()
