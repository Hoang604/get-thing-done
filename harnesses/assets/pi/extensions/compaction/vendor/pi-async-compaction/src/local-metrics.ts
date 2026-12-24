import { randomUUID } from "node:crypto";
import { closeSync, constants, openSync, writeFileSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { buildSessionProjection, getLatestCompactionEntry, type ExtensionContext } from "@earendil-works/pi-coding-agent";
import type { AsyncCompactionLifecycleEvent } from "./diagnostics";
import { estimateMessagesTokens } from "./utils";

const MAX_BYTES = 1_048_576;
type CommitSource = "boundary" | "session" | "native";

function tokenCount(value: number | undefined): number | undefined {
	return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

/** Only the built-in registration uses this sink. Never serialize an event, entry or provider object directly. */
export function createLocalMetrics(strategy: "pi") {
	const directory = process.env.PI_ASYNC_PREFIX_COMPACTION_DIAGNOSTICS_DIR;
	if (!directory || !isAbsolute(directory)) return undefined;
	const file = join(directory, `async-compaction-${randomUUID()}.jsonl`);
	let bytes = 0;
	let readyMs: number | undefined;
	let job = 0;

	function record(fields: () => Record<string, string | number | undefined>) {
		if (bytes >= MAX_BYTES) return;
		try {
			const line = JSON.stringify({ atMs: Date.now(), strategy, ...fields() }) + "\n";
			const length = Buffer.byteLength(line);
			if (bytes + length > MAX_BYTES) {
				bytes = MAX_BYTES;
				return;
			}
			const flag = constants.O_WRONLY | constants.O_NOFOLLOW |
				(bytes === 0 ? constants.O_CREAT | constants.O_EXCL : constants.O_APPEND);
			const fd = openSync(file, flag, 0o600);
			try {
				writeFileSync(fd, line);
			} finally {
				closeSync(fd);
			}
			bytes += length;
		} catch {
			bytes = MAX_BYTES;
			console.warn("async compaction diagnostics unavailable; disabled for this registration");
		}
	}

	return {
		onLifecycleEvent(event: AsyncCompactionLifecycleEvent) {
			if (event.event === "started") {
				job++;
				readyMs = undefined;
			}
			if (event.event === "ready") readyMs = event.durationMs;
			record(() => ({
				event: event.event, job,
				durationMs: event.event === "started" ? undefined : event.durationMs,
				readyWaitMs: event.event === "handed_off" && readyMs !== undefined
					? Math.max(0, event.durationMs - readyMs) : undefined,
				phase: event.event === "failed" ? event.phase : undefined,
				reason: event.event === "invalidated" ? event.reason : undefined,
			}));
		},
		onCommitted(ctx: ExtensionContext, source: CommitSource, entryId: string) {
			record(() => {
				const branch = ctx.sessionManager.getBranch();
				const index = branch.findIndex(entry => entry.id === entryId);
				const entry = branch[index];
				if (entry?.type !== "compaction") throw new Error("missing compaction");
				// Confirmation may arrive after more messages. Compare the same prefix on both sides.
				const before = branch.slice(0, index);
				const after = branch.slice(0, index + 1);
				return {
					event: "committed", source, job: source === "native" ? undefined : job,
					summaryChars: entry.summary.length,
					previousSummaryChars: getLatestCompactionEntry(before)?.summary.length ?? 0,
					inputTokens: tokenCount(entry.usage?.input),
					outputTokens: tokenCount(entry.usage?.output),
					estimatedTokensBefore: estimateMessagesTokens(buildSessionProjection(before).messages),
					estimatedTokensAfter: estimateMessagesTokens(buildSessionProjection(after).messages),
				};
			});
		},
	};
}
