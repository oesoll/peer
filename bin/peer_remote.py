"""Commands and files between machines when there is no ssh into the target (a laptop with Remote Login off).

Rides the same transport peer messages use, including the authenticated relay tunnels. A relay request must
finish within 25 s and travels as one string, so commands run detached on the target and are polled, and
files move in 1 MB pieces. Where ssh reaches the target directly, callers can use ssh/scp instead.

Target side: rpc ops exec_start / exec_poll / fget / fput (dispatched from `peer _rpc`). They give nothing
beyond what the transport already allows: ssh is a shell, and relay requests are signed with the owners' key.
Caller side: run(host, argv, cwd), get(host, src, dst) and put(host, src, dst), used by sm's `run` and `cp`.
"""
import base64
import json
import os
from pathlib import Path
import pwd
import secrets
import shlex
import subprocess
import sys
import time

import peer_core

# Each piece is one relay round trip that starts a peer process on the target, so 64 KB pieces took 117 MB more than
# ten minutes. A relay frame holds 8 MB; 1 MB, base64'd, fits it with room. Either side may still use another size:
# readers go by the length they get back.
CHUNK = 1024 * 1024
# What one request may weigh: `peer _rpc` on the target turns away anything bigger. Only a read's answer carries a
# CHUNK; a piece sent rides in the request, base64'd (4/3 its size) inside JSON, so it is smaller. Sent pieces were a
# CHUNK too, which never fit: every file above about 750 KB failed with "RPC request exceeds 1 MiB" (12/06 sm feedback).
RPC_LIMIT = 1024 * 1024
PUT_CHUNK = (RPC_LIMIT - 16 * 1024) * 3 // 4  # 16 KB left for the path and the rest of the request
# A read at an offset can simply be asked again, so one lost relay answer does not end a copy or a running command.
RETRIES = 3


def jobs_dir():
    return peer_core.root() / 'jobs'


# ---------- target side ----------

