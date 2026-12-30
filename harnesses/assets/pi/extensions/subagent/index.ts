/**
 * Subagent extension with persistent RPC sessions and follow-up messaging.
 *
 * Registers exactly three tools: subagent, send_message, manage_subagents.
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import type { Message } from "@earendil-works/pi-ai";
import { StringEnum } from "@earendil-works/pi-ai";
import {
	DEFAULT_MAX_BYTES,
	DEFAULT_MAX_LINES,
	type ExtensionAPI,
	type JsonAgentSessionEvent,
	RpcClient,
	truncateHead,
	withFileMutationQueue,
} from "@earendil-works/pi-coding-agent";
import { Text } from "@earendil-works/pi-tui";
import { Type } from "typebox";
import { type AgentConfig, loadUserAgents } from "./agents.ts";
import {
	acquireSubagentLease,
	currentOwner,
	ensureSubagentDirs,
	getSubagentSessionsDir,
	isOwnerAlive,
	listSubagentRecords,
	readSubagentRecord,
	releaseSubagentLease,
	removeSubagentRecord,
	saveSubagentRecord,
	updateSubagentRecord,
} from "./registry.ts";

const SUBAGENT_CHILD_ENV = "PI_SUBAGENT_CHILD";
const SUBAGENT_REPORT_TYPE = "subagent-report";
const SUBAGENT_REPORTING_EVENT = "gtd:subagent-reporting";
const SUBAGENT_SYSTEM_PROMPT = `You are a subagent working under a parent agent. Your final response is not delivered to the parent; use the report_to_parent tool to deliver your final result. Call report_to_parent only when your assigned task is fully complete, or when you are blocked and need a decision from the parent. Do not call it for intermediate progress, status updates, timer waits, or nested subagent waits; continue working silently through those states.`;
const FOLLOW_UP_REPORT_INSTRUCTION = `\n\nFor this follow-up, you must call the report_to_parent tool to deliver your final result; writing it directly in your response will not reach the parent agent.`;

type ChildStatus = "pending" | "running" | "completed" | "failed" | "aborted";

interface SingleResult {
	id: string;
	agent: string;
	task: string;
	status: ChildStatus;
	messages: Message[];
	stopReason?: string;
	errorMessage?: string;
}

interface SubagentDetails {
	result?: SingleResult;
	isError: boolean;
}

interface ManagedSubagent {
	id: string;
	agent: string;
	task: string;
	cwd: string;
	status: "running" | "idle" | "failed" | "killed" | "stopped";
	client: RpcClient | null;
	result: SingleResult;
	sessionFile: string;
	parentSessionId: string;
	// Empty when the subagent inherits the parent model.
	model?: string;
	// Empty when the subagent inherits the parent thinking level.
	thinkingLevel?: string;
	tmpPromptDir: string | null;
	tmpPromptPath: string | null;
	abortController: AbortController | null;
	unsubscribeReport: (() => void) | null;
	leaseToken: string;
	reportHandled: boolean;
	stopPromise: Promise<void> | null;
}

const SubagentParams = Type.Object({
	agent: Type.String({ description: "Name of the agent to invoke from ~/.pi/agent/agents" }),
	task: Type.String({ description: "Task to delegate to the subagent" }),
	// Empty when the subagent should inherit the parent session cwd.
	cwd: Type.Optional(Type.String({ description: "Working directory for the subagent (defaults to the parent session cwd)" })),
});

const ReportToParentParams = Type.Object({
	message: Type.String({ description: "Final result or blocker to send to the parent agent" }),
});

const SendMessageParams = Type.Object({
	subagent_id: Type.String({ description: "Subagent ID returned by the subagent tool" }),
	message: Type.String({ description: "Follow-up message or directive to deliver to the subagent" }),
});

const ManageSubagentsParams = Type.Object({
	action: StringEnum(["list", "kill", "resume", "set_model"] as const, {
		description: "Manage subagent sessions: list, kill, resume, or set_model",
	}),
	subagent_id: Type.Optional(Type.String({ description: "Subagent ID (required for kill, resume, set_model)" })),
	provider: Type.Optional(Type.String({ description: "Model provider (required for set_model)" })),
	model_id: Type.Optional(Type.String({ description: "Model ID (required for set_model)" })),
});

function resolveSubagentCwd(requestedCwd: string | undefined, parentCwd: string): string {
	const requested = requestedCwd?.trim();
	if (!requested) return parentCwd;
	const resolved = path.resolve(parentCwd, requested);
	let stat: fs.Stats;
	try {
		stat = fs.statSync(resolved);
	} catch {
		throw new Error(`Subagent cwd does not exist: ${resolved}`);
	}
	if (!stat.isDirectory()) throw new Error(`Subagent cwd is not a directory: ${resolved}`);
	return resolved;
}

interface SessionStats {
	calls: number;
	costUsd: number;
	ctxTokens: number;
	lastActivity: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readSessionStats(sessionFile: string): SessionStats | null {
	let raw: string;
	try {
		raw = fs.readFileSync(sessionFile, "utf-8");
	} catch {
		return null;
	}
	let calls = 0;
	let costUsd = 0;
	let ctxTokens = 0;
	let lastActivity = "";
	for (const line of raw.split("\n")) {
		if (!line.trim()) continue;
		let entry: unknown;
		try {
			entry = JSON.parse(line);
		} catch {
			continue;
		}
		if (!isRecord(entry)) continue;
		if (typeof entry.timestamp === "string" && entry.timestamp > lastActivity) {
			lastActivity = entry.timestamp;
		}
		if (entry.type !== "message") continue;
		const message = entry.message;
		if (!isRecord(message) || message.role !== "assistant") continue;
		calls += 1;
		const usage = message.usage;
		if (!isRecord(usage)) continue;
		const cost = usage.cost;
		if (isRecord(cost) && typeof cost.total === "number" && Number.isFinite(cost.total)) {
			costUsd += cost.total;
		}
		if (typeof usage.totalTokens === "number" && Number.isFinite(usage.totalTokens) && usage.totalTokens > 0) {
			ctxTokens = usage.totalTokens;
		}
	}
	return { calls, costUsd, ctxTokens, lastActivity };
}

function formatSessionStats(sessionFile: string): string {
	const stats = readSessionStats(sessionFile);
	if (!stats) return "";
	const last = stats.lastActivity ? ` | last=${stats.lastActivity}` : "";
	return ` | calls=${stats.calls} | cost=$${stats.costUsd.toFixed(6)} | ctx=${stats.ctxTokens}${last}`;
}

function getFinalOutput(messages: Message[]): string {
	for (let i = messages.length - 1; i >= 0; i--) {
		const msg = messages[i];
		if (msg.role === "assistant") {
			for (const part of msg.content) {
				if (part.type === "text") return part.text;
			}
		}
	}
	return "";
}

function truncateModelOutput(output: string): string {
	const initial = truncateHead(output);
	if (!initial.truncated) return output;
	const body = truncateHead(output, {
		maxLines: DEFAULT_MAX_LINES - 2,
		maxBytes: DEFAULT_MAX_BYTES - 256,
	});
	return body.content ? `${body.content}\n\n[Output truncated.]` : "[Output truncated.]";
}

async function writePromptToTempFile(agentName: string, prompt: string): Promise<{ dir: string; filePath: string }> {
	const dir = await fs.promises.mkdtemp(path.join(os.tmpdir(), "pi-subagent-"));
	const safeName = agentName.replace(/[^\w.-]+/g, "_");
	const filePath = path.join(dir, `prompt-${safeName}.md`);
	await withFileMutationQueue(filePath, async () => {
		await fs.promises.writeFile(filePath, prompt, { encoding: "utf-8", mode: 0o600 });
	});
	return { dir, filePath };
}

function resolvePiCliPath(): string | undefined {
	const currentScript = process.argv[1];
	const isBunVirtualScript =
		currentScript !== undefined &&
		(currentScript.startsWith("/$bunfs/root/") || /^[A-Za-z]:[\\/]~BUN[\\/]root[\\/]/.test(currentScript));
	if (currentScript && !isBunVirtualScript && fs.existsSync(currentScript)) return currentScript;

	for (const dir of (process.env.PATH ?? "").split(path.delimiter)) {
		if (!dir) continue;
		const candidate = path.join(dir, "pi");
		try {
			if (!fs.existsSync(candidate)) continue;
			const real = fs.realpathSync(candidate);
			if (fs.statSync(real).isFile()) return real;
		} catch {
			// Try the next PATH entry.
		}
	}

	const nodeDir = path.dirname(process.execPath);
	for (const candidate of [
		path.resolve(nodeDir, "..", "lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"),
		path.resolve(nodeDir, "..", "lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js"),
	]) {
		try {
			if (fs.existsSync(candidate)) return candidate;
		} catch {
			// Try the next candidate.
		}
	}
	return undefined;
}

function cleanupManagedTempFiles(managed: ManagedSubagent): void {
	if (managed.tmpPromptPath) {
		try {
			fs.unlinkSync(managed.tmpPromptPath);
		} catch {
			/* ignore */
		}
		managed.tmpPromptPath = null;
	}
	if (managed.tmpPromptDir) {
		try {
			fs.rmdirSync(managed.tmpPromptDir);
		} catch {
			/* ignore */
		}
		managed.tmpPromptDir = null;
	}
}

