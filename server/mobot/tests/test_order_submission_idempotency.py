"""Replay production JavaScript payloads into an isolated SIMULATION API/SQLite."""
import json
from contextlib import closing
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
from orders import connect


class OrderSubmissionIdempotencyTests(unittest.TestCase):
    def test_preview_and_real_submission_retries_do_not_double_reserve_stock(self):
        fixture = Path(__file__).with_name('order_page_fixture.cjs')
        captured = subprocess.run(
            ['node', str(fixture)], check=True, capture_output=True,
            text=True, encoding='utf-8', timeout=30,
        )
        cases = json.loads(captured.stdout)
        for name, statuses, count in (
            ('previewOnly', [201, 200], 1),
            ('sendB', [201, 201, 200], 2),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as folder:
                database = Path(folder) / 'orders.sqlite3'
                with patch.dict(os.environ, {
                    'MOBOT_DB': str(database), 'MOBOT_V1_MODE': 'SIMULATION',
                    'MOBOT_V1_BACKGROUND': '0',
                }):
                    app = create_app()
                try:
                    client = app.test_client()
                    with closing(connect(database)) as db:
                        before = dict(db.execute('SELECT stock_key,available_units FROM V1_STOCK'))
                    responses = [client.post('/api/v1/orders', json=body) for body in cases[name]]
                    self.assertEqual([r.status_code for r in responses], statuses,
                                     [r.get_json() for r in responses])
                    self.assertEqual(responses[-1].get_json()['order_id'],
                                     responses[-2].get_json()['order_id'])
                    with closing(connect(database)) as db:
                        self.assertEqual(db.execute('SELECT count(*) FROM V1_ORDERS').fetchone()[0], count)
                        after = dict(db.execute('SELECT stock_key,available_units FROM V1_STOCK'))
                    self.assertEqual(before['ARM_1'] - after['ARM_1'], count * 2)
                    self.assertEqual(before['BODY'] - after['BODY'], count)
                    if name == 'sendB':
                        self.assertNotEqual(cases[name][0]['request_id'], cases[name][1]['request_id'])
                        self.assertEqual(cases[name][1], cases[name][2])
                    else:
                        self.assertEqual(cases[name][0], cases[name][1])
                finally:
                    app.extensions['factory_v1'].close()
