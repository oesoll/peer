"""Local registration by an already running harness. No process launch or terminal input."""
import argparse
import os
from pathlib import Path
import re
import time

from peer_core import (ADAPTER_KINDS, alive, ancestry, claim_name, drop_inherited_identity, hold_fields, host,
                       lock, path, public, read, record_turn_failure, session_key, target, valid_name, write)


def register(argv):
    parser = argparse.ArgumentParser(prog='peer adapter')
    # idle: a turn ended well. failed: it ended with an error (--reason, as the engine said it); the agent is back at its
    # prompt, and whoever sent what that turn was handling hears why, since their receipt said delivered and no reply
    # will come (12/09: an agy turn failed on its account and two messages sat ten minutes unnoticed).
    parser.add_argument('event', choices=('start', 'working', 'idle', 'failed', 'blocked', 'stop'))
    parser.add_argument('--reason', default='', help='failed: why the turn failed')
    parser.add_argument('--kind', choices=ADAPTER_KINDS, required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--name', type=valid_name, required=True)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--socket', type=Path, required=True)
    parser.add_argument('--cwd', default=os.getcwd())
    args = parser.parse_args(argv)
    ident = session_key(args.kind, args.session)
    chain = ancestry()
    owner = next((p for p in chain if p['pid'] == args.pid and args.pid > 1), None)
    if not owner:
        raise ValueError('the registering adapter must be a child of its harness process')
    file = path('sessions', ident)
    with lock(file):
        row = read(file)
        if args.event == 'start':
            if row.get('channel') == 'pull':
                raise ValueError('a pull mailbox cannot be claimed by a native adapter')
            sock = args.socket
            if not sock.is_absolute() or not sock.is_socket() or sock.stat().st_uid != os.getuid():
                raise ValueError('adapter needs a listening local Unix socket owned by this user')
            parent = sock.parent.stat()
            if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
                raise ValueError('adapter socket must be inside a private directory (0700)')
            if row and alive(row) and row.get('state') != 'gone' and (
                    row.get('process') != owner or row.get('adapter_socket') != str(sock)):
                raise ValueError('this conversation already has a different live delivery endpoint')
            held = args.kind == 'agy' and drop_inherited_identity(chain) and os.environ.get('PEER_NAME') == args.name
            name = row.get('name') if row.get('chosen') else claim_name(ident, args.name, explicit=True)
            row.update(id=ident, session=args.session, name=name, kind=args.kind, host=host(), cwd=args.cwd,
                       target='', hold=None, parent=None, visible=True, channel='adapter', process=owner, adapter_socket=str(sock))
            if held:
                row.update(target=target(), **hold_fields())
        elif (row.get('channel') != 'adapter' or row.get('process') != owner
              or row.get('adapter_socket') != str(args.socket) or row.get('state') == 'gone'):
            raise ValueError('stale or unregistered adapter endpoint')
        state = {'start': 'idle', 'stop': 'gone', 'failed': 'idle'}.get(args.event, args.event)
        now = time.time()
        row.update(state=state, observed=now, reason='permission-or-question' if state == 'blocked' else 'adapter',
                   since=row.get('since', now) if state == row.get('state') else now)
        if args.event == 'idle':
            row['turn_ok_at'] = now  # what was asked before this was handled: a later failure does not report it
        write(file, row)
        if args.event == 'failed':
            record_turn_failure(dict(row, reason=re.sub(r'\s+', ' ', args.reason).strip()[:300] or 'turn failed'))
    return public(row)
