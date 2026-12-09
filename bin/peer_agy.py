"""Managed Antigravity text client; no stock TUI, auth UI, or permission approvals."""

import argparse
import asyncio
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Final, Optional, Sequence

from peer_agy_acp import ACPError, FRAME_LIMIT, Message, Wire, fields, result, text, visible
from peer_core import alive, config, launcher, lock, path, read, root, valid_name

BIN: Final = Path(__file__).resolve().parent
STDIN_LIMIT: Final = 64 * 1024
# A legal body can grow sixfold under JSON escaping, plus its peer envelope.
SOCKET_LIMIT: Final = 512 * 1024
UUID: Final = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def conversation(value: str) -> str:
    sid = value.lower()
    if not UUID.fullmatch(sid):
        raise ACPError('expected an agy conversation UUID')
    return sid


@dataclass(frozen=True)
class Endpoint:
    name: str
    sid: str
    address: Path

    def register(self, event: str) -> Message:
        # The CLI verifies that the endpoint owner really is its parent. The
        # bridge owns the listener; its one ACP child shares that same ancestry.
        cmd = [sys.executable, str(BIN / 'peer'), 'adapter', event, '--json', '--kind', 'agy',
               '--session', self.sid, '--name', self.name, '--pid', str(os.getpid()),
               '--socket', str(self.address)]
        response = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
        if response.returncode:
            raise ACPError(visible(response.stderr.strip()) or f'peer adapter {event} failed')
        return fields(json.loads(response.stdout))


class Bridge:
    """One outstanding prompt. Busy mail stays in peer's existing retry queue."""

    def __init__(self, wire: Wire, endpoint: Endpoint, first: str = '', skip_permissions: bool = False) -> None:
        self.wire = wire
        self.skip_permissions = skip_permissions
        self.first = first
        self.endpoint = endpoint
        self.ready = False
        self.turn = 0
        self.replied = False
        self.line = bytearray()

    def start(self, prompt: str) -> str:
        if not self.ready or self.wire.writer.is_closing():
            return 'agy session is not ready'
        if self.turn:
            return 'agy is working; try again when idle'
        if not prompt.strip():
            return 'empty prompt'
        try:
            self.endpoint.register('working')
        except (ACPError, OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        self.replied = False
        self.turn = self.wire.request('session/prompt', {
            'sessionId': self.endpoint.sid, 'prompt': [{'type': 'text', 'text': prompt}],
        })
        print(f'\n[agy: prompt]\n{visible(prompt)}\n[agy: reply]', flush=True)
        return ''

    async def receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), 2)
                if not raw.endswith(b'\n'):
                    raise ValueError('incomplete frame')
                request = fields(json.loads(raw))
                if request.get('session') != self.endpoint.sid or not text(request.get('id')):
                    raise ValueError('wrong conversation or missing message id')
                refused = self.start(text(request.get('text')))
            except (UnicodeError, ValueError, asyncio.TimeoutError):
                refused = 'invalid agy delivery (expected one framed message for this conversation)'
            if not refused:
                # After writing a prompt, an I/O failure must NOT advertise a
                # safe retry. Peer treats a missing ACK after write as uncertain.
                await asyncio.wait_for(self.wire.writer.drain(), 1)
            reply = {'ok': False, 'error': refused} if refused else {'ok': True, 'mode': 'start'}
            writer.write(json.dumps(reply).encode() + b'\n')
            await writer.drain()
        except (OSError, asyncio.TimeoutError):
            return
        finally:
            writer.close()

    def stdin(self, fd: int) -> None:
        try:
            data = os.read(fd, 4096)
        except OSError:
            data = b''
        if not data:
            asyncio.get_running_loop().remove_reader(fd)
            return  # Closing stdin does not retire the peer endpoint.
        self.line.extend(data)
        while b'\n' in self.line:
            end = self.line.index(b'\n')
            if end > STDIN_LIMIT:
                print('[agy: stdin line too long; stdin disabled]', flush=True)
                asyncio.get_running_loop().remove_reader(fd)
                return
            prompt = self.line[:end].decode(errors='replace').rstrip('\r')
            del self.line[:end + 1]
            if prompt.strip() and (refused := self.start(prompt)):
                print(f'[agy: {refused}]', flush=True)
        if len(self.line) > STDIN_LIMIT:
            print('[agy: stdin line too long; stdin disabled]', flush=True)
            asyncio.get_running_loop().remove_reader(fd)

    async def updates(self) -> None:
        while True:
            msg = await self.wire.read()
            if 'method' in msg:
                if 'id' in msg:
                    self.wire.answer_request(msg)
                elif self.turn and msg.get('method') == 'session/update':
                    params = fields(msg.get('params'))
                    update = fields(params.get('update'))
                    content = fields(update.get('content'))
                    if (params.get('sessionId') == self.endpoint.sid
                            and update.get('sessionUpdate') == 'agent_message_chunk'
                            and content.get('type') == 'text'):
                        chunk = visible(text(content.get('text')))
                        print(chunk, end='', flush=True)
                        self.replied |= bool(chunk.strip())
            elif self.turn and msg.get('id') == self.turn:
                try:
                    stop = visible(text(result(msg).get('stopReason'))) or 'unknown'
                    detail = f'{stop}; model text {"received" if self.replied else "not received"}'
                except ACPError as exc:
                    detail = f'prompt failed: {exc}'
                self.endpoint.register('idle')
                self.turn = 0
                print(f'\n[agy: {detail}; idle]', flush=True)


