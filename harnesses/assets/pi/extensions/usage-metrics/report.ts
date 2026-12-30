import { importAllSessions, readRecords } from "./ledger.ts";
import type { UsageRecord } from "./types.ts";

export const IDLE_BUCKETS = [
	"new-session",
	"<1m",
	"1–2m",
	"2–3m",
	"3–4m",
	"4–5m",
	"5–10m",
	"10–20m",
	"20–30m",
	"30m–2h",
	">2h",
] as const;

export type IdleBucket = (typeof IDLE_BUCKETS)[number];

export interface ReportOptions {
	importFirst: boolean;
	json: boolean;
	summaryOnly: boolean;
	since: number | null;
	until: number | null;
	provider: string | null;
	model: string | null;
	kind: string | null;
	help: boolean;
}

export interface AggregateStats {
	requests: number;
	promptTokens: number;
	inputTokens: number;
	cacheReadTokens: number;
	cacheWriteTokens: number;
	outputTokens: number;
	reasoningTokens: number;
	missTokens: number;
	cost: number;
	hitPct: number | null;
	avgDurationMs: number | null;
	p50DurationMs: number | null;
	p90DurationMs: number | null;
	p99DurationMs: number | null;
	durationSamples: number;
	avgTtftMs: number | null;
	p50TtftMs: number | null;
	p90TtftMs: number | null;
	p99TtftMs: number | null;
	ttftSamples: number;
	tps: number | null;
	decodeTps: number | null;
	tpsSamples: number;
	decodeTpsSamples: number;
	errors: number;
	aborts: number;
	retries: number;
}

export interface GroupStats {
	provider: string;
	model: string;
	idleBucket: IdleBucket;
	stats: AggregateStats;
}

export interface ProviderStats {
	provider: string;
	stats: AggregateStats;
}

export interface ReportResult {
	generatedAt: number;
	totalRequests: number;
	groups: GroupStats[];
	providers: ProviderStats[];
	providerBuckets: { provider: string; idleBucket: IdleBucket; stats: AggregateStats }[];
}

interface DraftStats {
	requests: number;
	promptTokens: number;
	inputTokens: number;
	cacheReadTokens: number;
	cacheWriteTokens: number;
	outputTokens: number;
	reasoningTokens: number;
	cost: number;
	durations: number[];
	ttfts: number[];
	tpsOutput: number;
	tpsSeconds: number;
	tpsSamples: number;
	decodeOutput: number;
	decodeSeconds: number;
	decodeSamples: number;
	errors: number;
	aborts: number;
	retries: number;
}

function createDraft(): DraftStats {
	return {
		requests: 0,
		promptTokens: 0,
		inputTokens: 0,
		cacheReadTokens: 0,
		cacheWriteTokens: 0,
		outputTokens: 0,
		reasoningTokens: 0,
		cost: 0,
		durations: [],
		ttfts: [],
		tpsOutput: 0,
		tpsSeconds: 0,
		tpsSamples: 0,
		decodeOutput: 0,
		decodeSeconds: 0,
		decodeSamples: 0,
		errors: 0,
		aborts: 0,
		retries: 0,
	};
}

function percentile(sorted: number[], p: number): number | null {
	if (sorted.length === 0) return null;
	const index = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
	return sorted[index];
}

function sum(values: number[]): number {
	let total = 0;
	for (const value of values) total += value;
	return total;
}

