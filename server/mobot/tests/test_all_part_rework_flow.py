"""All 54 single-missing-part flows with synthetic routes and an injected SDK.

Orders, ARM HTTP validation, the production joint controller, inspection lineage
and IR2 gating are exercised in process. No socket, camera, UART, field route or
physical approval is used. Fixture helpers are composed, not inherited, so this
module does not rediscover the existing catalog test methods.
"""
from contextlib import closing
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_taught_order_catalog_flow as flow
from devices.mycobot_pi.taught_profile import TaughtProfile, bundle_digest
from factory_v1 import contracts
from factory_v1.arm_execution import ArmExecution
from factory_v1.common import part_stock_key, uid
from orders import connect


SLOT_FIELDS = {
    'HEAD': 'target_head_id',
    'LEFT': 'target_arm_l_id',
    'RIGHT': 'target_arm_r_id',
}


class AllPartReworkFlowTests(unittest.TestCase):
    tick = flow.TaughtOrderCatalogFlowTests.tick
    order = flow.TaughtOrderCatalogFlowTests.order
    accept = flow.TaughtOrderCatalogFlowTests.accept
    start = flow.TaughtOrderCatalogFlowTests.start
    sleep = flow.TaughtOrderCatalogFlowTests.sleep
    next_arm_command = flow.TaughtOrderCatalogFlowTests.next_arm_command

    def setUp(self):
        flow.TaughtOrderCatalogFlowTests.setUp(self)
        data = self.profile.data
        data['rework_routes'] = [
            dict(spec=deepcopy(spec), slot=slot,
                 sequence_id=self.catalog['roles'][spec[field]],
                 evidence='Synthetic SDK regression only; no physical approval')
            for spec in flow.SPECS for slot, field in SLOT_FIELDS.items()
        ]
        data['route_sha256'] = bundle_digest(data)
        self.profile = TaughtProfile(data).validate()
        self.arm.profile = self.driver.profile = self.profile
        settings = self.profile.server_settings()
        self.engine.arm_execution = ArmExecution({'arm': settings})
        self.app.config['V1_SETTINGS']['arm'] = settings

    def post_arm(self, command, boot=None):
        headers = dict(self.transport.headers)
        headers['X-Expected-Boot-Id'] = boot or self.arm.boot
        return self.transport.client.post('/device/v1/commands', json=command, headers=headers)

    def stock(self):
        with closing(connect(self.path)) as db:
            return dict(db.execute('SELECT stock_key,available_units FROM V1_STOCK'))

    def no_pickup(self, cycle_id):
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM V1_COMMANDS WHERE cycle_id=? AND action='MOVE_TO_PICKUP'",
                (cycle_id,)).fetchone()[0], 0)

    def assemble_order(self, spec):
        order, _ = self.order(head=spec['target_head_id'], left=spec['target_arm_l_id'],
                              right=spec['target_arm_r_id'])
        self.accept(order)
        self.start()
        assembly = self.next_arm_command()
        self.assertEqual(assembly['action'], 'ASSEMBLE')
        self.assertEqual(assembly['params']['spec'], spec)
        self.arm.execute(assembly)
        self.assertEqual(self.transport.command(assembly['command_id'])['state'], 'COMPLETED')
        return order, assembly

    def complete_missing_case(self, spec, slot):
        inspections = []

        def inspect(data):
            inspections.append(data['inspection_id'])
            if len(inspections) == 1:
                data[slot.lower()] = dict(observation='MISSING', observed_id=None, confidence=None)

        self.engine.vision.inspection_override = inspect
        order, assembly = self.assemble_order(spec)
        cycle_id = assembly['cycle_id']
        before_reservation = self.stock()
        rework = self.next_arm_command()
        self.assertEqual(rework['action'], contracts.REWORK_ACTION)
        self.assertEqual(rework['cycle_id'], cycle_id)
        self.assertEqual(rework['params']['spec'], spec)
        self.assertEqual(rework['params']['slot'], slot)
        self.assertEqual(rework['params']['assembly_command_id'], assembly['command_id'])
        self.assertEqual(rework['params']['previous_inspection_id'], inspections[0])
        self.no_pickup(cycle_id)

        expected_stock = dict(before_reservation)
        expected_stock[part_stock_key(spec[SLOT_FIELDS[slot]])] -= 1
        self.assertEqual(self.stock(), expected_stock, 'reserve only the replacement part')

        # A repeated accepted HTTP request must not create another journal entry
        # or issue motion before the explicit serial-owner pump runs below.
        call_count = len(self.sdk.calls)
        duplicate = self.post_arm(rework)
        self.assertEqual(duplicate.status_code, 202, duplicate.json)
        self.assertEqual(duplicate.json['state'], 'ACCEPTED')
        self.assertEqual(len(self.sdk.calls), call_count)
        with self.arm.lock:
            self.assertEqual(self.arm.db.execute('SELECT count(*) FROM commands WHERE command_id=?',
                (rework['command_id'],)).fetchone()[0], 1)

        self.arm.execute(rework)
        self.assertEqual(self.transport.command(rework['command_id'])['state'], 'COMPLETED')
        writes = self.sdk.calls[call_count:]
        steps = self.profile.resolve_rework(spec, slot)
        role = spec[SLOT_FIELDS[slot]]
        selected_roles = {step['label'] for step in steps
                          if step['kind'] == 'move' and step['label'].startswith('FAKE role ')}
        self.assertEqual(selected_roles, {'FAKE role '+role})
        self.assertEqual([args for name, args in writes if name == 'send_angles'],
                         [(step['angles'], step['speed']) for step in steps if step['kind'] == 'move'])
        self.assertEqual([args for name, args in writes if name == 'set_gripper_value'],
                         [(step['value'], step['speed']) for step in steps if step['kind'] == 'grip'])
        self.assertFalse(any(name in ('send_coords', 'release_servo', 'focus_servo') for name, _ in writes))
        # Sentinel targets distinguish HEAD, BODY and both arms even when the
        # left/right part numbers are identical in the customer's order.
        self.assertNotIn(self.program['poses']['B']['angles'],
                         [args[0] for name, args in writes if name == 'send_angles'])

        events = [event for event in self.arm.events(self.arm.boot, 0)
                  if event['command_id'] == rework['command_id']]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event['kind'], contracts.REWORK_COMPLETED)
        self.assertEqual(event['cycle_id'], cycle_id)
        self.assertEqual(event['data']['slot'], slot)
        self.assertEqual(event['data']['previous_inspection_id'], inspections[0])
        self.assertEqual(event['data']['route_id'], self.profile.data['route_id'])
        self.assertEqual(event['data']['route_sha256'], self.profile.route_sha256)
        self.assertFalse(event['data']['physical_assembly_verified'])

        completed_call_count = len(self.sdk.calls)
        duplicate = self.post_arm(rework)
        self.assertEqual(duplicate.status_code, 200, duplicate.json)
        self.assertEqual(duplicate.json['state'], 'COMPLETED')
        second = self.post_arm({**rework, 'command_id': uid()})
        self.assertEqual(second.status_code, 409, second.json)
        self.assertEqual(second.json['code'], 'STALE_CYCLE')
        stale = self.post_arm({**rework, 'command_id': uid(), 'cycle_id': uid()})
        self.assertEqual(stale.status_code, 409, stale.json)
        self.assertEqual(stale.json['code'], 'STALE_CYCLE')
        changed = deepcopy(rework)
        changed['params']['slot'] = next(other for other in SLOT_FIELDS if other != slot)
        conflict = self.post_arm(changed)
        self.assertEqual(conflict.status_code, 409, conflict.json)
        self.assertEqual(conflict.json['code'], 'CONFLICT')
        self.assertEqual(len(self.sdk.calls), completed_call_count)
        self.assertEqual(self.transport.pending, [])
        self.assertEqual(self.stock(), expected_stock)

        with patch.object(self.engine, 'run_vision_jobs', return_value=None):
            self.tick()
        self.no_pickup(cycle_id)
        with closing(connect(self.path)) as db:
            waiting = db.execute('SELECT * FROM V1_INSPECTIONS WHERE cycle_id=? ORDER BY attempt_number',
                                 (cycle_id,)).fetchall()
            self.assertEqual(len(waiting), 2)
            self.assertEqual(waiting[0]['inspection_id'], inspections[0])
            self.assertIsNone(waiting[1]['body'])
            self.assertNotEqual(waiting[1]['inspection_id'], waiting[0]['inspection_id'])
            self.assertEqual(waiting[1]['previous_inspection_id'], waiting[0]['inspection_id'])
            self.assertEqual(waiting[1]['rework_command_id'], rework['command_id'])
            self.assertEqual(waiting[1]['source_command_id'], rework['command_id'])

        # Stop at completed delivery rather than spending another fixed batch
        # of idle ticks repeatedly validating all 54 production route entries.
        for _ in range(30):
            self.tick()
            with closing(connect(self.path)) as db:
                state = db.execute('SELECT factory_status FROM V1_ORDERS WHERE order_id=?',
                                   (order['order_id'],)).fetchone()[0]
            if state == 'COMPLETED':
                break
        result = self.client.get('/api/v1/orders/'+order['order_id'], headers=self.auth).json
        self.assertEqual(result['factory_status'], 'COMPLETED', result)
        with closing(connect(self.path)) as db, db:
            rows = db.execute('SELECT * FROM V1_INSPECTIONS WHERE cycle_id=? ORDER BY attempt_number',
                              (cycle_id,)).fetchall()
            bodies = [json.loads(row['body']) for row in rows]
            self.assertEqual([body['verdict'] for body in bodies], ['PART_MISSING', 'PASS'])
            self.assertEqual([body['inspection_id'] for body in bodies], inspections)
            self.assertNotEqual(bodies[0]['frame_id'], bodies[1]['frame_id'])
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE cycle_id=? AND action='REWORK_PART'",
                                        (cycle_id,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE cycle_id=? AND action='MOVE_TO_PICKUP'",
                                        (cycle_id,)).fetchone()[0], 1)
            # Simulate an operator returning the empty pallet after delivery;
            # never clear command history or reuse the previous cycle.
            db.execute("UPDATE V1_PALLETS SET stage='READY' WHERE stage='AWAIT_MANUAL_RETURN'")
        self.assertEqual(len(self.sdk.calls), completed_call_count)

    def test_all_18_orders_each_missing_slot_executes_only_its_part_then_new_pass(self):
        self.assertEqual(len(self.profile.data['orders']), 18)
        self.assertEqual(len(self.profile.data['rework_routes']), 54)
        self.assertEqual(set(row['slot'] for row in self.profile.data['rework_routes']), set(SLOT_FIELDS))
        completed = set()
        # Exercise all orders in one rate-limit window without changing the
        # production default or the deterministic assembly engine clock.
        case_count = len(flow.SPECS) * len(SLOT_FIELDS)
        with patch.dict(self.app.config, V1_PUBLIC_RATE_LIMIT=case_count), \
                patch('factory_v1.api.time', SimpleNamespace(time=lambda: 1_800_000_000.0)):
            for spec in flow.SPECS:
                for slot in SLOT_FIELDS:
                    with self.subTest(spec=spec, slot=slot):
                        self.complete_missing_case(spec, slot)
                        completed.add((tuple(spec[field] for field in SLOT_FIELDS.values()), slot))
        self.assertEqual(len(completed), 54)
        with closing(connect(self.path)) as db:
            for action in ('ASSEMBLE', contracts.REWORK_ACTION, 'MOVE_TO_PICKUP'):
                self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action=? AND state='COMPLETED'",
                                            (action,)).fetchone()[0], 54)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0], 108)
            self.assertEqual(db.execute('SELECT count(*) FROM V1_ARM_CHECKPOINTS').fetchone()[0], 0)
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())

    def assert_inspection_holds(self, observations):
        def inspect(data):
            data.update(deepcopy(observations))

        self.engine.vision.inspection_override = inspect
        _, assembly = self.assemble_order(flow.SPECS[0])
        call_count = len(self.sdk.calls)
        for _ in range(20):
            self.tick()
            with closing(connect(self.path)) as db:
                saved = db.execute('SELECT body FROM V1_INSPECTIONS WHERE cycle_id=?',
                                   (assembly['cycle_id'],)).fetchone()
            if saved and saved[0]:
                break
        self.tick(2)  # Allow a mistakenly queued command to reach dispatch.
        self.assertEqual(self.transport.pending, [])
        self.assertEqual(len(self.sdk.calls), call_count)
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM V1_COMMANDS WHERE action='REWORK_PART'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT stage FROM V1_CYCLES WHERE cycle_id=?',
                                        (assembly['cycle_id'],)).fetchone()[0], 'INSPECTING')
            rows = db.execute('SELECT body,vision FROM V1_INSPECTIONS').fetchall()
            self.assertEqual(len(rows), 1)
            body = json.loads(rows[0]['body'])
            self.assertNotEqual(body['verdict'], 'PASS')
            vision = json.loads(rows[0]['vision'])
            for slot, observation in observations.items():
                self.assertEqual(vision[slot], observation)
        self.no_pickup(assembly['cycle_id'])

    def test_wrong_part_without_a_missing_slot_never_queues_rework(self):
        self.assert_inspection_holds({'left': dict(observation='SEEN', observed_id='L2', confidence=.95)})

    def test_missing_slot_with_another_wrong_part_never_queues_rework(self):
        self.assert_inspection_holds({
            'head': dict(observation='MISSING', observed_id=None, confidence=None),
            'right': dict(observation='SEEN', observed_id='R2', confidence=.95),
        })

    def test_missing_slot_with_another_unknown_slot_never_queues_rework(self):
        self.assert_inspection_holds({
            'left': dict(observation='MISSING', observed_id=None, confidence=None),
            'right': dict(observation='UNKNOWN', observed_id=None, confidence=None),
        })

    def test_multiple_missing_slots_never_queue_a_sequence_of_repairs(self):
        self.assert_inspection_holds({slot: dict(observation='MISSING', observed_id=None, confidence=None)
                                     for slot in ('head', 'left', 'right')})

    def test_two_missing_slots_never_queue_one_of_the_two_repairs(self):
        self.assert_inspection_holds({slot: dict(observation='MISSING', observed_id=None, confidence=None)
                                     for slot in ('head', 'left')})


if __name__ == '__main__':
    unittest.main()
