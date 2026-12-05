"""Read a bounded tail of engine history; never scrape or persist terminal output."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from peer_transport import CodexClient


def history_file(row):
    """Where the conversation's history is now. Codex compresses old rollouts in place (.jsonl.zst) and moves archived
    ones to archived_sessions, so the path a session registered with can be gone while its history is not
    (12/04: peer read of ended sessions ended in a bare Errno 2)."""
    recorded = Path(row['transcript'])
    candidates = [recorded, recorded.with_name(recorded.name + '.zst')]
    if row.get('kind') == 'codex':
        archive = Path(row.get('codex_home') or Path.home() / '.codex') / 'archived_sessions'
        candidates += [archive / recorded.name, archive / (recorded.name + '.zst')]
    found = next((p for p in candidates if p.is_file()), None)
    if found:
        return found
    where = ' or '.join(str(p.parent) for p in candidates[::2])
    raise ValueError('%s\'s history is no longer on this machine: %s is gone and no compressed or archived copy is in %s. '
                     'peer keeps no copy of messages once delivered; ask the agent that worked with it, or resume it '
                     'if its engine still has the conversation' % (row.get('name'), recorded, where))


def tail_bytes(filename, limit):
    """The last `limit` bytes of a history file, a .zst one decompressed on the way (it has to be read from the start)."""
    if not str(filename).endswith('.zst'):
        with open(filename, 'rb') as stream:
            stream.seek(0, 2)
            end = stream.tell()
            stream.seek(max(0, end - limit))
            return stream.read()
    try:
        from compression import zstd  # Python 3.14
        stream, proc = zstd.open(filename, 'rb'), None
    except ImportError:
        tool = shutil.which('zstd')
        if not tool:
            raise ValueError('%s is compressed (zstd) and neither Python 3.14 nor the zstd command is here to read it' % filename)
        proc = subprocess.Popen([tool, '-dcq', str(filename)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        stream = proc.stdout
    kept = b''
    with stream:
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            kept = (kept + chunk)[-limit:]
    if proc and proc.wait():
        raise ValueError('could not decompress %s' % filename)
    return kept


def newest_records(filename, limit=2 * 1024 * 1024):
    for line in reversed(tail_bytes(filename, limit).splitlines()):
        try:
            yield json.loads(line)
        except ValueError:
            continue  # a bounded tail can start inside a line


def text_content(message):
    content = message.get('content', [])
    if isinstance(content, str):
        return content
    return '\n'.join(item.get('text', '') for item in content if item.get('type') in ('text', 'output_text'))


def history(row, last=3):
    messages = []
    if row['kind'] == 'codex' and row.get('codex_socket'):
        try:
            with CodexClient(row['codex_socket']) as client:
                turns = client.call('thread/turns/list', {'threadId': row['session'], 'limit': last, 'itemsView':'full'})['data']
            for turn in reversed(turns):
                for item in turn.get('items', []):
                    if item.get('type') == 'agentMessage' and item.get('text'):
                        messages.append(item['text'])
        except Exception:
            if not row.get('transcript'):
                raise ValueError('Codex history is unavailable; resume the session and try peer read again')
    if not messages and row.get('transcript'):
        for record in newest_records(history_file(row)):
            message = record.get('message', {}) if row['kind'] == 'claude' else record.get('payload', {})
            if row['kind'] == 'claude' and record.get('type') == 'assistant':
                text = text_content(message)
            elif record.get('type') == 'response_item' and message.get('role') == 'assistant':
                text = text_content(message)
            else:
                continue
            if text:
                messages.append(text)
                if len(messages) == last:
                    break
        messages.reverse()
    messages = messages[-last:]
    return {'name':row['name'], 'source':'engine-history', 'messages':messages,
            'text':'\n\n'.join(messages)[-24000:] if messages else 'No assistant answers recorded yet.\n'}
