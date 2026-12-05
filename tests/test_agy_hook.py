"""Antigravity hook wire fixtures against the real local mailbox CLI."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
ALPHA = 'ec33ebf9-0cba-4100-8142-c61503f6c587'
BETA = '3e42b9fe-4535-43ec-91fe-eb06a501aa97'


class AntigravityHookTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix='peer-agy-')
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.state = self.workspace / 'state'
        self.config = self.workspace / '.agents'
        self.config.mkdir()
        (self.config / 'hostname').write_text('fixture\n')
        checkout = self.workspace / '.local/share'
        checkout.mkdir(parents=True)
        (checkout / 'peer').symlink_to(REPO, target_is_directory=True)
        self.env = {
            'HOME': temp.name, 'PATH': f'{Path(sys.executable).parent}:/usr/bin:/bin',
            'PEER_STATE': str(self.state), 'PEER_CONFIG': str(self.config),
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.sender = self.workspace / 'sender'
        self.box(self.sender, 'join', 'fixture-sender', '--kind', 'agy')
        example = json.loads((REPO / 'examples/agy/hooks.json').read_text())
        hook, = example['peer-mailbox']['PreInvocation']
        self.hook = hook['command']

    def cli(self, words: list[str], raw: str = '') -> dict:
        proc = subprocess.run(words, input=raw, env=self.env, cwd=self.config,
                              text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, '')
        return json.loads(proc.stdout)

    def fire(self, sid: str, event: str = 'PreInvocation', invocation: int = 1) -> dict:
        raw = {
            'conversationId': sid, 'workspacePaths': [str(self.workspace)],
            'transcriptPath': str(self.workspace / '.gemini/antigravity-cli/transcript.jsonl'),
            'artifactDirectoryPath': str(self.workspace / '.gemini/antigravity-cli/artifacts'),
            'modelName': 'auto', 'lastUserInput': 'Inspect the fixture',
            'hookEventName': event, 'cwd': str(self.workspace),
        }
        if event == 'Stop':
            raw.update(executionNum=1, terminationReason='NO_TOOL_CALL')
        else:
            raw.update(invocationNum=invocation, initialNumSteps=10)
        return self.cli(['/bin/sh', '-c', self.hook], json.dumps(raw))

    def identity(self, sid: str) -> Path:
        return self.state / 'agy-hooks' / sid / 'identity'

    def box(self, identity: Path, action: str, *args: str) -> dict:
        return self.cli([sys.executable, str(REPO / 'bin/peer'), 'mailbox',
                         action, '--identity', str(identity), *args])

    def send(self, sid: str, body: str) -> str:
        return self.box(self.sender, 'say', f'agy-{sid}@fixture', body)['id']

    def test_offer_stays_pending_until_ack_and_reply_commands_work(self) -> None:
        self.assertEqual(self.fire(ALPHA), {})
        mid = self.send(ALPHA, 'Local synthetic mail')

        step, = self.fire(ALPHA)['injectSteps']
        lines = step['userMessage'].splitlines()
        self.assertEqual(json.loads(lines[1]), {
            'id': mid, 'from_peer': 'fixture-sender@fixture', 'body': 'Local synthetic mail',
        })
        inbox = lines[2].partition(': ')[2]
        ack = lines[3].partition(': ')[2]
        reply = lines[4].partition(': ')[2].replace("'YOUR REPLY'", "'Fixture reply'")
        pending, = self.cli(['/bin/sh', '-c', inbox])['messages']
        self.assertEqual(pending['id'], mid)
        self.assertEqual(self.fire(ALPHA, invocation=2), {})
        self.assertEqual(self.cli(['/bin/sh', '-c', ack])['stage'], 'delivered')
        self.assertEqual(self.cli(['/bin/sh', '-c', inbox]), {'messages': []})
        self.cli(['/bin/sh', '-c', reply])
        returned, = self.box(self.sender, 'inbox')['messages']
        self.assertEqual((returned['sender']['name'], returned['body']), (f'agy-{ALPHA}', 'Fixture reply'))

    def test_stop_and_another_conversation_cannot_offer_unread_mail(self) -> None:
        self.assertEqual(self.fire(ALPHA), {})
        mid = self.send(ALPHA, 'Only for alpha')

        self.assertEqual(self.fire(ALPHA, 'Stop'), {})
        self.assertEqual(self.fire(BETA), {})
        self.assertEqual(self.box(self.identity(BETA), 'inbox'), {'messages': []})
        step, = self.fire(ALPHA, invocation=2)['injectSteps']
        self.assertEqual(json.loads(step['userMessage'].splitlines()[1])['id'], mid)
        self.assertEqual(self.fire(ALPHA, 'Stop'), {})
        self.assertEqual(self.fire(ALPHA, invocation=3), {})

    def test_oversized_body_remains_available_by_pull(self) -> None:
        self.fire(ALPHA)
        body = 'x' * 5000
        mid = self.send(ALPHA, body)

        step, = self.fire(ALPHA)['injectSteps']
        self.assertEqual(json.loads(step['userMessage'].splitlines()[1]), {
            'id': mid, 'from_peer': 'fixture-sender@fixture', 'body_available_in_inbox': True,
        })
        message, = self.box(self.identity(ALPHA), 'inbox')['messages']
        self.assertEqual(message['body'], body)

    def test_invalid_conversation_cannot_create_a_mailbox(self) -> None:
        for sid in ('', '../not-a-conversation'):
            with self.subTest(sid=sid):
                self.assertEqual(self.fire(sid), {})
        self.assertFalse((self.state / 'agy-hooks').exists())


if __name__ == '__main__':
    unittest.main()
