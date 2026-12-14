"""Injected SDK/frame regressions; no installed SDK, UART or robot required."""
from collections import deque
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.query_transport import QUERY_CODES, install_query_transport
from devices.mycobot_pi.simple_move import SimpleMover


PROTOCOL = SimpleNamespace(**dict(zip(QUERY_CODES, (134, 138, 23, 7, 43, 105, 81, 80, 32, 35, 101))))


def frame(opcode, payload):
    return bytes([254, 254, len(payload)+2, opcode]+list(payload)+[250])


class WireSdk:
    """The installed _res write/retry structure with scripted raw replies."""
    def __init__(self, replies=()):
        self.replies = deque(replies)
        self.writes, self.reads = [], []
        self.now = 0.

    def _flatten(self, value):
        return list(value)

    def _write(self, command):
        self.writes.append(list(command))

    def _read(self, genre, *args, **kwargs):
        self.reads.append((genre, args, dict(kwargs)))
        delay, reply = self.replies.popleft() if self.replies else (kwargs.get('timeout', .5), b'')
        self.now += delay
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def _res(self, real_command, has_reply, genre):
        for _ in range(3):
            self._write(self._flatten(real_command))
            data = self._read(genre)
            if data is not None and data != b'':
                return data
        return -1

    def query(self, opcode=134, joint=None):
        return self._res(frame(opcode, [] if joint is None else [joint]), True, opcode)

    def send_angles(self):
        return self._res(frame(34, [1]), True, 34)


