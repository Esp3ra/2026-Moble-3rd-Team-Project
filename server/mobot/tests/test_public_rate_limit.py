"""Public order throttling with the production default and a local test DB."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import create_app
from factory_v1.common import uid
from orders import connect


class PublicRateLimitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'rate-limit.sqlite3'
        with patch.dict(os.environ, {
            'MOBOT_DB': str(self.path),
            'MOBOT_V1_MODE': 'SIMULATION',
            'MOBOT_V1_BACKGROUND': '0',
        }):
            self.app = create_app()
        self.addCleanup(self.app.extensions['factory_v1'].close)
        self.client = self.app.test_client()
        with closing(connect(self.path)) as db, db:
            db.execute('UPDATE V1_STOCK SET available_units=200')

    def order_body(self):
        return dict(
            request_id=uid(), company='시험', phone='010-0000-0000',
            address='경기도 광주시', payment_method='card',
            spec=dict(target_head_id='H1', target_arm_l_id='L1', target_arm_r_id='R1'),
        )

    def stock(self):
        with closing(connect(self.path)) as db:
            return dict(db.execute('SELECT stock_key,available_units FROM V1_STOCK'))

    def test_default_allows_30_orders_rejects_31st_and_recovers_next_minute(self):
        self.assertEqual(self.app.config['V1_PUBLIC_RATE_LIMIT'], 30)
        clock = [1_800_000_000.0]
        # Replace only the API's clock reference, not the shared time module.
        with patch('factory_v1.api.time', SimpleNamespace(time=lambda: clock[0])):
            for index in range(30):
                with self.subTest(order=index + 1):
                    response = self.client.post('/api/v1/orders', json=self.order_body())
                    self.assertEqual(response.status_code, 201, response.json)

            stock_before_rejection = self.stock()
            retry_body = self.order_body()
            rejected = self.client.post('/api/v1/orders', json=retry_body)
            self.assertEqual(rejected.status_code, 429, rejected.json)
            self.assertEqual(rejected.json['code'], 'RATE_LIMITED')
            self.assertEqual(self.stock(), stock_before_rejection)
            with closing(connect(self.path)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM V1_ORDERS').fetchone()[0], 30)

            clock[0] += 60
            recovered = self.client.post('/api/v1/orders', json=retry_body)
            self.assertEqual(recovered.status_code, 201, recovered.json)
            with closing(connect(self.path)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM V1_ORDERS').fetchone()[0], 31)

        self.assertEqual(self.app.config['V1_PUBLIC_RATE_LIMIT'], 30)


if __name__ == '__main__':
    unittest.main()
