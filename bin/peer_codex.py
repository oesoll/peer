"""Observe the private app-server owned by one peer-session launcher."""
from collections import deque
from contextlib import nullcontext
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
from peer_core import alive, claim_name, hold_fields, root, host, pane_label, lock, path, process, read, record_turn_failure, session_key, target, write
from peer_transport import CodexClient, RPCError


UNATTENDED_POLICY = {'approvalPolicy': 'never', 'sandbox': 'danger-full-access'}
BYPASS_ARG = '--dangerously-bypass-approvals-and-sandbox'


def prepare_resume(endpoint, thread):
    """Set a thread to run without approvals before a TUI resumes it through this server. A TUI attached with
    --remote cannot override a thread's stored policy (Codex refuses the flag there), so an explicit unattended
    resume is applied here, to that thread only. Model and effort arguments stay with the TUI."""
    try:
        with CodexClient(endpoint) as client:
            # This connection only sets policy; the TUI loads the conversation.
            # Fetching turns here can exceed the transport limit on long threads.
            client.call('thread/resume', {'threadId': thread, 'excludeTurns': True, **UNATTENDED_POLICY})
    except Exception as error:
        # Never let this keep the agent from starting. A long thread's reply can exceed the frame limit, but the
        # server applied the policy before replying; any other failure only means the thread keeps its stored
        # policy and may ask for approval.
        print('peer: could not pre-set the unattended policy (%s); resuming anyway' % error, file=sys.stderr)


def last_turn(client, sid):
    """How the newest turn ended: (failed?, why). A failed turn leaves the thread in systemError or plain idle."""
    turns = client.call('thread/turns/list', {'threadId': sid, 'limit': 1, 'itemsView': 'notLoaded'}).get('data') or []
    if not turns or turns[0].get('status') != 'failed':
        return False, None
    error = turns[0].get('error') or {}
    return True, ' '.join((error.get('message') or error.get('codexErrorInfo') or 'turn-failed').split())[:300]


def reclaim_sm_name(ident, name, previous):
    """The name sm gave this session, once whoever held it has ended. A Codex first opens an empty conversation and
    starts the real one later (after a login, a stop and resume), so the real one registered while an ended
    conversation still held the name and stayed NAME-3; mail for NAME went to the ended one for good (11/25
    fishing-codex-4). Asked on every look, so it only claims when the holder has really gone."""
    wanted = os.environ.get('PEER_NAME')
    if not wanted or name == wanted or previous.get('chosen'):
        return name
    owner = read(root() / 'names.json').get(wanted)
    if owner and owner != ident:
        row = read(path('sessions', owner))
        if row and alive(row) and row.get('state') != 'gone':
            return name
    try:
        return claim_name(ident, wanted, rename=True)
    except ValueError:
        return name


# Age-based /tmp cleaners (a tmpfs sweep, systemd-tmpfiles, macOS's daily clean) delete a socket nobody modifies. The
# app-server keeps listening on the deleted path and mail to it fails until a restart, which a Codex idle for half a
# day met on a machine that sweeps /tmp every 12 h. Touching it now and then keeps it young.
TOUCH_EVERY = 600


def keep_fresh(endpoint, touched):
    if time.time() - touched < TOUCH_EVERY:
        return touched
    try:
        os.utime(endpoint)
    except OSError:
        pass
    return time.time()


# How often to look. A turn in progress is watched closely (its end delivers waiting mail and tells a waiting lead);
# a Codex that sits idle is looked at less. Thirty idle Codex polled at 0.3 s each, and rewrote their rows each time,
# took about a fifth of the Mac's CPU while nothing happened (12/01 sm feedback). Idle → working shows up within IDLE_POLL.
BUSY_POLL, IDLE_POLL, SETTLE = .3, 2.0, 15
HEARTBEAT = 30  # an unchanged row is still rewritten this often, so `observed` says it is alive


def poll_interval(states, changed, now):
    """BUSY_POLL while any thread works or waits on its user, or just changed; otherwise IDLE_POLL."""
    if any(s in ('working', 'blocked') for s in states) or now - changed < SETTLE:
        return BUSY_POLL
    return IDLE_POLL


