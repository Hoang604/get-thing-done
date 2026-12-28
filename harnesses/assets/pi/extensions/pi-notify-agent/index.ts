import { execFile, spawnSync } from "node:child_process";
import path from "node:path";
import type { AgentMessage } from "@earendil-works/pi-agent-core";
import type { AssistantMessage, TextContent } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const DEFAULT_MIN_NOTIFY_MS = 3000;

type AgentOutcome = "success" | "error" | "aborted" | "other";
type NotifyKind = "success" | "error";

const commandExistsCache = new Map<string, boolean>();

function runDetached(command: string, args: string[]): void {
	execFile(command, args, () => {
		// Swallow errors. Notifications should never break the agent.
	});
}

function commandExists(command: string): boolean {
	const cached = commandExistsCache.get(command);
	if (cached !== undefined) return cached;

	const result = spawnSync("which", [command], { stdio: "ignore" });
	const exists = result.status === 0;
	commandExistsCache.set(command, exists);
	return exists;
}

function hasDesktopSession(): boolean {
	return Boolean(process.env.DISPLAY || process.env.WAYLAND_DISPLAY || process.env.DBUS_SESSION_BUS_ADDRESS);
}

function formatDuration(ms: number): string {
	const seconds = ms / 1000;
	if (seconds < 10) return `${seconds.toFixed(1)}s`;
	return `${Math.round(seconds)}s`;
}

function firstLine(text: string | undefined): string | undefined {
	if (!text) return undefined;
	const line = text
		.split(/\r?\n/)
		.map((part) => part.trim())
		.find(Boolean);
	if (!line) return undefined;
	return line.length > 100 ? `${line.slice(0, 97)}...` : line;
}

function getProjectLabel(ctx: ExtensionContext, pi: ExtensionAPI): string {
	const cwdName = path.basename(ctx.cwd);
	const sessionName = pi.getSessionName();
	return sessionName ? `${sessionName} (${cwdName})` : cwdName;
}

function notifyKitty(title: string, body: string): void {
	process.stdout.write(`\x1b]99;i=1:d=0;${title}\x1b\\`);
	process.stdout.write(`\x1b]99;i=1:p=body;${body}\x1b\\`);
}

function notifyOsc777(title: string, body: string): void {
	process.stdout.write(`\x1b]777;notify;${title};${body}\x07`);
}

function sendTerminalNotification(title: string, body: string): void {
	if (process.env.KITTY_WINDOW_ID) {
		notifyKitty(title, body);
		return;
	}
	notifyOsc777(title, body);
}

function sendDesktopNotification(title: string, body: string): boolean {
	if (hasDesktopSession() && commandExists("notify-send")) {
		runDetached("notify-send", [title, body]);
		return true;
	}

	return false;
}

function isAssistantMessage(message: AgentMessage): message is AssistantMessage {
	return message.role === "assistant" && Array.isArray(message.content);
}

function getTextContent(message: AssistantMessage): string {
	return message.content
		.filter((block): block is TextContent => block.type === "text")
		.map((block) => block.text)
		.join("\n");
}

function getLastAssistantMessage(messages: AgentMessage[]): AssistantMessage | undefined {
	return [...messages].reverse().find(isAssistantMessage);
}

function parseBoolean(value: boolean | string | undefined, fallback: boolean): boolean {
	if (typeof value === "boolean") return value;
	if (typeof value !== "string") return fallback;

	switch (value.trim().toLowerCase()) {
		case "1":
		case "true":
		case "on":
		case "yes":
		case "y":
			return true;
		case "0":
		case "false":
		case "off":
		case "no":
		case "n":
			return false;
		default:
			return fallback;
	}
}

function parseMinMs(value: boolean | string | undefined): number {
	if (typeof value === "string") {
		const parsed = Number.parseInt(value, 10);
		if (Number.isFinite(parsed) && parsed >= 0) return parsed;
	}
	return DEFAULT_MIN_NOTIFY_MS;
}

function resolveOutcome(
	lastAssistant: AssistantMessage | undefined,
	lastProviderErrorStatus: number | null,
): { outcome: AgentOutcome; reason?: string } {
	const stopReason = lastAssistant?.stopReason;

	if (stopReason === "stop") return { outcome: "success" };
	if (stopReason === "aborted") return { outcome: "aborted", reason: stopReason };
	if (stopReason === "error") return { outcome: "error", reason: stopReason };
	if (lastProviderErrorStatus && lastProviderErrorStatus >= 400) {
		return { outcome: "error", reason: `HTTP ${lastProviderErrorStatus}` };
	}
	if (!lastAssistant) {
		return { outcome: "other", reason: "assistant message missing" };
	}
	return { outcome: "other", reason: stopReason ?? "unknown" };
}

