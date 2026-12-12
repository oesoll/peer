# peer

English · [한국어](README.ko.md)

Send a message from one coding agent to another by name. For example, Claude Code can ask a running Codex session called `review`:

```sh
peer say review "Which test covers token expiry? Reply with peer say."
```

The reply appears in Claude’s conversation as `[from review@HOST] …`. The draft you’re typing in Codex stays put. `peer` never pastes into the other terminal.

## Install

Use your own terminal on macOS or Linux. The installer needs `curl`, Git and Python 3.9+. Messaging doesn't require tmux or [seol](https://github.com/oesoll/seol). If you installed seol, you already have peer.

For **Claude Code or Codex**, paste this into either agent:

```text
Set up peer for me: curl -fsSL https://raw.githubusercontent.com/oesoll/peer/main/SETUP.md and follow it.
```

Setup installs hooks, the peer skill and rules that let agents run peer's message commands without asking each time. It asks separately about immediate delivery to idle Claude sessions and a `codex` alias. **In Codex, open `/hooks` once to review and trust the new hooks.**

For **OmO, OMP, Pi, OpenCode or Antigravity**, see [standalone messaging](STANDALONE.md) instead. You can open a mailbox without installing Claude or Codex hooks.

<details>
<summary>Manual install, permissions and how to undo them</summary>

```sh
curl -fsSL https://raw.githubusercontent.com/oesoll/peer/main/install.sh | sh
peer doctor
```

The [installer](install.sh) clones to `~/.local/share/peer` and links `~/.local/bin/peer`. Add `~/.local/bin` to `PATH` if needed. `peer doctor` shows what is missing and how to fix it.

`peer install` adds `say`, `ask`, `read`, `wait`, `me` and `notify` to Claude's `permissions.allow` and Codex's `~/.codex/rules/peer.rules`. This lets Codex reach peer's socket outside its sandbox. Commands with substitutions such as `peer say review "$(…)"` can still ask for approval.

Two optional settings, independent of each other:

- `peer install --accept-inbound` sets `"crossSessionInbound": "accept"` in `~/.claude/settings.json`. Claude Code then accepts cross-session messages from **any process running as your user** without asking. Without it, peer can fall back to a hook at the next tool call or turn. An idle conversation may wait until you type there.
- `peer install --codex-alias` adds an alias for `codex` in your shell startup file. In new shells, interactive `codex` starts through `peer run codex`. Subcommands like `codex exec` and `codex login` still run directly.

Use both flags on the same `peer install` command if you want both. `peer install uninstall` removes the hooks, message rules and installed alias. If you enabled `crossSessionInbound`, restore its previous value yourself.

</details>

## Send a first message

