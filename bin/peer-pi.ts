import { spawn } from "node:child_process";
import { accessSync, chmodSync, constants, mkdtempSync, rmSync } from "node:fs";
import { createServer, type Server, type Socket } from "node:net";
import { dirname, isAbsolute, join } from "node:path";

type Kind = "pi" | "omp" | "omo";
type State = "working" | "idle" | "blocked";
type PeerEvent = "start" | "stop" | State;
type Context = {
	readonly cwd: string;
	readonly mode: string;
	readonly sessionEnv?: Readonly<Record<string, string>>;
	readonly sessionManager: { getSessionId(): string };
	isIdle(): boolean;
};
type Extension = {
	on(name: string, fn: (event: { willContinue?: boolean; sizesOnly?: boolean; attended?: boolean }, ctx: Context) => void | Promise<void>): void;
	sendUserMessage(text: string, options: { deliverAs?: "steer"; expandPromptTemplates?: false }): void | Promise<void>;
	isLoopRemote?(): boolean;
};
type Settings = { readonly kind: Kind; readonly name: string; readonly binary: string };
type Session = {
	readonly settings: Settings;
	readonly id: string;
	readonly ctx: Context;
	readonly directory: string;
	readonly path: string;
	readonly server: Server;
	readonly identity: string;
	readonly previousSelf: string | undefined;
	readonly previousPath: string | undefined;
	readonly toolPath: string;
	started: boolean;
	state: State;
	prompts: number;
};

// A 64 KiB body can expand sixfold in JSON before adding peer's envelope.
const limit = 512 * 1024;

function settings(env: Readonly<Record<string, string | undefined>>): Settings | undefined {
	if (env.OMO_PEER_IDENTITY || env.PEER_HOLD_SOCK) return;
	const omo = Boolean(env.OMO_PEER_NAME);
	const name = omo ? env.OMO_PEER_NAME : env.PEER_NAME;
	const kind = omo ? env.OMO_PEER_KIND ?? "omo" : env.PEER_KIND ?? "pi";
	if (!name || !/^[\p{L}\p{N}_][\p{L}\p{N}_.-]{0,63}$/u.test(name)) return;
	if (kind !== "omo" && kind !== "pi" && kind !== "omp") return;
	if (omo ? kind !== "omo" : kind !== "pi" && kind !== "omp") return;
	const dir = (omo ? env.OMO_PEER_BIN : undefined) ?? env.PEER_BIN;
	for (const candidate of dir === undefined ? (env.PATH ?? "").split(":") : [dir]) {
		if (!isAbsolute(candidate)) continue;
		const binary = join(candidate, "peer");
		try {
			accessSync(binary, constants.X_OK);
			return { kind, name, binary };
		} catch (error) {
			if (dir !== undefined) throw error;
		}
	}
}

function report(session: Session, event: PeerEvent): Promise<boolean> {
	const { settings, id, path, ctx } = session;
	return new Promise((resolve) => {
		const child = spawn(settings.binary, [
			"adapter", event, "--kind", settings.kind, "--session", id, "--pid", String(process.pid),
			"--name", settings.name, "--socket", path, "--cwd", ctx.cwd,
		], { stdio: "ignore", timeout: 1500, killSignal: "SIGKILL", env: process.env });
		child.once("error", () => resolve(false));
		child.once("close", (code) => resolve(code === 0));
	});
}

function readRequest(buffer: Buffer): { session: string; text: string } | undefined {
	const input: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer));
	if (!input || typeof input !== "object" || !("id" in input) || !("session" in input) || !("text" in input)) return;
	if (typeof input.id !== "string" || !input.id || typeof input.session !== "string"
		|| typeof input.text !== "string" || !input.text.trim()) return;
	return { session: input.session, text: input.text };
}