async function stopManaged(managed: ManagedSubagent, status: "failed" | "killed" | "stopped"): Promise<void> {
	const client = managed.client;
	managed.client = null;
	managed.unsubscribeReport?.();
	managed.unsubscribeReport = null;
	if (client) {
		try {
			await client.abort();
		} catch {
			/* ignore */
		}
		try {
			await client.stop();
		} catch {
			/* ignore */
		}
	}
	cleanupManagedTempFiles(managed);
	managed.status = status;
	try {
		updateSubagentRecord(managed.id, { status });
	} catch {
		/* ignore registry update errors during cleanup */
	}
	if (managed.leaseToken) {
		try {
			releaseSubagentLease(managed.id, managed.leaseToken);
		} catch {
			/* ignore */
		}
		managed.leaseToken = "";
	}
}

function applySessionEvent(managed: ManagedSubagent, event: JsonAgentSessionEvent, emitUpdate?: () => void): void {
	if (event.type !== "message_end") return;
	const eventMessage = event.message;
	if (eventMessage.role !== "user" && eventMessage.role !== "assistant" && eventMessage.role !== "toolResult") {
		return;
	}
	const message = eventMessage as Message;
	managed.result.messages.push(message);
	if (message.role === "assistant") {
		managed.result.stopReason = message.stopReason;
		managed.result.errorMessage = message.errorMessage;
	}
	emitUpdate?.();
}