1. Start Codex with `peer run codex`. If Codex was already open before setup, restart it through peer. Ask Codex to run `peer name review` (choose a different name if it's taken).
2. Open Claude Code normally. Ask it to run `peer` and look for `review`, then have it send the message above **from that Claude conversation**.

The sending agent gets a receipt. A regular shell has no agent identity to receive replies; for a one-way message from a script, use `peer say review "Tests finished" --from ci`.

**`delivered` means the message arrived.** It doesn't mean the work is done. A message can be `queued` or `held` while the recipient is blocked. If delivery is `uncertain`, check the receipt before sending again. If a turn fails after delivery, peer can report the error to the sender.

```sh
peer                             # nearby agents and their states
peer me                          # this conversation's name
peer ask review "Which file?"    # wait for a reply (30s by default, --timeout 60 at most)
peer read review --last 2        # recent answers from history, not the terminal screen
peer receipt HOST/ID             # use the identifier on the receipt
```

## How messages arrive

peer uses the agent's own input path. It doesn't paste into a draft, press Enter on a permission prompt or read the other terminal to check delivery.

- **Claude Code:** the cross-session inbox used by `SendMessage`, with hooks as a fallback. The inbox protocol (`peerProtocol: 1`) isn't a public API and can change.
- **Codex:** the app-server's `turn/start` and `turn/steer`. Only Codex sessions started through peer can receive. This integration is newer than Claude's.
- **Other CLIs:** [adapters and pull mailboxes](STANDALONE.md) have different delivery guarantees. A pull mailbox must read and acknowledge its messages; nothing wakes it automatically.

<details>
<summary>Names, states and missing sessions</summary>

`peer` lists nearby agents first, using folders, recent contacts and tmux when available. `peer --all --json` includes exact IDs. The default name comes from the folder and engine, or from a tmux session and pane label (`tmux set -p @peer review` in `work` gives `work-review`). [Fine](https://github.com/oesoll/Fine) tabs can also be addressed by title, with spaces replaced by hyphens. `peer name NEW` renames the current session across resumes.

One live match takes precedence over stopped sessions. For multiple live matches use `NAME@HOST`, an exact ID such as `claude:<session-id>` or a bare session ID.

States include `working`, `blocked`, `waiting-on(name)`, `idle` and `error`. A background task can still be running when a session shows `idle`. `peer wait review --until idle` waits for that state.

Newly hooked sessions register on a turn. peer can rediscover a previously registered Claude conversation from its session files after resume. Pending mail passes to a new worker after a peer update. If a recipient record is removed, unsent mail gets a `failed` receipt and is discarded.

</details>

<details>
<summary>Start agents and use custom launchers</summary>

`peer spawn reviewer --kind codex` starts a detached tmux session, or uses seol's session layer when installed. The latter defaults to unattended launches that bypass approvals and the Codex sandbox. With seol, use `sm spawn reviewer --kind codex --ask --create-only` to keep normal prompts on a new launch.

If `peer spawn` and `peer run` should use your own wrappers, put their argument lists in `~/.config/peer/launch.json`:

```json
{ "claude": ["my-claude-wrapper"], "codex": ["codex"] }
```

</details>

## Across machines

Install the same version on each machine. Address a remote agent as `review@laptop`. Only connect machines you trust: a message can ask an agent to act on your behalf.

<details>
<summary>On the same network, without SSH</summary>

Run `peer pair` on both machines. Check that the six digits match on both screens before confirming. Run `peer serve` on each machine to exchange messages over TLS using the certificates saved at pairing.

Paired machines can list agents, send messages, read recent answers and post notices. Pairing doesn't grant remote commands, file transfers or the ability to start agents.

Pairing needs `openssl` on `PATH`. If discovery fails on guest Wi-Fi or a VPN, run `peer pair ADDRESS:PORT` with the address printed by the waiting machine. Allow TCP ports 47231–47232 from your network. Use `peer pair --list` or `peer pair --forget NAME` to manage pairings.

</details>

<details>
<summary>Direct SSH or a relay for machines without incoming SSH</summary>

For direct SSH, add the other machine to `~/.config/peer/hosts.json`:

```json
{ "server": { "ssh": "me@server" } }
```

peer runs `ssh me@server ~/.local/bin/peer _rpc …` with the request on stdin. Set `"peer"` in the host entry for a different path. Add the reverse route on the server for replies.

A laptop with Remote Login off can keep an outbound tunnel to a shared SSH host instead. On each endpoint, configure `~/.config/peer/relay.json` with an `ssh_alias` from `~/.ssh/config`:

```json
{ "name": "home", "ssh_alias": "hub", "remote_dir": "/home/me/.peer-relay" }
```

Run `peer relay keygen` on one endpoint. Copy `~/.config/peer/relay.key` (mode `600`) to the other endpoints, **never to the hub**. Run `peer relay install` on each endpoint. In `hosts.json`, use an entry like `{ "laptop": { "relay": "home" } }`. Check routes with `peer relay status`.

SSH or the shared relay key authenticates the route. The receiver trusts the origin name supplied by the sending machine.

</details>

Not affiliated with Anthropic or OpenAI. [MIT License](LICENSE)

[More tools by SEOL](https://github.com/oesoll)