function finalizeDraft(draft: DraftStats): AggregateStats {
	const durations = [...draft.durations].sort((a, b) => a - b);
	const ttfts = [...draft.ttfts].sort((a, b) => a - b);
	const promptTokens = draft.inputTokens + draft.cacheReadTokens + draft.cacheWriteTokens;
	return {
		requests: draft.requests,
		promptTokens,
		inputTokens: draft.inputTokens,
		cacheReadTokens: draft.cacheReadTokens,
		cacheWriteTokens: draft.cacheWriteTokens,
		outputTokens: draft.outputTokens,
		reasoningTokens: draft.reasoningTokens,
		missTokens: promptTokens - draft.cacheReadTokens,
		cost: draft.cost,
		hitPct: promptTokens > 0 ? (draft.cacheReadTokens / promptTokens) * 100 : null,
		avgDurationMs: durations.length > 0 ? sum(durations) / durations.length : null,
		p50DurationMs: percentile(durations, 50),
		p90DurationMs: percentile(durations, 90),
		p99DurationMs: percentile(durations, 99),
		durationSamples: durations.length,
		avgTtftMs: ttfts.length > 0 ? sum(ttfts) / ttfts.length : null,
		p50TtftMs: percentile(ttfts, 50),
		p90TtftMs: percentile(ttfts, 90),
		p99TtftMs: percentile(ttfts, 99),
		ttftSamples: ttfts.length,
		tps: draft.tpsSeconds > 0 ? draft.tpsOutput / draft.tpsSeconds : null,
		decodeTps: draft.decodeSeconds > 0 ? draft.decodeOutput / draft.decodeSeconds : null,
		tpsSamples: draft.tpsSamples,
		decodeTpsSamples: draft.decodeSamples,
		errors: draft.errors,
		aborts: draft.aborts,
		retries: draft.retries,
	};
}

function accumulate(draft: DraftStats, record: UsageRecord): void {
	const tokens = record.tokens;
	draft.requests += 1;
	draft.inputTokens += tokens.input;
	draft.cacheReadTokens += tokens.cacheRead;
	draft.cacheWriteTokens += tokens.cacheWrite;
	draft.outputTokens += tokens.output;
	draft.reasoningTokens += tokens.reasoning;
	draft.cost += tokens.costTotal;
	if (record.durationMs !== null && record.durationMs > 0) {
		draft.durations.push(record.durationMs);
		draft.tpsOutput += tokens.output;
		draft.tpsSeconds += record.durationMs / 1000;
		draft.tpsSamples += 1;
		if (record.ttftMs !== null && record.ttftMs >= 0) {
			draft.ttfts.push(record.ttftMs);
			const generationMs = record.durationMs - record.ttftMs;
			if (generationMs > 0) {
				draft.decodeOutput += tokens.output;
				draft.decodeSeconds += generationMs / 1000;
				draft.decodeSamples += 1;
			}
		}
	}
	if (record.stopReason === "error") draft.errors += 1;
	if (record.stopReason === "aborted") draft.aborts += 1;
	if (record.attempts !== null && record.attempts > 1) draft.retries += 1;
}

export function idleBucketForGap(gapMs: number | null): IdleBucket {
	if (gapMs === null) return "new-session";
	if (gapMs < 60_000) return "<1m";
	if (gapMs < 120_000) return "1–2m";
	if (gapMs < 180_000) return "2–3m";
	if (gapMs < 240_000) return "3–4m";
	if (gapMs < 300_000) return "4–5m";
	if (gapMs < 600_000) return "5–10m";
	if (gapMs < 1_200_000) return "10–20m";
	if (gapMs < 1_800_000) return "20–30m";
	if (gapMs < 7_200_000) return "30m–2h";
	return ">2h";
}

function bucketOrder(bucket: IdleBucket): number {
	return IDLE_BUCKETS.indexOf(bucket);
}

interface EnrichedRecord {
	record: UsageRecord;
	idleBucket: IdleBucket;
}

function enrichWithIdleBuckets(records: UsageRecord[]): EnrichedRecord[] {
	const sorted = [...records].sort((a, b) => a.completedAt - b.completedAt);
	const lastCompletedBySession = new Map<string, number>();
	const enriched: EnrichedRecord[] = [];
	for (const record of sorted) {
		const previousCompleted = lastCompletedBySession.get(record.sessionId) ?? null;
		const start = record.startedAt ?? record.completedAt;
		const gap = previousCompleted === null ? null : Math.max(0, start - previousCompleted);
		enriched.push({ record, idleBucket: idleBucketForGap(gap) });
		lastCompletedBySession.set(record.sessionId, record.completedAt);
	}
	return enriched;
}

