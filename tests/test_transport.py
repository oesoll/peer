"""Between machines (relay, remote commands and files), attention, and the Codex launcher's resume handling."""
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
import peer_attention
import peer_codex
import peer_relay as relay
import peer_remote
from peer_transport import RPCError
loader = importlib.machinery.SourceFileLoader('peer_session_launcher', str(BIN / 'peer-session'))
spec = importlib.util.spec_from_loader(loader.name, loader)
session = importlib.util.module_from_spec(spec); loader.exec_module(session)


class RelayTests(unittest.TestCase):
    def test_relay_runs_only_peer_rpc_and_sends_the_body_on_stdin(self):
        body = json.dumps({'op': 'ping'})
        with patch.object(relay.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'{}', b'')) as run:
            relay.execute({'version': 1, 'args': ['_rpc', 'client', body]})
        self.assertEqual(run.call_args.args[0], [sys.executable, str(BIN / 'peer'), '_rpc', 'client'])
        self.assertEqual(run.call_args.kwargs['input'], body.encode())
        for args in (['sh', '-c', 'echo bad'], ['_rpc', 'bad host', body], ['_rpc', 'client'],
                     ['--remote', 'a', 'b', 'c', 'd', 'e']):
            with self.assertRaises(ValueError):
                relay.execute({'version': 1, 'args': args})

    def test_install_retries_launchd_job_removal_race(self):
        with tempfile.TemporaryDirectory() as temp:
            commands = []
            def run(command, **kwargs):
                commands.append(command)
                boot = [c for c in commands if 'bootstrap' in c]
                code = 5 if 'bootstrap' in command and len(boot) == 1 else 0
                return subprocess.CompletedProcess(command, code, '', 'Input/output error' if code else '')
            with patch.object(relay, 'hubs'), patch.object(relay, 'secret'), \
                    patch.object(relay, 'RUN', Path(temp) / 'run'), patch.object(Path, 'home', return_value=Path(temp)), \
                    patch.object(relay.sys, 'platform', 'darwin'), patch.object(relay.subprocess, 'run', side_effect=run), \
                    patch.object(relay.time, 'sleep'), patch('builtins.print'):
                relay.install()
            self.assertEqual(len([c for c in commands if 'bootstrap' in c]), 2)
            plist = Path(temp) / 'Library/LaunchAgents' / (relay.LABEL + '.plist')
            self.assertIn(b'peer-relay', plist.read_bytes())

    def test_hubs_come_from_relay_json_and_hosts_json(self):
        with tempfile.TemporaryDirectory() as temp:
            conf = Path(temp)
            (conf / 'hostname').write_text('laptop')
            (conf / 'hosts.json').write_text(json.dumps({'server': {'ssh': 'server'}, 'desk': {'relay': 'home'},
                                                         'laptop': {'relay': 'home'}}))
            with patch.dict(os.environ, PEER_CONFIG=temp), patch.object(relay, 'CONFIG', conf):
                with self.assertRaisesRegex(ValueError, 'no relay configured'):
                    relay.hubs()
                (conf / 'relay.json').write_text(json.dumps({'name': 'home', 'ssh_alias': 'hub', 'remote_dir': '/srv/peer'}))
                self.assertEqual(relay.hubs(), [('laptop', 'home', 'hub', '/srv/peer', ['desk'])])

    def test_signed_socket_reaches_real_peer(self):
        with tempfile.TemporaryDirectory(prefix='peer-rpc-', dir='/tmp') as temp:
            root = Path(temp)
            conf = root / 'config'; conf.mkdir(); (conf / 'hostname').write_text('fixture')
            endpoint = root / 'socket'
            key = b'k' * 32
            server = relay.Server(endpoint, 'fixture', key)
            thread = threading.Thread(target=server.serve_forever); thread.start()
            try:
                with patch.dict(os.environ, PEER_CONFIG=str(conf), PEER_STATE=str(root / 'state'), PATH='/missing'):
                    result = relay.request(endpoint, 'fixture', ['_rpc', 'client', '{"op":"ping"}'], key)
                    self.assertEqual(result['code'], 0, result)
                    self.assertEqual(json.loads(result['out']), {'host': 'fixture', 'protocol': 1, 'transport': 'peer'})
                    with self.assertRaisesRegex(ValueError, 'failed authentication'):
                        relay.request(endpoint, 'fixture', ['_rpc', 'client', '{"op":"ping"}'], b'x' * 32)
            finally:
                server.shutdown(); thread.join(); server.server_close()


