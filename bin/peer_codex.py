"""Observe the private app-server owned by one peer-session launcher."""
import os
from pathlib import Path
import time
from peer_core import alive, claim_name, hold_fields, root, host, pane_label, lock, path, process, read, record_turn_failure, session_key, target, write
from peer_transport import CodexClient


def prepare_resume(endpoint, thread):
    """Set a thread to run without approvals before a TUI resumes it through this server. A TUI attached with
    --remote cannot override a thread's stored policy (Codex refuses the flag there), so an explicit unattended
    resume is applied here, to that thread only. Model and effort arguments stay with the TUI."""
    try:
        with CodexClient(endpoint) as client:
            # This connection only sets policy; the TUI loads the conversation.
            # Fetching turns here can exceed the transport limit on long threads.
            client.call('thread/resume', {'threadId': thread, 'approvalPolicy': 'never',
                                          'sandbox': 'danger-full-access', 'excludeTurns': True})
    except Exception as error:
        # Never let this keep the agent from starting. A long thread's reply can exceed the frame limit, but the
        # server applied the policy before replying; any other failure only means the thread keeps its stored
        # policy and may ask for approval.
        import sys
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


def watch(server, endpoint, stopped):
    touched = 0
    while not stopped.is_set() and server.poll() is None:
        try:
            with CodexClient(endpoint) as client:
                while not stopped.is_set() and server.poll() is None:
                    touched = keep_fresh(endpoint, touched)
                    for sid in client.call('thread/loaded/list', {}).get('data', []):
                        thread = client.call('thread/read', {'threadId': sid})['thread']
                        # The TUI also loads ephemeral helper threads (no rollout file). Naming them
                        # took PEER_NAME-2 and replies left under the wrong name.
                        if thread.get('parentThreadId') or thread.get('ephemeral'):
                            continue
                        ident = session_key('codex', sid)
                        status = thread['status']
                        flags = status.get('activeFlags') or []
                        state = {'idle':'idle','active':'working','systemError':'error','notLoaded':'gone'}.get(status['type'], 'unknown')
                        if flags:
                            state = 'blocked'
                        file = path('sessions', ident)
                        before = read(file).get('state')
                        # A turn just ended, or the thread just entered an error: ask how. Polling only at these
                        # moments keeps the 0.3 s loop cheap.
                        failed, why = False, None
                        if before != state and (before == 'working' or state == 'error') and state != 'working':
                            failed, why = last_turn(client, sid)
                        with lock(file, .02):
                            previous = read(file)
                            # PEER_NAME comes from peer spawn; otherwise name it the way the hook would.
                            name = previous.get('name') or claim_name(ident, os.environ.get('PEER_NAME') or pane_label()
                                                                      or (Path(thread['cwd']).name or 'agent')[:45] + '-codex')
                            name = reclaim_sm_name(ident, name, previous)
                            now = time.time()
                            finished = before == 'working' and state == 'idle' and not failed
                            if failed:
                                state = 'error'
                            row = dict(id=ident, session=sid, kind='codex', name=name, host=host(),
                                       cwd=thread['cwd'], title=thread.get('name'), target=target(), process=process(server.pid), transcript=thread.get('path'),
                                       state=state, turn_ok_at=now if finished else previous.get('turn_ok_at'),
                                       reason=','.join(flags) or why or (previous.get('reason') if state == previous.get('state') == 'error' else None) or 'app-server',
                                       since=previous.get('since', now) if previous.get('state') == state else now,
                                       observed=now, codex_socket=endpoint, codex_home=os.environ.get('CODEX_HOME', str(Path.home()/'.codex')),
                                       tmux_socket=os.environ.get('TMUX','').split(',')[0], **hold_fields())
                            # This row is rewritten every 0.3 s. Losing `chosen` let the next hook put PEER_NAME back
                            # over a name set with `peer name`.
                            row.update({k: previous[k] for k in ('named', 'chosen', 'fine_named') if previous.get(k)})
                            write(file, row)
                            if failed:
                                record_turn_failure(row)
                        if failed:
                            from peer_delivery import start_worker
                            start_worker()
                    stopped.wait(.3)
        except Exception:
            stopped.wait(.5)
