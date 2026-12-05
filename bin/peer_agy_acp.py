"""The ACP v1 wire used by the managed Antigravity client."""

import asyncio
import json
from typing import Final, Union

JSON = Union[None, bool, int, float, str, list['JSON'], dict[str, 'JSON']]
Message = dict[str, JSON]

FRAME_LIMIT: Final = 4 * 1024 * 1024


class ACPError(ValueError):
    """The child did not provide a usable ACP session."""


def fields(value: JSON) -> Message:
    return value if isinstance(value, dict) else {}


def text(value: JSON) -> str:
    return value if isinstance(value, str) else ''


def visible(value: str) -> str:
    """Write text, not instructions to the holder's terminal."""
    return ''.join(c for c in value if c.isprintable() or c in '\n\t')


def result(message: Message) -> Message:
    if isinstance(body := message.get('result'), dict):
        return body
    err = fields(message.get('error'))
    if err.get('code') == -32000:
        raise ACPError('agy requires sign-in; sign in with the stock CLI before starting this session')
    raise ACPError(visible(text(err.get('message'))) or 'missing ACP result')


class Wire:
    def __init__(self, child: asyncio.subprocess.Process) -> None:
        if child.stdin is None or child.stdout is None:
            raise ACPError('ACP requires dedicated stdin and stdout pipes')
        self.reader = child.stdout
        self.writer = child.stdin
        self.serial = 0

    def send(self, message: Message) -> None:
        raw = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=True).encode('ascii')
        self.writer.write(raw + b'\n')

    def request(self, method: str, params: Message) -> int:
        self.serial += 1
        self.send(dict(id=self.serial, method=method, params=params))
        return self.serial

    async def read(self) -> Message:
        try:
            raw = await self.reader.readline()
        except ValueError as exc:
            raise ACPError('oversized ACP frame') from exc
        if not raw:
            raise ACPError('agy ACP child closed its output')
        try:
            msg: JSON = json.loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise ACPError('invalid ACP output (expected newline-delimited JSON)') from exc
        if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
            raise ACPError('invalid ACP JSON-RPC message')
        return msg

    def answer_request(self, msg: Message) -> None:
        if msg.get('method') == 'session/request_permission':
            print('[agy: permission request cancelled; managed mode cannot approve]', flush=True)
            self.send(dict(id=msg['id'], result={'outcome': {'outcome': 'cancelled'}}))
        else:
            self.send(dict(id=msg['id'], error={'code': -32601, 'message': 'Unsupported by managed peer client'}))

    async def setup(self, method: str, params: Message) -> Message:
        ident = self.request(method, params)
        async def receive() -> Message:
            while True:
                msg = await self.read()
                if 'method' in msg:
                    if 'id' in msg:
                        self.answer_request(msg)
                elif msg.get('id') == ident:
                    return result(msg)
        return await asyncio.wait_for(receive(), 20)
