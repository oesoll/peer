"""An explicit, pull-only identity for a conversation with a shell but no native input hook."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time

from peer_core import (claim_name, host, inbox, lock, mail_path, mark_delivered, path,
                       public, read, receipt, root, session, valid_name, write)
from peer_delivery import MAIL_TTL


def harness_label(value):
    # A pull mailbox does not need engine-specific code. Reserve namespaces with special delivery semantics.
    if value in ('service', 'claude', 'codex') or not re.fullmatch('[a-z][a-z0-9_-]{0,31}', value):
        raise ValueError('invalid or reserved mailbox harness label')
    return value


def identity(file, kind=None):
    """The file is a local capability, never a public peer name or a PID shared by other conversations."""
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if kind:
        try:
            fd = os.open(file, os.O_WRONLY | os.O_EXCL | os.O_CREAT | flags, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w') as stream:
                stream.write(kind + ':' + secrets.token_hex(32) + '\n')
    with os.fdopen(os.open(file, os.O_RDONLY | flags)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('mailbox identity must be a private file owned by this user (0600)')
        value = stream.read(160).strip()
        stored, _, secret = value.partition(':')
        if (kind and stored != kind) or not re.fullmatch('[a-f0-9]{64}', secret) or stream.read(1):
            raise ValueError('invalid mailbox identity file or harness kind')
    return harness_label(stored) + ':mail_' + hashlib.sha256(secret.encode()).hexdigest()


def join(ident, name):
    file = path('sessions', ident)
    with lock(file):
        row = read(file)
        if row.get('state') == 'mailbox':
            if row['name'] != name:
                raise ValueError('this identity has an open mailbox named ' + row['name'])
            return public(row)
        if row:
            raise ValueError('this identity is closed; use a new identity file for a new conversation')
        kind, sid = ident.split(':')
        now = time.time()
        row = dict(id=ident, session=sid, name=claim_name(ident, name, explicit=True), kind=kind, host=host(),
                   cwd=os.getcwd(), target='', channel='pull', state='mailbox', reason='explicit pull',
                   observed=now, since=now)
        write(file, row)
    return public(row)


def leave(ident):
    file = path('sessions', ident)
    with lock(file):
        row = read(file)
        row.update(state='gone', reason='mailbox closed', since=time.time())
        write(file, row)
        names_file = root() / 'names.json'
        with lock(names_file):
            names = read(names_file)
            if names.get(row['name']) == ident:
                del names[row['name']]
                write(names_file, names)
    return public(row)


def pending(mail):
    return (mail and time.time() - mail['created'] <= MAIL_TTL
            and receipt(mail['id']).get('stage') in ('queued', 'held'))


def command(argv, say):
    parser = argparse.ArgumentParser(prog='peer mailbox', description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('join', 'inbox', 'ack', 'say', 'leave'):
        p = sub.add_parser(action)
        default = os.environ.get('PEER_MAILBOX_IDENTITY')
        p.add_argument('--identity', type=Path, required=not default, default=default,
                       help='private file unique to this conversation (or PEER_MAILBOX_IDENTITY)')
        if action == 'join':
            p.add_argument('name', type=valid_name)
            p.add_argument('--kind', type=harness_label, required=True, help='harness label, e.g. omo, omp, pi, opencode, agy')
        elif action == 'say':
            p.add_argument('target')
            p.add_argument('text', help='message, or - to read stdin')
            p.add_argument('--id', help='stable message ID for retry')
        elif action == 'ack':
            p.add_argument('id')
    args = parser.parse_args(argv)
    ident = identity(args.identity, getattr(args, 'kind', None))
    if args.action == 'join':
        return join(ident, args.name)
    row = session(ident)
    if row.get('channel') != 'pull' or row['state'] != 'mailbox':
        raise ValueError('mailbox is not open in this peer state directory')
    if args.action == 'say':
        return say(args.target, sys.stdin.read() if args.text == '-' else args.text, sender=row, ident=args.id)
    if args.action == 'inbox':
        mails = []
        for file in inbox(ident):
            mail = read(file)
            if pending(mail):
                mails.append({k: mail[k] for k in ('id', 'sender', 'body', 'created')})
                if len(mails) == 20:
                    break
        return {'messages': mails}
    if args.action == 'ack':
        if not re.fullmatch('[a-f0-9]{24}', args.id):
            raise ValueError('invalid message id')
        with lock(path('delivery', args.id)):
            rec = receipt(args.id)
            if rec.get('recipient') != ident:
                raise ValueError('not a message for this mailbox')
            if rec['stage'] not in ('delivered', 'replied'):
                mail = read(mail_path(ident, args.id))
                if not pending(mail):
                    raise ValueError('message has expired or is not awaiting acknowledgement')
                mark_delivered(mail, 'mailbox-pull', 'recipient acknowledged the message')
        return {'id': args.id, 'stage': receipt(args.id)['stage']}
    return leave(ident)
