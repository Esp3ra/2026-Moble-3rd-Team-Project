"""Offline recipe tests; none connect to a robot or certify physical clearance."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.teach_model import (
    FRAME, PARTS, SEQUENCE_LABELS, build_assembly, load_project, load_project_snapshot,
    project_revision, new_project,
    resolve_sequence, save_pose, save_project, validate_project, validate_step,
)


SNAPSHOT = {'angles': [20., -80., 40., 50., -10., 15.],
            'coords': [25., 205., 168., -54., 40., 27.], 'gripper': 50}


def registered():
    data = new_project()
    key = save_pose(data, '중간 위치', SNAPSHOT)
    for route in data['sequences'].values():
        route['steps'] = [{'kind': 'move', 'pose': key, 'speed': 5}]
    return data, key


class TeachModelTests(unittest.TestCase):
    def test_blank_project_has_six_parts_nine_mounting_routes_and_common(self):
        data = new_project()
        self.assertEqual(len(PARTS), 6)
        self.assertEqual(len(data['sequences']), 10)
        self.assertEqual(set(data['sequences']), set(SEQUENCE_LABELS))
        self.assertEqual(data['poses'], {})
        self.assertFalse(data['simulation'])
        self.assertTrue(all(route['steps'] == [] for route in data['sequences'].values()))
        self.assertIs(validate_project(data), data)
        with self.assertRaisesRegex(ValueError, '아직 동작'):
            resolve_sequence(data, 'BODY')

    def test_new_projects_do_not_share_nested_state(self):
        first, second = new_project(), new_project()
        first['robot']['frame']['end_type'] = 1
        first['sequences']['BODY']['steps'].append({})
        self.assertEqual(second['robot']['frame'], FRAME)
        self.assertEqual(second['sequences']['BODY']['steps'], [])

    def test_save_pose_retains_joint_pose_coords_gripper_and_timezone(self):
        data = new_project()
        snap = deepcopy(SNAPSHOT)
        key = save_pose(data, ' 몸통 위 ', snap)
        point = data['poses'][key]
        self.assertEqual(point['name'], '몸통 위')
        self.assertEqual(point['angles'], SNAPSHOT['angles'])
        self.assertEqual(point['coords'], SNAPSHOT['coords'])
        self.assertEqual(point['gripper'], 50)
        self.assertTrue(point['recorded_at'].endswith('+00:00'))
        snap['angles'][0] = 160
        self.assertEqual(point['angles'][0], 20)

    def test_pose_update_preserves_reference_id_and_requires_existing_id(self):
        data, key = registered()
        other = deepcopy(SNAPSHOT); other['angles'][0] = 25
        self.assertEqual(save_pose(data, '수정 위치', other, key), key)
        self.assertEqual(len(data['poses']), 1)
        self.assertEqual(resolve_sequence(data, 'BODY')[0]['angles'][0], 25)
        before = deepcopy(data)
        with self.assertRaisesRegex(ValueError, '갱신할'):
            save_pose(data, '없는 위치', other, 'absent')
        self.assertEqual(data, before)

    def test_invalid_snapshot_cannot_partially_change_project(self):
        data, key = registered()
        before = deepcopy(data)
        cases = [None, {}, dict(SNAPSHOT, gripper=True), dict(SNAPSHOT, gripper=101),
                 dict(SNAPSHOT, angles=[0, -141, 0, 0, 0, 0]),
                 dict(SNAPSHOT, angles=[0, 0, 0, 0, 0, float('nan')]),
                 dict(SNAPSHOT, coords=[0, 0, 0, 0, 0, float('inf')])]
        for snap in cases:
            with self.subTest(snapshot=snap):
                with self.assertRaises(ValueError): save_pose(data, '오류', snap, key)
                self.assertEqual(data, before)

    def test_zero_joint_angles_are_valid_taught_pose(self):
        data = new_project()
        snap = dict(SNAPSHOT, angles=[0]*6)
        key = save_pose(data, '초기 관절 자세', snap)
        self.assertEqual(data['poses'][key]['angles'], [0]*6)

    def test_strict_step_ranges_and_types(self):
        valid = [
            {'kind': 'move', 'pose': 'p', 'speed': 5},
            {'kind': 'grip', 'label': '닫기', 'value': 48, 'speed': 5, 'expect_min': 48, 'expect_max': 55},
            {'kind': 'wait', 'label': '대기', 'seconds': .5},
        ]
        for step in valid: self.assertIs(validate_step(step), step)
        invalid = [None, [], {}, {'kind': 'resume'},
                   dict(valid[0], speed=True), dict(valid[0], speed=0), dict(valid[0], speed=101),
                   dict(valid[0], speed=10**1000), dict(valid[0], pose=''),
                   dict(valid[1], value=48.0), dict(valid[1], expect_min=60, expect_max=55),
                   dict(valid[1], expect_min=False), dict(valid[1], expect_max=101),
                   dict(valid[2], seconds=-.1), dict(valid[2], seconds=31),
                   dict(valid[2], seconds=True), dict(valid[2], seconds=float('nan'))]
        for step in invalid:
            with self.subTest(step=step):
                with self.assertRaises(ValueError): validate_step(step)

    def test_expanded_move_requires_actual_angles_and_coords(self):
        step = {'kind': 'move', 'label': '위치', 'angles': SNAPSHOT['angles'], 'coords': SNAPSHOT['coords'], 'speed': 5}
        self.assertIs(validate_step(step, expanded=True), step)
        for key in ('angles', 'coords'):
            invalid = dict(step); del invalid[key]
            with self.assertRaises(ValueError): validate_step(invalid, expanded=True)

    def test_resolved_steps_preserve_order_and_do_not_add_gripper_actions(self):
        data, key = registered()
        grip = {'kind': 'grip', 'label': '잡기', 'value': 48, 'speed': 5, 'expect_min': 48, 'expect_max': 55}
        wait = {'kind': 'wait', 'label': '확인 대기', 'seconds': .7}
        data['sequences']['BODY']['steps'].extend([grip, wait])
        steps = resolve_sequence(data, 'BODY')
        self.assertEqual([s['kind'] for s in steps], ['move', 'grip', 'wait'])
        self.assertEqual(steps[0], {'kind': 'move', 'label': '중간 위치', 'angles': SNAPSHOT['angles'], 'coords': SNAPSHOT['coords'], 'speed': 5})
        steps[0]['angles'][0] = -100
        steps[1]['value'] = 0
        self.assertEqual(data['poses'][key]['angles'][0], 20)
        self.assertEqual(grip['value'], 48)

    def test_missing_pose_empty_route_or_nonmove_first_is_not_runnable(self):
        data, key = registered()
        with self.assertRaisesRegex(ValueError, '시퀀스가 없습니다'):
            resolve_sequence(data, 'missing')
        data['sequences']['BODY']['steps'] = []
        with self.assertRaisesRegex(ValueError, '아직 동작'):
            resolve_sequence(data, 'BODY')
        data['sequences']['BODY']['steps'] = [{'kind': 'wait', 'label': '대기', 'seconds': 1}]
        validate_project(data)  # Editable/incomplete does not mean executable.
        with self.assertRaisesRegex(ValueError, '첫 동작'):
            resolve_sequence(data, 'BODY')
        data['sequences']['BODY']['steps'] = [{'kind': 'move', 'pose': 'missing', 'speed': 5}]
        with self.assertRaisesRegex(ValueError, '저장 위치가 없습니다'):
            validate_project(data)

    def test_assembly_order_body_head_left_right_and_body_optional(self):
        data, _ = registered()
        selected = ['BODY', 'HEAD2', 'ARM3_L', 'ARM1_R']
        for index, route in enumerate(selected):
            key = save_pose(data, route, dict(SNAPSHOT, angles=[index]*6))
            data['sequences'][route]['steps'] = [{'kind': 'move', 'pose': key, 'speed': 5}]
        full = build_assembly(data, 'HEAD2', 'ARM3_L', 'ARM1_R')
        self.assertEqual([step['label'] for step in full], selected)
        partial = build_assembly(data, 'HEAD2', 'ARM3_L', 'ARM1_R', include_body=False)
        self.assertEqual([step['label'] for step in partial], selected[1:])
        self.assertEqual(len(full), 4)

    def test_assembly_rejects_swapped_sides_wrong_parts_and_unregistered_selected_route(self):
        data, _ = registered()
        for head, left, right in [('BODY', 'ARM1_L', 'ARM1_R'), ('HEAD1', 'ARM1_R', 'ARM1_L'), ('HEAD1', 'HEAD2', 'ARM1_R')]:
            with self.assertRaises(ValueError): build_assembly(data, head, left, right)
        with self.assertRaises(ValueError): build_assembly(data, 'HEAD1', 'ARM1_L', 'ARM1_R', 1)
        data['sequences']['ARM1_R']['steps'] = []
        with self.assertRaisesRegex(ValueError, '아직 동작'):
            build_assembly(data, 'HEAD1', 'ARM1_L', 'ARM1_R')

    def test_assembly_rejects_unrecorded_cross_sequence_joint_or_cartesian_jump(self):
        for snapshot in (dict(SNAPSHOT, angles=[40]+SNAPSHOT['angles'][1:]),
                         dict(SNAPSHOT, coords=[28,208]+SNAPSHOT['coords'][2:]),
                         dict(SNAPSHOT, coords=SNAPSHOT['coords'][:3]+[-60,40,27])):
            with self.subTest(snapshot=snapshot):
                data, _ = registered()
                key = save_pose(data, '다른 출발 위치', snapshot)
                data['sequences']['HEAD1']['steps'][0]['pose'] = key
                self.assertEqual(len(resolve_sequence(data, 'HEAD1')), 1)
                with self.assertRaisesRegex(ValueError, '시퀀스 연결 위치가 다릅니다'):
                    build_assembly(data, 'HEAD1', 'ARM1_L', 'ARM1_R')

    def test_assembly_connects_routes_through_explicit_common_pose_only(self):
        data, common = registered()
        for index, route in enumerate(('BODY','HEAD1','ARM1_L','ARM1_R')):
            work = save_pose(data, route+' 작업', dict(SNAPSHOT, angles=[60+index]+SNAPSHOT['angles'][1:]))
            data['sequences'][route]['steps'] = [
                {'kind':'move','pose':common,'speed':5},
                {'kind':'move','pose':work,'speed':5},
                {'kind':'move','pose':common,'speed':5},
                {'kind':'wait','label':'완료 대기','seconds':.2},
            ]
        steps = build_assembly(data,'HEAD1','ARM1_L','ARM1_R')
        self.assertEqual(len(steps),16)
        self.assertEqual([steps[i]['angles'] for i in (0,4,8,12)], [SNAPSHOT['angles']]*4)
        self.assertEqual([steps[i]['angles'] for i in (2,6,10,14)], [SNAPSHOT['angles']]*4)

    def test_invalid_project_versions_frames_and_metadata_are_rejected(self):
        valid = new_project()
        invalid = [None, [], {}, dict(valid, version=True), dict(valid, version=1.0),
                   dict(valid, simulation=1), dict(valid, robot={'model': 'other', 'frame': FRAME}),
                   dict(valid, robot={'model': 'myCobot280', 'frame': dict(FRAME, end_type=False)}),
                   dict(valid, robot={'model': 'myCobot280', 'frame': dict(FRAME, end_type=1)}),
                   dict(valid, poses=[]), dict(valid, sequences=[])]
        for data in invalid:
            with self.subTest(data=data):
                with self.assertRaises(ValueError): validate_project(data)
        for update in ({'part': 'H3'}, {'part': 'A1', 'side': None}, {'part': 'H1', 'side': 'left'}, {'side': False}):
            data = new_project(); data['sequences']['BODY'].update(update)
            with self.assertRaises(ValueError): validate_project(data)


class ProjectStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)/'private'/'조립.json'

    def test_missing_project_has_no_filesystem_side_effects(self):
        self.assertEqual(load_project(self.path), new_project())
        self.assertFalse(self.path.parent.exists())

    def test_atomic_save_roundtrip_with_latest_previous_backup(self):
        data, _ = registered()
        data['simulation'] = True
        save_project(self.path, data)
        self.assertEqual(load_project(self.path), data)
        original = self.path.read_bytes()
        key = save_pose(data, '새 위치', SNAPSHOT)
        save_project(self.path, data)
        self.assertEqual(Path(str(self.path)+'.bak').read_bytes(), original)
        self.assertIn(key, load_project(self.path)['poses'])
        self.assertEqual(len(list(self.path.parent.iterdir())), 2)
        self.assertTrue(load_project(self.path)['simulation'])

    def test_invalid_save_preserves_project_and_backup(self):
        data, _ = registered()
        save_project(self.path, data)
        save_pose(data, '추가 위치', SNAPSHOT)
        save_project(self.path, data)
        original, backup = self.path.read_bytes(), Path(str(self.path)+'.bak').read_bytes()
        data['poses']['bad'] = {}
        with self.assertRaises(ValueError): save_project(self.path, data)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(Path(str(self.path)+'.bak').read_bytes(), backup)

    def test_failed_replace_preserves_original_and_cleans_temporary(self):
        data, _ = registered()
        save_project(self.path, data)
        original = self.path.read_bytes()
        save_pose(data, '추가 위치', SNAPSHOT)
        with patch('devices.mycobot_pi.teach_model.os.replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError): save_project(self.path, data)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_corrupt_json_is_reported_without_replacing_it(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{broken', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '기존 파일'):
            load_project(self.path)
        self.assertEqual(self.path.read_text(), '{broken')

    def test_snapshot_revision_uses_the_same_raw_bytes_including_bom(self):
        data, _ = registered()
        self.path.parent.mkdir(parents=True)
        raw = ('\ufeff'+json.dumps(data, ensure_ascii=False)).encode('utf-8')
        self.path.write_bytes(raw)
        loaded, revision = load_project_snapshot(self.path)
        self.assertEqual(loaded, data)
        self.assertEqual(revision, hashlib.sha256(raw).hexdigest())
        self.assertEqual(project_revision(self.path), revision)

    def test_stale_editor_cannot_replace_newer_file_or_backup(self):
        data, key = registered()
        old_revision = save_project(self.path, data, expected_revision=None)
        newer = deepcopy(data)
        newer['poses'][key]['angles'][0] += 10
        new_revision = save_project(self.path, newer, expected_revision=old_revision)
        original, backup = self.path.read_bytes(), Path(str(self.path)+'.bak').read_bytes()
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, '외부에서 변경'):
                save_project(self.path, data, expected_revision=old_revision)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(Path(str(self.path)+'.bak').read_bytes(), backup)
        self.assertEqual(project_revision(self.path), new_revision)
        self.assertFalse(Path(str(self.path)+'.lock').exists())

    def test_new_file_created_or_existing_file_deleted_since_load_is_a_conflict(self):
        data, _ = registered()
        self.assertEqual(load_project_snapshot(self.path), (new_project(), None))
        revision = save_project(self.path, data, expected_revision=None)
        with self.assertRaisesRegex(ValueError, '외부에서 변경'):
            save_project(self.path, data, expected_revision=None)
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, '외부에서 변경'):
            save_project(self.path, data, expected_revision=revision)
        self.assertFalse(self.path.exists())

    def test_identical_save_keeps_last_different_backup_and_revision(self):
        data, key = registered()
        initial = save_project(self.path, data, expected_revision=None)
        before = self.path.read_bytes()
        data['poses'][key]['angles'][0] += 1
        revision = save_project(self.path, data, expected_revision=initial)
        for _ in range(2):
            self.assertEqual(save_project(self.path, data, expected_revision=revision), revision)
        self.assertEqual(Path(str(self.path)+'.bak').read_bytes(), before)

    def test_competing_editor_lock_refuses_save_without_touching_files(self):
        data, _ = registered()
        revision = save_project(self.path, data)
        before = self.path.read_bytes()
        lock = Path(str(self.path)+'.lock')
        lock.write_bytes(b'other writer')
        with self.assertRaisesRegex(ValueError, '저장 중'):
            save_project(self.path, data, expected_revision=revision)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(lock.read_bytes(), b'other writer')
        self.assertFalse(Path(str(self.path)+'.bak').exists())


if __name__ == '__main__':
    unittest.main()
