"""The launcher runs the server on the executor host over SSH, or locally when it cannot.

A fake SSH client runs the remote command in a temporary home on this machine, so the relay,
code copy, file transfer and fall-back paths are exercised without a network or a browser.
"""
import base64
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import textwrap
import unittest

LAUNCH = Path(__file__).resolve().parents[1] / 'server/launch.py'
FAKE_SSH = textwrap.dedent('''\
    #!{python}
    import os, sys
    home = os.environ['FAKE_REMOTE_HOME']
    if os.environ.get('FAKE_SSH_LOG'):
        import json
        with open(os.environ['FAKE_SSH_LOG'], 'a') as log:
            log.write(json.dumps(sys.argv[1:]) + '\\n')
    if os.environ.get('FAKE_REMOTE_DOWN'):
        sys.exit(255)
    env = {{**os.environ, 'HOME': home}}
    for name in ('FAKE_REMOTE_HOME', 'FAKE_SSH_LOG', 'BL_BROWSER_REMOTE_HOST', 'BL_BROWSER_REMOTE_SSH'):
        env.pop(name, None)
    if 'BL_HOME' in sys.argv[-1]:
        # Like a real ssh client, the probe forwards whatever stdin it was given.
        import select
        if select.select([0], [], [], 1)[0]:
            os.read(0, 65536)
    os.chdir(home)
    os.execve('/bin/sh', ['/bin/sh', '-c', sys.argv[-1]], env)
''')


