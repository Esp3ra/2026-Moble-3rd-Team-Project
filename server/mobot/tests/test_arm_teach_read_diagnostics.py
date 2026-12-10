"""Invalid SDK reply diagnostics with an injected reader, never a live robot."""
from collections import deque
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from devices.mycobot_pi.teach_worker import TeachController


ANGLES = [20., -80., 40., 50., -10., 15.]
CONTEXT = {'index': 18, 'total': 46, 'label': '머리_장착접근', 'kind': 'move'}


class ReadSdk:
    def __init__(self, responses):
        self.responses = deque(responses)
        self.calls = []
        self.now = 0.

    def get_angles(self):
        self.calls.append('get_angles')
        self.now += .01
        result = self.responses.popleft()
        if isinstance(result, BaseException):
            raise result
        return result


class UnexpectedResponse:
    def __repr__(self):
        raise AssertionError('Unexpected response contents must not be represented')

    __str__ = __repr__

    def __len__(self):
        raise AssertionError('Unexpected objects must not run diagnostic hooks')


class TeachReadDiagnosticsTests(unittest.TestCase):
    def read(self, responses, succeeds):
        sdk = ReadSdk(responses)
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / 'teach.jsonl'
            controller = TeachController(sdk, journal=journal, clock=lambda: sdk.now)
            controller.step_context = dict(CONTEXT)
            if succeeds:
                self.assertEqual(controller.read('get_angles', controller.six), ANGLES)
            else:
                with self.assertRaisesRegex(RuntimeError, '상태 응답 확인 실패: get_angles'):
                    controller.read('get_angles', controller.six)
            text = journal.read_text(encoding='utf-8') if journal.exists() else ''
            def reject_nonfinite(value):
                raise AssertionError('Diagnostic JSON contains non-finite number: '+value)
            events = [json.loads(line, parse_constant=reject_nonfinite) for line in text.splitlines()]
            self.assertFalse(controller.blocked)
            self.assertFalse(controller.needs_hold)
            return sdk.calls, events, text

    def test_valid_first_reply_has_no_miss_log_or_extra_query(self):
        calls, events, _ = self.read([ANGLES], succeeds=True)
        self.assertEqual(calls, ['get_angles'])
        self.assertEqual(events, [])

    def test_invalid_reply_logs_once_before_successful_read_retry(self):
        for invalid in (None, [], [0.]*5, [0.]*7,
                        [0., 0., float('nan'), 0., 0., 0.],
                        [0., 0., float('inf'), 0., 0., 0.],
                        [0., 0., -float('inf'), 0., 0., 0.]):
            with self.subTest(response_type=type(invalid).__name__):
                calls, events, _ = self.read([invalid, ANGLES], succeeds=True)
                self.assertEqual(calls, ['get_angles', 'get_angles'])
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(event['event'], 'read_miss')
                self.assertEqual(event['method'], 'get_angles')
                self.assertEqual(event['reason'], 'invalid_result')
                self.assertEqual(event['attempt'], 1)
                self.assertEqual(event['elapsed_ms'], 10.)
                self.assertEqual(event['step_context'], CONTEXT)
                self.assertEqual(event['response_type'], type(invalid).__name__)
                self.assertEqual(event['response_length'], len(invalid) if isinstance(invalid, list) else None)

    def test_two_invalid_replies_log_both_attempts_and_still_fail(self):
        cases = ((None, []), ([0.]*5, [0.]*7),
                 ([float('nan')]*6, [float('inf')]*6))
        for replies in cases:
            with self.subTest(response_type=type(replies[0]).__name__):
                calls, events, _ = self.read(replies, succeeds=False)
                self.assertEqual(calls, ['get_angles', 'get_angles'])
                self.assertEqual([event['attempt'] for event in events], [1, 2])
                self.assertTrue(all(event['reason'] == 'invalid_result' for event in events))
                if replies[0] is None:
                    self.assertEqual([event['response_preview'] for event in events], [None, []])
                elif len(replies[0]) == 6:
                    self.assertEqual([event['response_preview'] for event in events],
                                     [['NaN']*6, ['Infinity']*6])

    def test_exception_diagnostics_preserve_two_attempt_failure(self):
        calls, events, _ = self.read([OSError('temporary'), TimeoutError('timed out')], succeeds=False)
        self.assertEqual(calls, ['get_angles', 'get_angles'])
        self.assertEqual([event['attempt'] for event in events], [1, 2])
        self.assertEqual([event['message'] for event in events], ['temporary', 'timed out'])
        self.assertTrue(all(event['reason'] == 'exception' and event['elapsed_ms'] == 10.
                            and event['step_context'] == CONTEXT for event in events))

    def test_preview_is_bounded_and_omits_text_and_arbitrary_objects(self):
        secret = 'test-auth-value-must-not-be-logged'
        for invalid in (secret, secret.encode(), {'token': secret}, UnexpectedResponse(),
                        [secret, UnexpectedResponse(), {'token': secret}, 10**1000]):
            with self.subTest(response_type=type(invalid).__name__):
                _, events, text = self.read([invalid, ANGLES], succeeds=True)
                self.assertNotIn(secret, text)
                self.assertLess(len(json.dumps(events[0]['response_preview'])), 200)
        _, events, _ = self.read([list(range(1000)), ANGLES], succeeds=True)
        self.assertEqual(events[0]['response_length'], 1000)
        self.assertEqual(events[0]['response_preview'], list(range(8)))


if __name__ == '__main__':
    unittest.main()
