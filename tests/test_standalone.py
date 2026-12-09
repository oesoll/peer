"""The public CLI in a private host: no sm spawn, harness accounts, hooks or shared peer state."""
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
import peer_core as core
import peer_delivery as delivery


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, dict(HOME=tmp.name, PATH='/usr/bin:/bin', PEER_CONFIG=tmp.name,
                                          PEER_STATE=str(self.dir / 'state'), FINE_HOME=tmp.name,
                                          CLAUDE_CONFIG_DIR=tmp.name, PYTHONDONTWRITEBYTECODE='1'), clear=True)
        env.start()
        self.addCleanup(env.stop)
        (self.dir / 'hostname').write_text('fixture')

    def cli(self, *args, fail=False, **env):
        run = subprocess.run([sys.executable, str(BIN / 'peer'), *map(str, args), '--json'],
                             cwd=self.dir, env=dict(os.environ, **env), capture_output=True, text=True, timeout=10)
        if fail:
            self.assertNotEqual(run.returncode, 0, run.stdout)
            return run.stderr
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def box(self, kind, action, *args, **kw):
        return self.cli('mailbox', action, '--identity', self.dir / kind, *args, **kw)

    def test_mail_crosses_harnesses_without_a_pid_and_only_its_recipient_can_ack(self):
        kinds = ('agy', 'pi', 'omp', 'omo', 'opencode', 'another-harness')
        for kind in kinds:
            self.box(kind, 'join', kind, '--kind', kind)
        with core.lock(core.root() / 'worker'):
            for sender, target in zip(kinds, kinds[1:] + kinds[:1]):
                sent = self.box(sender, 'say', target, 'hello ' + target)
                self.assertEqual((sent['stage'], sent['route']), ('queued', 'mailbox-pull'))
                self.assertIn('not a message for this mailbox', self.box(sender, 'ack', sent['id'], fail=True))
                mail, = self.box(target, 'inbox')['messages']
                self.assertEqual((mail['sender']['name'], mail['body'], mail['id']), (sender, 'hello ' + target, sent['id']))
                self.assertEqual(self.cli('receipt', 'fixture/' + sent['id'])['stage'], 'queued')
                self.box(target, 'ack', sent['id'])
                self.assertEqual(self.box(target, 'inbox')['messages'], [])
                self.assertEqual(self.cli('receipt', 'fixture/' + sent['id'])['stage'], 'delivered')
        self.box('agy', 'leave')
        self.assertIn('not open', self.box('agy', 'say', 'pi', 'still here?', fail=True))
        self.box('replacement', 'join', 'agy', '--kind', 'agy')
        self.assertIn('identity is closed', self.box('agy', 'join', 'agy', '--kind', 'agy', fail=True))

    def test_shared_server_routes_and_identifies_only_the_selected_conversation(self):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        address = self.dir / 'input'
        sock.bind(str(address))
        sock.listen()
        switch = lambda event, sid: self.cli('adapter', event, '--kind', 'opencode', '--pid', os.getpid(),
                                             '--session', sid, '--name', sid, '--socket', address)
        switch('start', 'one')
        switch('start', 'two')
        self.assertIn('PEER_SELF', self.cli('me', fail=True))
        self.assertEqual(self.cli('me', PEER_SELF='opencode:two')['name'], 'two')
        self.assertIn('does not identify', self.cli('me', PEER_SELF='opencode:other', fail=True))
        switch('blocked', 'two')
        req = dict(id='a' * 24, recipient='opencode:two', body='only for two',
                   sender=dict(id='service:test', name='service:test', host='fixture'))
        with patch.object(delivery, 'start_worker'):
            self.assertEqual(delivery.receive(req, 'fixture')['stage'], 'held')
        mail = core.mail_path(req['recipient'], req['id'])
        delivery.attempt(mail)
        self.assertEqual(core.receipt(req['id'])['stage'], 'held')
        switch('idle', 'two')
        messages = []
        def accept():
            conn, _ = sock.accept()
            with conn, conn.makefile('rb') as stream:
                messages.append(json.loads(stream.readline()))
                conn.sendall(b'{"ok":true,"mode":"start"}\n')
        sock.settimeout(3)
        thread = threading.Thread(target=accept)
        thread.start()
        delivery.attempt(mail)
        thread.join(5)
        self.assertEqual([(m['session'], m['id']) for m in messages], [('two', req['id'])])
        self.assertIn('only for two', messages[0]['text'])
        self.assertEqual((core.receipt(req['id'])['stage'], core.receipt(req['id'])['route']),
                         ('delivered', 'opencode-start'))
        switch('stop', 'two')
        self.assertIn('does not identify', self.cli('me', PEER_SELF='opencode:two', fail=True))

    def test_a_turn_an_adapter_reports_failed_tells_its_sender_why(self):
        # 12/09: an agy turn failed on its account (403); the sender saw "delivered" and heard nothing.
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        address = self.dir / 'input'
        sock.bind(str(address))
        sock.listen()
        adapter = lambda event, *more: self.cli('adapter', event, '--kind', 'agy', '--pid', os.getpid(),
                                                '--session', 'a' * 8 + '-0000-0000-0000-' + 'a' * 12,
                                                '--name', 'neon', '--socket', address, *more)
        row = adapter('start')
        def delivered(ident):
            req = dict(id=ident * 24, recipient=row['id'], body='review this',
                       sender=dict(id='claude:lead', name='lead', host='fixture'))
            with patch.object(delivery, 'start_worker'):
                delivery.receive(req, 'fixture')
            core.update_receipt(req['id'], stage='delivered', delivered=__import__('time').time())
        def notices():
            sent = []
            with patch.object(delivery, 'receive', side_effect=lambda req, source: sent.append(req)):
                delivery.notify_turn_failures()
            return sent
        delivered('a')
        adapter('idle')   # that turn ended well: the message was handled
        self.assertEqual(adapter('failed', '--reason', 'overloaded')['state'], 'idle')
        self.assertEqual(notices(), [])
        delivered('b')
        adapter('failed', '--reason', 'PERMISSION_DENIED: Verify your account to continue')
        sent = notices()
        self.assertEqual([m['recipient'] for m in sent], ['claude:lead'])
        self.assertIn('Verify your account', sent[0]['body'])
        self.assertIn('tell the user', sent[0]['body'])
        self.assertEqual(notices(), [], 'once per failure')
        self.assertTrue(delivery.account_failure('Verification Required'))

    def test_lost_native_ack_is_not_retried(self):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        address = self.dir / 'input'
        sock.bind(str(address))
        sock.listen()
        sock.settimeout(3)
        self.cli('adapter', 'start', '--kind', 'pi', '--pid', os.getpid(), '--session', 'review',
                 '--name', 'review', '--socket', address)
        req = dict(id='b' * 24, recipient='pi:review', body='do once',
                   sender=dict(id='service:test', name='service:test', host='fixture'))
        with patch.object(delivery, 'start_worker'):
            delivery.receive(req, 'fixture')
        def lose_ack():
            conn, _ = sock.accept()
            with conn, conn.makefile('rb') as stream:
                stream.readline()  # consumed by the engine; connection dies before its reply
        thread = threading.Thread(target=lose_ack)
        thread.start()
        mail = core.mail_path(req['recipient'], req['id'])
        delivery.attempt(mail)
        thread.join(5)
        self.assertEqual(core.receipt(req['id'])['stage'], 'uncertain')
        sock.close()  # a second connection would turn into a held/retry receipt
        delivery.attempt(mail)
        self.assertEqual(core.receipt(req['id'])['stage'], 'uncertain')


if __name__ == '__main__':
    unittest.main()
