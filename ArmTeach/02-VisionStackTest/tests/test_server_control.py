import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from server_control import start_pi_server
import pi_server_bootstrap as bootstrap


class ServerStartTests(unittest.TestCase):
    def test_ssh_uses_existing_key_alias_without_shell_and_returns_status(self):
        result=Mock(returncode=0,stdout=json.dumps({'status':'already_running','pid':42,'port':9000}))
        with patch('server_control.shutil.which',return_value='ssh.exe'),patch('server_control.subprocess.run',return_value=result) as run:
            self.assertEqual(start_pi_server('192.0.2.25')['pid'],42)
        args,kwargs=run.call_args
        self.assertIn('HostName=192.0.2.25',args[0])
        self.assertIn('BatchMode=yes',args[0])
        self.assertEqual(args[0][-4:],['mycobot','python3','-u','-'])
        self.assertNotIn('shell',kwargs)
        self.assertIn('ensure_server',kwargs['input'])

    def test_invalid_address_never_launches_ssh(self):
        with patch('server_control.subprocess.run') as run:
            for host in ('192.0.2.25; shutdown','-oProxyCommand=bad',''):
                with self.assertRaises(ValueError): start_pi_server(host)
            run.assert_not_called()

    def test_authentication_failure_and_timeout_are_reported(self):
        with patch('server_control.shutil.which',return_value='ssh.exe'):
            result=Mock(returncode=255,stdout='',stderr='Permission denied (publickey).')
            with patch('server_control.subprocess.run',return_value=result),self.assertRaisesRegex(RuntimeError,'SSH 연결 실패'):
                start_pi_server('192.0.2.25')
            with patch('server_control.subprocess.run',side_effect=subprocess.TimeoutExpired('ssh',15)),self.assertRaises(TimeoutError):
                start_pi_server('192.0.2.25')

    def test_existing_server_is_never_restarted(self):
        with patch.object(bootstrap,'listener',return_value=2734),patch.object(bootstrap.subprocess,'Popen') as start:
            self.assertEqual(bootstrap.ensure_server()['status'],'already_running')
            start.assert_not_called()

    def test_missing_server_is_not_installed(self):
        with patch.object(bootstrap,'listener',return_value=None),patch.object(bootstrap.SERVER.__class__,'is_file',return_value=False),patch.object(bootstrap.subprocess,'Popen') as start:
            with self.assertRaisesRegex(RuntimeError,'서버 파일'): bootstrap.ensure_server()
            start.assert_not_called()

    def test_start_once_and_wait_for_listener(self):
        child=Mock(pid=55); child.poll.return_value=None
        from unittest.mock import mock_open
        with patch.object(bootstrap,'listener',side_effect=[None,None,55]),patch.object(Path,'is_file',return_value=True),patch.object(Path,'open',mock_open()),patch.object(bootstrap.subprocess,'Popen',return_value=child) as start,patch.object(bootstrap.time,'sleep'):
            self.assertEqual(bootstrap.ensure_server(),{'status':'started','pid':55,'port':9000})
            start.assert_called_once()
            self.assertTrue(start.call_args.kwargs['start_new_session'])


if __name__=='__main__': unittest.main()