async def serve(bridge: Bridge) -> None:
    endpoint = bridge.endpoint
    server = await asyncio.start_unix_server(bridge.receive, path=endpoint.address, limit=SOCKET_LIMIT)
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()
    async with server:
        row = endpoint.register('start')
        try:
            if row.get('name') != endpoint.name:
                raise ACPError(f'conversation is registered under a different peer name: {row.get("name")}')
            bridge.ready = True
            # /dev/null and regular files need not be selectable on every OS.
            try:
                loop.add_reader(fd, bridge.stdin, fd)
            except OSError:
                pass
            print(f'[agy: {endpoint.name} | conversation {endpoint.sid} | idle]\n'
                  'Type a message and press Enter. Managed text mode: no TUI commands; ' + (
                      'agy approves its own tools (permissions skipped).' if bridge.skip_permissions
                      else 'permission requests are cancelled.'),
                  flush=True)
            if bridge.first and (refused := bridge.start(bridge.first)):
                print(f'[agy: {refused}]', flush=True)
            await bridge.updates()
        finally:
            bridge.ready = False
            loop.remove_reader(fd)
            try:
                endpoint.register('stop')
            except (ACPError, OSError, subprocess.TimeoutExpired) as exc:
                print(f'peer: agy unregister: {exc}', file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Launch:
    name: str
    sid: str
    sandbox: bool
    # Both default to the public behaviour: no model switch, and permission requests are cancelled (a person who
    # runs `peer run agy` by hand opts in). sm passes --dangerously-skip-permissions for the agents it spawns,
    # since nobody sits at their screen to approve.
    model: str = ''
    skip_permissions: bool = False
    prompt: str = ''


async def select_model(wire: Wire, sid: str, model: str, available: Message) -> None:
    """Switch the ACP session to MODEL (an ID from `agy models`) before its first turn. The session starts on the
    agent's own default, which is not the CLI's, so a worker that was asked for a model must say so here."""
    try:
        await wire.setup('session/set_model', {'sessionId': sid, 'modelId': model})
    except ACPError as exc:
        known = [text(fields(m).get('modelId')) for m in available.get('availableModels') or [] if isinstance(m, dict)]
        raise ACPError(f'agy could not use model {model}: {exc}' + (f' (available: {", ".join(known)})' if known else ''))


async def managed(options: Launch) -> None:
    cwd = str(Path.cwd())
    env = dict(os.environ, PEER_STATE=str(root().absolute()), PEER_CONFIG=str(config().absolute()),
               PEER_BIN=str(BIN), PEER_LAUNCHED='1')
    env.pop('PEER_SELF', None)  # A caller's conversation is not this child’s identity.
    env['PATH'] = os.pathsep.join([str(BIN), env.get('PATH', os.defpath), str(Path.home() / '.local/bin')])
    command = launcher('agy') + ['acp'] + (['--sandbox'] if options.sandbox else []) \
        + (['--dangerously-skip-permissions'] if options.skip_permissions else [])
    child = await asyncio.create_subprocess_exec(*command, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE,
                                                 stdout=asyncio.subprocess.PIPE, limit=FRAME_LIMIT)
    try:
        wire = Wire(child)
        initialized = await wire.setup('initialize', {'protocolVersion': 1, 'clientCapabilities': {}})
        if initialized.get('protocolVersion') != 1:
            raise ACPError('agy did not negotiate ACP v1')
        params: Message = {'cwd': cwd, 'mcpServers': []}
        sid = options.sid
        if sid:
            if fields(initialized.get('agentCapabilities')).get('loadSession') is not True:
                raise ACPError('this agy does not support ACP conversation loading')
            loaded = await wire.setup('session/load', dict(params, sessionId=sid))
            if loaded.get('sessionId', sid) != sid:
                raise ACPError('agy loaded a different conversation')
            available = fields(loaded.get('models'))
        else:
            created = await wire.setup('session/new', params)
            sid = conversation(text(created.get('sessionId')))
            available = fields(created.get('models'))
        if options.model:
            await select_model(wire, sid, options.model, available)
        # macOS has a 104-byte AF_UNIX path limit. The adapter verifies 0700.
        with tempfile.TemporaryDirectory(prefix='peer-agy-', dir='/tmp') as temp:
            await serve(Bridge(wire, Endpoint(options.name, sid, Path(temp) / 'input'), options.prompt, options.skip_permissions))
    finally:
        if child.returncode is None:
            try:
                child.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(child.wait(), 3)
            except asyncio.TimeoutError:
                child.kill()
                await child.wait()


async def supervise(options: Launch) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(managed(options))
    signals = (signal.SIGTERM, signal.SIGHUP)
    previous = {sig: signal.getsignal(sig) for sig in signals}
    for sig in signals:
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        return
    finally:
        for sig, handler in previous.items():
            loop.remove_signal_handler(sig)
            signal.signal(sig, handler)


def tui() -> Optional[Path]:
    """agy-tui, the full-screen client, when it is installed beside peer and a person's terminal is on both ends.
    PEER_AGY_TUI=0 keeps this text client; PEER_AGY_TUI=/path picks another build."""
    choice = os.environ.get('PEER_AGY_TUI', '')
    if choice == '0' or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    exe = Path(choice) if choice else BIN / 'agy-tui'
    return exe if exe.is_file() and os.access(exe, os.X_OK) else None


def claim(sid: str) -> int:
    """The resume lock as peer_core.lock takes it, but kept open across exec: agy-tui holds it while it lives."""
    file = path('agy-load', sid)
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(file.with_suffix('.lock'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    end = time.monotonic() + .02
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                os.close(fd)
                raise TimeoutError('peer state busy; try again')
            time.sleep(.002)
    if alive(read(path('sessions', 'agy:' + sid))):
        os.close(fd)
        raise ACPError('this agy conversation already has a live peer owner')
    os.set_inheritable(fd, True)
    return fd


def run(args: Sequence[str]) -> int:
    """Run the dedicated ACP conversation with working directory inherited from the holder."""
    parser = argparse.ArgumentParser(prog='peer run agy', description=__doc__, allow_abbrev=False)
    parser.add_argument('-r', '--resume', '--conversation', dest='conversation', default='',
                        help='load this agy conversation UUID instead of creating one')
    parser.add_argument('--sandbox', action='store_true', help='enable the official ACP sandbox flag')
    parser.add_argument('--dangerously-skip-permissions', dest='skip_permissions', action='store_true',
                        help='let agy approve its own file writes and commands (default: every request is cancelled)')
    parser.add_argument('-m', '--model', default='', help='model ID from `agy models` (default: the ACP default)')
    parser.add_argument('prompt', nargs='*', help='first message, sent once the session is ready')
    try:
        parsed = parser.parse_args(args)
        name = valid_name(os.environ.get('PEER_NAME', ''))
        sid = conversation(parsed.conversation) if parsed.conversation else ''
        options = Launch(name, sid, parsed.sandbox, parsed.model, parsed.skip_permissions, ' '.join(parsed.prompt))
        if exe := tui():
            env = dict(os.environ, PEER_BIN=str(BIN))
            if sid:
                # agy-tui marks it close-on-exec first, so agy and what agy starts never hold it.
                env['PEER_AGY_LOCK_FD'] = str(claim(sid))
            os.execve(exe, [str(exe), *args], env)
        if sid:
            # Claim before load, not only at adapter registration, so two
            # concurrent resume launches cannot both load the same UUID.
            with lock(path('agy-load', sid), .02):
                if alive(read(path('sessions', 'agy:' + sid))):
                    raise ACPError('this agy conversation already has a live peer owner')
                asyncio.run(supervise(options))
        else:
            asyncio.run(supervise(options))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, asyncio.TimeoutError, subprocess.TimeoutExpired) as exc:
        print(f'peer: agy: {exc or "ACP startup timed out"}', file=sys.stderr, flush=True)
        return 1
    return 0
