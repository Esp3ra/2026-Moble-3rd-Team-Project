"""SSH recovery uses fake children only; no network or device commands."""
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

import device_connections as connections


def child(result=None):
    process = Mock()
    process.poll.return_value = result
    return process


class SshReconnectTests(unittest.TestCase):
    def setUp(self):
        listener = patch.object(connections, '_listening', return_value=False)
        self.listening = listener.start()
        self.addCleanup(listener.stop)
        owner = patch.object(connections, '_tie_to_server')
        self.tie = owner.start()
        self.addCleanup(owner.stop)
        self.tunnel = connections._SshTunnel('ARM', 'mobot-arm-tunnel', 18102)
        self.settings = {'ARM': {'base_url': 'http://127.0.0.1:18102',
                                 'ssh_tunnel_host': 'mobot-arm-tunnel'}}

    def test_dead_child_restarts_once_after_backoff_and_keeps_ssh_security(self):
        first, second = child(), child()
        with patch.object(connections.subprocess, 'Popen', side_effect=[first, second]) as launch:
            self.tunnel.tick(0)
            first.poll.return_value = 255
            self.tunnel.tick(.1)
            self.tunnel.tick(1.09)
            self.assertEqual(launch.call_count, 1)
            self.tunnel.tick(1.1)
            self.tunnel.tick(2)
            self.assertEqual(launch.call_count, 2)
            self.assertEqual(launch.call_args_list[0], launch.call_args_list[1])
            args = launch.call_args.args[0]
            self.assertEqual(args[:2], ['ssh', '-NT'])
            self.assertIn('BatchMode=yes', args)
            self.assertIn('StrictHostKeyChecking=yes', args)
            self.assertIn('ExitOnForwardFailure=yes', args)
            self.assertEqual(args[-1], 'mobot-arm-tunnel')
            self.assertEqual(self.tie.call_count, 2)
            self.tunnel.close()
        first.terminate.assert_not_called()
        second.terminate.assert_called_once()

    def test_launch_failures_back_off_to_cap_without_busy_loop(self):
        with patch.object(connections.subprocess, 'Popen', side_effect=OSError) as launch:
            for count, now in enumerate((0, 1, 3, 7, 15, 31, 61), 1):
                self.tunnel.tick(now)
                self.tunnel.tick(now + .5)
                self.assertEqual(launch.call_count, count)
            self.assertEqual(self.tunnel.retry_at, 91)
            self.assertEqual(self.tunnel.delay, 30)

    def test_stable_child_resets_backoff_before_next_disconnect(self):
        process = child()
        with patch.object(connections.subprocess, 'Popen', side_effect=[OSError, process]):
            self.tunnel.tick(0)
            self.tunnel.tick(1)
            self.assertEqual(self.tunnel.delay, 2)
            self.tunnel.tick(61)
            self.assertEqual(self.tunnel.delay, 1)
            process.poll.return_value = 1
            self.tunnel.tick(62)
            self.assertEqual(self.tunnel.retry_at, 63)

    def test_external_listener_at_start_is_never_adopted_or_restarted(self):
        self.listening.return_value = True
        with patch.object(connections.subprocess, 'Popen') as launch, \
                patch.object(connections.threading, 'Thread') as thread:
            with connections.start_transports(self.settings):
                self.listening.return_value = False
            launch.assert_not_called()
            thread.assert_not_called()
        self.tie.assert_not_called()

    def test_new_external_listener_blocks_retry_until_port_is_free(self):
        first, second = child(), child()
        with patch.object(connections.subprocess, 'Popen', side_effect=[first, second]) as launch:
            self.tunnel.tick(0)
            first.poll.return_value = 1
            self.tunnel.tick(1)
            self.listening.return_value = True
            self.tunnel.tick(2)
            self.tunnel.tick(31)
            self.assertEqual(launch.call_count, 1)
            self.listening.return_value = False
            self.tunnel.tick(32)
            self.assertEqual(launch.call_count, 2)
            first.terminate.assert_not_called()

    def test_context_supervises_then_stops_worker_before_cleaning_latest_child(self):
        first, second = child(), child()
        restarted = threading.Event()
        created = []

        def launch(*args, **kwargs):
            process = first if not created else second
            created.append(process)
            if process is second:
                restarted.set()
            return process

        with patch.object(connections.subprocess, 'Popen', side_effect=launch), \
                patch.object(connections, 'TUNNEL_POLL_SECONDS', .01), \
                patch.object(connections, 'TUNNEL_RETRY_SECONDS', .01):
            with connections.start_transports(self.settings):
                first.poll.return_value = 1
                self.assertTrue(restarted.wait(2), 'supervisor did not restart the failed transport')
            self.assertEqual(len(created), 2)
            self.assertFalse(any(t.name == 'mobot-ssh-transports' for t in threading.enumerate()))
            second.terminate.assert_called_once()
            second.wait.assert_called_once_with(timeout=3)

    def test_cleanup_forces_only_owned_child_after_timeout(self):
        process = child()
        self.tunnel.process = process
        process.wait.side_effect = [subprocess.TimeoutExpired('ssh', 3), None]
        self.tunnel.close()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()

    def test_duplicate_ports_are_rejected_before_any_launch(self):
        settings = {**self.settings, 'LINE': dict(self.settings['ARM'], ssh_tunnel_host='mobot-line-tunnel')}
        with patch.object(connections.subprocess, 'Popen') as launch:
            with self.assertRaises(ValueError):
                with connections.start_transports(settings):
                    self.fail('duplicate ports were accepted')
            launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