def unchanged(previous, row, now):
    """Nothing but the time of the look differs from what is on disk, and that was written recently."""
    same = {k: v for k, v in row.items() if k != 'observed'} == {k: v for k, v in previous.items() if k != 'observed'}
    return same and now - (previous.get('observed') or 0) < HEARTBEAT


def loaded_threads(client):
    for sid in client.call('thread/loaded/list', {}).get('data', []):
        thread = client.call('thread/read', {'threadId': sid})['thread']
        # The TUI also loads ephemeral helper threads (e.g. title generation).
        if not (thread.get('parentThreadId') or thread.get('ephemeral')):
            yield thread


def thread_state(thread):
    status = thread['status']
    if status.get('activeFlags'):
        return 'blocked'
    return {'idle': 'idle', 'active': 'working', 'systemError': 'error', 'notLoaded': 'gone'}.get(status['type'], 'unknown')


def observe_thread(client, thread, state, server, endpoint, unattended, native=False, holder_busy=None):
    sid = thread['id']
    ident = session_key('codex', sid)
    file = path('sessions', ident)
    before = read(file).get('state')
    failed, why = False, None
    if before != state and (before in ('working', 'blocked') or state == 'error'
                            or (native and before is None and state == 'idle')) and state != 'working':
        try:
            failed, why = last_turn(client, sid)
        except RPCError as error:
            # Legacy rollouts can still be resumed, but their server may not expose turn paging.
            if 'not supported' not in str(error):
                raise
    with lock(file, .02):
        previous = read(file)
        wanted = os.environ.get('PEER_NAME')
        proc = process(server.pid)
        name = previous.get('name')
        if holder_busy is not None and wanted and name != wanted and not previous.get('chosen'):
            name = claim_name(ident, wanted, rename=True, process=proc, replacing=True)
        elif not name:
            base = (wanted[:55] + '-2' if native and wanted else wanted) or pane_label() \
                or (Path(thread['cwd']).name or 'agent')[:45] + '-codex'
            name = claim_name(ident, base)
        if not native:
            name = reclaim_sm_name(ident, name, previous)
        now = time.time()
        finished = before in ('working', 'blocked') and state == 'idle' and not failed
        if failed:
            state = 'error'
        row = dict(id=ident, session=sid, kind='codex', name=name, host=host(),
                   cwd=thread['cwd'], title=thread.get('name'), target=target(), process=proc, transcript=thread.get('path'),
                   state=state, turn_ok_at=now if finished else previous.get('turn_ok_at'),
                   reason=','.join(thread['status'].get('activeFlags') or []) or why
                   or (previous.get('reason') if state == previous.get('state') == 'error' else None) or 'app-server',
                   since=previous.get('since', now) if previous.get('state') == state else now,
                   observed=now, codex_socket=endpoint, codex_home=os.environ.get('CODEX_HOME', str(Path.home()/'.codex')),
                   unattended=unattended, tmux_socket=os.environ.get('TMUX', '').split(',')[0], **hold_fields())
        if holder_busy is not None:
            row['holder_busy'] = holder_busy
        row.update({k: previous[k] for k in ('named', 'chosen', 'fine_named') if previous.get(k)})
        if not unchanged(previous, row, now):
            write(file, row)
        if failed:
            record_turn_failure(row)
    if failed:
        from peer_delivery import start_worker
        start_worker()
    return previous.get('state') != state


def watch(server, endpoint, stopped, unattended=False, native=None, initial_client=None):
    """unattended: this Codex was started without approvals (-y). The row says so, and mail starts its turns with that
    policy: a thread the TUI opens itself after a remote resume (/new, a new conversation) takes the TUI's own default
    instead, asks before every command and sits on that screen with nobody to answer (12/04)."""
    touched = 0
    changed = time.monotonic()
    while not stopped.is_set() and server.poll() is None:
        try:
            connection = initial_client
            initial_client = None
            with (nullcontext(connection) if connection else CodexClient(endpoint)) as client:
                if native and not connection and native.current:
                    # Restore the host's subscription if its watch connection dropped.
                    client.call('thread/resume', {'threadId': native.current, 'excludeTurns': True})
                while not stopped.is_set() and server.poll() is None:
                    touched = keep_fresh(endpoint, touched)
                    if native:
                        states, changed_state = native.observe(client, server)
                        if changed_state:
                            changed = time.monotonic()
                    else:
                        states = []
                        for thread in loaded_threads(client):
                            state = thread_state(thread)
                            states.append(state)
                            if observe_thread(client, thread, state, server, endpoint, unattended):
                                changed = time.monotonic()
                    stopped.wait(poll_interval(states, changed, time.monotonic()))
        except Exception:
            if connection:
                connection.close()
            stopped.wait(.5)


