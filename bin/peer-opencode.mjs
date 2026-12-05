// OpenCode server plugin. Loading the file alone is inert: PEER_OPENCODE_SESSIONS
// must map exact, existing top-level session IDs to peer names.
import { execFile } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { delimiter, dirname, isAbsolute, join } from "node:path";
import { promisify } from "node:util";

const exec = promisify(execFile);
const refuse = (error) => ({ ok: false, error });
const limit = 512 * 1024;

function listen(send) {
	const server = createServer({ allowHalfOpen: true }, (conn) => {
		let chunks = [];
		let size = 0;
		conn.setTimeout(4500, () => conn.destroy());
		conn.on("error", () => conn.destroy());
		conn.on("end", () => {
			if (chunks) conn.end();
		});
		conn.on("data", (chunk) => {
			if (!chunks) return;
			const newline = chunk.indexOf(10);
			const part = newline < 0 ? chunk : chunk.subarray(0, newline);
			size += part.length;
			if (size > limit) {
				chunks = null;
				conn.end(JSON.stringify(refuse("message too large")) + "\n");
				return;
			}
			chunks.push(part);
			if (newline < 0) return;
			const line = Buffer.concat(chunks).toString("utf8");
			chunks = null;
			let request;
			try {
				request = JSON.parse(line);
			} catch (error) {
				if (!(error instanceof SyntaxError)) throw error;
				conn.end(JSON.stringify(refuse("invalid JSON")) + "\n");
				return;
			}
			// No reply after an ambiguous submission: peer records EOF after its write
			// as uncertain, whereas {ok:false} tells it the message can be retried.
			void send(request).then(
				(reply) => conn.end(reply ? JSON.stringify(reply) + "\n" : undefined),
				() => conn.destroy(),
			);
		});
	});
	server.unref();
	return server;
}