async function promptManaged(
	managed: ManagedSubagent,
	message: string,
	signal: AbortSignal | undefined,
	emitUpdate?: () => void,
): Promise<JsonAgentSessionEvent[]> {
	const client = managed.client;
	if (!client) throw new Error("Subagent process is not running");
	return await new Promise<JsonAgentSessionEvent[]>((resolve, reject) => {
		const events: JsonAgentSessionEvent[] = [];
		let settled = false;
		let unsubscribe = () => {};
		const cleanup = () => {
			unsubscribe();
			if (signal) signal.removeEventListener("abort", onAbort);
		};
		const finish = (error?: unknown, result?: JsonAgentSessionEvent[]) => {
			if (settled) return;
			settled = true;
			cleanup();
			if (error) reject(error);
			else resolve(result ?? events);
		};
		const onAbort = () => {
			if (settled) return;
			client.abort().catch(() => {});
			finish(new Error("Subagent was aborted"));
		};
		unsubscribe = client.onEvent((event) => {
			events.push(event);
			applySessionEvent(managed, event, emitUpdate);
			if (event.type === "agent_settled") finish(undefined, events);
		});
		if (signal) {
			if (signal.aborted) {
				onAbort();
				return;
			}
			signal.addEventListener("abort", onAbort, { once: true });
		}
		client
			.prompt(message)
			.then((disposition) => {
				if (disposition === "handled") finish(undefined, events);
			})
			.catch((error) => finish(error instanceof Error ? error : new Error(String(error))));
	});
}

function withSubagentId(id: string, text: string): string {
	return `${text}\n\nSubagent ID: ${id}`;
}

async function createManagedAgent(
	agent: AgentConfig,
	task: string,
	cwd: string,
	dispatchDefaults: { model?: string; thinkingLevel?: ThinkingLevel },
	approveProject: boolean,
	parentSessionId: string,
): Promise<ManagedSubagent> {
	const id = randomUUID();
	ensureSubagentDirs();
	const leaseToken = acquireSubagentLease(id);
	if (!leaseToken) throw new Error("Failed to acquire subagent lease");
	const result: SingleResult = {
		id,
		agent: agent.name,
		task,
		status: "running",
		messages: [],
	};
	const sessionFile = path.join(getSubagentSessionsDir(), `${id}.jsonl`);
	const args: string[] = ["--session", sessionFile, "--session-dir", getSubagentSessionsDir()];
	const model = agent.model ?? dispatchDefaults.model;
	const thinkingLevel = agent.model ? undefined : dispatchDefaults.thinkingLevel;
	if (model) args.push("--model", model);
	if (thinkingLevel) args.push("--thinking", thinkingLevel);
	if (agent.tools && agent.tools.length > 0) args.push("--tools", [...new Set([...agent.tools, "report_to_parent"])].join(","));
	if (approveProject) args.push("--approve");

	const managed: ManagedSubagent = {
		id,
		agent: agent.name,
		task,
		cwd,
		status: "running",
		client: null,
		result,
		sessionFile: "",
		parentSessionId,
		model,
		thinkingLevel,
		tmpPromptDir: null,
		tmpPromptPath: null,
		abortController: null,
		unsubscribeReport: null,
		leaseToken,
		reportHandled: false,
		stopPromise: null,
	};

	try {
		const systemPrompt = [agent.systemPrompt.trim(), SUBAGENT_SYSTEM_PROMPT].filter(Boolean).join("\n\n");
		const tmp = await writePromptToTempFile(agent.name, systemPrompt);
		managed.tmpPromptDir = tmp.dir;
		managed.tmpPromptPath = tmp.filePath;
		args.push("--append-system-prompt", tmp.filePath);
		const cliPath = resolvePiCliPath();
		if (!cliPath) throw new Error("Failed to locate the Pi CLI entry point for the subagent process");
		const client = new RpcClient({ cliPath, cwd, args, env: { [SUBAGENT_CHILD_ENV]: "1" } });
		managed.client = client;
		await client.start();
		const state = await client.getState();
		if (!state.sessionFile) throw new Error("Subagent did not create a persistent session file");
		managed.sessionFile = state.sessionFile;
		const now = Date.now();
		saveSubagentRecord({
			id,
			agent: agent.name,
			task,
			cwd,
			sessionFile: managed.sessionFile,
			parentSessionId,
			model,
			thinkingLevel,
			approveProject,
			status: "running",
			createdAt: now,
			updatedAt: now,
			owner: currentOwner(),
		});
		return managed;
	} catch (error) {
		result.errorMessage = error instanceof Error ? error.message : String(error);
		result.status = "failed";
		await stopManaged(managed, "failed");
		throw error;
	}
}

