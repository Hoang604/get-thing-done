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

const SUBAGENT_CHILD_ENV = "PI_SUBAGENT_CHILD";
const SUBAGENT_REPORT_TYPE = "subagent-report";
const SUBAGENT_SYSTEM_PROMPT = `You are a subagent working under a parent agent. Your final response is not delivered to the parent; use the report_to_parent tool to deliver your final result. Call report_to_parent only when your assigned task is fully complete, or when you are blocked and need a decision from the parent. Do not call it for intermediate progress, status updates, timer waits, or nested subagent waits; continue working silently through those states.`;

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
	status: "running" | "idle" | "failed" | "killed";
	client: RpcClient | null;
	result: SingleResult;
	tmpPromptDir: string | null;
	tmpPromptPath: string | null;
	abortController: AbortController | null;
	unsubscribeReport: (() => void) | null;
}

const SubagentParams = Type.Object({
	agent: Type.String({ description: "Name of the agent to invoke from ~/.pi/agent/agents" }),
	task: Type.String({ description: "Task to delegate to the subagent" }),
});

const ReportToParentParams = Type.Object({
	message: Type.String({ description: "Final result or blocker to send to the parent agent" }),
});

const SendMessageParams = Type.Object({
	subagent_id: Type.String({ description: "Subagent ID returned by the subagent tool" }),
	message: Type.String({ description: "Follow-up message or directive to deliver to the subagent" }),
});

const ManageSubagentsParams = Type.Object({
	action: StringEnum(["list", "kill"] as const, {
		description: "Manage subagent sessions: list them or kill one by ID",
	}),
	subagent_id: Type.Optional(Type.String({ description: "Subagent ID to kill (required for action='kill')" })),
});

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

async function stopManaged(managed: ManagedSubagent, status: "failed" | "killed"): Promise<void> {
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
): Promise<ManagedSubagent> {
	const id = randomUUID();
	const result: SingleResult = {
		id,
		agent: agent.name,
		task,
		status: "running",
		messages: [],
	};
	const args: string[] = ["--no-session"];
	const model = agent.model ?? dispatchDefaults.model;
	if (model) args.push("--model", model);
	if (!agent.model && dispatchDefaults.thinkingLevel) args.push("--thinking", dispatchDefaults.thinkingLevel);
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
		tmpPromptDir: null,
		tmpPromptPath: null,
		abortController: null,
		unsubscribeReport: null,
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
	const emitSettled = (id: string) => {
		pi.events.emit("gtd:subagent-settled", { id });
	};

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
			if (event.type !== "message_end") return;
			const text = extractReportText(event.message);
			if (text === null) return;
			notifyParent(managed, text || "(no output)", false);
		});
	};

	const runPromptInBackground = (managed: ManagedSubagent, message: string, startIndex: number): void => {
		const controller = new AbortController();
		managed.abortController = controller;
		void (async () => {
			try {
				await promptManaged(managed, message, controller.signal);
				if (managed.status === "killed") return;
				if (managed.result.stopReason === "aborted") managed.result.status = "aborted";
				else if (managed.result.stopReason === "error") managed.result.status = "failed";
				else managed.result.status = "completed";
				managed.status = "idle";
				managed.abortController = null;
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
				if (managed.status === "killed") return;
				const text = error instanceof Error ? error.message : String(error);
				const aborted = controller.signal.aborted || /aborted/i.test(text);
				managed.result.errorMessage = text;
				managed.result.status = aborted ? "aborted" : "failed";
				managed.abortController = null;
				await stopManaged(managed, aborted ? "killed" : "failed");
				emitSettled(managed.id);
				notifyParent(managed, `Agent ${managed.result.status}: ${text}`, true);
			}
		})();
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
				if (item.client) {
					item.status = "killed";
					item.result.status = "aborted";
					item.abortController?.abort();
					item.abortController = null;
					await stopManaged(item, "killed");
				}
			}),
		);
	});

	pi.registerTool({
		name: "subagent",
		label: "Subagent",
		description: `Start a subagent task. Returns a subagent ID immediately; the result arrives later as a message. Use send_message for follow-ups and manage_subagents to list or kill.`,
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
				managed = await createManagedAgent(
					agent,
					params.task,
					ctx.cwd,
					dispatchDefaults,
					ctx.isProjectTrusted(),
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

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
			const managed = managedById.get(params.subagent_id);
			if (!managed) {
				return {
					content: [{ type: "text", text: `Unknown subagent: "${params.subagent_id}"` }],
					details: { isError: true, subagent_id: params.subagent_id },
				};
			}
			if (managed.status === "killed" || managed.status === "failed" || !managed.client) {
				return {
					content: [{ type: "text", text: `Subagent ${managed.id} is ${managed.status} and cannot receive messages.` }],
					details: { isError: true, subagent_id: managed.id, status: managed.status },
				};
			}

			if (managed.status === "running") {
				try {
					const disposition = await managed.client.steer(params.message);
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
			runPromptInBackground(managed, params.message, startIndex);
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
			"Manage subagents spawned in this session. action='list' shows subagent IDs and status; action='kill' stops one subagent by subagent_id.",
		parameters: ManageSubagentsParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
			if (params.action === "list") {
				const entries = Array.from(managedById.values());
				if (entries.length === 0) {
					return {
						content: [{ type: "text", text: "No subagents in this session." }],
						details: { isError: false, action: "list" },
					};
				}
				const lines = entries.map((managed) => {
					const preview = managed.task.replace(/\s+/g, " ");
					const taskPreview = preview.length > 120 ? `${preview.slice(0, 120)}...` : preview;
					return `${managed.id} | ${managed.agent} | ${managed.status} | cwd=${managed.cwd} | ${taskPreview}`;
				});
				return {
					content: [{ type: "text", text: lines.join("\n") }],
					details: { isError: false, action: "list" },
				};
			}

			const targetId = params.subagent_id?.trim();
			if (!targetId) {
				return {
					content: [{ type: "text", text: "action='kill' requires subagent_id." }],
					details: { isError: true, action: "kill" },
				};
			}
			const managed = managedById.get(targetId);
			if (!managed) {
				return {
					content: [{ type: "text", text: `Unknown subagent: "${targetId}"` }],
					details: { isError: true, action: "kill", subagent_id: targetId },
				};
			}
			if (managed.status === "killed") {
				return {
					content: [{ type: "text", text: `Subagent ${managed.id} is already killed.` }],
					details: { isError: false, action: "kill", subagent_id: managed.id },
				};
			}
			managed.status = "killed";
			managed.result.status = "aborted";
			managed.result.errorMessage ||= "Subagent was killed";
			managed.abortController?.abort();
			managed.abortController = null;
			await stopManaged(managed, "killed");
			emitSettled(managed.id);
			return {
				content: [{ type: "text", text: `Killed subagent ${managed.id}.` }],
				details: { isError: false, action: "kill", subagent_id: managed.id },
			};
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
