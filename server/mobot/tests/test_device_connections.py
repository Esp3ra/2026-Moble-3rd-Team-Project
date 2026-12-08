"""Local adapter ownership without hardware or production state."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import device_connections
from device_connections import start_local_agv, start_transports
from process_owner import write_owner_record


class LocalAgvLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_path = Path(self.temp.name) / 'factory-v1.json'
        self.profile = self.settings_path.with_name('agv-adapter.json')
        self.profile.write_text('{}')
        self.settings = {'AGV': {'base_url': 'http://127.0.0.1:8765'}}

    def test_existing_listener_is_not_started_or_stopped(self):
        with patch('device_connections.socket.create_connection'), patch('device_connections.subprocess.Popen') as launch:
            with start_local_agv(self.settings, self.settings_path):
                pass
        launch.assert_not_called()

    def test_local_adapter_has_no_position_argument_and_is_cleaned_up_after_server_error(self):
        with patch('device_connections.socket.create_connection', side_effect=OSError), \
                patch('device_connections.subprocess.Popen') as launch:
            process = launch.return_value
            process.poll.return_value = None
            with self.assertRaises(RuntimeError):
                with start_local_agv(self.settings, self.settings_path):
                    args = launch.call_args.args[0]
                    self.assertEqual(args[-2:], ['--settings', str(self.settings_path)])
                    self.assertEqual(args[args.index('--owner-pid') + 1], str(os.getpid()))
                    self.assertNotIn('--confirmed-position', args)
                    raise RuntimeError('business server stopped')
            self.assertTrue(process.send_signal.called or process.terminate.called)
            process.wait.assert_called_once_with(timeout=5)

    def test_failed_adapter_is_not_replayed(self):
        with patch('device_connections.socket.create_connection', side_effect=OSError), \
                patch('device_connections.subprocess.Popen') as launch:
            launch.return_value.poll.return_value = 1
            with start_local_agv(self.settings, self.settings_path):
                pass
            launch.assert_called_once()
            launch.return_value.send_signal.assert_not_called()
            launch.return_value.terminate.assert_not_called()

    def test_disabled_remote_and_missing_profile_do_not_start_adapter(self):
        cases = [{}, {'AGV': {'base_url': 'https://agv.internal:8443'}},
                 {'AGV': {'base_url': 'http://127.0.0.1:8765', 'auto_start': False}}]
        with patch('device_connections.subprocess.Popen') as launch:
            for settings in cases:
                with start_local_agv(settings, self.settings_path):
                    pass
            self.profile.unlink()
            with start_local_agv(self.settings, self.settings_path):
                pass
        launch.assert_not_called()


class OrphanAdapterTests(unittest.TestCase):
    """An adapter left by a stopped server is replaced only after it closed itself."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_path = Path(self.temp.name) / 'factory-v1.json'
        self.journal = Path(self.temp.name) / 'agv_journal.sqlite3'
        self.settings_path.with_name('agv-adapter.json').write_text(json.dumps({'journal_path': str(self.journal)}))
        self.settings = {'AGV': {'base_url': 'http://127.0.0.1:8765'}}
        patcher = patch.object(device_connections, 'ORPHAN_ADAPTER_WAIT_SECONDS', 0.3)
        patcher.start(); self.addCleanup(patcher.stop)

    def run_start(self, listening):
        answers = list(listening)
        with patch.object(device_connections, '_listening', side_effect=lambda port: answers.pop(0) if len(answers) > 1 else answers[0]), \
                patch('device_connections.subprocess.Popen') as launch:
            launch.return_value.poll.return_value = 1
            with start_local_agv(self.settings, self.settings_path):
                pass
        return launch

    def test_adapter_of_stopped_server_is_waited_for_then_restarted(self):
        write_owner_record(self.journal, 999999)
        with patch.object(device_connections, 'pid_alive', return_value=False):
            launch = self.run_start([True, True, False])
        launch.assert_called_once()
        self.assertIn('--owner-pid', launch.call_args.args[0])

    def test_adapter_that_does_not_close_is_retained_not_killed(self):
        write_owner_record(self.journal, 999999)
        with patch.object(device_connections, 'pid_alive', return_value=False):
            launch = self.run_start([True])
        launch.assert_not_called()

    def test_live_owner_manual_or_older_adapter_is_retained(self):
        with patch.object(device_connections, 'pid_alive', return_value=True):
            write_owner_record(self.journal, 999999)
            self.assertFalse(self.run_start([True]).called)
        self.journal.with_name(self.journal.name + '-owner.json').unlink()
        self.assertFalse(self.run_start([True]).called)  # no record: started manually or by an older build


class TransportLifetimeTests(unittest.TestCase):
    def test_new_tunnel_is_tied_to_the_server(self):
        settings = {'LINE': {'base_url': 'http://127.0.0.1:18101', 'ssh_tunnel_host': 'mobot-line-tunnel'}}
        with patch('device_connections.socket.create_connection', side_effect=OSError), \
                patch('device_connections.subprocess.Popen') as launch, \
                patch.object(device_connections, '_tie_to_server') as tie:
            launch.return_value.poll.return_value = 0
            with start_transports(settings):
                pass
        tie.assert_called_once_with(launch.return_value)

    def test_existing_tunnel_is_reused_untouched(self):
        settings = {'LINE': {'base_url': 'http://127.0.0.1:18101', 'ssh_tunnel_host': 'mobot-line-tunnel'}}
        with patch('device_connections.socket.create_connection'), \
                patch('device_connections.subprocess.Popen') as launch, \
                patch.object(device_connections, '_tie_to_server') as tie:
            with start_transports(settings):
                pass
        launch.assert_not_called(); tie.assert_not_called()


if __name__ == '__main__':
    unittest.main()
