import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { RecordSource, RequestKind, UsageRecord, UsageTokens } from "./types.ts";

const KINDS: ReadonlySet<RequestKind> = new Set(["assistant", "compaction", "branch_summary", "usage"]);
const SOURCES: ReadonlySet<RecordSource> = new Set(["live", "backfill"]);

export function getMetricsDir(): string {
	return path.join(os.homedir(), ".pi", "agent", "usage-metrics");
}

export function getLedgerPath(): string {
	return path.join(getMetricsDir(), "requests.jsonl");
}

function getSessionRoots(): string[] {
	return [
		path.join(os.homedir(), ".pi", "agent", "sessions"),
		path.join(os.homedir(), ".pi", "agent", "subagents", "sessions"),
	];
}

function asObject(value: unknown): Record<string, unknown> | null {
	if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
	return value as Record<string, unknown>;
}

function finiteOrNull(value: unknown): number | null {
	return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function stringOrNull(value: unknown): string | null {
	return typeof value === "string" ? value : null;
}

function nonNegative(value: unknown): number {
	const n = finiteOrNull(value);
	return n !== null && n >= 0 ? n : 0;
}

function parseTokens(raw: unknown): UsageTokens | null {
	const obj = asObject(raw);
	if (!obj) return null;
	const cost = asObject(obj.cost);
	return {
		input: nonNegative(obj.input),
		output: nonNegative(obj.output),
		cacheRead: nonNegative(obj.cacheRead),
		cacheWrite: nonNegative(obj.cacheWrite),
		reasoning: nonNegative(obj.reasoning),
		totalTokens: nonNegative(obj.totalTokens),
		costTotal: cost ? nonNegative(cost.total) : nonNegative(obj.costTotal),
	};
}

function parseRecord(raw: unknown): UsageRecord | null {
	const obj = asObject(raw);
	if (!obj) return null;
	if (obj.version !== 1) return null;
	const id = stringOrNull(obj.id);
	const kind = stringOrNull(obj.kind) as RequestKind | null;
	const source = stringOrNull(obj.source) as RecordSource | null;
	const provider = stringOrNull(obj.provider);
	const model = stringOrNull(obj.model);
	const sessionId = stringOrNull(obj.sessionId);
	const entryId = stringOrNull(obj.entryId);
	const completedAt = finiteOrNull(obj.completedAt);
	const tokens = parseTokens(obj.tokens);
	if (
		!id ||
		!kind ||
		!KINDS.has(kind) ||
		!source ||
		!SOURCES.has(source) ||
		!provider ||
		!model ||
		!sessionId ||
		!entryId ||
		completedAt === null ||
		!tokens
	) {
		return null;
	}
	return {
		version: 1,
		id,
		kind,
		source,
		provider,
		model,
		api: stringOrNull(obj.api),
		sessionId,
		sessionPath: stringOrNull(obj.sessionPath),
		cwd: stringOrNull(obj.cwd),
		entryId,
		startedAt: finiteOrNull(obj.startedAt),
		completedAt,
		durationMs: finiteOrNull(obj.durationMs),
		ttftMs: finiteOrNull(obj.ttftMs),
		attempts: finiteOrNull(obj.attempts),
		tokens,
		stopReason: stringOrNull(obj.stopReason),
		thinkingLevel: stringOrNull(obj.thinkingLevel),
	};
}

export function readRecords(): UsageRecord[] {
	const ledgerPath = getLedgerPath();
	if (!fs.existsSync(ledgerPath)) return [];
	const content = fs.readFileSync(ledgerPath, "utf8");
	const byId = new Map<string, UsageRecord>();
	for (const line of content.split("\n")) {
		const trimmed = line.trim();
		if (!trimmed) continue;
		let parsed: unknown;
		try {
			parsed = JSON.parse(trimmed);
		} catch {
			continue;
		}
		const record = parseRecord(parsed);
		if (record) byId.set(record.id, record);
	}
	return [...byId.values()];
}

export function appendRecords(records: UsageRecord[]): void {
	if (records.length === 0) return;
	fs.mkdirSync(getMetricsDir(), { recursive: true });
	const payload = records.map((record) => JSON.stringify(record)).join("\n") + "\n";
	fs.appendFileSync(getLedgerPath(), payload, "utf8");
}

function parseTimestamp(value: unknown): number | null {
	if (typeof value === "number" && Number.isFinite(value)) return value;
	if (typeof value === "string") {
		const parsed = Date.parse(value);
		if (Number.isFinite(parsed)) return parsed;
	}
	return null;
}

function listSessionFiles(): string[] {
	const files: string[] = [];
	for (const root of getSessionRoots()) {
		if (!fs.existsSync(root)) continue;
		const entries = fs.readdirSync(root, { recursive: true, withFileTypes: true });
		for (const entry of entries) {
			if (entry.isFile() && entry.name.endsWith(".jsonl")) {
				files.push(path.join(entry.parentPath, entry.name));
			}
		}
	}
	return files.sort();
}

function collectSessionRecords(filePath: string): UsageRecord[] {
	const records: UsageRecord[] = [];
	let content: string;
	try {
		content = fs.readFileSync(filePath, "utf8");
	} catch {
		return records;
	}
	let sessionId: string | null = null;
	let cwd: string | null = null;
	let currentProvider: string | null = null;
	let currentModel: string | null = null;
	for (const line of content.split("\n")) {
		const trimmed = line.trim();
		if (!trimmed) continue;
		let raw: unknown;
		try {
			raw = JSON.parse(trimmed);
		} catch {
			continue;
		}
		const entry = asObject(raw);
		if (!entry) continue;
		const type = stringOrNull(entry.type);
		if (type === "session") {
			sessionId = stringOrNull(entry.id);
			cwd = stringOrNull(entry.cwd);
			continue;
		}
		if (!sessionId) continue;
		if (type === "model_change") {
			currentProvider = stringOrNull(entry.provider) ?? currentProvider;
			currentModel = stringOrNull(entry.modelId) ?? currentModel;
			continue;
		}
		const entryId = stringOrNull(entry.id);
		if (!entryId) continue;
		const completedAt = parseTimestamp(entry.timestamp);
		if (completedAt === null) continue;
		if (type === "message") {
			const message = asObject(entry.message);
			if (!message || message.role !== "assistant") continue;
			const tokens = parseTokens(message.usage);
			if (!tokens) continue;
			const startedAt = parseTimestamp(message.timestamp);
			const durationMs = finiteOrNull(message.durationMs) ?? (startedAt !== null ? Math.max(0, completedAt - startedAt) : null);
			records.push({
				version: 1,
				id: `${sessionId}:${entryId}`,
				kind: "assistant",
				source: "backfill",
				provider: stringOrNull(message.provider) ?? currentProvider ?? "unknown",
				model: stringOrNull(message.model) ?? currentModel ?? "unknown",
				api: stringOrNull(message.api),
				sessionId,
				sessionPath: filePath,
				cwd,
				entryId,
				startedAt,
				completedAt,
				durationMs,
				ttftMs: null,
				attempts: null,
				tokens,
				stopReason: stringOrNull(message.stopReason),
				thinkingLevel: stringOrNull(message.thinkingLevel),
			});
			continue;
		}
		if (type === "compaction" || type === "branch_summary" || type === "usage") {
			const tokens = parseTokens(entry.usage);
			if (!tokens) continue;
			records.push({
				version: 1,
				id: `${sessionId}:${entryId}`,
				kind: type,
				source: "backfill",
				provider: stringOrNull(entry.provider) ?? currentProvider ?? "unknown",
				model: stringOrNull(entry.model) ?? currentModel ?? "unknown",
				api: null,
				sessionId,
				sessionPath: filePath,
				cwd,
				entryId,
				startedAt: null,
				completedAt,
				durationMs: null,
				ttftMs: null,
				attempts: null,
				tokens,
				stopReason: null,
				thinkingLevel: null,
			});
		}
	}
	return records;
}

function mergeInto(existingById: Map<string, UsageRecord>, candidates: UsageRecord[]): number {
	const toAppend: UsageRecord[] = [];
	for (const candidate of candidates) {
		const existing = existingById.get(candidate.id);
		if (!existing) {
			existingById.set(candidate.id, candidate);
			toAppend.push(candidate);
			continue;
		}
		if (existing.source !== "live" && candidate.source === "live") {
			existingById.set(candidate.id, candidate);
			toAppend.push(candidate);
		}
	}
	appendRecords(toAppend);
	return toAppend.length;
}

export function importAllSessions(): { files: number; added: number } {
	const existingById = new Map(readRecords().map((record) => [record.id, record]));
	const files = listSessionFiles();
	const candidates: UsageRecord[] = [];
	for (const file of files) candidates.push(...collectSessionRecords(file));
	const added = mergeInto(existingById, candidates);
	return { files: files.length, added };
}

export function importSessionFile(filePath: string): number {
	if (!fs.existsSync(filePath)) return 0;
	const existingById = new Map(readRecords().map((record) => [record.id, record]));
	return mergeInto(existingById, collectSessionRecords(filePath));
}
