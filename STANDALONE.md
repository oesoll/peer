# Messaging without spawn

The harness owns its process, conversation and permissions. `peer` only moves messages. Use the same peer installation and state directory as the colleagues you want to talk to. To try a checkout without installing it, use the absolute path to `bin/peer` everywhere (including in adapters).

If you *do* want a managed session instead: `sm spawn NAME --kind omo` and `sm spawn NAME --kind agy` (or `peer spawn`).
The managed agy route uses a single ACP child that accepts messages while idle. `sm attach` shows a line-oriented
text client, not the full Antigravity TUI. Permission requests are cancelled by default; pass `--dangerously-skip-permissions` to let agy write files and run commands unasked (`sm spawn` does this unless you add `--ask`). `--model ID` (an ID from `agy models`) picks the model, and a message after the flags is sent as the first turn: `peer run agy --dangerously-skip-permissions --model gemini-4-carbon-high "write hello.txt"`.
Sign in with the normal `agy` CLI first. Pi, OMP and OpenCode remain messaging-only.

## Already running? Open a pull mailbox

Works through a shell tool in OmO, Oh My Pi (`omp`), Pi, OpenCode and Antigravity CLI (`agy`). Other harnesses that can run the CLI can join with their own lowercase `--kind` label; that does not advertise native push support. No plugin, restart, network listener, tmux or sm session is needed. Choose a **different name and identity file for each conversation**, including two conversations in the same folder. Don't put identity files in a shared repository.

```sh
# Inside the first conversation, labelled “review” on the network:
mkdir -p -m 700 "$HOME/.local/state/peer-identities"
export PEER_MAILBOX_IDENTITY="$HOME/.local/state/peer-identities/review.key"
peer mailbox join review --kind agy
peer mailbox say writer "Ready to review"
peer mailbox inbox
peer mailbox ack MESSAGE_ID
peer mailbox leave
```

Another independent conversation joins under `writer` with its own file and `--kind pi` (or `omo`, `omp`, `opencode`, `agy`). A native peer just runs `peer say review "…"`. The registered name also works across machines already connected to peer. If the harness starts a fresh shell for each command, use `--identity /absolute/private/review.key` on **each** mailbox command instead of `export`.

- `join` creates a mode-0600 identity file. Keep it local; it's what authorizes an inbox read, reply or acknowledgement. The public ID printed by `join` cannot replace it. Repeating `join` with the same open identity and name is safe.
- A pull peer is listed as `mailbox`, not `idle` or `working`. `queued · mailbox-pull` means the recipient **can** read the message, not that it saw it. No thread is woken. `inbox` returns up to 20 pending messages, oldest first; it does **not** consume them. `ack ID` removes the body and marks the receipt `delivered`. An unacknowledged message expires after six hours.
- Replies go out with `peer mailbox say TARGET TEXT` from the *mailbox*, not `peer say --from …` from a service. Use `--id` with the same text when retrying an uncertain send. Use `NAME@HOST` to reply across machines.
- `leave` closes this identity and frees the display name. A later conversation can use that name with a new file; it does not inherit the old inbox. Closing a terminal alone does not close a pull mailbox.
- These routes do not export the harness transcript, answer approval prompts, or change the engine's sandbox. A `delivered` receipt is not proof the recipient completed the requested work.

## Pi, OMP and OmO: native push

Load the extension when **you** start a dedicated harness normally. Set `bin` to the directory containing this version of `peer`, not to the executable itself:

```sh
bin=/absolute/path/to/peer/bin
PEER_NAME=pi-review  PEER_KIND=pi  PEER_BIN="$bin" pi  -e "$bin/peer-pi.ts"
PEER_NAME=omp-review PEER_KIND=omp PEER_BIN="$bin" omp -e "$bin/peer-pi.ts"
OMO_PEER_NAME=omo-review OMO_PEER_BIN="$bin" omo -e "$bin/peer-pi.ts"
```

Use upstream `pi`, not an `omo`-bundled binary of the same name. Colleagues can now use `peer say pi-review "…"`. The extension submits to this conversation's native input API: idle starts a turn, busy requests steering. The socket is retired on conversation changes. The sender's receipt means *submitted*, not *answered*.

This path was exercised with Pi 0.87.1, OMP 18.3.1 and OmO 5.1.99 in dedicated local stdio RPC processes using a loopback model; the harness shell tool resolved the correct sender identity. **Shared RPC hosts and remote execution use pull instead.** A normal OmO TUI that delegates execution to a shared host is not equivalent to a dedicated process. Existing sm-managed OmO keeps its original adapter.

## OpenCode: opt in exact conversations

Configure `bin/peer-opencode.mjs` as a local server plugin. Select the existing **top-level session IDs**, not merely the working directory or server PID. Set the environment on the process hosting the plugin:

```sh
export PEER_OPENCODE_BIN=/absolute/path/to/peer/bin/peer
export PEER_OPENCODE_SESSIONS='{"ses_REPLACE_WITH_REAL_ID":"review"}'
# In the OpenCode config for this instance, append to the existing plugin list:
# "plugin": ["file:///absolute/path/to/peer/bin/peer-opencode.mjs"]
```

Find the ID with `opencode session list --format json`. For an existing conversation, exit its old runner normally and resume the **same** conversation using `opencode --session "$SID"` after enabling the plugin. On OpenCode 1.18.31 a per-process `OPENCODE_CONFIG_CONTENT='{"plugin":["file:///absolute/path/to/peer/bin/peer-opencode.mjs"]}'` can be used instead of editing a config file; preserve any other configuration you rely on.

An already-running server without the plugin can use the pull mailbox immediately. Don't start a second server against a live conversation just to get push. The plugin uses the selected session's input API after checking it is idle; it does not claim it can steer a busy turn. During work or a permission/question wait, mail stays pending. Unselected sessions and subagents do not receive it. In selected sessions, shell tools get the correct session-scoped sender and peer binary; other conversations on the same server cannot speak under that identity.

## Antigravity: offer mail during an active turn

The optional [agy workspace hook](examples/agy/README.md) registers a mailbox for the exact conversation UUID. On `PreInvocation` it offers one pending message to the model. The recipient explicitly acknowledges it; emitting hook output is not proof agy consumed it. This hook does **not** start a turn in an idle conversation.

## Adding another native input adapter

Start with pull unless the harness can identify a particular conversation and accept user input without touching the terminal. A native adapter runs **inside** the opted-in harness. It listens on a per-conversation Unix socket in a private directory and invokes the local CLI:

```text
peer adapter start|working|blocked|idle|stop --kind KIND --session SID --pid PID --name NAME --socket PATH
```

`PID` must be a live ancestor of the registering command. `SID` is the engine's conversation ID, not a workspace name; the sender side must also disambiguate conversations that share a process. Add a new native kind to `ADAPTER_KINDS` only when the harness side is implemented. This list does not restrict manual mailbox labels.

The worker sends one newline-terminated JSON object with `id`, `session`, and `text`. Validate the current session before handing off the text. Reply with `{"ok":true,"mode":"start"}` or `"steer"` only after native acceptance, and `{"ok":false,"error":"…"}` only when you know no handoff happened. If submission may have happened but its outcome is unknown, close without acknowledging: peer records `uncertain` instead of retrying and duplicating work. None of these operations uses a launch command or an approval override.
