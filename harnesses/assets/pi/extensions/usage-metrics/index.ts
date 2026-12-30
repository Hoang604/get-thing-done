import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import type { Usage } from "@earendil-works/pi-ai";
import { appendRecords, importAllSessions, importSessionFile } from "./ledger.ts";
import { formatSummary, parseReportArgs, runReport } from "./report.ts";
import type { UsageRecord, UsageTokens } from "./types.ts";

interface PendingRequest {
	startedAt: number;
	firstTokenAt: number | null;
	attempts: number;
	completedAt: number | null;
}

function finiteOrZero(value: unknown): number {
	return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : 0;
}

function objectNumberField(value: unknown, field: string): number {
	if (typeof value !== "object" || value === null || !(field in value)) return 0;
	return finiteOrZero((value as Record<string, unknown>)[field]);
}

function toTokens(usage: Usage): UsageTokens {
	return {
		input: finiteOrZero(usage?.input),
		output: finiteOrZero(usage?.output),
		cacheRead: finiteOrZero(usage?.cacheRead),
		cacheWrite: finiteOrZero(usage?.cacheWrite),
		reasoning: objectNumberField(usage, "reasoning"),
		totalTokens: objectNumberField(usage, "totalTokens"),
		costTotal: finiteOrZero(usage?.cost?.total),
	};
}

function isStreamDelta(value: unknown): boolean {
	if (typeof value !== "object" || value === null || !("type" in value)) return false;
	return typeof value.type === "string" && value.type.endsWith("_delta");
}

function errorMessage(error: unknown): string {
	return error instanceof Error ? error.message : String(error);
}

export default function usageMetricsExtension(pi: ExtensionAPI): void {
	let pending: PendingRequest | null = null;

	const resetPending = (): void => {
		pending = { startedAt: Date.now(), firstTokenAt: null, attempts: 0, completedAt: null };
	};

	pi.on("before_provider_request", () => {
		resetPending();
	});

	pi.on("after_provider_response", () => {
		if (pending) pending.attempts += 1;
	});

	pi.on("message_update", (event) => {
		if (!pending || pending.firstTokenAt !== null) return;
		if (event.message.role !== "assistant") return;
		if (isStreamDelta(event.assistantMessageEvent)) pending.firstTokenAt = Date.now();
	});

	pi.on("message_end", (event) => {
		if (!pending) return;
		if (event.message.role !== "assistant") return;
		pending.completedAt = Date.now();
	});

	pi.on("turn_end", (event, ctx) => {
		if (event.message.role !== "assistant") return;
		const request = pending;
		pending = null;
		const message = event.message;
		const startedAt = request?.startedAt ?? message.timestamp;
		const completedAt = request?.completedAt ?? Date.now();
		const durationMs = message.durationMs ?? Math.max(0, completedAt - startedAt);
		const sessionId = ctx.sessionManager.getSessionId();
		const record: UsageRecord = {
			version: 1,
			id: `${sessionId}:${event.messageEntryId}`,
			kind: "assistant",
			source: "live",
			provider: message.provider,
			model: message.model,
			api: message.api ?? null,
			sessionId,
			sessionPath: ctx.sessionManager.getSessionFile() ?? null,
			cwd: ctx.sessionManager.getCwd(),
			entryId: event.messageEntryId,
			startedAt,
			completedAt,
			durationMs,
			ttftMs: request && request.firstTokenAt !== null ? Math.max(0, request.firstTokenAt - request.startedAt) : null,
			attempts: request ? request.attempts : null,
			tokens: toTokens(message.usage),
			stopReason: message.stopReason ?? null,
			thinkingLevel: message.thinkingLevel ?? null,
		};
		try {
			appendRecords([record]);
		} catch {
			// Metrics recording must never break a pi turn.
		}
	});

	pi.on("agent_end", () => {
		pending = null;
	});

	pi.on("session_start", () => {
		setTimeout(() => {
			try {
				importAllSessions();
			} catch {
				// Best-effort background backfill.
			}
		}, 0);
	});

	pi.on("session_compact", (_event, ctx: ExtensionContext) => {
		const sessionFile = ctx.sessionManager.getSessionFile();
		if (!sessionFile) return;
		try {
			importSessionFile(sessionFile);
		} catch {
			// Best-effort compaction import.
		}
	});

	pi.registerCommand("usage-metrics", {
		description: "Show cache hit/miss, TTFT, TPS and cost metrics grouped by provider and idle gap: /usage-metrics [--summary|--json] [--since 7d] [--provider name]",
		handler: async (args, ctx) => {
			try {
				const argv = args.trim() ? args.trim().split(/\s+/) : [];
				const options = parseReportArgs(argv);
				if (options.help) {
					ctx.ui.notify("Usage: /usage-metrics [--since 7d] [--until 2026-01-01] [--provider name] [--model name] [--kind assistant] [--json]", "info");
					return;
				}
				const result = runReport(options);
				ctx.ui.notify(options.json ? JSON.stringify(result, null, 2) : formatSummary(result), "info");
			} catch (error) {
				ctx.ui.notify(`usage-metrics: ${errorMessage(error)}`, "error");
			}
		},
	});
}