class QueryTransportTests(unittest.TestCase):
    def install(self, replies=(), callback=None):
        sdk = WireSdk(replies)
        transport = install_query_transport(sdk, PROTOCOL, clock=lambda: sdk.now,
                                            on_mismatch=callback if callback is not None else lambda event: None)
        return sdk, transport

    def test_install_is_inert_idempotent_and_does_not_patch_the_sdk_class(self):
        sdk, transport = self.install()
        self.assertEqual(sdk.writes, [])
        self.assertEqual(sdk.reads, [])
        self.assertIs(install_query_transport(sdk, PROTOCOL), transport)
        other = WireSdk()
        self.assertNotIn('_res', other.__dict__)
        self.assertNotIn('_read', other.__dict__)
        self.assertFalse(hasattr(other, '_mobot_query_transport'))

    def test_delayed_servo_frames_are_skipped_before_frame_query_without_writes(self):
        wanted = frame(134, [0])
        sdk, transport = self.install([(.01, frame(80, [5, 1])), (.01, frame(80, [6, 1])), (.01, wanted)])
        self.assertEqual(sdk.query(), wanted)
        self.assertEqual(len(sdk.writes), 1)
        self.assertEqual(len(sdk.reads), 3)
        self.assertEqual([row['received_opcode'] for row in transport.last_mismatches], [80, 80])
        self.assertEqual([row['received_joint'] for row in transport.last_mismatches], [5, 6])
        self.assertEqual([round(row[2]['timeout'], 2) for row in sdk.reads], [.5, .49, .48])

    def test_servo_response_must_belong_to_requested_joint_and_preserves_disabled_flag(self):
        wanted = frame(80, [6, 0])
        sdk, transport = self.install([(.01, frame(80, [5, 1])), (.01, wanted)])
        self.assertEqual(sdk.query(80, 6), wanted)
        self.assertEqual(len(sdk.writes), 1)
        self.assertEqual(transport.last_mismatches[0]['requested_joint'], 6)
        self.assertEqual(transport.last_mismatches[0]['received_joint'], 5)

    def test_bad_envelopes_and_short_servo_payload_do_not_pass(self):
        valid = frame(80, [6, 1])
        invalid = (b'not a frame', b'\xfe\xfe\xff\x50\x06\x01\xfa',
                   valid[:-1]+b'\x00', frame(80, [6]), frame(80, [6, 1, 1]))
        sdk, transport = self.install([(.01, item) for item in invalid]+[(.01, valid)])
        self.assertEqual(sdk.query(80, 6), valid)
        self.assertEqual(len(sdk.writes), 1)
        self.assertEqual(len(transport.last_mismatches), len(invalid))

    def test_empty_results_keep_exactly_three_original_sdk_attempts(self):
        sdk, transport = self.install([(.5, None), (.5, b''), (.5, b'')])
        self.assertEqual(sdk.query(), -1)
        self.assertEqual(len(sdk.writes), 3)
        self.assertEqual(len(sdk.reads), 3)
        self.assertEqual(transport.last_mismatches, [])

    def test_recorded_j5_retries_do_not_satisfy_j6_or_next_frame_query(self):
        sdk, transport = self.install([(.5, b''), (.5, b''), (.29, frame(80, [5, 1])),
                                      (.008, frame(80, [5, 1])), (.008, frame(80, [5, 1])),
                                      (.008, frame(80, [6, 1])), (.001, frame(134, [0]))])
        self.assertEqual(sdk.query(80, 5), frame(80, [5, 1]))
        self.assertEqual(len(sdk.writes), 3)
        self.assertEqual(sdk.query(80, 6), frame(80, [6, 1]))
        self.assertEqual([row['received_joint'] for row in transport.last_mismatches], [5, 5])
        self.assertEqual(sdk.query(), frame(134, [0]))
        self.assertEqual(len(sdk.writes), 5)

    def test_application_and_sdk_read_retry_counts_remain_unchanged(self):
        sdk, transport = self.install()
        sdk.get_angles = lambda: sdk.query(32)
        with self.assertRaisesRegex(RuntimeError, 'get_angles'):
            SimpleMover(sdk).read('get_angles', lambda value: type(value) is bytes)
        self.assertEqual(len(sdk.writes), 6)
        self.assertIsNone(transport.context)

    def test_only_mismatched_frames_exhaust_each_original_read_budget(self):
        sdk, transport = self.install([(.1, frame(80, [5, 1]))]*30)
        self.assertEqual(sdk.query(), -1)
        self.assertEqual(len(sdk.writes), 3)
        self.assertLessEqual(sdk.now, 1.8)
        self.assertEqual(len(transport.last_mismatches), 8)
        self.assertIsNone(transport.context)

    def test_complete_sdk_call_still_times_out_and_restores_context(self):
        sdk, transport = self.install([(2.01, frame(134, [0]))])
        with self.assertRaises(TimeoutError):
            sdk.query()
        self.assertEqual(len(sdk.writes), 1)
        self.assertIsNone(transport.context)

    def test_exceptions_propagate_without_hidden_retry_or_context_leak(self):
        sdk, transport = self.install([(.01, OSError('read failed'))])
        with self.assertRaisesRegex(OSError, 'read failed'):
            sdk.query()
        self.assertEqual(len(sdk.writes), 1)
        self.assertIsNone(transport.context)

    def test_mutations_and_unlisted_queries_are_not_filtered(self):
        foreign = frame(80, [5, 1])
        for opcode in (34, 254):
            with self.subTest(opcode=opcode):
                sdk, transport = self.install([(.01, foreign)])
                self.assertEqual(sdk.query(opcode), foreign)
                self.assertEqual(sdk.reads, [(opcode, (), {})])
                self.assertEqual(transport.last_mismatches, [])
                self.assertEqual(len(sdk.writes), 1)

    def test_existing_mutation_write_guard_still_blocks_sdk_resend(self):
        sdk, _ = self.install([(.01, b''), (.01, frame(34, [1]))])
        with self.assertRaisesRegex(RuntimeError, '중복 명령 전송'):
            SimpleMover(sdk).call('send_angles')
        self.assertEqual(len(sdk.writes), 1)
        self.assertEqual(len(sdk.reads), 1)

    def test_mismatch_metadata_is_bounded_numeric_only(self):
        events = []
        secret = b'do not record arbitrary device text'
        sdk, transport = self.install([(.01, secret)]*12+[(.01, frame(134, [0]))], events.append)
        self.assertEqual(sdk.query(), frame(134, [0]))
        self.assertEqual(len(events), 8)
        self.assertEqual(events, transport.last_mismatches)
        self.assertTrue(all(event['received_opcode'] is None and event['declared_length'] is None
                            for event in events))
        self.assertTrue(all(value is None or type(value) in (int, float)
                            for event in events for value in event.values()))

    def test_default_logger_persists_at_most_eight_numeric_mismatch_events(self):
        sdk = WireSdk([(.01, frame(80, [5, 1]))]*12+[(.01, frame(134, [0]))])
        transport = install_query_transport(sdk, PROTOCOL, clock=lambda: sdk.now)
        with self.assertLogs('mobot.arm.query_transport', level='WARNING') as captured:
            self.assertEqual(sdk.query(), frame(134, [0]))
        self.assertEqual(len(captured.records), 8)
        events = [json.loads(record.getMessage().split(' ', 1)[1]) for record in captured.records]
        self.assertEqual(events, transport.last_mismatches)
        self.assertTrue(all(value is None or type(value) in (int, float)
                            for event in events for value in event.values()))

    def test_diagnostic_timeout_is_not_swallowed_and_cannot_resend_or_accept(self):
        def expired(event):
            raise TimeoutError('deadline during diagnostic output')
        sdk, transport = self.install([(.01, frame(80, [5, 1])), (.01, frame(134, [0]))], expired)
        with self.assertRaisesRegex(TimeoutError, 'deadline during diagnostic'):
            sdk.query()
        self.assertEqual(len(sdk.writes), 1)
        self.assertEqual(len(sdk.reads), 1)
        self.assertIsNone(transport.context)

    def test_unrecognized_servo_request_fails_before_serial_write(self):
        sdk, _ = self.install()
        for joint in (0, 7, None):
            with self.subTest(joint=joint), self.assertRaises(ValueError):
                sdk.query(80, joint)
        self.assertEqual(sdk.writes, [])
        self.assertEqual(sdk.reads, [])


if __name__ == '__main__':
    unittest.main()
