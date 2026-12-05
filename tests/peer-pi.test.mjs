import { deepEqual, equal, rejects } from "node:assert/strict";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { createConnection } from "node:net";
import { dirname, join } from "node:path";
import { once } from "node:events";
import { test } from "node:test";
import peer from "../bin/peer-pi.ts";

async function harness(t, env) {
	const dir = await mkdtemp("/tmp/peer-pi-test-");
	const log = join(dir, "events");
	const keys = ["PEER_NAME", "PEER_KIND", "PEER_BIN", "PEER_HOLD_SOCK", "PEER_SELF",
		"OMO_PEER_NAME", "OMO_PEER_KIND", "OMO_PEER_BIN", "OMO_PEER_IDENTITY"];
	const saved = new Map(keys.map((key) => [key, process.env[key]]));
	for (const key of keys) delete process.env[key];
	Object.assign(process.env, { PEER_BIN: dir, OMO_PEER_BIN: dir, ...env });
	await writeFile(join(dir, "peer"), `#!/bin/sh\nprintf '%s\\n' "$*" >> '${log}'\n`, { mode: 0o700 });
	const hooks = new Map();
	const delivered = [];
	const session = { id: "exact-old-session", idle: true };
	const ctx = { cwd: dir, mode: "tui", sessionManager: { getSessionId: () => session.id }, isIdle: () => session.idle };
	const accept = { send(text, { deliverAs }) { delivered.push([text, deliverAs ?? "start"]); } };
	peer({
		on(name, handle) { hooks.set(name, handle); },
		sendUserMessage(...args) { return accept.send(...args); },
	});
	const emit = (name, event = {}) => hooks.get(name)(event, ctx);
	const events = async () => (await readFile(log, "utf8")).trim().split("\n").map((row) => row.split(" "));
	t.after(async () => {
		await emit("session_shutdown");
		for (const [key, value] of saved) {
			if (value === undefined) delete process.env[key];
			else process.env[key] = value;
		}
		await rm(dir, { recursive: true, force: true });
	});
	return { ctx, session, emit, events, delivered, log, accept };
}

async function send(socket, fields, conn = createConnection(socket)) {
	const response = once(conn, "data");
	conn.end(JSON.stringify({ id: "message-id", ...fields }) + "\n");
	const [data] = await response;
	return JSON.parse(data);
}

test("private OMP sockets deliver to the exact active conversation and retire on switch", async (t) => {
	const { session, emit, events, delivered, ctx } = await harness(t, { PEER_NAME: "standalone", PEER_KIND: "omp" });
	await emit("session_start");
	const [[, , , , , , , , , , , socket]] = await events();
	deepEqual((await events())[0], ["adapter", "start", "--kind", "omp", "--session", session.id,
		"--pid", String(process.pid), "--name", "standalone", "--socket", socket, "--cwd", ctx.cwd]);
	equal((await stat(dirname(socket))).mode & 0o777, 0o700);
	equal((await stat(socket)).mode & 0o777, 0o600);
	equal(process.env.PEER_SELF, "omp:exact-old-session");

	deepEqual(await send(socket, { session: session.id, text: "Hello,\n세계" }), { ok: true, mode: "start" });
	session.idle = false;
	deepEqual(await send(socket, { session: session.id, text: "Interrupt" }), { ok: true, mode: "steer" });
	equal((await send(socket, { text: "missing SID" })).ok, false);

	const pending = createConnection(socket);
	await once(pending, "connect");
	session.id = "exact-new-session";
	const switching = emit("session_switch");
	equal((await send(socket, { session: "exact-old-session", text: "wrong conversation" }, pending)).ok, false);
	await switching;
	const [, stop, start] = await events();
	deepEqual([stop[1], stop[5], start[1], start[5]], ["stop", "exact-old-session", "start", "exact-new-session"]);
	const next = start[11];
	equal(process.env.PEER_SELF, "omp:exact-new-session");
	await rejects(send(socket, { session: session.id, text: "old socket" }), { code: "ENOENT" });
	equal((await send(next, { session: "exact-old-session", text: "old SID on new socket" })).ok, false);
	deepEqual(delivered, [["Hello,\n세계", "start"], ["Interrupt", "steer"]]);
});

test("OmO blocks delivery during a UI prompt in a scoped local conversation", async (t) => {
	const { ctx, session, emit, events, delivered } = await harness(t, { OMO_PEER_NAME: "independent" });
	await emit("session_start");
	const [start] = await events();
	equal(start[3], "omo");
	equal(process.env.PEER_SELF, `omo:${session.id}`);
	equal(process.env.PATH.split(":")[0], ctx.cwd);
	await emit("ui_prompt_start");
	equal((await send(start[11], { session: session.id, text: "must not answer the dialog" })).ok, false);
	await emit("session_shutdown");
	deepEqual((await events()).map((row) => row[1]), ["start", "blocked", "stop"]);
	deepEqual(delivered, []);
});

test("accepts a decorated 65536-byte message with worst-case JSON escaping", async (t) => {
	const { session, emit, events, delivered } = await harness(t, { PEER_NAME: "standalone" });
	await emit("session_start");
	const [start] = await events();
	const text = `[from @sender@host] ${"\x01".repeat(65536)}`;
	deepEqual(await send(start[11], { session: session.id, text }), { ok: true, mode: "start" });
	deepEqual(delivered, [[text, "start"]]);
});

for (const [scenario, fail] of [
	["throws after submit", () => { throw new Error("ambiguous"); }],
	["rejects after submit", () => Promise.reject(new Error("ambiguous"))],
]) {
	test(`omits acknowledgement when native delivery ${scenario}`, async (t) => {
		const { session, emit, events, accept } = await harness(t, { PEER_NAME: "standalone" });
		await emit("session_start");
		const [start] = await events();
		accept.send = fail;
		const conn = createConnection(start[11]);
		let received = "";
		conn.on("data", (chunk) => { received += chunk; });
		conn.end(JSON.stringify({ id: "message-id", session: session.id, text: "do not retry" }) + "\n");
		await once(conn, "close");
		equal(received, "");
	});
}

test("does not register or mutate tool identity in a shared session host", async (t) => {
	const { ctx, emit, log } = await harness(t, { OMO_PEER_NAME: "manual", PEER_SELF: "preserve" });
	ctx.mode = "rpc";
	ctx.sessionEnv = { OMO_PEER_NAME: "manual" };
	await emit("session_start");
	await rejects(stat(log), { code: "ENOENT" });
	equal(process.env.PEER_SELF, "preserve");
});

for (const [scenario, env] of [
	["without opt-in", {}],
	["inside managed OmO", { OMO_PEER_NAME: "manual", OMO_PEER_IDENTITY: '{"PEER_NAME":"managed"}' }],
	["inside a managed holder", { PEER_NAME: "manual", PEER_HOLD_SOCK: "/tmp/managed.sock" }],
]) {
	test(`does not register ${scenario}`, async (t) => {
		const { emit, log } = await harness(t, env);
		await emit("session_start");
		await rejects(stat(log), { code: "ENOENT" });
	});
}
