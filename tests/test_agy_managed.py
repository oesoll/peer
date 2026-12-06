"""Offline ACP fixture driven through the real managed launcher and peer socket."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
from typing import Iterator
import unittest

BIN = Path(__file__).resolve().parents[1] / 'bin'
SID = 'b4d13ccb-7721-47b8-8179-bd94e0ea56bf'
OTHER = '9737ae3d-d556-47e7-a2da-0b4a88089a09'
NAME = 'agy-fixture'


def fixture_agent() -> None:
    saved = Path(os.environ['PEER_STATE']) / 'fixture-conversation'

    def emit(payload: dict) -> None:
        print(json.dumps(dict(jsonrpc='2.0', **payload)), flush=True)

    def chunk(sid: str, body: str) -> None:
        emit(dict(method='session/update', params=dict(sessionId=sid, update=dict(
            sessionUpdate='agent_message_chunk', content=dict(type='text', text=body)))))

    sid = ''
    for line in sys.stdin:
        request = json.loads(line)
        params = request['params']
        method = request['method']
        if method in ('session/new', 'session/load'):
            assert params == dict(cwd=os.getcwd(), mcpServers=[], **(
                {'sessionId': params['sessionId']} if method == 'session/load' else {}))
        if method == 'initialize':
            assert params['clientCapabilities'] == {}
            reply = dict(protocolVersion=1, agentCapabilities=dict(loadSession=True))
        elif method == 'session/new':
            assert not saved.exists(), 'resume forked the fixture conversation'
            saved.write_text('')
            sid = SID
            reply = dict(sessionId=sid, models=dict(availableModels=[dict(modelId='model-a'), dict(modelId='model-b')]))
        elif method == 'session/load':
            if params['sessionId'] != SID or not saved.exists():
                emit(dict(id=request['id'], error=dict(code=-32602, message='conversation not found')))
                continue
            sid = SID
            chunk(sid, 'old replay must not appear as a new model reply')
            reply = {}
        elif method == 'session/set_model':
            if params['modelId'] not in ('model-a', 'model-b'):
                emit(dict(id=request['id'], error=dict(code=-32602, message='Unknown model ID: ' + params['modelId'])))
                continue
            (saved.parent / 'fixture-model').write_text(params['modelId'])
            reply = {}
        elif method == 'session/prompt':
            assert params['sessionId'] == sid == SID
            me = subprocess.check_output(['peer', 'me', '--json'], text=True)
            assert json.loads(me)['id'] == 'agy:' + SID
            body = params['prompt'][0]['text']
            if body == 'check approval':
                emit(dict(id='permission', method='session/request_permission', params=dict(
                    sessionId=sid, options=[dict(kind='allow_once', optionId='yes')])))
                answer = json.loads(sys.stdin.readline())
                assert answer['id'] == 'permission'
                assert answer.get('result') == {'outcome': {'outcome': 'cancelled'}}
            elif body == 'argv':
                chunk(sid, 'acp flags: ' + ' '.join(sys.argv[2:]) + '\n')
            elif body == 'model':
                model = saved.parent / 'fixture-model'
                chunk(sid, 'model: ' + (model.read_text() if model.exists() else 'default'))
            elif body == 'recall':
                chunk(sid, 'previous turn: ' + saved.read_text())
            elif body.endswith('\x01' * 65536):
                chunk(sid, 'fixture received the full escaped body')
            else:
                first = body.splitlines()[0]
                content = first.partition('] ')[2] if first.startswith('[from ') else first
                saved.write_text(content)
                chunk(OTHER, 'wrong session chunk')
                chunk(sid, '\x1bfixture model reply: ')
                chunk(sid, content)
            reply = dict(stopReason='end_turn')
        else:
            raise AssertionError(method)
        emit(dict(id=request['id'], result=reply))


class ManagedAgyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.state = self.cwd / 'state'
        self.state.mkdir()
        self.env = dict(HOME=tmp.name, PATH=os.defpath, PEER_NAME=NAME, PEER_STATE=str(self.state),
                        PEER_CONFIG=tmp.name, PEER_SELF='agy:' + OTHER, PYTHONDONTWRITEBYTECODE='1')
        (self.cwd / 'hostname').write_text('fixture')
        (self.cwd / 'launch.json').write_text(json.dumps({'agy': [sys.executable, __file__]}))
        self.command = [sys.executable, str(BIN / 'peer-session'), 'agy']

    @contextmanager
    def launch(self, *args: str) -> Iterator[subprocess.Popen]:
        with subprocess.Popen(self.command + list(args), env=self.env, cwd=self.cwd, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0) as bridge:
            try:
                yield bridge
            finally:
                if bridge.poll() is None:
                    bridge.terminate()
                bridge.communicate(timeout=10)
            self.assertEqual(bridge.returncode, 0)

    def until(self, bridge: subprocess.Popen, expected: bytes) -> bytes:
        stream = bridge.stdout
        assert stream is not None
        out = b''
        deadline = time.monotonic() + 10
        while expected not in out:
            if not select.select([stream], [], [], max(0, deadline - time.monotonic()))[0]:
                self.fail(f'timed out waiting for {expected!r} in {out!r}')
            data = stream.read(1)
            if not data:
                self.fail(f'bridge exited waiting for {expected!r}: {out!r}')
            out += data
        return out

    def test_idle_named_peer_delivers_and_human_input_resumes_the_same_uuid(self) -> None:
        with self.launch() as bridge:
            self.until(bridge, f'conversation {SID} | idle]'.encode())
            result = subprocess.run([sys.executable, str(BIN / 'peer'), 'say', NAME, 'peer marker', '--from',
                                     'fixture', '--json'], env=self.env, cwd=self.cwd, capture_output=True,
                                    check=True, timeout=10)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt['route'], 'agy-start')
            self.assertEqual(receipt['stage'], 'delivered')
            output = self.until(bridge, b'model text received; idle]')
            self.assertIn(b'fixture model reply: peer marker', output)
            self.assertNotIn(b'wrong session chunk', output)
            self.assertNotIn(b'\x1b', output)
        with self.launch('-r', SID) as bridge:
            ready = self.until(bridge, f'conversation {SID} | idle]'.encode())
            self.assertNotIn(b'old replay', ready)
            assert bridge.stdin is not None
            bridge.stdin.write(b'recall\n')
            self.assertIn(b'previous turn: peer marker', self.until(bridge, b'model text received; idle]'))

    def test_permission_is_cancelled_and_foreign_socket_delivery_is_refused(self) -> None:
        with self.launch() as bridge:
            self.until(bridge, f'conversation {SID} | idle]'.encode())
            row, = [json.loads(f.read_text()) for f in (self.state / 'sessions').glob('*.json')]
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(5)
                conn.connect(row['adapter_socket'])
                conn.sendall(json.dumps(dict(id='fixture', session=OTHER, text='wrong target')).encode() + b'\n')
                with conn.makefile('rb') as stream:
                    self.assertIs(json.loads(stream.readline())['ok'], False)
            assert bridge.stdin is not None
            bridge.stdin.write(b'check approval\n')
            output = self.until(bridge, b'model text not received; idle]')
            self.assertIn(b'permission request cancelled', output)

    def test_socket_accepts_full_size_mail_after_json_escaping(self) -> None:
        with self.launch() as bridge:
            self.until(bridge, f'conversation {SID} | idle]'.encode())
            row, = [json.loads(f.read_text()) for f in (self.state / 'sessions').glob('*.json')]
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(5)
                conn.connect(row['adapter_socket'])
                conn.sendall(json.dumps(dict(id='fixture', session=SID,
                                             text='[from fixture]\n' + '\x01' * 65536)).encode() + b'\n')
                with conn.makefile('rb') as stream:
                    self.assertEqual(json.loads(stream.readline()), {'ok': True, 'mode': 'start'})
            self.assertIn(b'fixture received the full escaped body',
                          self.until(bridge, b'model text received; idle]'))

    def test_opt_in_flags_reach_acp_and_the_model_is_chosen_before_the_first_turn(self) -> None:
        with self.launch() as bridge:
            self.assertIn(b'permission requests are cancelled', self.until(bridge, f'conversation {SID} | idle]'.encode() + b'\n') + self.until(bridge, b'cancelled.'))
            assert bridge.stdin is not None
            bridge.stdin.write(b'argv\n')
            self.assertIn(b'acp flags: \n', self.until(bridge, b'idle]\n'))  # nothing opted in
            bridge.stdin.write(b'model\n')
            self.until(bridge, b'model: default')  # and no model switch
        (self.state / 'fixture-conversation').unlink()
        with self.launch('--dangerously-skip-permissions', '--model', 'model-b', 'argv') as bridge:
            # The first message is sent by the bridge itself, once, when the session is ready.
            out = self.until(bridge, b'acp flags: --dangerously-skip-permissions\n')
            self.assertIn(b'permissions skipped', out)
            self.until(bridge, b'model text received; idle]')
            assert bridge.stdin is not None
            bridge.stdin.write(b'model\n')
            self.until(bridge, b'model: model-b')
            self.assertEqual(out.count(b'[agy: prompt]'), 1)

    def test_unknown_model_stops_the_launch_and_lists_the_choices(self) -> None:
        result = subprocess.run(self.command + ['--model', 'nope'], env=self.env, cwd=self.cwd,
                                capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'Unknown model ID: nope (available: model-a, model-b)', result.stderr)

    def test_failed_load_does_not_create_a_new_conversation(self) -> None:
        result = subprocess.run(self.command + ['--resume', OTHER], env=self.env, cwd=self.cwd,
                                capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'conversation not found', result.stderr)
        self.assertFalse((self.state / 'fixture-conversation').exists())


if __name__ == '__main__':
    if sys.argv[1:2] == ['acp']:
        fixture_agent()
    else:
        unittest.main()