class Session:
    def __init__(self, env):
        self.proc = subprocess.Popen([sys.executable, '-B', str(LAUNCH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env, text=True)
        self.sequence = 0

    def request(self, method, params=None):
        self.sequence += 1
        self.proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': self.sequence, 'method': method, 'params': params or {}}) + '\n')
        self.proc.stdin.flush()
        if not select.select([self.proc.stdout], [], [], 20)[0]:
            raise AssertionError('no response to ' + method)
        response = json.loads(self.proc.stdout.readline())
        assert response['id'] == self.sequence, response
        return response

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=30)
        self.proc.stdout.close()


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bl-launch-')
        root = Path(self.temp.name)
        self.local_home, self.remote_home = root / 'local', root / 'remote'
        self.local_home.mkdir()
        runtime = self.remote_home / '.blacklabel/remote-browser/runtime/node/bin'
        runtime.mkdir(parents=True)
        (runtime / 'node').write_text('#!/bin/sh\n')
        (runtime / 'node').chmod(0o755)
        (runtime.parent.parent / 'READY').write_text('')
        state = self.remote_home / '.blacklabel/isolated-browser'
        state.mkdir(parents=True)
        (state / 'runtime.json').write_text('{}')
        ssh = root / 'ssh'
        ssh.write_text(FAKE_SSH.format(python=sys.executable))
        ssh.chmod(0o755)
        self.env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.local_home),
                    'BL_BROWSER_REMOTE_HOST': 'executor', 'BL_BROWSER_REMOTE_SSH': str(ssh),
                    'FAKE_REMOTE_HOME': str(self.remote_home)}

    def tearDown(self):
        self.temp.cleanup()

    def log(self):
        return (self.local_home / '.blacklabel/isolated-browser/launch.log').read_text()

    def test_server_runs_on_executor_from_a_copied_tree(self):
        session = Session(self.env)
        try:
            init = session.request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}})
            self.assertEqual(init['result']['serverInfo']['name'], 'black-label-browser')
            names = [tool['name'] for tool in session.request('tools/list')['result']['tools']]
            self.assertIn('browser_capture', names)
            routed = session.request('tools/call', {'name': 'browser_email_code_route', 'arguments': {
                'provider': 'gmail', 'sender': 'no-reply@example.com', 'service': 'Example', 'after': '2000-01-01T00:00:00Z'}})
            self.assertTrue(routed['result']['isError'])  # The executor's server validated it.
        finally:
            session.close()
        copies = list((self.remote_home / '.blacklabel/remote-browser/plugin').glob('*/server/launch.py'))
        self.assertEqual(len(copies), 1)
        self.assertTrue((copies[0].parents[1] / '.complete').is_file())
        self.assertIn('remote: executor', self.log())
        # Work directories are removed when the connection ends.
        self.assertEqual(list((self.remote_home / '.blacklabel/remote-browser/work').iterdir()), [])

    def test_browser_ssh_uses_its_own_shared_connection(self):
        # A browser session holds an SSH session open for its whole life. On the user's own ControlPath a
        # dozen of them exhausted sshd's MaxSessions and every other `ssh <host>` was refused and reconnected.
        log = Path(self.temp.name) / 'ssh-argv.log'
        session = Session({**self.env, 'FAKE_SSH_LOG': str(log)})
        try:
            session.request('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}})
            session.request('tools/list')
        finally:
            session.close()
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertGreaterEqual(len(calls), 2)  # The probe, then the long-lived shim (plus the copy).
        self.assertTrue(any('--remote-shim' in call[-1] for call in calls))
        for call in calls:
            options = [call[i + 1] for i, word in enumerate(call[:-1]) if word == '-o']
            self.assertIn('ControlMaster=auto', options)
            self.assertIn('ControlPath=~/.ssh/cm-blbrowser-%C', options)
            self.assertIn('BatchMode=yes', options)
            self.assertEqual(call[-2], 'executor')

    def test_unreachable_executor_runs_the_local_server(self):
        session = Session({**self.env, 'FAKE_REMOTE_DOWN': '1'})
        try:
            self.assertIn('result', session.request('initialize', {'protocolVersion': '2025-06-18'}))
            self.assertTrue(session.request('tools/list')['result']['tools'])
        finally:
            session.close()
        self.assertIn('local: host unreachable', self.log())
        self.assertFalse((self.remote_home / '.blacklabel/remote-browser/plugin').exists())

    def test_force_local_and_saved_profiles_never_contact_the_executor(self):
        for extra, reason in (({'BL_BROWSER_LOCAL': '1'}, 'BL_BROWSER_LOCAL=1'),
                              ({'BL_BROWSER_PROFILE': 'owner'}, 'saved session or named profile'),
                              ({'BL_BROWSER_REMOTE_HOST': 'off'}, 'no executor host configured')):
            with self.subTest(reason=reason):
                session = Session({**self.env, **extra})
                try:
                    self.assertIn('result', session.request('initialize', {'protocolVersion': '2025-06-18'}))
                finally:
                    session.close()
                self.assertIn('local: ' + reason, self.log())
        self.assertFalse((self.remote_home / '.blacklabel/remote-browser/plugin').exists())

    def test_no_configured_host_means_local_and_the_config_file_names_one(self):
        env = {key: value for key, value in self.env.items() if key != 'BL_BROWSER_REMOTE_HOST'}
        session = Session(env)
        try:
            self.assertIn('result', session.request('initialize', {'protocolVersion': '2025-06-18'}))
        finally:
            session.close()
        self.assertIn('local: no executor host configured', self.log())
        (self.local_home / '.blacklabel/isolated-browser/remote.json').write_text('{"host": "executor"}')
        session = Session(env)
        try:
            self.assertIn('result', session.request('initialize', {'protocolVersion': '2025-06-18'}))
        finally:
            session.close()
        self.assertIn('remote: executor', self.log())

    def test_shim_file_transfer_is_confined_to_its_work_directory(self):
        launch = LAUNCH
        env = {'PATH': self.env['PATH'], 'HOME': str(self.remote_home)}
        proc = subprocess.Popen([sys.executable, '-B', str(launch), '--remote-shim'], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
        sequence = 0

        def call(method, params):
            nonlocal sequence
            sequence += 1
            proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 'bl-' + str(sequence), 'method': method, 'params': params}) + '\n')
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        try:
            put = call('bl-remote/put', {'name': '../../upload.txt', 'data': base64.b64encode(b'hello').decode()})['result']
            self.assertEqual(Path(put['path']).name, 'upload.txt')
            self.assertEqual(Path(put['path']).read_bytes(), b'hello')
            directory = call('bl-remote/tempdir', {})['result']['dir']
            Path(directory, 'capture.png').write_bytes(b'png')
            taken = call('bl-remote/take', {'path': directory + '/capture.png'})['result']
            self.assertEqual(base64.b64decode(taken['data']), b'png')
            self.assertFalse(Path(directory).exists())
            self.assertIn('error', call('bl-remote/take', {'path': str(self.remote_home / '.blacklabel/isolated-browser/runtime.json')}))
            self.assertIn('error', call('bl-remote/fetch', {'path': '/etc/hosts'}))
            listed = call('tools/list', {})  # Plain MCP traffic is relayed to server.py.
            self.assertIn('browser_capture', [tool['name'] for tool in listed['result']['tools']])
        finally:
            proc.stdin.close()
            proc.wait(timeout=30)
            proc.stdout.close()
        self.assertEqual(list((self.remote_home / '.blacklabel/remote-browser/work').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