class HostLaunch(NamedTuple):
    thread: str
    prompt: str
    model: str
    effort: str
    config: list
    viewer: list


def thread_order(thread):
    return (thread.get('createdAt') or 0, thread['id'])


def has_rollout(thread):
    """The thread's record is on disk and no longer empty: Codex makes the file first and writes to it a moment later."""
    try:
        return bool(thread.get('path')) and Path(thread['path']).stat().st_size > 0
    except OSError:
        return False


class NativeCodex:
    def __init__(self, directory, launch):
        self.directory = directory
        self.endpoint = str(directory / 'codex.sock')
        self.ready = directory / 'ready'
        self.launch = launch
        self.current = launch.thread
        self.started = int(time.time())
        self.order = (0, '')
        self.published = None

    def initialize(self, client, server, stopped, first):
        selected = dict(UNATTENDED_POLICY)
        if first and self.launch.model:
            selected['model'] = self.launch.model
        if first and self.launch.effort:
            selected['config'] = {'model_reasoning_effort': self.launch.effort}
        if self.current:
            result = client.call('thread/resume', dict(selected, threadId=self.current, excludeTurns=True))
        elif first and self.launch.prompt:
            result = client.call('thread/start', dict(selected, cwd=os.getcwd(), historyMode='paginated'))
            self.current = result['thread']['id']
        else:
            self.publish()
            return
        thread = result['thread']
        self.order = thread_order(thread)
        until = time.monotonic() + 10
        if first and self.launch.prompt:
            client.call('turn/start', {'threadId': self.current, 'input': [{'type': 'text', 'text': self.launch.prompt}]})
            while not has_rollout(thread) and server.poll() is None and not stopped.wait(.05):
                if time.monotonic() >= until:
                    raise RuntimeError('Codex did not save the opening turn')
        while not stopped.is_set():
            try:
                self.observe(client, server)
            except RPCError:
                # The server cannot read a thread back before its record's first line is written ("rollout … is empty"),
                # and giving up on that ended an agent whose opening turn was already running (12/10 sm feedback).
                if server.poll() is not None or time.monotonic() >= until:
                    raise
                stopped.wait(.05)
                continue
            if self.published != self.current:
                raise RuntimeError('Codex did not load the initial thread')
            break

    def publish(self):
        viewer = ['resume', self.current] if self.current else [*self.launch.viewer, BYPASS_ARG]
        if self.current:
            temp = self.directory / 'thread.tmp'
            temp.write_text(self.current + '\n')
            temp.replace(self.directory / 'thread')
        write(self.ready, dict(thread=self.current, blank=self.current is None, socket=self.endpoint, viewer=viewer))
        self.published = self.current

    def observe(self, client, server):
        threads = list(loaded_threads(client))
        # A provisional /new has a prospective rollout path even before the
        # first turn. An already-loaded older thread never takes over by use.
        durable = [t for t in threads if t['id'] == self.current or has_rollout(t)]
        candidates = [t for t in durable
                      if thread_order(t)[0] >= self.started and thread_order(t) > self.order]
        if candidates:
            primary = max(candidates, key=thread_order)
            client.call('thread/resume', {'threadId': primary['id'], 'excludeTurns': True})
            self.current = primary['id']
            self.order = thread_order(primary)
        live_ids = {t['id'] for t in durable}
        states = [thread_state(t) for t in threads]
        busy = any(t['id'] != self.current and s in ('working', 'blocked') for t, s in zip(threads, states))
        changed = False
        # Claim the canonical name before refreshing the former owner's row,
        # which hand_over_sm_name briefly marks gone during the transfer.
        for thread in sorted(durable, key=lambda t: t['id'] != self.current):
            holder_busy = busy if thread['id'] == self.current else None
            changed |= observe_thread(client, thread, thread_state(thread), server, self.endpoint,
                                      True, native=True, holder_busy=holder_busy)
        if self.current in live_ids and (self.current != self.published or not self.ready.is_file()):
            self.publish()
        return states, changed