function matchesFilters(record: UsageRecord, options: ReportOptions): boolean {
	if (!record.sessionId) return false;
	if (options.since !== null && record.completedAt < options.since) return false;
	if (options.until !== null && record.completedAt > options.until) return false;
	if (options.provider !== null && record.provider !== options.provider) return false;
	if (options.model !== null && record.model !== options.model) return false;
	if (options.kind !== null && record.kind !== options.kind) return false;
	return true;
}

export function buildReport(records: UsageRecord[], options: ReportOptions): ReportResult {
	const filtered = records.filter((record) => matchesFilters(record, options));
	const enriched = enrichWithIdleBuckets(filtered);
	const groupDrafts = new Map<string, DraftStats>();
	const providerDrafts = new Map<string, DraftStats>();
	const providerBucketDrafts = new Map<string, DraftStats>();
	for (const item of enriched) {
		const { record, idleBucket } = item;
		const groupKey = `${record.provider}\u0000${record.model}\u0000${idleBucket}`;
		let groupDraft = groupDrafts.get(groupKey);
		if (!groupDraft) {
			groupDraft = createDraft();
			groupDrafts.set(groupKey, groupDraft);
		}
		accumulate(groupDraft, record);
		let providerDraft = providerDrafts.get(record.provider);
		if (!providerDraft) {
			providerDraft = createDraft();
			providerDrafts.set(record.provider, providerDraft);
		}
		accumulate(providerDraft, record);
		const providerBucketKey = `${record.provider}\u0000${idleBucket}`;
		let providerBucketDraft = providerBucketDrafts.get(providerBucketKey);
		if (!providerBucketDraft) {
			providerBucketDraft = createDraft();
			providerBucketDrafts.set(providerBucketKey, providerBucketDraft);
		}
		accumulate(providerBucketDraft, record);
	}
	const groups: GroupStats[] = [];
	for (const [key, draft] of groupDrafts) {
		const [provider, model, bucket] = key.split("\u0000") as [string, string, IdleBucket];
		groups.push({ provider, model, idleBucket: bucket, stats: finalizeDraft(draft) });
	}
	groups.sort(
		(a, b) =>
			a.provider.localeCompare(b.provider) ||
			a.model.localeCompare(b.model) ||
			bucketOrder(a.idleBucket) - bucketOrder(b.idleBucket),
	);
	const providers: ProviderStats[] = [];
	for (const [provider, draft] of providerDrafts) {
		providers.push({ provider, stats: finalizeDraft(draft) });
	}
	providers.sort((a, b) => b.stats.requests - a.stats.requests || a.provider.localeCompare(b.provider));
	const providerBuckets: { provider: string; idleBucket: IdleBucket; stats: AggregateStats }[] = [];
	for (const [key, draft] of providerBucketDrafts) {
		const [provider, bucket] = key.split("\u0000") as [string, IdleBucket];
		providerBuckets.push({ provider, idleBucket: bucket, stats: finalizeDraft(draft) });
	}
	providerBuckets.sort((a, b) => a.provider.localeCompare(b.provider) || bucketOrder(a.idleBucket) - bucketOrder(b.idleBucket));
	return { generatedAt: Date.now(), totalRequests: enriched.length, groups, providers, providerBuckets };
}

function formatNumber(value: number, digits = 1): string {
	if (!Number.isFinite(value)) return "-";
	return value.toFixed(digits);
}

function formatDuration(ms: number | null): string {
	if (ms === null) return "-";
	if (ms < 1000) return `${Math.round(ms)}ms`;
	return `${(ms / 1000).toFixed(1)}s`;
}

function formatTokensCompact(value: number): string {
	if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
	if (value >= 1_000) return `${Math.round(value / 1000)}k`;
	return `${Math.round(value)}`;
}

function padRight(text: string, width: number): string {
	return text.length >= width ? text : text + " ".repeat(width - text.length);
}

function padLeft(text: string, width: number): string {
	return text.length >= width ? text : " ".repeat(width - text.length) + text;
}

function formatPct(stats: AggregateStats): string {
	return stats.hitPct === null ? "-" : `${formatNumber(stats.hitPct)}%`;
}

