"""The physical LINE lease survives slow peers and remains fenced by controller ownership."""
from contextlib import closing
import io
import json
import threading
import unittest
from unittest.mock import patch

from factory_v1.devices import HttpDevice
from factory_v1.common import Fault
from orders import connect
import test_factory_v1 as factory_fixtures


class LineControllerStatusTests(unittest.TestCase):
    def setUp(self):
        self.fixture = factory_fixtures.FactoryTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.engine = self.fixture.engine
        self.release_tick = threading.Event()
        self.addCleanup(self.release_tick.set)
        self.engine.tick = lambda: self.release_tick.wait(2)
        self.snapshot = self.engine.clients['LINE'].status()
        self.line = HttpDevice('LINE', {'base_url': 'http://127.0.0.1:18101', 'controller_token': 'test-only'})
        self.line.renew_lease = self.engine.acquire
        self.engine.clients['LINE'] = self.line

    def test_slow_main_tick_does_not_interrupt_status_and_shutdown_stops_reader(self):
        self.engine.app.config['V1_MODE'] = 'HARDWARE'
        ready = threading.Event()
        requests = []

        def reply(request, **kwargs):
            requests.append((request.get_method(), request.full_url))
            if len(requests) >= 3:
                ready.set()
            return io.BytesIO(json.dumps(self.snapshot).encode())

        with patch('urllib.request.urlopen', side_effect=reply):
            self.engine.start()
            self.assertTrue(ready.wait(2))
            self.assertFalse(self.release_tick.is_set())
            self.assertEqual(set(requests), {('GET', 'http://127.0.0.1:18101/device/v1/status')})
            self.release_tick.set()
            self.engine.close()
            self.assertFalse(self.engine.line_watchdog_worker.is_alive())

    def test_controller_takeover_blocks_further_requests(self):
        self.engine.app.config['V1_MODE'] = 'HARDWARE'
        checked = threading.Event()

        def owner_check():
            try:
                self.engine.acquire()
            except Fault:
                checked.set()
                raise

        self.line.renew_lease = owner_check
        with patch('urllib.request.urlopen') as send:
            self.engine.start()
            with closing(connect(self.fixture.path)) as db, db:
                db.execute("UPDATE V1_CONTROLLER_LEASE SET instance_id='another-controller'")
            self.assertTrue(checked.wait(2))
            send.assert_not_called()
            self.release_tick.set()
            self.engine.close()


if __name__ == '__main__':
    unittest.main()