export async function PeerOpenCode({ client, directory }) {
	const config = process.env.PEER_OPENCODE_SESSIONS;
	if (!config) return {};
	const bin = process.env.PEER_OPENCODE_BIN;
	if (!bin || !isAbsolute(bin)) throw new TypeError("PEER_OPENCODE_BIN must be an absolute executable path");
	const names = JSON.parse(config);
	if (!names || typeof names !== "object" || Array.isArray(names))
		throw new TypeError("PEER_OPENCODE_SESSIONS must map exact session IDs to peer names");

	const sessions = new Map();
	for (const [id, name] of Object.entries(names)) {
		if (!/^ses_[a-zA-Z0-9]+$/.test(id) || typeof name !== "string" || !name.trim())
			throw new TypeError("PEER_OPENCODE_SESSIONS contains an invalid session ID or name");
		sessions.set(id, { id, name, waits: new Set(), attempts: new Map(), queue: Promise.resolve() });
	}

	const owns = (info, row) =>
		info?.id === row.id && info.directory === directory && !info.parentID && !info.workspaceID && !info.time?.archived;
	const lookup = (row) => client.session.get({ path: { id: row.id }, signal: AbortSignal.timeout(1200) });
	const statuses = () => client.session.status({ signal: AbortSignal.timeout(1200) });
	const state = (row) => row.waits.size || row.initiallyBusy ? "blocked" : row.status === "idle" ? "idle" : "working";

	function report(row, event) {
		const args = [
			"adapter", event, "--kind", "opencode", "--session", row.id, "--pid", String(process.pid),
			"--name", row.name, "--socket", row.socket, "--cwd", directory,
		];
		return exec(bin, args, { timeout: 3000, killSignal: "SIGKILL" });
	}

	function publish(row) {
		if (!row.registered || row.closed) return;
		const next = state(row);
		if (next === row.reported) return;
		row.reported = next;
		row.queue = row.queue.then(() => report(row, next)).catch(() => {
			if (row.reported === next) row.reported = undefined;
		});
	}

	async function submit(row, request) {
		if (request?.session !== row.id) return refuse("session mismatch");
		const { id, text } = request;
		if (typeof id !== "string" || !id || typeof text !== "string" || !text.trim())
			return refuse("expected nonempty id and text");
		if (row.attempts.has(id)) return row.attempts.get(id); // Includes uncertain attempts.
		if (!row.registered || row.closed || row.sending) return refuse("session not ready");
		if (state(row) !== "idle") return refuse("session is busy or waiting for user input");
		row.sending = true;
		try {
			const [info, current] = await Promise.all([lookup(row), statuses()]).then(
				([session, status]) => [session.data, status.data],
				() => [],
			);
			if (!owns(info, row) || row.closed) return refuse("session is unavailable");
			// prompt_async does not expose an atomic idle-only or steer operation.
			if (!current || (current[row.id] && current[row.id].type !== "idle") || state(row) !== "idle")
				return refuse("session is busy or waiting for user input");
			const { agent, model } = info;
			const selection = model ? { model: { providerID: model.providerID, modelID: model.id }, variant: model.variant } : {};
			row.attempts.set(id, undefined);
			const response = await client.session.promptAsync({
				path: { id: row.id },
				body: { agent, ...selection, parts: [{ type: "text", text }] },
				signal: AbortSignal.timeout(2000),
			});
			if (response.response?.status !== 204) return;
			const reply = { ok: true, mode: "start" };
			row.attempts.set(id, reply);
			return reply;
		} finally {
			row.sending = false;
		}
	}

	async function open(row) {
		const [{ data: info }, { data: current }] = await Promise.all([
			lookup(row),
			statuses(),
		]);
		if (row.closed || !owns(info, row) || !current) return;
		const initial = current[row.id]?.type ?? "idle";
		// We may have missed permission events for an already-running turn.
		row.initiallyBusy = initial !== "idle" && row.status !== "idle";
		if (!row.status) {
			row.status = initial;
		}

		const temp = tmpdir();
		row.dir = await mkdtemp(join(Buffer.byteLength(temp) < 85 ? temp : "/tmp", "peer-oc-"));
		row.socket = join(row.dir, "in");
		if (row.closed) return;
		row.server = listen((request) => submit(row, request));
		await new Promise((resolve, reject) => {
			row.server.once("error", reject);
			row.server.listen(row.socket, resolve);
		});
		if (row.closed) return;
		await report(row, "start");
		row.registered = true;
		row.reported = "idle";
		publish(row);
	}

	function close(row) {
		if (row.closing) return row.closing;
		row.closed = true;
		row.closing = (async () => {
			await row.opening;
			row.server?.close();
			await row.queue;
			try {
				if (row.registered) await report(row, "stop");
			} finally {
				if (row.dir) await rm(row.dir, { recursive: true, force: true });
			}
		})().catch(() => { /* A dead socket makes the backend reject this endpoint. */ });
		return row.closing;
	}

	// The injected SDK may route requests back through plugin initialization.
	// Do not await those requests from the initializer.
	const timer = setTimeout(() => {
		for (const row of sessions.values()) {
			row.opening = open(row).catch(() => { void close(row); });
		}
	}, 0);

	return {
		async event({ event: { type, properties: p } }) {
			if (type === "server.instance.disposed") {
				clearTimeout(timer);
				await Promise.all([...sessions.values()].map(close));
				return;
			}
			const row = sessions.get(p?.sessionID);
			if (!row || row.closed) return;
			switch (type) {
				case "session.status":
					row.status = p.status.type;
					if (row.status === "idle") {
						row.initiallyBusy = false;
						row.waits.clear(); // Aborted tools can disappear without a reply event.
					}
					break;
				case "permission.asked":
				case "question.asked":
					row.waits.add(p.id);
					break;
				case "permission.replied":
				case "question.replied":
				case "question.rejected":
					row.waits.delete(p.requestID);
					break;
				case "session.updated":
					if (owns(p.info, row)) return;
					return close(row);
				case "session.deleted":
					return close(row);
				default:
					return;
			}
			publish(row);
		},
		async "shell.env"({ sessionID }, { env }) {
			const row = sessions.get(sessionID);
			// OpenCode overlays hook output on process.env, so omitting PEER_SELF
			// would leak a parent identity into unrelated sessions.
			env.PEER_SELF = row?.registered && !row.closed ? `opencode:${sessionID}` : "";
			const path = env.PATH ?? process.env.PATH;
			env.PATH = path ? `${dirname(bin)}${delimiter}${path}` : dirname(bin);
		},
		async dispose() {
			clearTimeout(timer);
			await Promise.all([...sessions.values()].map(close));
		},
	};
}