// The three loaders accept a default factory.
export default function peer(pi: Extension) {
	let active: Session | undefined;
	let queue = Promise.resolve();
	const enqueue = (session: Session, event: PeerEvent) => {
		queue = queue.then(async () => {
			// Drop superseded progress events, but never reorder a published start and stop.
			if (event === "start") {
				session.started = await report(session, event);
				if (!session.started && active === session) close();
			} else if (session.started && (event === "stop" || (active === session && session.state === event))) {
				await report(session, event);
			}
		});
		return queue;
	};

	const close = () => {
		const session = active;
		if (!session) return queue;
		active = undefined;
		if (process.env.PEER_SELF === session.identity) {
			if (session.previousSelf === undefined) delete process.env.PEER_SELF;
			else process.env.PEER_SELF = session.previousSelf;
			if (process.env.PATH === session.toolPath) {
				if (session.previousPath === undefined) delete process.env.PATH;
				else process.env.PATH = session.previousPath;
			}
		}
		session.server.close(() => rmSync(session.directory, { recursive: true, force: true }));
		return enqueue(session, "stop");
	};

	const connect = (session: Session, socket: Socket) => {
		socket.on("error", () => socket.destroy());
		const timer = setTimeout(() => socket.destroy(), 2500);
		timer.unref();
		socket.once("close", () => clearTimeout(timer));
		const chunks: Buffer[] = [];
		let length = 0;
		let answered = false;
		const reply = (response: { ok: true; mode: "start" | "steer" } | { ok: false; error: string }) => {
			answered = true;
			socket.end(JSON.stringify(response) + "\n");
		};
		socket.on("end", () => {
			if (!answered) reply({ ok: false, error: "incomplete request" });
		});
		socket.on("data", (chunk: Buffer) => {
			if (answered) return;
			length += chunk.length;
			if (length > limit) return reply({ ok: false, error: "request too large" });
			chunks.push(chunk);
			const end = chunk.indexOf(10);
			if (end < 0) return;
			let request;
			try {
				request = end === chunk.length - 1 && readRequest(Buffer.concat(chunks, length).subarray(0, length - 1));
			} catch {
				return reply({ ok: false, error: "invalid request" });
			}
			if (!request) return reply({ ok: false, error: "invalid request" });
			// SessionManager is live in OMP; active also fences closed loaders and reused session IDs.
			if (active !== session || session.id !== request.session || session.ctx.sessionManager.getSessionId() !== session.id) {
				return reply({ ok: false, error: "stale session" });
			}
			if (session.prompts) return reply({ ok: false, error: "waiting for user input" });
			const mode = session.ctx.isIdle() ? "start" : "steer";
			answered = true;
			try {
				// Installed engines return void, not provider/turn completion. If a runtime
				// returns a promise, a rejection is still ambiguous, not safe to retry.
				const submitted = pi.sendUserMessage(request.text, {
					expandPromptTemplates: false, ...(mode === "steer" ? { deliverAs: "steer" } : {}),
				});
				if (submitted) void submitted.then(() => reply({ ok: true, mode }), () => socket.destroy());
				else reply({ ok: true, mode });
			} catch {
				socket.destroy();
			}
		});
	};

	const open = async (ctx: Context) => {
		const id = ctx.sessionManager.getSessionId();
		if (active?.id === id) return;
		close();
		// Hosted Senpi sessions have their own env and can share a process. They
		// must not inherit an unrelated conversation's process-wide PEER_SELF.
		if (ctx.mode !== "tui" && ctx.mode !== "rpc") return;
		const argv = process.argv.slice(2);
		if (ctx.sessionEnv || argv.some((arg) => arg === "--rpc-socket" || arg.startsWith("--rpc-socket="))) return;
		if (ctx.mode === "rpc" && !argv.some((arg, i) => arg === "--mode=rpc" || (arg === "--mode" && argv[i + 1] === "rpc"))) return;
		if (process.env.OMO_PEER_IDENTITY || process.env.PEER_HOLD_SOCK) return;
		if (pi.isLoopRemote && !process.env.OMO_PEER_NAME) return;
		const config = settings(process.env);
		if (!config || !/^[a-zA-Z0-9_-]{1,128}$/.test(id)) return;
		const directory = mkdtempSync("/tmp/peer-native-");
		const server = createServer({ allowHalfOpen: true }, (socket) => connect(session, socket));
		const previousPath = process.env.PATH;
		const toolPath = [dirname(config.binary), previousPath].filter(Boolean).join(":");
		const session: Session = {
			settings: config, id, ctx, directory, server, path: join(directory, "push.sock"),
			identity: `${config.kind}:${id}`, previousSelf: process.env.PEER_SELF,
			previousPath, toolPath,
			started: false, state: "idle", prompts: 0,
		};
		active = session;
		const listening = await new Promise<boolean>((resolve) => {
			server.once("error", () => resolve(false));
			server.listen(session.path, () => resolve(true));
		});
		if (active !== session) return;
		if (!listening) {
			close();
			return;
		}
		server.unref();
		try {
			chmodSync(session.path, 0o600);
		} catch (error) {
			close();
			throw error;
		}
		process.env.PEER_SELF = session.identity;
		process.env.PATH = session.toolPath;
		await enqueue(session, "start");
	};

	const progress = (ctx: Context, update: (session: Session) => State) => {
		const session = active;
		if (!session || session.id !== ctx.sessionManager.getSessionId()) return;
		const state = update(session);
		if (state === session.state) return;
		session.state = state;
		void enqueue(session, state);
	};
	pi.on("session_start", (event, ctx) => {
		if (event.sizesOnly || event.attended === false || pi.isLoopRemote?.()) return;
		return open(ctx);
	});
	// OMP retains the loader across switch/branch; Pi and OmO replace it via shutdown/start.
	pi.on("session_switch", (_event, ctx) => open(ctx));
	pi.on("session_branch", (_event, ctx) => open(ctx));
	pi.on("session_shutdown", () => close());
	pi.on("agent_start", (_event, ctx) => progress(ctx, (s) => s.prompts ? "blocked" : "working"));
	pi.on("agent_settled", (_event, ctx) => progress(ctx, (s) => s.prompts ? "blocked" : "idle"));
	pi.on("agent_end", (event, ctx) => {
		if (!event.willContinue) progress(ctx, (s) => s.settings.kind !== "omp" ? s.state : "idle");
	});
	pi.on("session_abort", (_event, ctx) => progress(ctx, (s) => s.prompts ? "blocked" : "idle"));
	pi.on("ui_prompt_start", (_event, ctx) => progress(ctx, (s) => {
		s.prompts++;
		return "blocked";
	}));
	pi.on("ui_prompt_end", (_event, ctx) => progress(ctx, (s) => {
		s.prompts = Math.max(0, s.prompts - 1);
		return s.prompts ? "blocked" : ctx.isIdle() ? "idle" : "working";
	}));
}