function formatRate(value: number | null): string {
	return value === null ? "-" : formatNumber(value);
}

function formatTriple(p50: number | null, p90: number | null, p99: number | null, samples?: number): string {
	if (p50 === null && p90 === null && p99 === null) return "-";
	const body = `${formatDuration(p50)}/${formatDuration(p90)}/${formatDuration(p99)}`;
	return samples === undefined ? body : `${body} (${samples})`;
}

function formatBucketRows(
	headerLabel: string,
	rows: { idleBucket: IdleBucket; stats: AggregateStats }[],
): string[] {
	const header = [
		padRight(headerLabel, 13),
		padLeft("reqs", 6),
		padLeft("hit%", 7),
		padLeft("miss", 7),
		padLeft("dur avg", 8),
		padLeft("ttft avg", 9),
		padLeft("tps", 7),
	].join(" ");
	const lines = [`  ${header}`];
	for (const row of rows) {
		const s = row.stats;
		const ttft = s.ttftSamples > 0 ? `${formatDuration(s.avgTtftMs)} (${s.ttftSamples})` : "-";
		lines.push(
			`  ${[
				padRight(row.idleBucket, 13),
				padLeft(String(s.requests), 6),
				padLeft(s.hitPct === null ? "-" : formatNumber(s.hitPct), 7),
				padLeft(formatTokensCompact(s.missTokens), 7),
				padLeft(formatDuration(s.avgDurationMs), 8),
				padLeft(ttft, 9),
				padLeft(formatRate(s.tps), 7),
			].join(" ")}`,
		);
	}
	return lines;
}

export function formatSummary(result: ReportResult): string {
	const lines = [
		`Usage metrics — ${result.totalRequests} requests`,
		"gap = request start − previous completion in same session",
	];
	const bucketsByProvider = new Map<string, { idleBucket: IdleBucket; stats: AggregateStats }[]>();
	for (const row of result.providerBuckets) {
		const list = bucketsByProvider.get(row.provider) ?? [];
		list.push({ idleBucket: row.idleBucket, stats: row.stats });
		bucketsByProvider.set(row.provider, list);
	}
	for (const provider of result.providers) {
		const s = provider.stats;
		lines.push("");
		lines.push(`${provider.provider} — ${s.requests} requests`);
		lines.push(
			`  cache   hit ${formatPct(s)} | miss ${formatTokensCompact(s.missTokens)} / prompt ${formatTokensCompact(s.promptTokens)} | out ${formatTokensCompact(s.outputTokens)} | cost $${formatNumber(s.cost, 3)}`,
		);
		lines.push(
			`  timing  dur avg ${formatDuration(s.avgDurationMs)} p90 ${formatDuration(s.p90DurationMs)} | ttft avg ${s.ttftSamples > 0 ? formatDuration(s.avgTtftMs) : "-"} p90 ${s.ttftSamples > 0 ? formatDuration(s.p90TtftMs) : "-"} (n=${s.ttftSamples}) | tps ${formatRate(s.tps)} | decode tps ${formatRate(s.decodeTps)}`,
		);
		lines.push(`  status  err ${s.errors} | abort ${s.aborts} | retry ${s.retries}`);
		lines.push(...formatBucketRows("idle gap", bucketsByProvider.get(provider.provider) ?? []));
	}
	return lines.join("\n");
}

