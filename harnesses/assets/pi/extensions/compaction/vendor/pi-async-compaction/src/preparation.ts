import type { AgentMessage } from "@earendil-works/pi-agent-core";
import type { SessionEntry } from "@earendil-works/pi-coding-agent";
import { buildSessionProjection, findCutPoint } from "@earendil-works/pi-coding-agent";
import type { FileOperations, LocalCompactionPreparation, ResolvedCompactionSettings } from "./types";
import { BUILTIN_ADAPTER_ID } from "./constants";
import { estimateContextUsageTokens, getAsyncCompactionMarker, getStringArrayProperty, hasUnsafeContextEdits } from "./utils";

function createFileOps(): FileOperations {
	return {
		read: new Set<string>(),
		written: new Set<string>(),
		edited: new Set<string>(),
	};
}

function extractFileOpsFromMessage(message: AgentMessage, fileOps: FileOperations): void {
	const calls = message.role === "toolResult"
		? message.nestedCalls?.calls ?? []
		: message.role === "assistant" ? message.content.filter((block) => block.type === "toolCall") : [];
	for (const call of calls) {
		const path = typeof call.arguments?.path === "string" ? call.arguments.path : undefined;
		if (!path) continue;

		switch (call.name) {
			case "read":
				fileOps.read.add(path);
				break;
			case "write":
				fileOps.written.add(path);
				break;
			case "edit":
				fileOps.edited.add(path);
				break;
		}
	}
}

// Pi appends these lists again from fileOps, even when it copies the previous summary
// verbatim for a split turn. Never strip prose or a foreign/unrecognized trailer.
function withoutInheritedLists(summary: string, read: string[], modified: string[]): string {
	let suffix = "";
	if (read.length) suffix += `\n\n<read-files>\n${read.join("\n")}\n</read-files>`;
	if (modified.length) suffix += `\n\n<modified-files>\n${modified.join("\n")}\n</modified-files>`;
	return suffix && summary.endsWith(suffix) ? summary.slice(0, -suffix.length) : summary;
}

export function prepareHandoff(
	pathEntries: readonly SessionEntry[],
	settings: ResolvedCompactionSettings,
): LocalCompactionPreparation | undefined {
	const prepared = prepareAsyncCompaction(pathEntries, settings);
	if (!prepared) return undefined;

	// Pi's native fallback skips extension-owned details. Restore the last built-in
	// inventory across native checkpoints only, never across a foreign extension.
	let crossedNative = false;
	for (let i = pathEntries.length - 1; i >= 0; i--) {
		const entry = pathEntries[i];
		if (entry?.type !== "compaction") continue;
		if (!entry.fromHook) {
			crossedNative = true;
			continue;
		}
		if (crossedNative && getAsyncCompactionMarker(entry.details)?.adapterId === BUILTIN_ADAPTER_ID) {
			for (const file of getStringArrayProperty(entry.details, "readFiles")) prepared.fileOps.read.add(file);
			for (const file of getStringArrayProperty(entry.details, "modifiedFiles")) prepared.fileOps.edited.add(file);
		}
		break;
	}
	return prepared;
}

export function prepareAsyncCompaction(
	pathEntries: readonly SessionEntry[],
	settings: ResolvedCompactionSettings,
): LocalCompactionPreparation | undefined {
	if (pathEntries.at(-1)?.type === "compaction") return undefined;

	const projection = buildSessionProjection([...pathEntries]);
	if (hasUnsafeContextEdits(pathEntries, projection.entries)) return undefined;

	// Pi places the latest checkpoint first and projects only its retained tail. Drop
	// omitted attempts before finding the cut, not just when serializing the summary.
	const checkpoint = projection.entries[0]?.sourceEntry;
	const latestCompaction = checkpoint?.type === "compaction" ? checkpoint : undefined;
	const active = projection.entries.filter(({ sourceEntry, messages }) =>
		sourceEntry.type !== "compaction" && sourceEntry.type !== "context_edit"
		&& (sourceEntry.type !== "message" || messages.length > 0));
	const cutPoint = findCutPoint(active.map((entry) => entry.sourceEntry), 0, active.length, settings.keepRecentTokens);
	const firstKeptEntry = active[cutPoint.firstKeptEntryIndex]?.sourceEntry;
	if (!firstKeptEntry) return undefined;

	const messagesBetween = (start: number, end: number) =>
		active.slice(start, end).flatMap((entry) => entry.messages).filter((message) => message.role !== "system");
	const historyEnd = cutPoint.isSplitTurn ? cutPoint.turnStartIndex : cutPoint.firstKeptEntryIndex;
	const messagesToSummarize = messagesBetween(0, historyEnd);
	const turnPrefixMessages = cutPoint.isSplitTurn ? messagesBetween(historyEnd, cutPoint.firstKeptEntryIndex) : [];
	if (messagesToSummarize.length === 0 && turnPrefixMessages.length === 0) return undefined;

	const fileOps = createFileOps();
	let previousSummary = latestCompaction?.summary;
	if (latestCompaction && (!latestCompaction.fromHook || getAsyncCompactionMarker(latestCompaction.details))) {
		const read = getStringArrayProperty(latestCompaction.details, "readFiles");
		const modified = getStringArrayProperty(latestCompaction.details, "modifiedFiles");
		for (const file of read) fileOps.read.add(file);
		for (const file of modified) fileOps.edited.add(file);
		previousSummary = withoutInheritedLists(latestCompaction.summary, read, modified);
	}
	for (const message of [...messagesToSummarize, ...turnPrefixMessages]) {
		extractFileOpsFromMessage(message, fileOps);
	}

	return {
		firstKeptEntryId: firstKeptEntry.id,
		messagesToSummarize,
		turnPrefixMessages,
		isSplitTurn: cutPoint.isSplitTurn,
		tokensBefore: estimateContextUsageTokens(projection.messages),
		previousSummary,
		fileOps,
		settings,
	};
}
