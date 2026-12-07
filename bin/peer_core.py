"""Peer identity and local state. Hook-safe: kernel reads and small atomic files only."""
import contextlib
import ctypes
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

@functools.lru_cache(maxsize=1)
def darwin_proc_pidinfo():
    return ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidinfo


def process(pid):
    """PID + kernel start time prevents stale observations after PID reuse."""
    try:
        if sys.platform == 'darwin':
            buf = ctypes.create_string_buffer(136)
            if darwin_proc_pidinfo()(int(pid), 3, 0, buf, 136) != 136:
                return None
            data = buf.raw
            return {'pid': int(pid), 'parent': struct.unpack_from('I', data, 16)[0],
                    'start': list(struct.unpack_from('QQ', data, 120)),
                    'name': data[48:64].split(b'\0')[0].decode(errors='replace')}
        data = Path('/proc/%s/stat' % pid).read_text()
        name, rest = data.split('(', 1)[1].rsplit(')', 1)
        fields = rest.split()
        return {'pid': int(pid), 'parent': int(fields[1]), 'start': fields[19], 'name': name}
    except (OSError, ValueError):
        return None


def ancestry():
    rows = []
    pid = os.getppid()
    for _ in range(32):
        row = process(pid)
        if not row or pid <= 1:
            break
        rows.append(row)
        pid = row['parent']
    return rows



def root():
    """Mailboxes, receipts and session records. Never shared between machines."""
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local/state')
    return Path(os.environ.get('PEER_STATE') or Path(base) / 'peer')


def config():
    """hostname (optional) and hosts.json for other machines."""
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(os.environ.get('PEER_CONFIG') or Path(base) / 'peer')


def launcher(kind):
    """Command that starts an engine, from launch.json: {"claude": ["claude"], "codex": ["codex"]}.

    Point it at your own wrapper if you have one; peer passes your arguments through unchanged."""
    value = read(config() / 'launch.json').get(kind) or [kind]
    if not isinstance(value, list) or not value or not all(isinstance(a, str) for a in value):
        raise ValueError('launch.json: "%s" must be a nonempty list of arguments' % kind)
    return value


def host():
    """This machine's name as other machines' hosts.json call it."""
    try:
        return (config() / 'hostname').read_text().strip()
    except OSError:
        return socket.gethostname().split('.')[0]


