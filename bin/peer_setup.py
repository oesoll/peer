"""peer install / uninstall / doctor: wire the hooks into Claude Code and Codex, and explain state."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from peer_core import config, launcher, read, root, sm
from peer_transport import BIN, hosts, remote

MARKER = 'peer-hook'
CLAUDE_EVENTS = ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PermissionRequest',
                 'Notification', 'Stop', 'StopFailure', 'SessionEnd']
CODEX_EVENTS = ['UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PermissionRequest', 'Stop', 'SessionEnd', 'Interrupt']
# Claude refuses a tool call whose PreToolUse hook does not finish in time. peer needs PreToolUse only to see a question
# tool (it marks the session blocked); every other tool is "working", which PostToolUse and UserPromptSubmit already
# say. On a Mac swapping hard, Python took 4-13 s to start and ordinary calls were refused (12/03: 14 in an hour).
CLAUDE_MATCHERS = {'PreToolUse': 'AskUserQuestion|request_user_input'}


def claude_dir():
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')


def codex_dir():
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def hook_command(kind):
    """The hook names python3 as PATH finds it (/usr/bin/python3 on a Mac), not this interpreter's own path: on a
    Mac that is inside one Xcode or Command Line Tools version, and every hook broke when it was removed."""
    stable = shutil.which('python3')
    return shlex.join([stable or sys.executable, str(BIN / 'peer-hook'), '--kind', kind])


def save(path, data):
    """Back up, then replace atomically; a half-written settings file would break the engine."""
    return save_text(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def save_text(path, text):
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, str(path) + '.peer-backup-' + time.strftime('%Y%m%d-%H%M%S'))
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.peer-')
    with os.fdopen(fd, 'w') as stream:
        stream.write(text)
    os.replace(temp, path)
    return True


def same_hook(installed, wanted):
    """An installed peer hook that runs the same peer-hook through a python that is still there. Codex trusts each hook
    by its text and its place in the file, so an install that rewrote one (another python3 first on the installer's
    PATH, or the hook moved to the end) stopped every new Codex at "Hooks need review" until someone approved the
    hooks again, before it could reach peer (12/08)."""
    try:
        have, want = shlex.split(installed), shlex.split(wanted)
    except ValueError:
        return False
    return bool(have) and have[1:] == want[1:] and Path(have[0]).exists()


def set_hooks(path, kind, events, remove=False, matchers=None):
    """peer's hook in each event; one already there as it should be stays as it is and where it is (same_hook)."""
    data = read(path) if path.exists() else {}
    hooks = data.setdefault('hooks', {})
    command = hook_command(kind)
    placed = set()
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            mine = group.get('hooks', [])
            if (not remove and event in events and event not in placed and len(mine) == 1 and mine[0].get('timeout') == 3
                    and group.get('matcher') == (matchers or {}).get(event) and MARKER in mine[0].get('command', '')
                    and same_hook(mine[0]['command'], command)):
                groups.append(group)
                placed.add(event)
                continue
            kept = [h for h in mine if MARKER not in h.get('command', '')]
            if kept:
                groups.append(dict(group, hooks=kept))
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event)
    if not remove:
        for event in events:
            if event in placed:
                continue
            group = {'hooks': [{'type': 'command', 'command': command, 'timeout': 3}]}
            if (matchers or {}).get(event):
                group = dict(matcher=matchers[event], **group)
            hooks.setdefault(event, []).append(group)
    if not hooks:
        data.pop('hooks')
    return save(path, data)


def hooks_installed(path, kind):
    return any(same_hook(h.get('command', ''), hook_command(kind))
               for groups in read(path).get('hooks', {}).values() for g in groups for h in g.get('hooks', []))


ALIAS_START = '# >>> peer: plain `codex` starts reachable by peer (peer uninstall removes this)'
ALIAS_END = '# <<< peer'


def shell_rc():
    """The rc file the person's login shell reads, and the alias line in its syntax."""
    shell = Path(os.environ.get('SHELL', '')).name
    if shell == 'fish':
        return Path.home() / '.config' / 'fish' / 'conf.d' / 'peer.fish', "alias codex 'peer run codex'"
    if shell == 'bash':
        # macOS terminals open login shells, which read .bash_profile rather than .bashrc
        return Path.home() / ('.bash_profile' if sys.platform == 'darwin' else '.bashrc'), "alias codex='peer run codex'"
    return Path(os.environ.get('ZDOTDIR') or Path.home()) / '.zshrc', "alias codex='peer run codex'"


