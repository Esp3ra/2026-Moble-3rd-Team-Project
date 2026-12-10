import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.package_arm import build
from tests.test_arm_assembly import fixture


class PackageTests(unittest.TestCase):
    def test_isolated_package_startup_check_and_invalid_profile_never_connect(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = build(root/'arm.zip')
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
                self.assertIn('factory_v1/pose_math.py', names)
                self.assertIn('factory_v1/assembly_parts.py', names)
                self.assertIn('docs/ARM_TEACH_INTEGRATION.md', names)
                self.assertIn('devices/mycobot_pi/simple_move.py', names)
                for module in ('teach_model.py', 'teach_worker.py', 'teach_app.py', 'taught_profile.py', 'taught_driver.py', 'taught_catalog.py', 'taught_rework_catalog.py', 'query_transport.py'):
                    self.assertIn('devices/mycobot_pi/'+module, names)
                self.assertFalse(any(n.endswith(('.sqlite3', '.pem', 'config.json', '.pyc')) for n in names))
                archive.extractall(root/'bundle')
            environment = dict(os.environ)
            environment.pop('PYTHONPATH', None)
            simple = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B',
                                     str(root/'bundle/devices/mycobot_pi/simple_move.py'), '--help'],
                cwd=root/'bundle', env=environment, capture_output=True, text=True, encoding='utf-8', timeout=15)
            self.assertEqual(simple.returncode, 0, simple.stderr)
            self.assertIn('BASE/FLANGE', simple.stdout)
            for module in ('teach_worker.py', 'teach_app.py'):
                help_result = subprocess.run([sys.executable, '-X', 'utf8', '-B',
                    str(root/'bundle/devices/mycobot_pi'/module), '--help'],
                    cwd=root/'bundle', env=environment, capture_output=True,
                    text=True, encoding='utf-8', timeout=15)
                self.assertEqual(help_result.returncode, 0, help_result.stderr)
                self.assertIn('--help', help_result.stdout)
            for module in ('taught_profile', 'taught_catalog', 'taught_rework_catalog'):
                help_result = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B', '-c',
                    "import sys,runpy; sys.path.insert(0,sys.argv[1]); "
                    "module=sys.argv[2]; sys.argv=[module,'--help']; runpy.run_module(module,run_name='__main__')",
                    str(root/'bundle'), 'devices.mycobot_pi.'+module],
                    cwd=root, env=environment, capture_output=True, text=True, encoding='utf-8', timeout=15)
                self.assertEqual(help_result.returncode, 0, help_result.stderr)
            config = root/'private'/'arm.json'
            def run(*args):
                return subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'devices.mycobot_pi', '--config', str(config), *args],
                    cwd=root/'bundle', env=environment, capture_output=True, text=True, encoding='utf-8', timeout=15)
            initialized = run('--init-config')
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            data = json.loads(config.read_text())
            self.assertNotEqual(data['controller_token'], data['device_token'])
            self.assertGreaterEqual(len(data['evidence']['token']), 32)
            profile = config.parent/'arm-profile.json'
            profile.write_text(json.dumps(fixture()))
            checked = run('--check')
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn('hardware was not operated', checked.stdout)
            partial = fixture(); partial['enabled_parts'] = ['H1', 'L1', 'R1']
            partial['parts'] = {code: row for code, row in partial['parts'].items() if code in partial['enabled_parts']}
            profile.write_text(json.dumps(partial))
            checked = run('--check')
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(json.loads(checked.stdout.splitlines()[0])['deferred_parts'], ['H2', 'L2', 'L3', 'R2', 'R3'])
            data = fixture(); data['approved'] = False
            profile.write_text(json.dumps(data))
            invalid = run('--check')
            self.assertNotEqual(invalid.returncode, 0)
            self.assertFalse((config.parent/'arm-journal.sqlite3').exists())

    def test_server_plugin_imports_from_server_without_repo_root_on_path(self):
        server = Path(__file__).resolve().parents[1]
        code = "import sys; sys.path.insert(0,sys.argv[1]); import assembly_vision.calibration, assembly_vision.evidence; print('OK')"
        result = subprocess.run([sys.executable, '-I', '-X', 'utf8', '-B', '-c', code, str(server)], capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__': unittest.main()
