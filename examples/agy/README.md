# Antigravity active-turn mailbox

Copy or merge `hooks.json` into a **trusted, opted-in** workspace's
`.agents/hooks.json`. The example uses the standalone install at
`$HOME/.local/share/peer/bin`; for a checkout or a seol install, replace that directory with the absolute path
to its `bin` directory, or set `PEER_BIN` in the harness environment. Do not put this in global settings if you want workspace-only
opt-in. The hook needs Python 3 and access to the same local peer state as
your shell. Do not disable a sandbox or confirmation prompts to make it work.

An independently launched `agy` joins on its first `PreInvocation`.
The peer name is `agy-<full-lowercase-conversation-uuid>`; the local capability
is `$PEER_STATE/agy-hooks/<uuid>/identity` (`PEER_STATE` defaults to
`${XDG_STATE_HOME:-$HOME/.local/state}/peer`). Each conversation gets its own
private directory and capability, not an identity inferred from a PID.
Use the same state/config paths from the shell if you override them.

At most one new message is offered per model invocation, as a labeled,
untrusted `userMessage` trajectory step. It may become part of the
conversation history. The hook does not acknowledge mail; it includes exact
`inbox`, `ack`, and `say` commands so the recipient can handle it, acknowledge
it, then reply if appropriate. Oversized bodies are available only via `inbox`.
If the hook fails after reserving an offer, it cannot know whether Antigravity
accepted it, so it does not repeat the offer. The message is still available
in the non-destructive inbox until acknowledged or expired. The backend
shows at most 20 pending messages per read; handle and acknowledge earlier
items to advance a backlog.

There is no `Stop` handler, continuation, idle wake, launcher, or socket.
While idle, pull explicitly. To close the mailbox, use `leave` with its
identity; disabling the hook alone doesn't close an already joined mailbox.
The generic backend does not reopen a closed identity.

```sh
PEER="${PEER_BIN:-$HOME/.local/share/peer/bin}/peer"
IDENTITY="${PEER_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/peer}/agy-hooks/<uuid>/identity"
"$PEER" mailbox inbox --identity "$IDENTITY"
"$PEER" mailbox ack MESSAGE_ID --identity "$IDENTITY"
"$PEER" mailbox say TARGET 'Reply text' --identity "$IDENTITY"
"$PEER" mailbox leave --identity "$IDENTITY"
```

Without the hook, generic pull still works: pick a separate private identity
file per conversation, then use `peer mailbox join NAME --kind agy --identity
FILE` and the same inbox/ack/say/leave commands with that file.

The hook contract is documented by Antigravity and present in the installed
`agy` 1.5.25 build. Repository tests replay raw hook JSON against local
fixture mailboxes; they do not start an agent or exercise a model turn.