def alias_installed():
    rc, _ = shell_rc()
    return rc.exists() and ALIAS_START in rc.read_text()


def set_alias(remove=False):
    """A plain `codex` keeps its app-server inside its own process, where peer cannot reach it, so its
    mail waits forever. Aliasing codex to `peer run codex` makes the session people already start
    the reachable one. peer-session passes non-interactive subcommands (exec, login, ...) straight on."""
    rc, line = shell_rc()
    text = rc.read_text() if rc.exists() else ''
    if ALIAS_START in text:
        head, rest = text.split(ALIAS_START, 1)
        text = head.rstrip('\n') + ('\n' if head.strip() else '') + rest.split(ALIAS_END, 1)[-1].lstrip('\n')
    if not remove:
        text = text.rstrip('\n') + ('\n\n' if text.strip() else '') + '%s\n%s\n%s\n' % (ALIAS_START, line, ALIAS_END)
    return rc if save_text(rc, text) else None


CODEX_RULES = """# peer: messages between coding agents (installed by `peer install`, removed by `peer install uninstall`).
# These only talk to peer's own socket, which Codex's sandbox blocks, so a reply would wait on an approval
# nobody is there to give. Starting agents and running commands on other machines are not listed.
prefix_rule(pattern=["peer", ["say", "ask", "read", "wait", "me", "notify"]], decision="allow")
"""


MESSAGE_VERBS = ('say', 'ask', 'read', 'wait', 'me', 'notify')
CLAUDE_ALLOW = ['Bash(peer %s:*)' % verb for verb in MESSAGE_VERBS]


def set_claude_allow(remove=False):
    """The same for Claude: in its default (manual) mode every peer say asked first, so a reply to a message
    waited on an approval. Only these rules are added or removed; the person's own stay as they are. A command
    with something run inside it (peer say x "$(...)") still asks: Claude cannot check it before it runs."""
    file = claude_dir() / 'settings.json'
    data = read(file)
    permissions = data.setdefault('permissions', {})
    allow = [rule for rule in permissions.get('allow', []) if rule not in CLAUDE_ALLOW]
    if not remove:
        allow += CLAUDE_ALLOW
    if allow == permissions.get('allow', []) or (remove and 'allow' not in permissions):
        return False
    if allow:
        permissions['allow'] = allow
    else:
        permissions.pop('allow', None)
    if not permissions:
        data.pop('permissions', None)
    return save(file, data)


def claude_allow_installed():
    return all(rule in read(claude_dir() / 'settings.json').get('permissions', {}).get('allow', []) for rule in CLAUDE_ALLOW)


def codex_rules():
    return codex_dir() / 'rules' / 'peer.rules'


def set_codex_rules(remove=False):
    """Codex runs a command outside its sandbox without asking when a rules file allows it."""
    file = codex_rules()
    if remove:
        if file.exists():
            file.unlink()
            return True
        return False
    if file.exists() and file.read_text() == CODEX_RULES:
        return False
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(CODEX_RULES)
    return True


def install(argv):
    remove = argv[:1] == ['uninstall']
    accept = '--accept-inbound' in argv
    alias = '--codex-alias' in argv
    changed = []
    if set_hooks(claude_dir() / 'settings.json', 'claude', CLAUDE_EVENTS, remove, CLAUDE_MATCHERS):
        changed.append(str(claude_dir() / 'settings.json'))
    if codex_dir().exists() and set_hooks(codex_dir() / 'hooks.json', 'codex', CODEX_EVENTS, remove):
        changed.append(str(codex_dir() / 'hooks.json'))
    if codex_dir().exists() and set_codex_rules(remove):
        changed.append(str(codex_rules()))
    if set_claude_allow(remove):
        changed.append(str(claude_dir() / 'settings.json') + ' (peer messages run without asking)')
    settings = claude_dir() / 'settings.json'
    if accept and not remove:
        data = read(settings)
        data['crossSessionInbound'] = 'accept'
        if save(settings, data):
            changed.append(str(settings) + ' (crossSessionInbound)')
    if (alias and not remove) or (remove and alias_installed()):
        rc = set_alias(remove)
        if rc:
            changed.append(str(rc) + ' (codex alias)')
    for path in changed:
        print(('removed peer from ' if remove else 'updated ') + path)
    if not changed:
        print('nothing to change')
    if not remove and str(codex_dir() / 'hooks.json') in changed:
        # Only when they changed: said on every install, it sent people to approve hooks Codex already trusted.
        print('Codex: open /hooks in a Codex session and trust the new peer hooks; until then Codex skips them.')
    if not remove and not accept and read(settings).get('crossSessionInbound') != 'accept':
        print(INBOUND_NOTE)
    if not remove and shutil.which('codex') and not alias_installed():
        print(CODEX_NOTE)
    elif alias and not remove:
        print('Open a new shell (or `source %s`) so `codex` picks up the alias.' % shell_rc()[0])