export function formatReport(result: ReportResult): string {
	const lines = formatSummary(result).split("\n");
	lines.push("");
	lines.push("Per provider/model × idle gap:");
	const groupedByModel = new Map<string, GroupStats[]>();
	for (const group of result.groups) {
		const key = `${group.provider} / ${group.model}`;
		const list = groupedByModel.get(key) ?? [];
		list.push(group);
		groupedByModel.set(key, list);
	}
	for (const [label, groups] of groupedByModel) {
		lines.push("");
		lines.push(label);
		const header = [
			padRight("idle gap", 13),
			padLeft("reqs", 6),
			padLeft("hit%", 7),
			padLeft("prompt", 8),
			padLeft("miss", 8),
			padLeft("out", 8),
			padLeft("cost", 9),
			padLeft("dur p50/90/99", 20),
			padLeft("ttft p50/90/99", 20),
			padLeft("tps", 7),
			padLeft("decTps", 7),
			padLeft("err", 4),
			padLeft("abt", 4),
		].join(" ");
		lines.push(`  ${header}`);
		for (const group of groups) {
			const s = group.stats;
			lines.push(
				`  ${[
					padRight(group.idleBucket, 13),
					padLeft(String(s.requests), 6),
					padLeft(s.hitPct === null ? "-" : formatNumber(s.hitPct), 7),
					padLeft(formatTokensCompact(s.promptTokens), 8),
					padLeft(formatTokensCompact(s.missTokens), 8),
					padLeft(formatTokensCompact(s.outputTokens), 8),
					padLeft(`$${formatNumber(s.cost, 3)}`, 9),
					padLeft(formatTriple(s.p50DurationMs, s.p90DurationMs, s.p99DurationMs), 20),
					padLeft(formatTriple(s.p50TtftMs, s.p90TtftMs, s.p99TtftMs, s.ttftSamples), 20),
					padLeft(formatRate(s.tps), 7),
					padLeft(formatRate(s.decodeTps), 7),
					padLeft(String(s.errors), 4),
					padLeft(String(s.aborts), 4),
				].join(" ")}`,
			);
		}
	}
	return lines.join("\n");
}

function parseTimeArg(value: string, now: number): number {
	const relative = /^(\d+)([mhd])$/.exec(value.trim());
	if (relative) {
		const amount = Number(relative[1]);
		const unitMs = relative[2] === "m" ? 60_000 : relative[2] === "h" ? 3_600_000 : 86_400_000;
		return now - amount * unitMs;
	}
	const numeric = Number(value);
	if (Number.isFinite(numeric) && value.trim() !== "") return numeric;
	const parsed = Date.parse(value);
	if (Number.isFinite(parsed)) return parsed;
	throw new Error(`Invalid time value: ${value}`);
}

export function parseReportArgs(argv: string[], now = Date.now()): ReportOptions {
	const options: ReportOptions = {
		importFirst: false,
		json: false,
		summaryOnly: false,
		since: null,
		until: null,
		provider: null,
		model: null,
		kind: null,
		help: false,
	};
	for (let i = 0; i < argv.length; i++) {
		const arg = argv[i];
		const nextValue = (): string => {
			const value = argv[i + 1];
			if (value === undefined) throw new Error(`Missing value for ${arg}`);
			i += 1;
			return value;
		};
		if (arg === "--import") options.importFirst = true;
		else if (arg === "--json") options.json = true;
		else if (arg === "--summary") options.summaryOnly = true;
		else if (arg === "--help" || arg === "-h") options.help = true;
		else if (arg === "--since") options.since = parseTimeArg(nextValue(), now);
		else if (arg === "--until") options.until = parseTimeArg(nextValue(), now);
		else if (arg === "--provider") options.provider = nextValue();
		else if (arg === "--model") options.model = nextValue();
		else if (arg === "--kind") options.kind = nextValue();
		else throw new Error(`Unknown argument: ${arg}`);
	}
	return options;
}

export function runReport(options: ReportOptions): ReportResult {
	if (options.importFirst) importAllSessions();
	return buildReport(readRecords(), options);
}

export function usageText(): string {
	return [
		"Usage: pi-usage-report [options]",
		"  --import             Import session JSONL files into the ledger first (idempotent)",
		"  --since <time>       Include requests completed at/after time (epoch ms, ISO date, or 7d/12h/30m)",
		"  --until <time>       Include requests completed at/before time",
		"  --provider <name>    Filter by provider",
		"  --model <name>       Filter by model",
		"  --kind <kind>        Filter by kind (assistant|compaction|branch_summary|usage)",
		"  --summary            Print only provider summary + idle-bucket matrix",
		"  --json               Print JSON result",
		"  -h, --help           Show this help",
	].join("\n");
}