function extractReportText(message: unknown): string | null {
	if (typeof message !== "object" || message === null) return null;
	if (!("role" in message) || message.role !== "custom") return null;
	if (!("customType" in message) || message.customType !== SUBAGENT_REPORT_TYPE) return null;
	const content = "content" in message ? message.content : undefined;
	if (typeof content === "string") return content;
	if (!Array.isArray(content)) return null;
	return content
		.map((part) => {
			if (typeof part !== "object" || part === null) return "";
			if (!("type" in part) || part.type !== "text") return "";
			return "text" in part && typeof part.text === "string" ? part.text : "";
		})
		.join("");
}

export default function (pi: ExtensionAPI) {
	const managedById = new Map<string, ManagedSubagent>();
	const assertSessionOwnsSubagent = (id: string, ownerSessionId: string, parentSessionId: string): void => {
		if (ownerSessionId !== parentSessionId) throw new Error(`Subagent ${id} belongs to another session.`);
	};
	const emitSettled = (id: string) => {
		pi.events.emit("gtd:subagent-settled", { id });
	};

	const formatLine = (
		id: string,
		status: string,
		agent: string,
		model: string,
		cwd: string,
		sessionFile: string,
		task: string,
	): string => {
		const preview = task.replace(/\s+/g, " ");
		const taskPreview = preview.length > 120 ? `${preview.slice(0, 120)}...` : preview;
		return `${id} | ${status} | ${agent} | ${model} | cwd=${cwd}${formatSessionStats(sessionFile)} | ${taskPreview}`;
	};

	const formatManaged = (managed: ManagedSubagent): string =>
		formatLine(
			managed.id,
			managed.status === "running" ? "running" : "idle",
			managed.agent,
			managed.model ?? "-",
			managed.cwd,
			managed.sessionFile,
			managed.task,
		);

	const listSubagentLines = (parentSessionId: string): string[] => {
		const activeIds = new Set(managedById.keys());
		const lines: string[] = [];
		for (const managed of managedById.values()) {
			if (managed.status === "killed" || managed.parentSessionId !== parentSessionId) continue;
			lines.push(formatManaged(managed));
		}
		for (const record of listSubagentRecords()) {
			if (activeIds.has(record.id)) continue;
			if (record.parentSessionId !== parentSessionId) continue;
			if (record.status === "killed" || !record.sessionFile || !fs.existsSync(record.sessionFile)) {
				try {
					removeSubagentRecord(record.id);
				} catch {
					/* ignore cleanup errors */
				}
				continue;
			}
			const status =
				isOwnerAlive(record.owner) && record.owner.pid !== process.pid && record.status === "running"
					? "running"
					: "idle";
			lines.push(formatLine(record.id, status, record.agent, record.model ?? "-", record.cwd, record.sessionFile, record.task));
		}
		return lines;
	};

	// Implemented below after lifecycle helpers are initialized; command handlers run later.
	let resumeManagedAgent: (id: string, parentSessionId: string) => Promise<ManagedSubagent>;
	let killSubagentById: (id: string, parentSessionId: string) => Promise<string>;
	let setSubagentModel: (id: string, provider: string, modelId: string, parentSessionId: string) => Promise<string>;

	pi.registerCommand("agents", {
		description: "List and manage persistent subagents: /agents [list|resume <id>|kill <id>|model <id> <provider> <modelId>] (kill deletes permanently)",
		handler: async (args, ctx) => {
			const parts = args.trim().split(/\s+/).filter(Boolean);
			const action = parts[0] ?? "list";
			const sessionId = ctx.sessionManager.getSessionId();
			try {
				if (action === "list") {
					const lines = listSubagentLines(sessionId);
					ctx.ui.notify(lines.length > 0 ? lines.join("\n") : "No subagents recorded.", "info");
					return;
				}
				if (action === "resume") {
					const id = parts[1];
					if (!id) throw new Error("Usage: /agents resume <id>");
					const active = managedById.get(id);
					if (active) {
						assertSessionOwnsSubagent(id, active.parentSessionId, sessionId);
						ctx.ui.notify(`Subagent ${id} is already active.`, "info");
						return;
					}
					await resumeManagedAgent(id, sessionId);
					ctx.ui.notify(`Resumed subagent ${id}.`, "info");
					return;
				}
				if (action === "kill") {
					const id = parts[1];
					if (!id) throw new Error("Usage: /agents kill <id>");
					ctx.ui.notify(await killSubagentById(id, sessionId), "info");
					return;
				}
				if (action === "model") {
					const [, id, provider, modelId] = parts;
					if (!id || !provider || !modelId) throw new Error("Usage: /agents model <id> <provider> <modelId>");
					const model = await setSubagentModel(id, provider, modelId, sessionId);
					ctx.ui.notify(`Model for subagent ${id} set to ${model}.`, "info");
					return;
				}
				throw new Error("Usage: /agents [list|resume <id>|kill <id>|model <id> <provider> <modelId>]");
			} catch (error) {
				ctx.ui.notify(error instanceof Error ? error.message : String(error), "error");
			}
		},
	});

	const notifyParent = (managed: ManagedSubagent, body: string, isError: boolean): void => {
		pi.sendMessage(
			{
				customType: "subagent-result",
				content: truncateModelOutput(withSubagentId(managed.id, body)),
				display: true,
				details: { subagent_id: managed.id, agent: managed.agent, status: managed.result.status, isError },
			},
			{ triggerTurn: true, deliverAs: "followUp" },
		);
	};

	const attachReportListener = (managed: ManagedSubagent): void => {
		const client = managed.client;
		if (!client) return;
		managed.unsubscribeReport = client.onEvent((event) => {
			if (event.type === "agent_start" || event.type === "agent_settled") {
				if (
					managed.reportHandled ||
					managed.stopPromise ||
					managed.status === "killed" ||
					managed.status === "stopped" ||
					managed.status === "failed"
				) {
					return;
				}
				const status = event.type === "agent_start" ? "running" : "idle";
				managed.status = status;
				try {
					updateSubagentRecord(managed.id, { status, owner: currentOwner() });
				} catch {
					/* ignore */
				}
				return;
			}
			if (event.type !== "message_end") return;
			const text = extractReportText(event.message);
			if (text === null) return;
			if (
				managed.reportHandled ||
				managed.status === "killed" ||
				managed.status === "stopped" ||
				managed.status === "failed"
			) {
				return;
			}
			managed.reportHandled = true;
			managed.status = "stopped";
			managed.abortController?.abort();
			managed.abortController = null;
			managed.stopPromise = (async () => {
				try {
					await stopManaged(managed, "stopped");
				} finally {
					managedById.delete(managed.id);
					emitSettled(managed.id);
				}
			})().catch(() => {});
			notifyParent(managed, text || "(no output)", false);
		});
	};

	const runPromptInBackground = (managed: ManagedSubagent, message: string, startIndex: number): void => {
		const controller = new AbortController();
		managed.abortController = controller;
		void (async () => {
			try {
				await promptManaged(managed, message, controller.signal);
				if (managed.status === "killed" || managed.status === "stopped") return;
				if (managed.result.stopReason === "aborted") managed.result.status = "aborted";
				else if (managed.result.stopReason === "error") managed.result.status = "failed";
				else managed.result.status = "completed";
				managed.status = "idle";
				managed.abortController = null;
				try {
					updateSubagentRecord(managed.id, { status: "idle" });
				} catch {
					/* ignore */
				}
				emitSettled(managed.id);
				if (managed.result.status === "failed") {
					const output = getFinalOutput(managed.result.messages.slice(startIndex));
					notifyParent(
						managed,
						`Agent ${managed.result.stopReason || managed.result.status}: ${managed.result.errorMessage || output || "(no output)"}`,
						true,
					);
				}
			} catch (error) {
				if (managed.status === "killed" || managed.status === "stopped") return;
				const text = error instanceof Error ? error.message : String(error);
				const aborted = controller.signal.aborted || /aborted/i.test(text);
				managed.result.errorMessage = text;
				managed.result.status = aborted ? "aborted" : "failed";
				managed.abortController = null;
				await stopManaged(managed, "failed");
				managedById.delete(managed.id);
				emitSettled(managed.id);
				notifyParent(managed, `Agent ${managed.result.status}: ${text}`, true);
			}
		})();
	};

	resumeManagedAgent = async (id: string, parentSessionId: string): Promise<ManagedSubagent> => {
		const existing = managedById.get(id);
		if (existing) {
			assertSessionOwnsSubagent(id, existing.parentSessionId, parentSessionId);
			return existing;
		}
		const record = readSubagentRecord(id);
		if (!record) throw new Error(`Unknown subagent: "${id}"`);
		assertSessionOwnsSubagent(id, record.parentSessionId, parentSessionId);
		if (record.status === "killed") throw new Error(`Subagent ${id} was killed and cannot be resumed.`);
		if (!record.sessionFile || !fs.existsSync(record.sessionFile)) {
			throw new Error(`Subagent session file not found for ${id}.`);
		}
		const agent = loadUserAgents().find((candidate) => candidate.name === record.agent);
		if (!agent) throw new Error(`Unknown agent: "${record.agent}".`);
		const leaseToken = acquireSubagentLease(id);
		if (!leaseToken) throw new Error(`Subagent ${id} is already active in another process.`);

		const result: SingleResult = {
			id,
			agent: record.agent,
			task: record.task,
			status: "pending",
			messages: [],
		};
		const managed: ManagedSubagent = {
			id,
			agent: record.agent,
			task: record.task,
			cwd: record.cwd,
			status: "idle",
			client: null,
			result,
			sessionFile: record.sessionFile,
			parentSessionId: record.parentSessionId,
			model: record.model,
			thinkingLevel: record.thinkingLevel,
			tmpPromptDir: null,
			tmpPromptPath: null,
			abortController: null,
			unsubscribeReport: null,
			leaseToken,
			reportHandled: false,
			stopPromise: null,
		};

		try {
			const args: string[] = ["--session", record.sessionFile, "--session-dir", getSubagentSessionsDir()];
			if (record.model) args.push("--model", record.model);
			if (record.thinkingLevel) args.push("--thinking", record.thinkingLevel);
			if (agent.tools && agent.tools.length > 0) {
				args.push("--tools", [...new Set([...agent.tools, "report_to_parent"])].join(","));
			}
			if (record.approveProject) args.push("--approve");
			const systemPrompt = [agent.systemPrompt.trim(), SUBAGENT_SYSTEM_PROMPT].filter(Boolean).join("\n\n");
			const tmp = await writePromptToTempFile(agent.name, systemPrompt);
			managed.tmpPromptDir = tmp.dir;
			managed.tmpPromptPath = tmp.filePath;
			args.push("--append-system-prompt", tmp.filePath);
			const cliPath = resolvePiCliPath();
			if (!cliPath) throw new Error("Failed to locate the Pi CLI entry point for the subagent process");
			const client = new RpcClient({ cliPath, cwd: record.cwd, args, env: { [SUBAGENT_CHILD_ENV]: "1" } });
			managed.client = client;
			managedById.set(id, managed);
			await client.start();
			const state = await client.getState();
			if (state.sessionFile) managed.sessionFile = state.sessionFile;
			attachReportListener(managed);
			updateSubagentRecord(id, {
				status: "idle",
				owner: currentOwner(),
				sessionFile: managed.sessionFile,
			});
			return managed;
		} catch (error) {
			managedById.delete(id);
			const message = error instanceof Error ? error.message : String(error);
			managed.result.errorMessage = message;
			managed.result.status = "failed";
			try {
				await stopManaged(managed, "failed");
			} catch {
				/* ignore */
			}
			updateSubagentRecord(id, { status: record.status, owner: record.owner });
			throw error instanceof Error ? error : new Error(message);
		}
	};

	killSubagentById = async (id: string, parentSessionId: string): Promise<string> => {
		const managed = managedById.get(id);
		if (managed) {
			assertSessionOwnsSubagent(id, managed.parentSessionId, parentSessionId);
			if (managed.stopPromise) await managed.stopPromise;
			managed.status = "killed";
			managed.result.status = "aborted";
			managed.result.errorMessage ||= "Subagent was killed";
			managed.abortController?.abort();
			managed.abortController = null;
			await stopManaged(managed, "killed");
			managedById.delete(id);
			removeSubagentRecord(id);
			emitSettled(id);
			return `Killed subagent ${id}.`;
		}
		const record = readSubagentRecord(id);
		if (!record) throw new Error(`Unknown subagent: "${id}"`);
		assertSessionOwnsSubagent(id, record.parentSessionId, parentSessionId);
		if (isOwnerAlive(record.owner) && record.owner.pid !== process.pid) {
			throw new Error(`Subagent ${id} is active in another process.`);
		}
		removeSubagentRecord(id);
		emitSettled(id);
		return `Killed subagent ${id}.`;
	};

	setSubagentModel = async (id: string, provider: string, modelId: string, parentSessionId: string): Promise<string> => {
		const normalizedProvider = provider.trim();
		const normalizedModel = modelId.trim();
		if (!normalizedProvider || !normalizedModel) throw new Error("provider and model_id are required.");
		const managed = managedById.get(id);
		const record = readSubagentRecord(id);
		if (!managed && !record) throw new Error(`Unknown subagent: "${id}"`);
		if (managed) assertSessionOwnsSubagent(id, managed.parentSessionId, parentSessionId);
		if (record) assertSessionOwnsSubagent(id, record.parentSessionId, parentSessionId);
		if (managed?.status === "killed" || record?.status === "killed") {
			throw new Error(`Subagent ${id} was killed and its model cannot be changed.`);
		}
		const model = `${normalizedProvider}/${normalizedModel}`;
		if (managed?.client) {
			await managed.client.setModel(normalizedProvider, normalizedModel);
			managed.model = model;
			if (record) updateSubagentRecord(id, { model });
		} else if (record) {
			updateSubagentRecord(id, { model });
		}
		return model;
	};

	pi.on("tool_result", (event) => {
		if (event.toolName === "subagent") {
			const details = event.details as SubagentDetails | undefined;
			if (details?.isError) return { isError: true };
			return;
		}
		if (event.toolName === "send_message" || event.toolName === "manage_subagents") {
			const details = event.details as { isError?: boolean } | undefined;
			if (details?.isError) return { isError: true };
		}
	});

	pi.on("session_shutdown", async () => {
		const managed = Array.from(managedById.values());
		await Promise.all(
			managed.map(async (item) => {
				if (item.stopPromise) {
					await item.stopPromise;
					return;
				}
				if (item.client) {
					item.status = "stopped";
					item.result.status = "aborted";
					item.abortController?.abort();
					item.abortController = null;
					await stopManaged(item, "stopped");
				}
			}),
		);
	});

	pi.registerTool({
		name: "subagent",
		label: "Subagent",
		description: `Start a subagent task. Returns a subagent ID immediately; the result arrives later as a message. After starting it, do not sleep, poll, schedule timers, or inspect subagent progress; end your turn and wait for the result message (unless doing unrelated independent work). Use send_message for follow-ups and manage_subagents to list, resume, change model, or kill.`,
		parameters: SubagentParams,

		async execute(_toolCallId, params, signal, _onUpdate, ctx) {
			const agents = loadUserAgents();
			const dispatchDefaults = {
				model: ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : undefined,
				thinkingLevel: ctx.thinkingLevel,
			};
			const findAgent = (name: string) => agents.find((candidate) => candidate.name === name);

			const agent = params.agent ? findAgent(params.agent) : undefined;
			if (!agent || !params.task) {
				const available = agents.map((a) => `"${a.name}"`).join(", ") || "none";
				return {
					content: [{ type: "text", text: `Unknown agent: "${params.agent ?? ""}". Available agents: ${available}.` }],
					details: { isError: true } as SubagentDetails,
				};
			}
			if (signal?.aborted) {
				return {
					content: [{ type: "text", text: "Subagent was aborted before starting" }],
					details: { isError: true } as SubagentDetails,
				};
			}
			let managed: ManagedSubagent;
			try {
				const cwd = resolveSubagentCwd(params.cwd, ctx.cwd);
				managed = await createManagedAgent(
					agent,
					params.task,
					cwd,
					dispatchDefaults,
					ctx.isProjectTrusted(),
					ctx.sessionManager.getSessionId(),
				);
			} catch (error) {
				const message = error instanceof Error ? error.message : String(error);
				return {
					content: [{ type: "text", text: `Agent failed: ${message}` }],
					details: { isError: true } as SubagentDetails,
				};
			}
			managedById.set(managed.id, managed);
			attachReportListener(managed);
			runPromptInBackground(managed, `Task: ${params.task}`, 0);
			return {
				content: [{ type: "text", text: `Subagent running.\n\nSubagent ID: ${managed.id}` }],
				details: { result: managed.result, isError: false } as SubagentDetails,
			};
		},

		renderCall(args, theme, _context) {
			const preview = args.task ? (args.task.length > 60 ? `${args.task.slice(0, 60)}...` : args.task) : "...";
			const text =
				theme.fg("toolTitle", theme.bold("subagent ")) +
				theme.fg("accent", args.agent || "...") +
				`\n  ${theme.fg("dim", preview)}`;
			return new Text(text, 0, 0);
		},

		renderResult(result, _options, theme, _context) {
			const text = result.content[0];
			return new Text(theme.fg("toolOutput", text?.type === "text" ? text.text : "(no output)"), 0, 0);
		},
	});

	pi.registerTool({
		name: "send_message",
		label: "Send Message",
		description:
			"Send a follow-up message to a subagent by ID. Running subagents receive it as steering; idle subagents resume and report back later as a message.",
		parameters: SendMessageParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			const parentSessionId = ctx.sessionManager.getSessionId();
			let managed = managedById.get(params.subagent_id);
			if (managed) {
				try {
					assertSessionOwnsSubagent(params.subagent_id, managed.parentSessionId, parentSessionId);
				} catch (error) {
					return {
						content: [{ type: "text", text: error instanceof Error ? error.message : String(error) }],
						details: { isError: true, subagent_id: params.subagent_id },
					};
				}
				if (managed.stopPromise) {
					await managed.stopPromise;
					managed = managedById.get(params.subagent_id);
				}
			}
			if (!managed) {
				try {
					managed = await resumeManagedAgent(params.subagent_id, parentSessionId);
				} catch (error) {
					const message = error instanceof Error ? error.message : String(error);
					return {
						content: [{ type: "text", text: message }],
						details: { isError: true, subagent_id: params.subagent_id },
					};
				}
			}
			if (managed.status === "killed" || managed.status === "failed" || !managed.client) {
				return {
					content: [{ type: "text", text: `Subagent ${managed.id} is ${managed.status} and cannot receive messages.` }],
					details: { isError: true, subagent_id: managed.id, status: managed.status },
				};
			}

			const followUpMessage = `${params.message}${FOLLOW_UP_REPORT_INSTRUCTION}`;
			if (managed.status === "running") {
				try {
					const disposition = await managed.client.steer(followUpMessage);
					return {
						content: [{ type: "text", text: `Message queued to running subagent ${managed.id} (${disposition}).` }],
						details: { isError: false, subagent_id: managed.id, status: managed.status },
					};
				} catch (error) {
					const message = error instanceof Error ? error.message : String(error);
					return {
						content: [{ type: "text", text: `Failed to message subagent ${managed.id}: ${message}` }],
						details: { isError: true, subagent_id: managed.id, status: managed.status },
					};
				}
			}

			const startIndex = managed.result.messages.length;
			managed.status = "running";
			managed.result.status = "running";
			managed.result.errorMessage = undefined;
			managed.result.stopReason = undefined;
			try {
				updateSubagentRecord(managed.id, { status: "running", owner: currentOwner() });
			} catch {
				/* ignore */
			}
			runPromptInBackground(managed, followUpMessage, startIndex);
			return {
				content: [{ type: "text", text: `Message sent to subagent ${managed.id}.` }],
				details: { isError: false, subagent_id: managed.id, status: managed.status },
			};
		},

		renderCall(args, theme, _context) {
			const preview =
				typeof args.message === "string" && args.message.length > 60
					? `${args.message.slice(0, 60)}...`
					: (args.message ?? "...");
			return new Text(
				theme.fg("toolTitle", theme.bold("send_message ")) +
					theme.fg("accent", args.subagent_id || "...") +
					`\n  ${theme.fg("dim", preview)}`,
				0,
				0,
			);
		},

		renderResult(result, _options, theme, _context) {
			const text = result.content[0];
			return new Text(theme.fg("toolOutput", text?.type === "text" ? text.text : "(no output)"), 0, 0);
		},
	});

	pi.registerTool({
		name: "manage_subagents",
		label: "Manage Subagents",
		description:
			"Manage persistent subagents. action='list' shows IDs, status, agent, model, cwd, calls, cost, ctx, last activity, and task; action='kill' permanently stops and removes one; action='resume' reloads a saved session; action='set_model' changes model using subagent_id, provider, model_id.",
		parameters: ManageSubagentsParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			if (params.action === "list") {
				const lines = listSubagentLines(ctx.sessionManager.getSessionId());
				if (lines.length === 0) {
					return {
						content: [{ type: "text", text: "No subagents recorded." }],
						details: { isError: false, action: "list" },
					};
				}
				return {
					content: [{ type: "text", text: lines.join("\n") }],
					details: { isError: false, action: "list" },
				};
			}

			const targetId = params.subagent_id?.trim();
			if (!targetId) {
				return {
					content: [{ type: "text", text: `action='${params.action}' requires subagent_id.` }],
					details: { isError: true, action: params.action },
				};
			}
			const sessionId = ctx.sessionManager.getSessionId();
			try {
				if (params.action === "resume") {
					const active = managedById.get(targetId);
					if (active) {
						assertSessionOwnsSubagent(targetId, active.parentSessionId, sessionId);
						return {
							content: [{ type: "text", text: `Subagent ${targetId} is already active.` }],
							details: { isError: false, action: "resume", subagent_id: targetId },
						};
					}
					await resumeManagedAgent(targetId, sessionId);
					return {
						content: [{ type: "text", text: `Resumed subagent ${targetId}.` }],
						details: { isError: false, action: "resume", subagent_id: targetId },
					};
				}
				if (params.action === "set_model") {
					const provider = params.provider?.trim();
					const modelId = params.model_id?.trim();
					if (!provider || !modelId) {
						throw new Error("action='set_model' requires provider and model_id.");
					}
					const model = await setSubagentModel(targetId, provider, modelId, sessionId);
					return {
						content: [{ type: "text", text: `Model for subagent ${targetId} set to ${model}.` }],
						details: { isError: false, action: "set_model", subagent_id: targetId, model },
					};
				}
				const message = await killSubagentById(targetId, sessionId);
				return {
					content: [{ type: "text", text: message }],
					details: { isError: false, action: "kill", subagent_id: targetId },
				};
			} catch (error) {
				return {
					content: [{ type: "text", text: error instanceof Error ? error.message : String(error) }],
					details: { isError: true, action: params.action, subagent_id: targetId },
				};
			}
		},

		renderCall(args, theme, _context) {
			let text =
				theme.fg("toolTitle", theme.bold("manage_subagents ")) + theme.fg("accent", args.action || "...");
			if (args.subagent_id) text += theme.fg("muted", ` ${args.subagent_id}`);
			return new Text(text, 0, 0);
		},

		renderResult(result, _options, theme, _context) {
			const text = result.content[0];
			return new Text(theme.fg("toolOutput", text?.type === "text" ? text.text : "(no output)"), 0, 0);
		},
	});

	if (process.env[SUBAGENT_CHILD_ENV] === "1") {
		pi.registerTool({
			name: "report_to_parent",
			label: "Report to Parent",
			description:
				"Send the final result or blocker to the parent agent. Call only when the task is fully complete or when blocked and needing input from the parent; never for intermediate progress or waiting states.",
			parameters: ReportToParentParams,
			executionMode: "sequential",

			async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
				const message = params.message.trim();
				if (message.length === 0) {
					return {
						content: [{ type: "text", text: "Report message must not be empty." }],
						details: { isError: true },
					};
				}
				pi.events.emit(SUBAGENT_REPORTING_EVENT);
				pi.sendMessage(
					{ customType: SUBAGENT_REPORT_TYPE, content: message, display: false },
					{ triggerTurn: false },
				);
				return {
					content: [{ type: "text", text: "Reported final result to parent." }],
					details: { isError: false },
				};
			},

			renderCall(args, theme, _context) {
				const preview =
					typeof args.message === "string" && args.message.length > 60
						? `${args.message.slice(0, 60)}...`
						: (args.message ?? "...");
				return new Text(
					theme.fg("toolTitle", theme.bold("report_to_parent ")) + `\n  ${theme.fg("dim", preview)}`,
					0,
					0,
				);
			},

			renderResult(result, _options, theme, _context) {
				const text = result.content[0];
				return new Text(theme.fg("toolOutput", text?.type === "text" ? text.text : "(no output)"), 0, 0);
			},
		});
	}
}