def exec_start(request):
    argv = request.get('argv')
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError('argv must be a nonempty list of strings')
    cwd = os.path.expanduser(request.get('cwd') or '~')
    argv = [os.path.expanduser(a) if a.startswith('~') else a for a in argv]  # '~/…' means the target's home
    job = secrets.token_hex(6)
    folder = jobs_dir() / job
    folder.mkdir(parents=True)
    env = dict(os.environ)
    for k in ('TMUX', 'TMUX_PANE', 'PEER_HOLD_SOCK', 'PEER_NAME', 'SM_PANE_ID', 'FINE_TAB_ID'):
        env.pop(k, None)
    # A login shell gives the target's own PATH (wrappers, brew, version managers); the command itself is argv-quoted.
    # The user's login shell, not $SHELL: a relay daemon started by launchd or systemd has none. The wrapper is
    # POSIX shell, so a fish or nu user gets /bin/sh's login profile instead.
    wrapper = '( ' + 'cd ' + shlex.quote(cwd) + ' && ' + shlex.join(argv) + ' ) >"$1/out" 2>"$1/err"; echo $? >"$1/code"'
    try:
        shell = pwd.getpwuid(os.getuid()).pw_shell or '/bin/sh'
    except KeyError:
        shell = '/bin/sh'
    if Path(shell).name not in ('sh', 'bash', 'zsh', 'dash', 'ksh'):
        shell = '/bin/sh'
    subprocess.Popen([shell, '-lc', wrapper, 'peer-run', str(folder)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, env=env, cwd=os.path.expanduser('~'))
    return dict(job=job)


def exec_poll(request):
    job = request.get('job', '')
    if not job.isalnum():
        raise ValueError('bad job id')
    folder = jobs_dir() / job
    if not folder.is_dir():
        raise ValueError('no such job (finished long ago?)')
    out = {}
    for stream in ('out', 'err'):
        offset = int(request.get(stream, 0))
        try:
            with open(folder / stream, 'rb') as f:
                f.seek(offset)
                data = f.read(CHUNK)
        except FileNotFoundError:
            data = b''
        out[stream] = base64.b64encode(data).decode()
    code = (folder / 'code').read_text().strip() if (folder / 'code').exists() else None
    out['code'] = int(code) if code not in (None, '') else None
    if out['code'] is not None and not out['out'] and not out['err']:
        for f in folder.iterdir():
            f.unlink()
        folder.rmdir()  # read to the end: nothing left to keep
    return out


def there(path):
    """A path on this machine as the caller meant it: '~' is the home here, and so is the start of a relative path,
    as with scp and with exec_start's cwd. The process answering runs from / on the Mac, so a copy to mac:notes/x
    went to /notes/x (12/07 sm feedback)."""
    path = Path(os.path.expanduser(path))
    return path if path.is_absolute() else Path.home() / path


def fget(request):
    path = there(request['path'])
    offset = int(request.get('offset', 0))
    st = path.stat()
    with open(path, 'rb') as f:
        f.seek(offset)
        data = f.read(CHUNK)
    return dict(data=base64.b64encode(data).decode(), size=st.st_size, mode=st.st_mode & 0o777)


def fput(request):
    path = there(request['path'])
    part = path.with_name('.' + path.name + '.part-' + request['token'])
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(part, 'r+b' if request.get('offset', 0) else 'wb') as f:
        f.seek(int(request.get('offset', 0)))
        f.write(base64.b64decode(request.get('data', '')))
    if request.get('final'):
        os.chmod(part, int(request.get('mode', 0o644)))
        os.replace(part, path)
    return dict(ok=True)


OPS = dict(exec_start=exec_start, exec_poll=exec_poll, fget=fget, fput=fput)


# ---------- caller side ----------

def call(host, request):
    from peer_transport import remote
    return remote(host, request)


def call_again(host, request):
    """For requests that are safe to repeat (reads at an offset, a piece written at its offset)."""
    for attempt in range(RETRIES):
        try:
            return call(host, request)
        except OSError:  # the relay or tunnel did not answer (TimeoutError is one)
            if attempt == RETRIES - 1:
                raise
            time.sleep(1 + attempt)


class Progress:
    """A line now and then on stderr for a big copy: an agent watching a silent copy for minutes could not tell it
    from a hung one and gave up."""

    def __init__(self, label, total, sink=None):
        self.label, self.total, self.sink = label, total, sink or sys.stderr
        self.shown = time.monotonic()

    def __call__(self, done):
        if self.total and self.total > 8 * CHUNK and time.monotonic() - self.shown >= 5:
            self.shown = time.monotonic()
            print('%s: %d / %d MB' % (self.label, done >> 20, self.total >> 20), file=self.sink, flush=True)


def run(host, argv, cwd=None, out=None, err=None):
    """Run argv on host and stream its output here; returns its exit code."""
    out = out or sys.stdout.buffer
    err = err or sys.stderr.buffer
    try:
        job = call(host, dict(op='exec_start', argv=argv, cwd=cwd))['job']
    except OSError as error:
        # Not asked again: the command may have started, and a second start would run it twice.
        raise ValueError('%s did not answer while starting %s (%s); it may or may not have run there, so check '
                         'before running it again' % (host, argv[0], error or 'timed out')) from error
    got = {'out': 0, 'err': 0}
    wait = .1
    while True:
        try:
            r = call_again(host, dict(op='exec_poll', job=job, out=got['out'], err=got['err']))
        except OSError as error:
            raise ValueError('lost %s while %s ran (%s); it keeps running there (job %s), and the output above is '
                             'all that came back' % (host, argv[0], error or 'timed out', job)) from error
        moved = False
        for stream, sink in (('out', out), ('err', err)):
            data = base64.b64decode(r[stream])
            if data:
                sink.write(data); sink.flush()
                got[stream] += len(data)
                moved = True
        if r['code'] is not None and not moved:
            return r['code']
        if not moved:
            time.sleep(wait)
            wait = min(wait * 1.5, 1.0)
        else:
            wait = .1


def get(host, src, dst):
    token, offset, size, mode = secrets.token_hex(4), 0, None, 0o644
    dst = Path(dst)
    part = dst.with_name('.' + dst.name + '.part-' + token)
    progress = None
    with open(part, 'wb') as f:
        while size is None or offset < size:
            r = call_again(host, dict(op='fget', path=src, offset=offset))
            data = base64.b64decode(r['data'])
            size, mode = r['size'], r['mode']
            progress = progress or Progress('sm cp %s:%s' % (host, src), size)
            progress(offset + len(data))
            if not data:
                break
            f.write(data)
            offset += len(data)
    os.chmod(part, mode)
    os.replace(part, dst)
    return offset


def put(host, src, dst):
    token, offset = secrets.token_hex(4), 0
    src = Path(src)
    mode = src.stat().st_mode & 0o777
    progress = Progress('sm cp %s:%s' % (host, dst), src.stat().st_size)
    with open(src, 'rb') as f:
        while True:
            data = f.read(PUT_CHUNK)
            final = len(data) < PUT_CHUNK
            request = dict(op='fput', path=dst, offset=offset, data=base64.b64encode(data).decode(), token=token,
                           final=final, mode=mode)
            # The last piece also moves the file into place, which cannot be asked twice.
            (call if final else call_again)(host, request)
            offset += len(data)
            progress(offset)
            if final:
                return offset