INBOUND_NOTE = '''Idle Claude sessions are not reachable yet. To let them take messages at once:
  peer install --accept-inbound
This sets "crossSessionInbound": "accept" in Claude's settings. Claude then accepts cross-session
messages from any process of your user without asking. Any such process can already type into your
terminals, so it opens little that was closed; without it, a message waits for the session's next turn.'''

CODEX_NOTE = '''Plain `codex` sessions cannot receive messages: only Codex started with `peer run codex` can.
To make plain `codex` do that:
  peer install --codex-alias
This adds `alias codex='peer run codex'` to your shell rc; `codex exec`, `codex login` and the other
non-interactive commands still run Codex directly.'''


def doctor(argv):
    rows = []
    def line(mark, what, detail='', fix=''):
        rows.append((mark, what, detail, fix))
    line('✓' if shutil.which('peer') else '✗', 'peer on PATH', shutil.which('peer') or '',
         '' if shutil.which('peer') else 'ln -s %s ~/.local/bin/peer' % (BIN / 'peer'))
    for kind in ('claude', 'codex'):
        exe = shutil.which(launcher(kind)[0])
        line('✓' if exe else '·', kind, exe or 'not found', '' if exe else 'set {"%s": [...]} in %s if you use a wrapper' % (kind, config() / 'launch.json'))
    claude_ok = hooks_installed(claude_dir() / 'settings.json', 'claude')
    line('✓' if claude_ok else '✗', 'Claude hooks', str(claude_dir() / 'settings.json'), '' if claude_ok else 'peer install')
    allow_ok = claude_allow_installed()
    line('✓' if allow_ok else '✗', 'Claude replies', 'peer say runs without an approval' if allow_ok
         else 'in manual mode each reply waits for an approval', '' if allow_ok else 'peer install')
    if codex_dir().exists():
        codex_ok = hooks_installed(codex_dir() / 'hooks.json', 'codex')
        line('✓' if codex_ok else '✗', 'Codex hooks', 'trust them once with /hooks in Codex', '' if codex_ok else 'peer install')
        rules_ok = codex_rules().exists() and codex_rules().read_text() == CODEX_RULES
        line('✓' if rules_ok else '✗', 'Codex replies', 'peer say runs without an approval' if rules_ok
             else 'each reply from Codex waits for an approval', '' if rules_ok else 'peer install')
    inbound = read(claude_dir() / 'settings.json').get('crossSessionInbound')
    line('✓' if inbound == 'accept' else '·', 'idle Claude reachable', 'crossSessionInbound=%s' % (inbound or 'unset'),
         '' if inbound == 'accept' else 'peer install --accept-inbound  (otherwise messages wait for the next turn)')
    if shutil.which(launcher('codex')[0]):
        rc = shell_rc()[0]
        reachable = alias_installed()
        line('✓' if reachable else '·', 'plain codex reachable', 'alias in %s' % rc if reachable else 'only `peer run codex` sessions',
             '' if reachable else 'peer install --codex-alias  (otherwise a plain `codex` never gets messages)')
    if sm():
        line('✓', 'sm', 'peer spawn starts sessions through it')
    line('✓' if shutil.which('tmux') else '·', 'tmux', 'nearby grouping' + ('' if sm() else ' and peer spawn'),
         '' if shutil.which('tmux') else 'install tmux')
    line('✓', 'state', str(root()))
    try:
        others = hosts()
    except ValueError as error:
        others = {}
        line('✗', 'hosts.json', str(error))
    for name in others:
        try:
            count = len(remote(name, {'op': 'list'})['peers'])
            line('✓', 'host ' + name, '%d sessions' % count)
        except Exception as error:  # noqa: BLE001 — report every host, whatever broke
            entry = others[name]
            line('✗', 'host ' + name, str(error)[:120], 'check ssh %s and peer there' % entry['ssh'] if entry.get('ssh')
                 else 'peer relay status  (the relay tunnel to %s)' % entry.get('relay'))
    width = max(len(r[1]) for r in rows)
    for mark, what, detail, fix in rows:
        print('%s %-*s  %s' % (mark, width, what, detail))
        if fix:
            print('  ' + ' ' * width + '  → ' + fix)
    return 1 if any(r[0] == '✗' for r in rows) else 0