def key(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def path(kind, ident):
    return root() / kind / (key(ident) + '.json')


def read(file):
    try:
        return json.loads(file.read_text())
    except FileNotFoundError:
        return {}


def write(file, data):
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd, temp = tempfile.mkstemp(dir=file.parent)
    except FileNotFoundError:  # the worker pruned an empty mailbox between the two calls
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(dir=file.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(temp, file)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextlib.contextmanager
def lock(file, timeout=2):
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file.with_suffix('.lock').open('a') as stream:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError('peer state busy; try again')
                time.sleep(.002)
        yield


def alive(row):
    recorded = row.get('process') or {}
    actual = process(recorded.get('pid', 0)) if recorded else None
    return bool(actual and actual['start'] == recorded.get('start'))


def target():
    """Where this session's terminal is. A tmux pane inside anything wins, then an sm pane, a Fine
    tab, and last the holder socket of a background sm session nobody has placed on screen yet."""
    env = os.environ
    if env.get('TMUX_PANE'):
        return env['TMUX_PANE']
    if env.get('SM_PANE_ID'):
        return 'sm:' + env['SM_PANE_ID'].lower()
    if env.get('FINE_TAB_ID'):
        return 'fine:' + env['FINE_TAB_ID'].lower()
    if env.get('PEER_HOLD_SOCK'):
        return 'hold:' + Path(env['PEER_HOLD_SOCK']).stem
    return ''


def python():
    """The interpreter for long-lived peer processes (mail worker, peer-session, relay). Pin it in
    <config>/python when PATH's python3 differs between login and ssh shells; otherwise this one."""
    try:
        value = (config() / 'python').read_text().strip()
    except OSError:
        value = ''
    return value if value and Path(value).exists() else sys.executable


@functools.lru_cache(maxsize=1)
def sm():
    """The session layer (sm) when it is installed: sm_session.py beside these files, or `sm-session` on PATH.
    Else None, and peer runs on its own.

    With it, agents live in sm's holder processes instead of tmux: `peer spawn` hands over to sm, a session sm
    put to sleep counts as idle, and mail for it wakes it. sm imports peer_core itself; this is the only way back."""
    found = shutil.which('sm-session')
    for folder in (Path(__file__).resolve().parent, Path(found).resolve().parent if found else None):
        if folder and (folder / 'sm_session.py').is_file():
            if str(folder) not in sys.path:
                sys.path.append(str(folder))
            try:
                import sm_session
            except Exception:  # noqa: BLE001 - a broken session layer must not take peer down with it
                return None
            return sm_session
    return None


def sm_entry(name):
    """sm's own record for a session name ({} without sm): which engine session it holds, whether it sleeps."""
    layer = sm() if name else None
    return layer.read(layer.entry_path(name)) if layer else {}


IDENTITY = ('PEER_NAME', 'PEER_HOLD_SOCK', 'PEER_PARENT', 'PEER_VISIBLE', 'SM_WORKSPACE')


def drop_inherited_identity(chain, env=os.environ):
    """Forget peer/sm identity this session merely inherited. An agent that relaunches an app from its own
    shell hands its PEER_NAME and holder socket down to every tab that app starts, and each of those tabs
    then registered under that agent's name. Identity from sm is real only when the holder named by
    PEER_HOLD_SOCK is an ancestor of this agent; inside a Fine tab, a PEER_NAME without such a holder came
    from Fine's own environment, and so did an SM_PANE_ID."""
    sock = env.get('PEER_HOLD_SOCK')
    held = False
    if sock:
        holder = read(Path(sock).with_suffix('.json')).get('holder')
        held = bool(holder) and any(p.get('pid') == holder for p in chain)
        if not held:
            for k in IDENTITY:
                env.pop(k, None)
    if env.get('FINE_TAB_ID') and not held:
        for k in IDENTITY + ('SM_PANE_ID',):
            env.pop(k, None)
    return held


def hold_fields():
    """sm session facts every registration path records (Claude hook, Codex app-server watch): the holder
    socket to attach to, who started it, and whether the user placed it on screen."""
    env = os.environ
    return dict(hold=env.get('PEER_HOLD_SOCK'), parent=sm_parent(env),
                visible=bool(env.get('SM_PANE_ID') or env.get('PEER_VISIBLE') == '1' or not env.get('PEER_HOLD_SOCK')))


def sm_parent(env=os.environ):
    """Who leads this session. `sm reparent` hands a running session to another lead without restarting it, so
    sm's record of it wins over PEER_PARENT, which the process got when it started (11/29 sm feedback: moving a Sol
    worker under a new lead took a hand-edited record and a restart)."""
    if env.get('PEER_HOLD_SOCK') and env.get('PEER_NAME'):
        try:
            entry = sm_entry(env['PEER_NAME'])
        except Exception:  # noqa: BLE001 - a broken session layer must not stop the hook
            entry = {}
        if entry.get('hold') == env['PEER_HOLD_SOCK'] and 'parent' in entry:
            return entry['parent']
    return env.get('PEER_PARENT')


ADAPTER_KINDS = ('omo', 'omp', 'pi', 'opencode', 'agy')
# Messaging support alone does not add another choice to the launcher.
SPAWN_KINDS = ('claude', 'codex', 'omo', 'agy')


def session_key(kind, sid):
    if kind not in ('claude', 'codex') + ADAPTER_KINDS or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', sid):
        raise ValueError('invalid engine/session identity')
    return kind + ':' + sid


def clean_name(text):
    """A usable name from a folder, pane label or PEER_NAME: valid_name wants a letter, digit or underscore first, so a
    folder like ~/.dotfiles must not lead with its dot. None if nothing is left."""
    return re.sub(r'[^\w.-]+', '-', text or '').strip('-.')[:64] or None


def valid_name(name):
    if not re.fullmatch(r'[\w][\w.-]{0,63}', name, re.UNICODE):
        raise ValueError('use a name of 1–64 letters, digits, dots, hyphens or underscores')
    return name


def session(ident):
    return read(path('sessions', ident))


def sessions():
    return [read(p) for p in sorted((root() / 'sessions').glob('*.json'))]


def claude_processes():
    """Find running sessions from Claude's per-process files, including resumed sessions."""
    found = {}
    folder = Path(os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude'))) / 'sessions'
    for file in folder.glob('*.json'):
        try:
            info = read(file)
        except (OSError, ValueError):
            continue  # the engine may be replacing a file while we read it
        if not isinstance(info, dict):
            continue
        sid = info.get('sessionId')
        pid = info.get('pid') or (int(file.stem) if file.stem.isdigit() else None)
        if not isinstance(sid, str) or not isinstance(pid, int) or pid <= 0:
            continue
        proc = process(pid)
        if proc and (proc['name'] == 'claude' or re.fullmatch(r'\d+\.\d+\.\d+', proc['name'])):
            found[sid] = (proc, info.get('status'))
    return found


def revive(row, live=None):
    """Refresh an already registered Claude session after resume, before its next hook."""
    if row.get('kind') != 'claude' or alive(row):
        return row
    live = claude_processes() if live is None else live
    hit = live.get(row.get('session'))
    if not hit:
        return row
    proc, status = hit
    file = path('sessions', row['id'])
    with lock(file, .05):
        current = read(file)
        if not current or alive(current):
            return current or row  # never recreate a record removed during discovery
        if not alive({'process': proc}):
            return current  # the discovered process ended or its PID was reused
        # Only known runnable statuses allow delivery; a newer engine can add states.
        state = {'busy': 'working', 'idle': 'idle'}.get(status, 'unknown')
        now = time.time()
        current.update(process=proc, state=state, reason='engine-file', since=now, observed=now)
        write(file, current)
        return current


def fine_tabs(timeout=.6):
    """Fine's open tabs (id, name, harness, sessionId, running) from its control socket, or [] when Fine
    isn't running here or doesn't answer quickly."""
    sock = Path(os.environ.get('FINE_HOME', str(Path.home()))) / '.fine/control.sock'
    if not sock.exists():
        return []
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(str(sock))
            s.sendall((json.dumps({'command': 'tab.list', 'args': {}}) + '\n').encode())
            data = b''
            while not data.endswith(b'\n'):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        reply = json.loads(data or b'{}')
        tabs = reply.get('result', reply) if isinstance(reply, dict) else reply
        return tabs if isinstance(tabs, list) else []
    except (OSError, ValueError):
        return []


def codex_process(sid):
    """(pid, None) of the Codex TUI for this thread: by its resume argument, else by the rollout file it has
    open right now (Codex opens it while writing), else None. Fine doesn't report its tabs' pids."""
    try:
        out = subprocess.run(['ps', '-eo', 'pid=,args='], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        pid, _, args = line.strip().partition(' ')
        words = args.split()
        program = os.path.basename(words[0]) if words else ''
        node_codex = program == 'node' and len(words) > 1 and '/codex' in words[1]
        if (program == 'codex' or node_codex) and sid in args and 'app-server' not in args and int(pid) != os.getpid():
            return int(pid), None
    files = list((Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'sessions').glob('*/*/*/rollout-*' + sid + '.jsonl'))
    if not files:
        return None
    try:
        pids = subprocess.run(['lsof', '-a', '-t', '-c', 'codex', str(files[-1])], capture_output=True, text=True, timeout=2).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return (int(pids[0]), None) if pids else None


def title_name(title, kind):
    name = re.sub(r'[^\w.-]+', '-', title, flags=re.UNICODE).strip('-.')[:40]
    return name if name and re.fullmatch(r'[\w][\w.-]{0,63}', name, re.UNICODE) else None


def adopt_fine_tabs(tabs, live=None):
    """Fine tabs are agents the user knows by their tab titles. Give their peer rows that name (unless someone
    chose one), the tab address, and register open tabs whose hook never registered them (sessions started
    before the hook, Codex tabs), so `peer` lists every Fine tab once, by the name on screen."""
    live = claude_processes() if live is None else live
    for tab in tabs:
        kind, sid = tab.get('harness'), tab.get('sessionId')
        if kind not in ('claude', 'codex') or not sid or not tab.get('running') or not re.fullmatch(r'[\w-]{1,128}', sid):
            continue
        ident = session_key(kind, sid)
        file = path('sessions', ident)
        with lock(file, .05):
            previous = read(file)
            row = dict(previous)
            target = 'fine:' + str(tab['id']).lower()
            if not row or not alive(row):
                hit = live.get(sid) if kind == 'claude' else codex_process(sid)
                now = time.time()
                if not hit:
                    continue
                found = hit[0] if isinstance(hit[0], dict) else process(hit[0])
                fresh = dict(id=ident, session=sid, kind=kind, host=host(), cwd=tab.get('cwd') or str(Path.home()),
                             title=tab.get('name'), target=target, process=found,
                             state={'busy': 'working'}.get(hit[1], 'idle'), reason='fine-tab', since=now, observed=now,
                             named=False, chosen=False, label_checked=True, visible=True, hold=None, parent=None)
                row = dict(fresh, **{k: v for k, v in row.items() if k in ('name', 'named', 'chosen', 'fine_named', 'cwd')})
            row['title'] = tab.get('name') or row.get('title')
            row['target'] = row.get('target') if str(row.get('target', '')).startswith('%') else target
            wanted = title_name(row['title'] or '', kind)
            if row.get('hold'):
                pass  # an sm session: its name is its sm name, used for resume; the title only shows
            elif wanted and not row.get('chosen') and not row.get('fine_named') and row.get('name') != wanted:
                try:
                    row['name'] = claim_name(ident, wanted, rename=bool(row.get('name')))
                    row['fine_named'] = True  # once: a later title change must not move a name others use
                except ValueError:
                    pass
            elif not row.get('name'):
                row['name'] = claim_name(ident, (title_name(row['title'] or '', kind) or 'fine') + '-' + kind)
            if row != previous:
                write(file, row)


def asleep(row, running=None):
    """sm put this session to sleep. A message or opening the holder wakes it."""
    if not row.get('hold'):
        return False
    if running is None:
        running = alive(row)
    return not running and bool(sm_entry(row.get('name')).get('slept'))


def public(row):
    fields = ('id', 'session', 'name', 'kind', 'host', 'cwd', 'title', 'target', 'state', 'reason', 'since', 'observed', 'tmux_socket',
              'hold', 'parent', 'visible')
    out = {k: row.get(k) for k in fields}
    running = alive(row)
    if asleep(row, running):
        out.update(state='idle', reason='asleep')
    elif not running and row.get('channel') != 'pull':
        out.update(state='gone', reason='process-ended')
    if out['state'] not in ('blocked', 'gone', 'error'):
        waiting = read(path('waiting', row['id']))
        if waiting.get('until', 0) > time.time() and alive(waiting):
            out.update(state='waiting-on', waiting_on=waiting['name'], since=waiting['since'])
    return out


def me(required=True):
    chain = ancestry()
    matches = [row for row in sessions() if row.get('process') in chain and alive(row)]
    nearest = min((chain.index(r['process']) for r in matches), default=None)
    same = [r for r in matches if chain.index(r['process']) == nearest]
    scoped = os.environ.get('PEER_SELF')
    if scoped:
        exact = next((r for r in same if r['id'] == scoped and r.get('state') != 'gone'), None)
        if not exact and required:
            raise ValueError('PEER_SELF does not identify a live session of this caller')
        return exact
    # An OpenCode server also runs tools for unregistered conversations. Even a sole
    # registered row in that process cannot identify which conversation started this shell.
    if any(r.get('channel') == 'adapter' and r['kind'] == 'opencode' for r in same):
        if required:
            raise ValueError('this shared harness needs PEER_SELF from its session-scoped shell hook')
        return None
    matches = [r for r in same if r.get('channel') != 'adapter' or r.get('state') != 'gone']
    if len(matches) > 1 and any(r.get('channel') == 'adapter' for r in matches):
        if required:
            raise ValueError('multiple conversations share this process; use the session-scoped peer identity')
        return None
    # The nearest harness wins if an agent runs another agent as a tool. One process can hold several conversations:
    # a Codex app-server keeps the threads it ran before /new or a resume, and a Claude keeps the one it /clear-ed. Those
    # ended ones live as long as the process, and the first by file name won: `peer me` in a Codex answered the name of
    # a conversation it had ended, so its messages went out signed with that name and replies went there (12/03).
    # The conversation still going wins, then the one seen last.
    if matches:
        return min(matches, key=lambda row: (chain.index(row['process']), row.get('state') == 'gone', -(row.get('observed') or 0)))
    if required:
        raise ValueError('this session has no peer identity yet; install peer-hook or launch with peer spawn')
    return None


def pane_label():
    """`<tmux session>-<pane label>` when the pane has a label, e.g. `team-review`; else None.

    The label is the pane option @peer (`tmux set -p @peer review`), or @name as smux sets it.
    Folder names alone read like `src-claude`, which nobody can place in a room of ten agents."""
    pane = os.environ.get('TMUX_PANE')
    if not pane:
        return None
    try:
        out = subprocess.run(['tmux', 'display-message', '-p', '-t', pane,
                              '#{session_name}\t#{?@peer,#{@peer},#{@name}}'],
                             capture_output=True, text=True, timeout=.5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    session, _, label = out.partition('\t')
    if not label:
        return None
    return clean_name(session + '-' + label)


def permission_mode(pid):
    """How the agent at pid runs, attested to Claude's inbox: 'bypass' without prompts, else 'default'.

    Claude uses it to keep a prompting session from driving a bypass one, so it is read from the
    real command line, never chosen to make delivery pass."""
    try:
        args = subprocess.run(['ps', '-o', 'args=', '-p', str(pid)], capture_output=True, text=True, timeout=1).stdout
    except (OSError, subprocess.SubprocessError):
        return 'default'
    flags = ('--dangerously-skip-permissions', 'danger-full-access', '--dangerously-bypass-approvals')
    return 'bypass' if any(f in args for f in flags) else 'default'


def free_name(names, preferred, ident):
    chosen, n = preferred, 2
    while chosen in names and names[chosen] != ident:
        chosen = preferred[:55] + '-' + str(n)
        n += 1
    return chosen


def hand_over_sm_name(names, name, ident, process=None, replacing=False):
    """sm reuses a closed session's name, but that session's peer row kept it, so the new one became name-2 and mail
    for name went to the dead row. When sm's own record gives name to this session and the old owner has ended,
    the name moves here and the old row steps aside to name-N.

    The same running agent in a new conversation (/clear, /resume: same pid and start time, the old one ended)
    takes its name along too. sm's record still names the old conversation then and the process is alive, so
    neither test above held, and mail for the name waited on the ended conversation for good.

    `replacing`: this conversation's SessionStart said it replaced the previous one (/clear, /resume). Then the
    agent's other row is that previous conversation even when its SessionEnd hook has not landed: the hook has a
    short deadline, a loaded machine missed it, and the agent went on as NAME-2 while replies to NAME sat with the
    cleared conversation (two reports, the second held six replies for 17 hours)."""
    owner = names.get(name)
    if not owner or owner == ident:
        return
    file = path('sessions', owner)
    row = read(file)
    if row.get('channel') == 'pull' and row.get('state') == 'mailbox':
        return  # A pull mailbox has no engine pid; that does not make its name available.
    same_agent = process and row and (row.get('state') == 'gone' or replacing) \
        and row.get('kind') == ident.partition(':')[0] and row.get('process') == process
    # Started again under the name it asked for (PEER_NAME=review peer run codex, after the last one was closed):
    # without sm there is no record to say so, and the new session became review-2 while `peer say review` waited
    # on the closed one. Mail already sent stays with the conversation it was sent to.
    # Its process having ended is what counts: a Codex whose app-server went away keeps "idle" in its row.
    asked = clean_name(os.environ.get('PEER_NAME')) == name and row and not alive(row)
    if row.get('channel') == 'adapter' and (row.get('state') == 'gone' or not alive(row)):
        asked = True  # A stopped standalone adapter has no sm entry to hand over its name.
    if not (same_agent or asked):
        if sm_entry(name).get('session') != ident.partition(':')[2]:
            return
        if row and alive(row):
            return
    if row:
        row['name'] = free_name(names, name, None)
        names[row['name']] = owner
        if same_agent and row.get('state') != 'gone':
            row.update(state='gone', reason='conversation-replaced')
        write(file, row)
    del names[name]


def claim_name(ident, preferred, explicit=False, rename=False, process=None, replacing=False):
    file = root() / 'names.json'
    with lock(file, .02):
        names = read(file)
        previous = next((n for n, owner in names.items() if owner == ident), None)
        if previous and not explicit and not rename:
            return previous
        if previous == preferred:
            return previous
        preferred = valid_name(preferred)
        hand_over_sm_name(names, preferred, ident, process, replacing)
        chosen = preferred
        n = 2
        while chosen in names and names[chosen] != ident:
            if explicit:
                raise ValueError('name already belongs to another session: ' + preferred)
            chosen = preferred[:55] + '-' + str(n)
            n += 1
        if previous:
            del names[previous]
        names[chosen] = ident
        write(file, names)
        return chosen


def failure_reason(event):
    """Why Claude's turn ended in an API error (StopFailure): rate_limit, overloaded, billing_error, … and its detail.
    The code alone can mislead: Claude Code reports a refusal by the model's safeguards as invalid_request, so a
    sender heard its report failed on an invalid request and its resend was held as if the agent were stuck (12/07).
    The first line of the error Claude Code showed goes along: last_assistant_message is then its own "API Error: …"
    text, and anything else in it is left out, since it could be conversation."""
    why = ' '.join(str(event.get(k) or '') for k in ('error', 'error_details')).strip()
    shown = str(event.get('last_assistant_message') or '').strip()
    shown = shown.split('\n', 1)[0][len('API Error:'):].strip() if shown.startswith('API Error:') else ''
    if shown and shown not in why:
        why = why + ' — ' + shown if why else shown
    return re.sub(r'\s+', ' ', why)[:300] or 'turn-failed'


def record_turn_failure(row):
    """The worker tells whoever was waiting on this agent (peer_delivery.notify_turn_failures)."""
    write(path('turn-failures', row['id']), dict(recipient=row['id'], name=row.get('name'), reason=row.get('reason'),
                                                 after=row.get('turn_ok_at') or 0, at=time.time()))


def event_state(event):
    kind = event.get('hook_event_name')
    if kind == 'PermissionRequest':
        return 'blocked', 'permission'
    if kind == 'PreToolUse' and event.get('tool_name', '').split('.')[-1] in ('AskUserQuestion', 'request_user_input'):
        return 'blocked', 'question'
    if kind == 'Notification':
        if event.get('notification_type') in ('permission_prompt', 'elicitation_dialog'):
            return 'blocked', 'permission-or-question'
        return None
    return {'SessionStart': ('idle', 'session-start'), 'UserPromptSubmit': ('working', 'prompt'),
            'PreToolUse': ('working', 'tool'), 'PostToolUse': ('working', 'tool'),
            'Stop': ('idle', 'turn-ended'), 'Interrupt': ('idle', 'interrupted'),
            'StopFailure': ('error', failure_reason(event)), 'SessionEnd': ('gone', 'session-ended')}.get(kind)


def note_hook_failure(error):
    """A hook stays silent toward the agent, but its failure must not vanish: an agent that never registers otherwise
    leaves no trace at all. Type and place only, never the event: it can hold the prompt."""
    try:
        tb = error.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        place = '%s:%d' % (Path(tb.tb_frame.f_code.co_filename).name, tb.tb_lineno) if tb else '?'
        file = root() / 'hook-errors.log'
        file.parent.mkdir(parents=True, exist_ok=True)
        with open(file, 'a') as out:
            out.write('%s %s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), type(error).__name__, place))
    except Exception:
        pass


def observe(event, kind):
    state = event_state(event)
    sid = event.get('session_id')
    if not sid or event.get('agent_id') or not state:
        return None
    chain = ancestry()
    # OmO runs its session in an RPC host (bun) under the TUI; the hook is that host's child (peer-omo.js).
    agent = next((p for p in chain if p['name'] in ('claude', 'codex') or (kind == 'omo' and p['name'] in ('bun', 'node')) or
                  (kind == 'claude' and re.fullmatch(r'\d+\.\d+\.\d+', p['name']))), None)
    if not agent:
        return None
    drop_inherited_identity(chain)
    ident = session_key(kind, sid)
    file = path('sessions', ident)
    with lock(file, .02):
        old = read(file)
        cwd = event.get('cwd') or os.getcwd()
        base = clean_name(Path(cwd).name) or 'agent'
        name = old.get('name')
        replacing = event.get('hook_event_name') == 'SessionStart' and event.get('source') in ('clear', 'resume')
        # One look at the pane label per session; a name someone chose (peer name, PEER_NAME) stays.
        if not name or not (old.get('named') or old.get('label_checked')):
            label = None if os.environ.get('PEER_NAME') else pane_label()
            preferred = clean_name(os.environ.get('PEER_NAME')) or label or base[:45] + '-' + kind
            if not name or label:
                name = claim_name(ident, preferred, rename=bool(name), process=agent, replacing=replacing)
        # sm passes the session's name as PEER_NAME. It wins over a name this session picked up on its own
        # (e.g. its last hook in another terminal before sm resumed it), but never over one chosen with `peer name`.
        wanted = clean_name(os.environ.get('PEER_NAME'))
        # A conversation that is ending never takes a name back: its SessionEnd can land after /clear handed the
        # name to the conversation that replaced it.
        if wanted and name != wanted and not old.get('chosen') and state[0] != 'gone':
            try:
                name = claim_name(ident, wanted, rename=True, process=agent, replacing=replacing)
            except ValueError:
                pass
        now = time.time()
        row = dict(id=ident, session=sid, kind=kind, name=name, host=host(), cwd=cwd,
                   title=old.get('title'), target=target(), process=agent, ancestors=chain,
                   state=state[0], reason=state[1], since=old.get('since', now) if old.get('state') == state[0] else now,
                   observed=now, tmux_socket=os.environ.get('TMUX', '').split(',')[0],
                   codex_home=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')),
                   codex_socket=os.environ.get('PEER_CODEX_SOCKET'), transcript=event.get('transcript_path'),
                   omo_socket=event.get('omo_socket') or old.get('omo_socket'),
                   named=bool(old.get('named') or os.environ.get('PEER_NAME')), chosen=bool(old.get('chosen')),
                   label_checked=True, **hold_fields())
        # What it was doing when it ended: a machine shutting down ends every agent the same way, and sm restore tells
        # only the ones that were working to carry on.
        if state[0] == 'gone':
            row['before_end'] = old.get('before_end') if old.get('state') == 'gone' else old.get('state')
        # A turn that ended well closes what was asked of it; a failed one tells those still waiting.
        row['turn_ok_at'] = now if event.get('hook_event_name') == 'Stop' else old.get('turn_ok_at')
        if event.get('hook_event_name') == 'StopFailure':
            record_turn_failure(row)
        write(file, row)
    return row


def receipt(ident):
    return read(path('receipts', ident))


def recent_receipts(max_age=7 * 86400, limit=200):
    """Read only recent receipt JSON files, newest first, avoiding O(N) scans over historical receipts."""
    folder = root() / 'receipts'
    cutoff = time.time() - max_age
    entries = []
    try:
        with os.scandir(folder) as it:
            for item in it:
                if not item.name.endswith('.json'):
                    continue
                try:
                    mtime = item.stat().st_mtime
                except OSError:
                    continue
                if mtime >= cutoff:
                    entries.append((mtime, Path(item.path)))
    except OSError:
        return []
    entries.sort(key=lambda pair: pair[0], reverse=True)
    out = []
    for _, file in entries[:limit]:
        row = read(file)
        if row:
            out.append(row)
    return out


def prune_state(max_age=7 * 86400, interval=3600):
    """Now and then drop receipts older than max_age beyond the newest 200, outgoing records (nothing reads them) and orphan locks."""
    stamp = root() / '.pruned'
    now = time.time()
    try:
        if now - stamp.stat().st_mtime < interval:
            return
    except OSError:
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp.write_text(str(int(now)))
    except OSError:
        return

    cutoff = now - max_age
    receipts_dir = root() / 'receipts'
    if receipts_dir.is_dir():
        json_items = []
        with os.scandir(receipts_dir) as it:
            for item in it:
                try:
                    st = item.stat()
                except OSError:
                    continue
                if item.name.endswith('.lock'):
                    if st.st_mtime < now - 3600 and not receipts_dir.joinpath(item.name[:-5] + '.json').exists():
                        Path(item.path).unlink(missing_ok=True)
                elif item.name.endswith('.json'):
                    json_items.append((st.st_mtime, Path(item.path)))
        json_items.sort(key=lambda pair: pair[0], reverse=True)
        for mtime, file in json_items[200:]:
            if mtime < cutoff:
                file.unlink(missing_ok=True)
                file.with_suffix('.lock').unlink(missing_ok=True)

    outgoing_dir = root() / 'outgoing'
    if outgoing_dir.is_dir():
        with os.scandir(outgoing_dir) as it:
            for item in it:
                try:
                    if item.stat().st_mtime < now - 86400:
                        Path(item.path).unlink(missing_ok=True)
                except OSError:
                    pass

    # Only orphan locks. Session rows stay however old: a stopped or long-asleep session keeps its name so a message
    # can still find and wake it, and --all keeps its history.
    for folder in (root() / 'delivery', root() / 'sessions'):
        if not folder.is_dir():
            continue
        with os.scandir(folder) as it:
            for item in it:
                if not item.name.endswith('.lock'):
                    continue
                try:
                    if item.stat().st_mtime < now - 3600 and not folder.joinpath(item.name[:-5] + '.json').exists():
                        Path(item.path).unlink(missing_ok=True)
                except OSError:
                    pass


def update_receipt(ident, **fields):
    file = path('receipts', ident)
    with lock(file, .02):
        row = read(file)
        if not row:
            return {}
        # A prompt hook can beat a transport ACK. Never regress delivered evidence.
        if row.get('stage') in ('delivered', 'replied') and fields.get('stage') not in ('delivered', 'replied'):
            fields.pop('stage', None)
        row.update(fields)
        row['updated'] = time.time()
        write(file, row)
        return row


def mail_path(recipient, ident):
    return root() / 'mail' / key(recipient) / (ident + '.json')


def inbox(ident):
    return sorted((root() / 'mail' / key(ident)).glob('*.json'), key=lambda p: p.stat().st_mtime)


def envelope(mail, labelled=True):
    """The text a recipient sees. Routes where the engine names the sender itself (Claude's inbox shows
    "Message from @NAME@HOST") pass labelled=False; a second [from ...] there only repeated the name."""
    label = '[from ' + mail['sender']['name'] + '@' + mail['sender']['host'] + '] ' if labelled else ''
    return label + mail['body'] + '\n[peer-id:' + mail['id'] + ']'


def mark_delivered(mail, route, evidence):
    update_receipt(mail['id'], stage='delivered', route=route, evidence=evidence, delivered=time.time(), reason=None)
    mail_path(mail['recipient'], mail['id']).unlink(missing_ok=True)


def prompt_receipts(row, event):
    prompt = event.get('prompt', '')
    if not isinstance(prompt, str):
        return
    for ident in set(re.findall(r'\[peer-id:([0-9a-f]{24})\]', prompt)):
        rec = receipt(ident)
        if rec.get('recipient') == row['id']:
            file = mail_path(row['id'], ident)
            mail = read(file)
            if mail:
                mark_delivered(mail, rec.get('route'), 'UserPromptSubmit')


def hook_deliver(row, event):
    """Claude tool boundaries consume only unclaimed mail; no network/process work."""
    if row['kind'] != 'claude' or event.get('hook_event_name') not in ('PostToolUse', 'Stop'):
        return None
    accepted = []
    deadline = time.monotonic() + .04
    # Bounded batch keeps hooks short. Keep already assembled context even if
    # another sender briefly owns a later message's lock.
    for file in inbox(row['id'])[:8]:
        if time.monotonic() >= deadline:
            break
        try:
            mail = read(file)
            if not mail:
                continue
            with lock(path('delivery', mail['id']), .002):
                rec = receipt(mail['id'])
                if rec.get('stage') not in ('queued', 'held'):
                    continue
                text = envelope(mail)
                mark_delivered(mail, 'claude-hook', event['hook_event_name'])
                accepted.append(text)
        except (OSError, TimeoutError):
            continue
    if not accepted:
        return None
    text = '\n\n'.join(accepted)
    if event['hook_event_name'] == 'Stop':
        return {'decision': 'block', 'reason': text}
    return {'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': text}}
