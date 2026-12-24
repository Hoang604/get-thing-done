import type { ExtensionContext, ProjectedSessionEntry, SessionBeforeCompactEvent, SessionEntry } from "@earendil-works/pi-coding-agent";
import { buildSessionContext, buildSessionProjection } from "@earendil-works/pi-coding-agent";
import { InvalidationReason } from "./constants";
import type { ReadyJob, ResolvedCompactionSettings } from "./types";
import { estimateMessagesTokens, getThinkingLevel, hasUnsafeContextEdits, isToolResultEntry, modelKey, settingsKey } from "./utils";

function buildPreviewCompactionEntry(job: ReadyJob, currentPath: readonly SessionEntry[]): SessionEntry {
	return {
		type: "compaction",
		id: "__async_prefix_compaction_preview__",
		parentId: currentPath[currentPath.length - 1]?.id ?? null,
		timestamp: new Date().toISOString(),
		summary: job.result.summary,
		firstKeptEntryId: job.result.firstKeptEntryId,
		tokensBefore: job.result.tokensBefore,
		details: job.result.details,
	};
}

function estimateAfterApply(job: ReadyJob, currentPath: readonly SessionEntry[]): number {
	const previewEntry = buildPreviewCompactionEntry(job, currentPath);
	return estimateMessagesTokens(buildSessionContext([...currentPath, previewEntry]).messages);
}

export function getReadyJobContextInvalidationReason(
	job: ReadyJob,
	ctx: ExtensionContext,
	settings: ResolvedCompactionSettings,
	boundaryEntries?: readonly ProjectedSessionEntry[],
): InvalidationReason | undefined {
	if (job.sessionId !== ctx.sessionManager.getSessionId()) {
		return InvalidationReason.SESSION_CHANGED;
	}
	if (!ctx.model || job.modelKey !== modelKey(ctx.model)) {
		return InvalidationReason.MODEL_CHANGED;
	}
	if (job.settingsKey !== settingsKey(settings)) {
		return InvalidationReason.SETTINGS_CHANGED;
	}
	if (job.result.firstKeptEntryId !== job.firstKeptEntryId) {
		return InvalidationReason.FIRST_KEPT_MISMATCH;
	}

	const currentPath = ctx.sessionManager.getBranch();
	const projection = buildSessionProjection(currentPath);
	if (hasUnsafeContextEdits(currentPath, projection.entries, job)
		|| (boundaryEntries && hasUnsafeContextEdits(currentPath, boundaryEntries, job))) {
		return InvalidationReason.CONTEXT_EDITED;
	}
	if (job.thinkingLevel !== getThinkingLevel(currentPath, projection.thinkingLevel)) {
		return InvalidationReason.THINKING_CHANGED;
	}

	const firstKeptIndex = currentPath.findIndex((entry) => entry.id === job.firstKeptEntryId);
	if (firstKeptIndex === -1) {
		return InvalidationReason.FIRST_KEPT_MISSING;
	}
	if (isToolResultEntry(currentPath[firstKeptIndex]!)) {
		return InvalidationReason.FIRST_KEPT_TOOL_RESULT;
	}

	const snapshotLeafIndex = currentPath.findIndex((entry) => entry.id === job.snapshotLeafId);
	if (snapshotLeafIndex === -1) {
		return InvalidationReason.SNAPSHOT_LEAF_MISSING;
	}
	if (firstKeptIndex > snapshotLeafIndex) {
		return InvalidationReason.FIRST_KEPT_AFTER_SNAPSHOT;
	}

	// Another extension may commit a checkpoint while this job runs. Its projection can
	// hide edits that would have invalidated the old summary.
	for (let i = snapshotLeafIndex + 1; i < currentPath.length; i++) {
		if (currentPath[i]?.type === "compaction") return InvalidationReason.SUPERSEDED;
	}

	const maxAfter = (ctx.model.contextWindow ?? 0) - settings.reserveTokens;
	if (maxAfter > 0 && estimateAfterApply(job, currentPath) > maxAfter) {
		return InvalidationReason.TOO_LARGE;
	}

	return undefined;
}

export function validateReadyJob(
	job: ReadyJob,
	event: SessionBeforeCompactEvent,
	ctx: ExtensionContext,
): InvalidationReason | undefined {
	if (event.customInstructions?.trim()) {
		return InvalidationReason.CUSTOM_INSTRUCTIONS;
	}
	// Pi omits the failed attempt before its one overflow retry. Use a fresh cut:
	// the tail accumulated since our snapshot could overflow again.
	if (event.reason === "overflow" && event.willRetry) return InvalidationReason.CONTEXT_EDITED;
	return getReadyJobContextInvalidationReason(job, ctx, event.preparation.settings);
}
