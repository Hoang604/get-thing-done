export type RequestKind = "assistant" | "compaction" | "branch_summary" | "usage";

export type RecordSource = "live" | "backfill";

export interface UsageTokens {
	input: number;
	output: number;
	cacheRead: number;
	cacheWrite: number;
	reasoning: number;
	totalTokens: number;
	costTotal: number;
}

export interface UsageRecord {
	version: 1;
	id: string;
	kind: RequestKind;
	source: RecordSource;
	provider: string;
	model: string;
	api: string | null;
	sessionId: string;
	sessionPath: string | null;
	cwd: string | null;
	entryId: string;
	startedAt: number | null;
	completedAt: number;
	durationMs: number | null;
	ttftMs: number | null;
	attempts: number | null;
	tokens: UsageTokens;
	stopReason: string | null;
	thinkingLevel: string | null;
}
