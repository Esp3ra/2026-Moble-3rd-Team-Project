"""Production wiring checks; temporary DB only, with no device or camera I/O."""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import create_app
from factory_v1.devices import HttpDevice
from factory_v1.vision import PcVision
from orders import connect


class HardwareAgvGatesTests(unittest.TestCase):
    def test_hardware_keeps_real_arm_and_vision_and_holds_unready_process(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'production.sqlite3'
            settings = {'mode':'HARDWARE', 'devices':{
                device:{'base_url':'http://127.0.0.1:9','controller_token':'fake-'+device}
                for device in ('LINE','ARM','AGV')}}
            path.with_name('factory-v1.json').write_text(json.dumps(settings), encoding='utf-8')
            with patch.dict(os.environ, {'MOBOT_DB':str(path),'MOBOT_V1_MODE':'HARDWARE',
                                         'MOBOT_V1_BACKGROUND':'0'}):
                app = create_app()
            engine = app.extensions['factory_v1']
            try:
                self.assertIs(type(engine.vision), PcVision)
                self.assertEqual(set(engine.clients), {'LINE','ARM','AGV'})
                self.assertTrue(all(isinstance(client, HttpDevice) for client in engine.clients.values()))
                self.assertFalse(engine.vision.assembly_ready())
                self.assertFalse(engine.vision.inspection_ready())
                with app.app_context(), closing(connect(path)) as db, db:
                    self.assertFalse(engine.ready(db))
                    db.execute("UPDATE V1_PLANT SET auto_enabled=1,state='READY'")
                    engine.start_next(db)
                    self.assertEqual(db.execute('SELECT count(*) FROM V1_COMMANDS').fetchone()[0], 0)
                    self.assertEqual(db.execute('SELECT count(*) FROM V1_INSPECTIONS').fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT value FROM V1_META WHERE key='database_scope'").fetchone()[0], 'PRODUCTION')
            finally:
                engine.close()


if __name__ == '__main__':
    unittest.main()