def stop_app_server(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    # On older Node, Codex runs below an npm launcher. If that wrapper died,
    # the native process can remain in our group even though the Popen ended.
    group = os.getpgrp()
    if group == os.getpid():
        members = subprocess.run(['ps', '-axo', 'pid=,pgid='], capture_output=True, text=True, check=True, timeout=2)
        for line in members.stdout.splitlines():
            pid, pgid = map(int, line.split())
            if pgid == group and pid != group:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def clear_orphan(directory):
    # Normally the holder reaps the old group. When both the holder and
    # host died, verify the saved process and group before signaling it.
    saved = read(directory / 'server.json')
    pid, group = saved.get('pid'), saved.get('group')
    if not (isinstance(pid, int) and pid > 1 and isinstance(group, int) and group > 1):
        return
    actual = process(pid)
    if not actual or actual['start'] != saved.get('start'):
        return
    try:
        if group != os.getpgrp() and os.getpgid(pid) == group:
            os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass


def app_server_error(log, message):
    log.seek(max(0, log.seek(0, os.SEEK_END) - 16384))
    lines = log.read().decode(errors='replace').strip().splitlines()
    return message + (': ' + lines[-1] if lines else '')


def run_host(launch, env, binary):
    hold = os.environ.get('PEER_HOLD_SOCK')
    if not hold:
        raise ValueError('native Codex needs PEER_HOLD_SOCK')
    hold = Path(hold)
    directory = hold.with_suffix('.d')
    error_file = hold.with_suffix('.error')
    native = NativeCodex(directory, launch)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGHUP, lambda *_: stopped.set())
    first = True
    restarts = deque()
    try:
        error_file.unlink(missing_ok=True)
        limit = 104 if sys.platform == 'darwin' else 108
        if len(os.fsencode(native.endpoint)) >= limit:
            raise ValueError('Codex Unix socket path is too long: ' + native.endpoint)
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        clear_orphan(directory)
        command = [binary, 'app-server', '--listen', 'unix://' + native.endpoint] + launch.config + [
            '-c', 'approval_policy="never"', '-c', 'sandbox_mode="danger-full-access"',
        ]
        while not stopped.is_set():
            native.ready.unlink(missing_ok=True)
            Path(native.endpoint).unlink(missing_ok=True)
            with tempfile.TemporaryFile(dir=directory) as log:
                server = subprocess.Popen(command, env=dict(env, PEER_CODEX_SOCKET=native.endpoint),
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
                try:
                    identity = process(server.pid)
                    if identity and os.getpgrp() == os.getpid():
                        write(directory / 'server.json', dict(identity, group=os.getpgrp()))
                    until = time.monotonic() + 10
                    while not Path(native.endpoint).is_socket():
                        if stopped.wait(.05):
                            return 0
                        if server.poll() is not None or time.monotonic() >= until:
                            raise RuntimeError(app_server_error(log, 'Codex app-server failed to start'))
                    with CodexClient(native.endpoint) as client:
                        native.initialize(client, server, stopped, first)
                        watch(server, native.endpoint, stopped, unattended=True, native=native, initial_client=client)
                    if stopped.is_set():
                        return 0
                    error = app_server_error(log, 'Codex app-server exited (%s)' % server.poll())
                finally:
                    native.ready.unlink(missing_ok=True)
                    stop_app_server(server)
            now = time.monotonic()
            while restarts and now - restarts[0] >= 60:
                restarts.popleft()
            if len(restarts) == 3:
                raise RuntimeError(error + '; restarted three times in 60 seconds')
            print(error + '; restarting', file=sys.stderr, flush=True)
            restarts.append(now)
            first = False
    except (OSError, RuntimeError, RPCError, ValueError, subprocess.SubprocessError) as error:
        if stopped.is_set():
            return 0
        message = 'peer: ' + str(error)
        print(message, file=sys.stderr, flush=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=hold.parent, delete=False) as log:
            log.write(message + '\n')
        os.replace(log.name, error_file)
        return 1
    finally:
        if directory.is_dir():
            shutil.rmtree(directory)
    return 0
