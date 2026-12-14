import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from factory_v1.common import Fault, now, uid
from factory_v1.pose_math import coordinates, transform
from assembly_vision.calibration import Locator
from assembly_vision.evidence import PublishedFrames, TemplateEvidence, create_app
from tests.test_arm_assembly import fixture, IDS, SPEC, SLOTS


class VisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rng = np.random.default_rng(2001)
        self.frame = self.rng.integers(0, 255, (120, 160, 3), dtype=np.uint8)
        self.p = dict(approved=True, valid_until=fixture()['valid_until'], calibration_id='UNIT_TEST_ONLY',
                      image_size=[160, 120], minimum_score=.9, minimum_margin=.1, anchors=[], HELD={}, PLACED={})
        self.p['anchors'] = [self.template('anchor', [0, 0, 20, 20], self.frame[:20, :20])]
        self.p['EMPTY'] = self.template('empty', [120, 0, 20, 20], self.frame[:20, 120:140])
        for i, code in enumerate(IDS):
            random = self.rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
            for phase in ('HELD', 'PLACED'): self.p[phase][code] = self.template(phase+code, [30, 30, 20, 20], random)
        self.verifier = TemplateEvidence(self.p, self.root)

    def template(self, name, roi, image):
        cv2.imwrite(str(self.root/(name+'.png')), image)
        return dict(roi=roi, template=name+'.png')

    def part_frame(self, code):
        frame = self.frame.copy()
        frame[30:50, 30:50] = cv2.imread(str(self.root/self.p['HELD'][code]['template']))
        return frame

    def test_correct_variant_verified_wrong_variant_blank_and_shifted_camera_rejected(self):
        for code in IDS:
            frame = self.part_frame(code)
            self.assertTrue(self.verifier.verify(frame, 'HELD', code))
            self.assertTrue(self.verifier.verify(frame, 'PLACED', code))
            alternatives = next(values for values in SPEC.values() if code in values)
            wrong = next(value for value in alternatives if value != code)
            with self.assertRaises(Fault): self.verifier.verify(frame, 'HELD', wrong)
        with self.assertRaises(Fault): self.verifier.verify(np.zeros_like(self.frame), 'GUARD')
        with self.assertRaises(Fault): self.verifier.verify(np.roll(self.frame, 4, axis=1), 'GUARD')
        with self.assertRaises(Fault): self.verifier.verify(self.frame[:50], 'GUARD')

    def test_ambiguous_similar_types_fail_closed(self):
        self.verifier.templates['HELDH2.png'] = self.verifier.templates['HELDH1.png'].copy()
        with self.assertRaises(Fault): self.verifier.verify(self.part_frame('H1'), 'HELD', 'H1')

    def test_prepared_templates_accept_known_parts_but_reject_wrong_and_disabled(self):
        wrong_frame = self.part_frame('H2')
        self.p['enabled_parts'] = ['H1', 'L1', 'R1']
        for phase in ('HELD', 'PLACED'):
            self.p[phase] = {code: row for code, row in self.p[phase].items() if code in self.p['enabled_parts']}
        verifier = TemplateEvidence(self.p, self.root)
        for code in self.p['enabled_parts']:
            self.assertTrue(verifier.verify(self.part_frame(code), 'HELD', code))
        with self.assertRaises(Fault): verifier.verify(wrong_frame, 'HELD', 'H1')
        with self.assertRaises(Fault): verifier.verify(wrong_frame, 'HELD', 'H2')
        del self.p['PLACED']['R1']
        with self.assertRaises(Fault): TemplateEvidence(self.p, self.root)

    def test_optional_inactive_template_still_blocks_ambiguous_evidence(self):
        self.p['enabled_parts'] = ['H1', 'L1', 'R1']
        self.p['HELD']['H2'] = copy.deepcopy(self.p['HELD']['H1'])
        verifier = TemplateEvidence(self.p, self.root)
        with self.assertRaises(Fault): verifier.verify(self.part_frame('H1'), 'HELD', 'H1')

    def test_guard_rejects_unprepared_order_before_acquiring_frames(self):
        self.p['enabled_parts'] = ['H1', 'L1', 'R1']
        verifier = TemplateEvidence(self.p, self.root)
        class Source:
            def sample(self): raise AssertionError('Must reject before reading frames')
        client = create_app(Source(), verifier, 'v'*40).test_client()
        data = dict(request_id=uid(), calibration_id=self.p['calibration_id'], phase='GUARD',
                    spec=dict(target_head_id='H2', target_arm_l_id='L1', target_arm_r_id='R1'))
        response = client.post('/observe', json=data, headers={'Authorization': 'Bearer '+'v'*40})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json['code'], 'STALE_CALIBRATION')

    def test_locator_rejects_unprepared_order_before_detection_and_missing_active_offset(self):
        locator, truth = self.locator()
        locator.arm['enabled_parts'] = ['H1', 'L1', 'R1']
        unsupported = dict(target_head_id='H2', target_arm_l_id='L1', target_arm_r_id='R1')
        with patch.object(locator, 'marker', side_effect=AssertionError('Must not locate')):
            with self.assertRaises(Fault): locator.locate(unsupported, self.frame, now())
        ready = dict(unsupported, target_head_id='H1')
        with patch.object(locator, 'marker', return_value=truth):
            self.assertEqual(locator.locate(ready, self.frame, now())['spec'], ready)
        del locator.c['marker_to_grip']['R1']
        with self.assertRaises(Fault): Locator(locator.c, locator.arm, self.root)

    def test_driver_includes_order_in_pre_motion_camera_guard(self):
        import io
        from devices.mycobot_pi.driver import VisionEvidence
        from tests.test_arm_assembly import command
        p = fixture(); cmd = command(p)
        requests = []
        def respond(request, timeout):
            data = json.loads(request.data); requests.append(data)
            return io.BytesIO(json.dumps(dict(request_id=data['request_id'], calibration_id=p['calibration_id'],
                                               verified=True, frame_id=uid(), captured_at=now())).encode())
        evidence = VisionEvidence(dict(url='http://127.0.0.1:8110', token='v'*40), p['calibration_id'])
        with patch('urllib.request.urlopen', side_effect=respond): evidence.check('GUARD', command=cmd)
        self.assertEqual(requests[0]['spec'], cmd['params']['initial_poses']['spec'])

    def test_identical_arm_held_template_can_be_shared_but_placement_stays_side_specific(self):
        self.p['HELD']['R1'] = copy.deepcopy(self.p['HELD']['L1'])
        verifier = TemplateEvidence(self.p, self.root)
        frame = self.part_frame('L1')
        self.assertTrue(verifier.verify(frame, 'HELD', 'L1'))
        self.assertTrue(verifier.verify(frame, 'HELD', 'R1'))
        for wrong in ('L2', 'R2'):
            with self.assertRaises(Fault): verifier.verify(frame, 'HELD', wrong)
        self.assertTrue(verifier.verify(frame, 'PLACED', 'L1'))
        with self.assertRaises(Fault): verifier.verify(frame, 'PLACED', 'R1')

    def test_shared_arm_supply_yields_same_pick_but_separate_place_coordinates(self):
        locator, truth = self.locator()
        spec = dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1')
        with patch.object(locator, 'marker', return_value=truth): result = locator.locate(spec, self.frame, now())
        self.assertEqual(result['points']['left_pick'], result['points']['right_pick'])
        self.assertNotEqual(result['points']['left_place'], result['points']['right_place'])

    def test_private_service_requires_new_distinct_frames_not_repeated_old_evidence(self):
        owner = self
        class Source:
            def sample(self): return owner.part_frame('H1'), uid(), now()
        client = create_app(Source(), self.verifier, 'v'*40).test_client()
        data = dict(request_id=uid(), calibration_id=self.p['calibration_id'], phase='HELD', part_id='H1',
                    command_id=uid(), cycle_id=uid(), spec=dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1'))
        self.assertEqual(client.post('/observe', json=data).status_code, 401)
        headers = {'Authorization': 'Bearer '+'v'*40}
        result = client.post('/observe', json=data, headers=headers)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['verified'])
        class Frozen:
            def sample(self): return owner.part_frame('H1'), 'old', '2000-01-01T00:00:00Z'
        stale_client = create_app(Frozen(), self.verifier, 'v'*40).test_client()
        self.assertEqual(stale_client.post('/observe', json=data, headers=headers).status_code, 503)

    def test_published_source_rejects_wrong_camera_and_stale_frames(self):
        manifest = self.root/'status.json'
        data = dict(pid=1, frames=2, stage='streaming_unvalidated', time=time.time(), camera={'path': 'SIDE_ONLY'}, frame_file=str(self.root/'anchor.png'))
        manifest.write_text(json.dumps(data))
        source = PublishedFrames(manifest, 'SIDE_ONLY')
        self.assertEqual(source.sample()[1], '1:2')
        data['camera']['path'] = 'ORIGINAL_CAMERA'
        manifest.write_text(json.dumps(data))
        with self.assertRaises(Fault): source.sample()
        data.update(camera={'path': 'SIDE_ONLY'}, time=1)
        manifest.write_text(json.dumps(data))
        with self.assertRaises(Fault): source.sample()

    def locator(self):
        p = fixture()
        c = dict(approved=True, valid_until=p['valid_until'], calibration_id=p['calibration_id'], image_size=[160, 120],
                 base_from_camera=np.eye(4).tolist(), camera_matrix=[[500, 0, 80], [0, 500, 60], [0, 0, 1]], distortion=[0.]*5,
                 marker_size_mm=[20, 30], anchors=self.p['anchors'], anchor_min_score=.9,
                 body_marker_roi=[30, 20, 100, 100], black_threshold=40, marker_area_px=[100, 4000],
                 marker_reference_pose=[0., 0., 250., 15., 5., 0.], max_body_shift_mm=3, max_body_angle_deg=3,
                 max_reprojection_px=1, marker_to_grip={})
        base_from_marker = transform(c['marker_reference_pose'])
        for code in IDS:
            c['marker_to_grip'][code] = coordinates(np.linalg.inv(base_from_marker) @ transform(p['parts'][code]['place_reference']))
        return Locator(c, p, self.root), base_from_marker

    def test_pose_solver_and_order_mapping_with_projected_measured_marker(self):
        locator, truth = self.locator()
        rvec = cv2.Rodrigues(truth[:3, :3])[0]
        image_points, _ = cv2.projectPoints(locator.object_points, rvec, truth[:3, 3], locator.k, locator.dist)
        recovered = locator.pose_from_corners(image_points[:, 0])
        np.testing.assert_allclose(recovered, truth, atol=1e-5)
        spec = dict(target_head_id='H2', target_arm_l_id='L3', target_arm_r_id='R2')
        with patch.object(locator, 'marker', return_value=recovered): result = locator.locate(spec, self.frame, now())
        self.assertEqual(result['spec'], spec)
        for part, key in SLOTS.items():
            expected = locator.arm['parts'][spec[key]]['place_reference']
            actual = result['points'][part.lower()+'_place']
            np.testing.assert_allclose([actual[k] for k in ('x_mm','y_mm','z_mm','rx_deg','ry_deg','rz_deg')], expected, atol=1e-5)
        with self.assertRaises(Fault): locator.pose_from_corners(image_points[:, 0]+[30, 0])
        with self.assertRaises(Fault): locator.marker(np.zeros_like(self.frame))

    def test_black_rectangle_detection_and_duplicate_marker_rejection(self):
        locator, truth = self.locator()
        points, _ = cv2.projectPoints(locator.object_points, cv2.Rodrigues(truth[:3, :3])[0], truth[:3, 3], locator.k, locator.dist)
        image = np.full_like(self.frame, 255)
        image[:20, :20] = self.frame[:20, :20]
        cv2.fillConvexPoly(image, np.round(points[:, 0]).astype(np.int32), (0, 0, 0))
        # Isolate corner detection from subpixel PnP uncertainty: the independent
        # pose solver test above covers metric reconstruction and rejection.
        with patch.object(locator, 'pose_from_corners', return_value=truth) as solve:
            np.testing.assert_allclose(locator.marker(image), truth)
            np.testing.assert_allclose(solve.call_args.args[0], points[:, 0], atol=1)
        cv2.rectangle(image, (34, 95), (49, 110), (0, 0, 0), -1)
        with self.assertRaises(Fault): locator.marker(image)


if __name__ == '__main__': unittest.main()
