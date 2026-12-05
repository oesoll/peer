import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import { mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { createConnection, createServer } from "node:net";
import { basename, join } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { PeerOpenCode } from "../bin/peer-opencode.mjs";

const peer = fileURLToPath(new URL("../bin/peer", import.meta.url));
const plugin = new URL("../bin/peer-opencode.mjs", import.meta.url).href;
const record = (dir, id) =>
	join(dir, "peer", "sessions", createHash("sha256").update(`opencode:${id}`).digest("hex").slice(0, 32) + ".json");

async function waitForState(dir, id, state) {
	const deadline = Date.now() + 8000;
	let row;
	do {
		try {
			row = JSON.parse(await readFile(record(dir, id), "utf8"));
			if (row.state === state) return row;
		} catch (error) {
			if (error.code !== "ENOENT") throw error;
		}
		await delay(20);
	} while (Date.now() < deadline);
	assert.fail(`No ${state} record for ${id}; last row: ${JSON.stringify(row)}`);
}

async function deliver(row, request) {
	const conn = createConnection(row.adapter_socket);
	conn.setTimeout(4500, () => conn.destroy(new Error("No adapter reply")));
	await once(conn, "connect");
	conn.write(JSON.stringify({ session: row.session, text: "peer input", ...request }) + "\n");
	let line = "";
	for await (const chunk of conn.setEncoding("utf8")) line += chunk;
	return line ? JSON.parse(line) : null;
}

test("OpenCode isolates sessions, honors permission waits, and never resends an uncertain request", async () => {
	const dir = await mkdtemp("/tmp/peer-opencode-test-");
	const a = "ses_testA", b = "ses_testB", child = "ses_testChild", unrelated = "ses_testOther";
	const installed = new Map([
		[a, { id: a, directory: dir }],
		[b, { id: b, directory: dir }],
		[child, { id: child, directory: dir, parentID: a }],
	]);
	const writes = [];
	const current = { [b]: { type: "busy" } };
	const client = { session: {
		get: async ({ path }) => ({ data: installed.get(path.id) }),
		status: async () => ({ data: { ...current } }),
		promptAsync: async ({ path, body }) => {
			writes.push([path.id, body.parts[0].text]);
			if (body.parts[0].text === "lost response") throw new Error("response lost");
			return { response: { status: 204 } };
		},
	} };
	const values = {
		PEER_STATE: join(dir, "peer"),
		PEER_OPENCODE_BIN: peer,
		PEER_OPENCODE_SESSIONS: JSON.stringify({ [a]: "alice", [b]: "bob", [child]: "child" }),
	};
	const before = Object.fromEntries(Object.keys(values).map((key) => [key, process.env[key]]));
	delete process.env.PEER_OPENCODE_SESSIONS;
	assert.deepEqual(await PeerOpenCode({ client, directory: dir }), {});
	Object.assign(process.env, values);
	const hooks = await PeerOpenCode({ client, directory: dir });
	try {
		const first = await waitForState(dir, a, "idle");
		const second = await waitForState(dir, b, "blocked");
		assert.notEqual(first.adapter_socket, second.adapter_socket);
		assert.equal((await stat(join(first.adapter_socket, ".."))).mode & 0o777, 0o700);

		for (const [sid, expected] of [[a, `opencode:${a}`], [b, `opencode:${b}`], [child, ""], [unrelated, ""], [undefined, ""]]) {
			const output = { env: { PEER_SELF: "opencode:ses_inherited", PATH: "/old:/usr/bin" } };
			await hooks["shell.env"]({ sessionID: sid }, output);
			assert.equal(output.env.PEER_SELF, expected, sid);
			assert.equal(output.env.PATH, `${fileURLToPath(new URL("../bin", import.meta.url))}:/old:/usr/bin`, sid);
		}
		assert.equal((await deliver(first, { id: "wrong", session: b })).ok, false);
		assert.equal((await deliver(second, { id: "blocked-initially" })).ok, false);
		assert.deepEqual(writes, []);

		const event = (type, properties) => hooks.event({ event: { type, properties } });
		delete current[b];
		await event("session.status", { sessionID: b, status: { type: "idle" } });
		assert.deepEqual(await deliver(second, { id: "two" }), { ok: true, mode: "start" });
		assert.deepEqual(await deliver(second, { id: "two" }), { ok: true, mode: "start" });

		await event("session.status", { sessionID: a, status: { type: "busy" } });
		await event("permission.asked", { sessionID: a, id: "permission" });
		await waitForState(dir, a, "blocked");
		assert.equal((await deliver(first, { id: "blocked" })).ok, false);
		await event("permission.replied", { sessionID: a, requestID: "permission" });
		await waitForState(dir, a, "working");
		assert.equal((await deliver(first, { id: "one" })).ok, false);
		await event("session.status", { sessionID: a, status: { type: "idle" } });
		current[a] = { type: "busy" };
		assert.equal((await deliver(first, { id: "one" })).ok, false);
		delete current[a];
		const escaped = "\x01".repeat(64 * 1024);
		assert.deepEqual(await deliver(first, { id: "one", text: escaped }), { ok: true, mode: "start" });
		assert.equal(await deliver(first, { id: "uncertain", text: "lost response" }), null);
		assert.equal(await deliver(first, { id: "uncertain", text: "lost response" }), null);
		assert.deepEqual(writes, [[b, "peer input"], [a, escaped], [a, "lost response"]]);

		await event("session.deleted", { sessionID: a, info: installed.get(a) });
		await waitForState(dir, a, "gone");
		await assert.rejects(deliver(first, { id: "closed" }), { code: "ENOENT" });
	} finally {
		await hooks.dispose();
		for (const [key, value] of Object.entries(before)) {
			if (value === undefined) delete process.env[key];
			else process.env[key] = value;
		}
		await rm(dir, { recursive: true, force: true });
	}
});

async function serve(t, binary, dir, config, env) {
	const reservation = createServer().listen(0, "127.0.0.1");
	await once(reservation, "listening");
	const port = reservation.address().port;
	await new Promise((resolve) => reservation.close(resolve));
	const child = spawn(binary, ["serve", "--hostname", "127.0.0.1", "--port", String(port), "--print-logs", "--log-level", "DEBUG"], {
		cwd: dir,
		env: {
			PATH: "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
			HOME: dir,
			XDG_CONFIG_HOME: join(dir, "config"),
			XDG_CACHE_HOME: join(dir, "cache"),
			XDG_DATA_HOME: join(dir, "data"),
			XDG_STATE_HOME: join(dir, "state"),
			TMPDIR: join(dir, "tmp"),
			OPENCODE_CONFIG_CONTENT: JSON.stringify(config),
			OPENCODE_DISABLE_AUTOUPDATE: "1",
			OPENCODE_DISABLE_MODELS_FETCH: "1",
			OPENCODE_DISABLE_DEFAULT_PLUGINS: "1",
			OPENCODE_DISABLE_LSP_DOWNLOAD: "1",
			OPENCODE_DISABLE_SHARE: "1",
			npm_config_offline: "true",
			npm_config_fetch_retries: "0",
			PEER_STATE: join(dir, "peer"),
			...env,
		},
	});
	const closed = once(child, "close");
	const stop = async () => {
		child.kill("SIGTERM");
		const force = setTimeout(() => child.kill("SIGKILL"), 1500);
		try {
			await closed;
		} finally {
			clearTimeout(force);
		}
	};
	t.after(stop);
	let logs = "";
	child.stderr.on("data", (chunk) => { logs += chunk; });
	const url = await new Promise((resolve, reject) => {
		const timer = setTimeout(() => reject(new Error(`OpenCode did not start: ${logs}`)), 8000);
		child.stdout.on("data", (chunk) => {
			logs += chunk;
			const url = `http://127.0.0.1:${port}`;
			if (logs.includes(`listening on ${url}`)) {
				clearTimeout(timer);
				resolve(url);
			}
		});
		void closed.then(([code]) => {
			clearTimeout(timer);
			reject(new Error(`${basename(binary)} exited ${code}: ${logs}`));
		}, reject);
	});
	return { url, stop, diagnostics: () => logs.slice(-5000) };
}

const real = process.env.PEER_TEST_OPENCODE;
if (real) {
	test("installed OpenCode registers the selected session and persists real peer input in its history", async (t) => {
		const dir = await mkdtemp("/tmp/peer-opencode-real-");
		try {
			await mkdir(join(dir, "tmp"));
			// This ESM plugin imports only builtins. Satisfy OpenCode's dependency
			// bootstrap check locally rather than letting it install the unused SDK.
			const configDir = join(dir, "config", "opencode");
			await mkdir(join(configDir, "node_modules"), { recursive: true });
			await writeFile(join(configDir, "package-lock.json"), JSON.stringify({
				lockfileVersion: 3,
				packages: { "": { dependencies: { "@opencode-ai/plugin": "1.18.31" } } },
			}));
			const config = { enabled_providers: [] };
			const seed = await serve(t, real, dir, config);
			const create = async () => {
				const response = await fetch(`${seed.url}/session`, { method: "POST", signal: AbortSignal.timeout(8000) })
					.catch((error) => { throw new Error("Seed session creation failed", { cause: error }); });
				assert.equal(response.status, 200);
				return (await response.json()).id;
			};
			const selected = await create(), other = await create();
			await seed.stop();
			const oldBin = join(dir, "old");
			await mkdir(oldBin);
			await writeFile(join(oldBin, "peer"), "#!/bin/sh\nexit 99\n", { mode: 0o700 });
			const enabled = await serve(t, real, dir, { ...config, plugin: [plugin] }, {
				PATH: `${oldBin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin`,
				PEER_SELF: `opencode:${selected}`,
				PEER_OPENCODE_BIN: peer,
				PEER_OPENCODE_SESSIONS: JSON.stringify({ [selected]: "real-opencode" }),
			});
			try {
				const listed = await fetch(`${enabled.url}/session`, { signal: AbortSignal.timeout(8000) })
					.catch((error) => { throw new Error(`Plugin instance did not bootstrap:\n${enabled.diagnostics()}`, { cause: error }); });
				assert.equal(listed.status, 200);
				const row = await waitForState(dir, selected, "idle");
				assert.equal(row.name, "real-opencode");
				await assert.rejects(stat(record(dir, other)), { code: "ENOENT" });
				assert.equal((await deliver(row, { id: "wrong-real", session: other })).ok, false);
				for (const [id, expected] of [[selected, `opencode:${selected}`], [other, ""]]) {
					const shell = await fetch(`${enabled.url}/session/${id}/shell`, {
						method: "POST",
						headers: { "Content-Type": "application/json" },
						body: JSON.stringify({
							agent: "build",
							model: { providerID: "openai", modelID: "offline-placeholder" },
							command: 'printf "%s|%s" "$(command -v peer)" "${PEER_SELF-unset}"',
						}),
						signal: AbortSignal.timeout(8000),
					});
					assert.equal(shell.status, 200, await shell.clone().text());
					const message = await shell.json();
					assert.equal(message.parts.find((part) => part.type === "tool")?.state.output, `${peer}|${expected}`);
				}
				await waitForState(dir, selected, "idle");
				const tag = `peer-opencode-offline-${randomUUID()}`;
				const { stdout } = await promisify(execFile)(peer, [
					"--json", "say", row.name, tag, "--from", "offline-test", "--session", selected,
				], {
					cwd: dir,
					env: { HOME: dir, PATH: "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", PEER_STATE: join(dir, "peer") },
					timeout: 8000,
				});
				const receipt = JSON.parse(stdout);
				assert.equal(receipt.stage, "delivered", stdout);
				assert.equal(receipt.route, "opencode-start", stdout);

				const matchingInput = async (id) => {
					const response = await fetch(`${enabled.url}/session/${id}/message`, { signal: AbortSignal.timeout(1200) });
					assert.equal(response.status, 200);
					return (await response.json()).filter(({ info, parts }) => info.role === "user" &&
						parts.some((part) => part.type === "text" && part.text.includes(tag)));
				};
				const deadline = Date.now() + 3000;
				let matches = await matchingInput(selected);
				while (!matches.length && Date.now() < deadline) {
					await delay(30);
					matches = await matchingInput(selected);
				}
				assert.deepEqual(matches.map(({ info }) => info.sessionID), [selected], `Missing delivered tag ${tag}`);
				assert.deepEqual(await matchingInput(other), []);
				const deletion = await fetch(`${enabled.url}/session/${selected}`, { method: "DELETE", signal: AbortSignal.timeout(8000) });
				assert.equal(deletion.status, 200);
				await waitForState(dir, selected, "gone");
			} finally {
				await enabled.stop();
			}
		} finally {
			await rm(dir, { recursive: true, force: true });
		}
	});
}