function notifyOutcome(
	pi: ExtensionAPI,
	ctx: ExtensionContext,
	durationMs: number,
	kind: NotifyKind,
	reason?: string,
	messagePreview?: string,
): void {
	const label = getProjectLabel(ctx, pi);
	const duration = formatDuration(durationMs);
	const title = kind === "success" ? "Pi - Job finished" : "Pi - Agent stopped with error";

	let body = `${label} • ${duration}`;
	if (kind === "error" && reason) body += ` • ${reason}`;
	else if (messagePreview) body += ` • ${messagePreview}`;

	if (!sendDesktopNotification(title, body)) {
		sendTerminalNotification(title, body);
	}
}

export default function notifyExtension(pi: ExtensionAPI): void {
	pi.registerFlag("notify-min-ms", {
		description: "Minimum agent runtime before sending a notification (milliseconds)",
		type: "string",
		default: String(DEFAULT_MIN_NOTIFY_MS),
	});
	pi.registerFlag("notify-success", {
		description: "Send notifications for successful completions: on/off",
		type: "string",
		default: "on",
	});
	pi.registerFlag("notify-error", {
		description: "Send notifications for errors/stops: on/off",
		type: "string",
		default: "on",
	});

	let agentStartedAt: number | null = null;
	let lastProviderErrorStatus: number | null = null;
	let lastAssistantThisRun: AssistantMessage | undefined;

	pi.on("agent_start", async () => {
		agentStartedAt = Date.now();
		lastProviderErrorStatus = null;
		lastAssistantThisRun = undefined;
	});

	pi.on("message_end", async (event) => {
		if (isAssistantMessage(event.message)) {
			lastAssistantThisRun = event.message;
		}
	});

	pi.on("after_provider_response", async (event) => {
		if (event.status >= 400) {
			lastProviderErrorStatus = event.status;
		}
	});

	pi.on("agent_end", async (event, ctx) => {
		const startedAt = agentStartedAt;
		agentStartedAt = null;

		if (startedAt === null) return;

		const durationMs = Date.now() - startedAt;
		if (durationMs < parseMinMs(pi.getFlag("notify-min-ms"))) return;

		const notifySuccess = parseBoolean(pi.getFlag("notify-success"), true);
		const notifyError = parseBoolean(pi.getFlag("notify-error"), true);

		const lastAssistant = lastAssistantThisRun ?? getLastAssistantMessage(event.messages);
		const preview = firstLine(lastAssistant ? getTextContent(lastAssistant) : undefined);
		const { outcome, reason } = resolveOutcome(lastAssistant, lastProviderErrorStatus);

		if (outcome === "aborted") return;
		if (outcome === "success") {
			if (!notifySuccess) return;
			notifyOutcome(pi, ctx, durationMs, "success", undefined, preview);
			return;
		}

		if (!notifyError) return;
		notifyOutcome(pi, ctx, durationMs, "error", reason, preview);
	});

	pi.registerCommand("notify-test", {
		description: "Test notification delivery: /notify-test [success|error]",
		handler: async (args, ctx) => {
			const mode = args.trim().toLowerCase();
			const kind: NotifyKind = mode === "error" ? "error" : "success";
			notifyOutcome(
				pi,
				ctx,
				4200,
				kind,
				kind === "error" ? "manual test" : undefined,
				"manual test",
			);
			ctx.ui.notify(`notify-test: ${kind}`, kind === "error" ? "warning" : "info");
		},
	});

	pi.registerCommand("notify-status", {
		description: "Show active notification settings",
		handler: async (_args, ctx) => {
			const minMs = parseMinMs(pi.getFlag("notify-min-ms"));
			const success = parseBoolean(pi.getFlag("notify-success"), true);
			const error = parseBoolean(pi.getFlag("notify-error"), true);
			const lines = [
				`notify-min-ms: ${minMs}`,
				`notify-success: ${success ? "on" : "off"}`,
				`notify-error: ${error ? "on" : "off"}`,
			];
			ctx.ui.notify(lines.join("\n"), "info");
		},
	});
}