class RemoteTests(unittest.TestCase):
    """sm's `run` and `cp` toward a machine without ssh: the target side runs here, as `peer _rpc` would."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, PEER_STATE=str(Path(self.temp.name) / 'state')); self.env.start()
        self.call = patch.object(peer_remote, 'call', side_effect=lambda host, request: peer_remote.OPS[request['op']](request))
        self.call.start()

    def tearDown(self):
        self.call.stop(); self.env.stop(); self.temp.cleanup()

    def test_a_command_runs_there_and_streams_back(self):
        out, err = io.BytesIO(), io.BytesIO()
        code = peer_remote.run('there', ['sh', '-c', 'printf "out $1"; printf err >&2; exit 3', 'x', 'arg one'],
                               cwd=self.temp.name, out=out, err=err)
        self.assertEqual((code, out.getvalue(), err.getvalue()), (3, b'out arg one', b'err'))
        self.assertEqual(list((Path(self.temp.name) / 'state/jobs').iterdir()), [])  # read to the end: cleaned up

    def test_files_move_in_pieces_and_keep_their_mode(self):
        src = Path(self.temp.name) / 'src.bin'
        src.write_bytes(os.urandom(peer_remote.CHUNK * 2 + 7)); src.chmod(0o750)
        there = Path(self.temp.name) / 'far/dst.bin'
        back = Path(self.temp.name) / 'back.bin'
        self.assertEqual(peer_remote.put('there', src, str(there)), src.stat().st_size)
        self.assertEqual(peer_remote.get('there', str(there), back), src.stat().st_size)
        self.assertEqual((there.read_bytes(), back.read_bytes()), (src.read_bytes(), src.read_bytes()))
        self.assertEqual(there.stat().st_mode & 0o777, 0o750)


    def test_every_piece_sent_fits_what_the_target_takes(self):
        src = Path(self.temp.name) / 'src.bin'
        src.write_bytes(os.urandom(peer_remote.PUT_CHUNK * 2 + 7))
        sizes = []
        def measured(host, request):
            sizes.append(len(json.dumps(request)))
            return peer_remote.OPS[request['op']](request)
        with patch.object(peer_remote, 'call', side_effect=measured):
            peer_remote.put('there', src, str(Path(self.temp.name) / 'far' / ('d' * 200)))
        self.assertEqual(len(sizes), 3)
        self.assertLessEqual(max(sizes), peer_remote.RPC_LIMIT)

    def test_a_relative_path_there_starts_at_its_home_as_with_scp(self):
        home = Path(self.temp.name) / 'home'
        home.mkdir()
        src, back = Path(self.temp.name) / 'src.txt', Path(self.temp.name) / 'back.txt'
        src.write_text('x')
        was = os.getcwd()
        try:
            os.chdir('/')  # where the answering process runs on the Mac
            with patch.dict(os.environ, HOME=str(home)):
                peer_remote.put('there', src, 'notes/x.txt')
                peer_remote.get('there', 'notes/x.txt', back)
        finally:
            os.chdir(was)
        self.assertEqual(((home / 'notes/x.txt').read_text(), back.read_text()), ('x', 'x'))

    def test_a_lost_relay_answer_while_it_runs_is_asked_again(self):
        real, lost = peer_remote.call, []
        def flaky(host, request):
            if request['op'] == 'exec_poll' and not lost:
                lost.append(request)
                raise TimeoutError('timed out')
            return peer_remote.OPS[request['op']](request)
        out = io.BytesIO()
        with patch.object(peer_remote, 'call', side_effect=flaky), patch.object(peer_remote.time, 'sleep'):
            code = peer_remote.run('there', ['sh', '-c', 'printf done'], out=out, err=io.BytesIO())
        self.assertEqual((code, out.getvalue(), len(lost)), (0, b'done', 1))

    def test_a_start_that_got_no_answer_says_it_may_have_run(self):
        with patch.object(peer_remote, 'call', side_effect=TimeoutError('timed out')) as call, \
                self.assertRaisesRegex(ValueError, 'may or may not have run there'):
            peer_remote.run('there', ['make', 'deploy'], out=io.BytesIO(), err=io.BytesIO())
        self.assertEqual(call.call_count, 1)  # never started twice

    def test_a_piece_whose_answer_was_lost_is_sent_again_but_the_last_one_is_not(self):
        src = Path(self.temp.name) / 'src.bin'
        src.write_bytes(os.urandom(peer_remote.PUT_CHUNK + 7))
        there = Path(self.temp.name) / 'far/dst.bin'
        sent = []
        def flaky(host, request):
            sent.append(request['final'])
            if sent == [False]:
                raise TimeoutError('timed out')
            return peer_remote.OPS[request['op']](request)
        with patch.object(peer_remote, 'call', side_effect=flaky), patch.object(peer_remote.time, 'sleep'):
            peer_remote.put('there', src, str(there))
        self.assertEqual((sent, there.read_bytes()), ([False, False, True], src.read_bytes()))
        small = Path(self.temp.name) / 'small.bin'; small.write_bytes(b'one piece, so it is the last')
        with patch.object(peer_remote, 'call', side_effect=TimeoutError('timed out')) as call, \
                self.assertRaises(TimeoutError):
            peer_remote.put('there', small, str(there) + '.2')
        self.assertEqual(call.call_count, 1)

    def test_a_big_copy_says_how_far_it_got(self):
        sink, now = io.StringIO(), [0]
        with patch.object(peer_remote.time, 'monotonic', lambda: now[0]):
            progress = peer_remote.Progress('sm cp there:f', 100 << 20, sink)
            for at, done in ((6, 10), (7, 20), (13, 30)):
                now[0] = at
                progress(done << 20)
        self.assertEqual(sink.getvalue().splitlines(), ['sm cp there:f: 10 / 100 MB', 'sm cp there:f: 30 / 100 MB'])


class AttentionTests(unittest.TestCase):
    def test_app_socket_receives_unicode_and_the_return_address(self):
        with tempfile.TemporaryDirectory(prefix='attention-', dir='/tmp') as temp:
            address = str(Path(temp) / 'control.sock')
            server = socket.socket(socket.AF_UNIX); server.bind(address); server.listen()
            self.addCleanup(server.close)
            seen = []
            def serve():
                conn, _ = server.accept()
                with conn, conn.makefile('rb') as stream:
                    seen.append(json.loads(stream.readline()))
                    conn.sendall(b'{"ok":true,"result":{"accepted":true}}\n')
            thread = threading.Thread(target=serve); thread.start()
            with patch.dict(os.environ, SM_CONTROL_SOCK=address, FINE_HOME=temp):
                result = peer_attention.post({'source': 'sm:worker', 'key': 'fixture', 'message': '원문\n$(false)',
                                              'state': 'waiting', 'title': 'check'}, 'remote')
            thread.join(2)
            self.assertEqual(result, {'accepted': True})
            self.assertEqual(seen[0]['args']['host'], 'remote')
            self.assertEqual(seen[0]['args']['message'], '원문\n$(false)')
            self.assertEqual(seen[0]['args']['source'], 'sm:worker')

    def test_invalid_attention_does_not_touch_apps(self):
        with patch.object(peer_attention, 'app_rpc') as rpc:
            for request in ({'state': 'unknown-state'}, {'message': 'x' * 1801}):
                with self.assertRaises(ValueError):
                    peer_attention.post(request, 'client')
            rpc.assert_not_called()


class ResumeTests(unittest.TestCase):
    def test_native_launch_preserves_fine_prompt_and_checks_without_starting(self):
        args = ['-y', '-m', 'gpt', '-c', 'model_reasoning_effort="high"', '--', '-opening prompt']
        with patch.object(session, 'run_host') as run, patch.object(session, 'hosts_native', return_value=True):
            self.assertEqual(session.main(['--host', '--check', *args]), 0)
            for denied in (['resume', '--last'], ['-ry'], ['-p', 'other'], ['fork', 'id'],
                           ['exec', 'command'], ['-i', 'photo'], ['--worktree'], ['archive', 'id']):
                self.assertEqual(session.main(['--host', '--check', *denied]), 1, denied)
            run.assert_not_called()
        launch = session.host_args(args)
        self.assertEqual((launch.thread, launch.prompt, launch.model, launch.effort),
                         (None, '-opening prompt', 'gpt', 'high'))
        self.assertEqual(launch.viewer, args[1:5])
        self.assertEqual(session.host_args(['-yr', 'id', '-m', 'gpt']).thread, 'id')

    def test_native_launch_needs_a_codex_whose_app_server_was_tried(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(session, 'run_host') as run:
            fake = Path(temp, 'codex')
            with patch.dict(os.environ, PEER_CODEX_BIN=str(fake)):
                self.assertEqual(session.main(['--host', '--check', '-y']), 1, 'no codex')
                for version, code in (('codex-cli 0.172.0', 1), ('codex-cli 0.173.0', 0), ('codex-cli 0.175.0-alpha.1', 0),
                                      ('codex-cli 1.0.0', 0), ('broken install', 1)):
                    fake.write_text('#!/bin/sh\necho "%s"\n' % version)
                    fake.chmod(0o755)
                    self.assertEqual(session.main(['--host', '--check', '-y']), code, version)
            run.assert_not_called()

    def test_native_observer_promotes_only_a_new_durable_thread_and_counts_other_work(self):
        with tempfile.TemporaryDirectory() as temp:
            run = peer_codex.NativeCodex(Path(temp), session.host_args(['-ry', 'original']))
            rollout = Path(temp, 'rollout.jsonl')
            old = {'id': 'original', 'createdAt': run.started - 20, 'status': {'type': 'active'}}
            new = {'id': 'new', 'createdAt': run.started, 'status': {'type': 'idle'}, 'path': str(rollout)}
            client = unittest.mock.Mock()
            with patch.object(peer_codex, 'loaded_threads', return_value=[old, new]), \
                    patch.object(peer_codex, 'observe_thread', return_value=False) as observe:
                run.observe(client, None)
                self.assertEqual(json.loads(run.ready.read_text())['thread'], 'original')
                rollout.touch()
                run.observe(client, None)
                self.assertEqual(run.current, 'original', 'an empty record cannot be read back yet')
                rollout.write_text('{}\n')
                run.observe(client, None)
                self.assertEqual(json.loads(run.ready.read_text())['viewer'], ['resume', 'new'])
                self.assertEqual((run.directory / 'thread').read_text().strip(), 'new')
                self.assertEqual(observe.call_args_list[-2].kwargs['holder_busy'], True)
                self.assertIsNone(observe.call_args_list[-1].kwargs['holder_busy'])
                self.assertEqual(run.current, 'new')

    def test_native_start_waits_until_its_new_thread_can_be_read_back(self):
        # 12/10: the record of a new thread is empty for a moment, and reading it then ended the agent at startup.
        with tempfile.TemporaryDirectory() as temp:
            run = peer_codex.NativeCodex(Path(temp), session.host_args(['--', 'go']))
            rollout = Path(temp, 'rollout.jsonl')
            thread = {'id': 'new', 'createdAt': run.started, 'status': {'type': 'active'}, 'path': str(rollout)}
            def call(method, params):
                if method == 'turn/start':
                    rollout.touch()
                    threading.Timer(.15, rollout.write_text, ['{']).start()
                return {'thread': thread}
            client, server = unittest.mock.Mock(), unittest.mock.Mock()
            client.call.side_effect = call
            server.poll.return_value = None
            empty = RPCError('rollout at rollout.jsonl is empty')
            def loaded(client):
                self.assertTrue(rollout.stat().st_size)
                if reads.call_count < 3:
                    raise empty
                return [thread]
            with patch.object(peer_codex, 'loaded_threads', side_effect=loaded) as reads, \
                    patch.object(peer_codex, 'observe_thread', return_value=False):
                run.initialize(client, server, threading.Event(), True)
            self.assertEqual(json.loads(run.ready.read_text())['thread'], 'new')
            server.poll.return_value = 1   # an app-server that died is not waited for
            run.published = None
            with patch.object(peer_codex, 'loaded_threads', side_effect=empty), self.assertRaises(RPCError):
                run.initialize(client, server, threading.Event(), False)

    def test_stock_engines_get_their_own_flags_not_the_wrapper_shorthand(self):
        skip, bypass = '--dangerously-skip-permissions', '--dangerously-bypass-approvals-and-sandbox'
        with tempfile.TemporaryDirectory() as cfg, patch.dict(os.environ, PEER_CONFIG=cfg):
            self.assertEqual(session.stock_args('claude', ['-y']), [skip])
            self.assertEqual(session.stock_args('claude', ['-ry', 'sid', '--model', 'opus']), ['--resume', 'sid', skip, '--model', 'opus'])
            self.assertEqual(session.stock_args('claude', ['-r', 'sid']), ['--resume', 'sid'])
            self.assertEqual(session.stock_args('claude', ['-r']), ['-r'])  # the picker
            self.assertEqual(session.stock_args('claude', ['-y', '--', '-y is a prompt']), [skip, '--', '-y is a prompt'])
            self.assertEqual(session.stock_args('codex', ['-y', '-m', 'gpt']), [bypass, '-m', 'gpt'])
            self.assertEqual(session.stock_args('codex', ['-ry', 'tid']), ['resume', 'tid', bypass])
            # the codex resume then takes the server path: policy set there, the flag kept off the TUI
            self.assertEqual(session.unattended_resume(session.stock_args('codex', ['-ry', 'tid'])), ('tid', ['resume', 'tid']))
            with self.assertRaises(ValueError):
                session.stock_args('claude', ['-ry'])
            self.assertEqual(session.stock_args('omo', ['-y']), ['-y'])
            Path(cfg, 'launch.json').write_text('{"claude": ["ccv"], "codex": ["ccx"]}')
            self.assertEqual(session.stock_args('claude', ['-y']), ['-y'], 'a wrapper reads its own shorthand')
            self.assertEqual(session.stock_args('codex', ['-ry', 'tid']), ['-ry', 'tid'])

    def test_only_an_explicit_unattended_resume_sets_the_policy(self):
        bypass = '--dangerously-bypass-approvals-and-sandbox'
        for args in (['-r', 'thread'], ['-y', 'new prompt'], ['--', '-ry', 'not-an-option'], ['resume', 'thread'],
                     [bypass, 'a new prompt'], ['-m', 'resume', bypass]):
            self.assertEqual(session.unattended_resume(args), (None, args), args)
        with self.assertRaisesRegex(ValueError, 'thread id'):
            session.unattended_resume(['-ry'])
        self.assertEqual(session.unattended_resume(['-ry', 'same-thread', '-m', 'model']),
                         ('same-thread', ['-ry', 'same-thread', '-m', 'model']))  # the wrapper reads -ry itself
        # Codex's own spelling: the override is set on the server and left out of the TUI's arguments
        self.assertEqual(session.unattended_resume(['-m', 'gpt', 'resume', bypass, 'abc']), ('abc', ['-m', 'gpt', 'resume', 'abc']))
        self.assertEqual(session.unattended_resume(['resume', '--last', bypass]), (None, ['resume', '--last', bypass]))

    def test_policy_is_set_on_that_thread_only(self):
        with patch.object(peer_codex, 'CodexClient') as client:
            peer_codex.prepare_resume('/fixture.sock', 'same-thread')
        client.return_value.__enter__.return_value.call.assert_called_once_with(
            'thread/resume', {'threadId': 'same-thread', 'approvalPolicy': 'never',
                              'sandbox': 'danger-full-access', 'excludeTurns': True})

    def test_policy_setup_failure_does_not_prevent_resume(self):
        for failure in (ConnectionError('frame exceeds 64 MiB'), TimeoutError('slow server'), RPCError('unsupported option')):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(peer_codex, 'CodexClient') as client, \
                    patch('sys.stderr', new_callable=io.StringIO) as stderr:
                client.return_value.__enter__.return_value.call.side_effect = failure
                peer_codex.prepare_resume('/fixture.sock', 'same-thread')
                self.assertIn('resuming anyway', stderr.getvalue())
                client.return_value.__exit__.assert_called_once()

    def test_omo_gets_its_identity_packed_into_one_variable(self):
        with patch.object(session.os, 'execvpe') as execvpe, \
                patch.object(session, 'launcher', return_value=['omo']), \
                patch.dict(os.environ, PEER_NAME='lane', PEER_STATE='/state', PEER_CONFIG='/config', PATH='/usr/bin'):
            session.run_omo(['--x'])
        file, argv, env = execvpe.call_args.args
        identity = json.loads(env['OMO_PEER_IDENTITY'])
        self.assertEqual((identity['PEER_NAME'], identity['PEER_STATE'], identity['PEER_CONFIG'], identity['PEER_BIN']),
                         ('lane', '/state', '/config', str(BIN)))
        self.assertEqual((file, argv), ('omo', ['omo', '-e', str(BIN / 'peer-omo.js'), '--x']))
        self.assertIn(str(BIN), env['PATH'].split(':'))
        self.assertEqual(env['PATH'].split(':')[0], '/usr/bin')  # appended, never ahead of the caller's PATH


if __name__ == '__main__':
    unittest.main()
