import { createHash } from "node:crypto";
import { readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { extname, isAbsolute, resolve } from "node:path";

const MIN_EDGE_TRIM_LINES = 5;
const MAX_TRACKED_FILE_BYTES = 10_000_000n;
const MAX_READ_LINES = 2000;
const NON_TEXT_EXTENSIONS = new Set([
	".png",
	".jpg",
	".jpeg",
	".gif",
	".webp",
	".bmp",
	".ico",
	".pdf",
	".mp3",
	".wav",
	".ogg",
	".flac",
	".m4a",
	".mp4",
	".webm",
	".mov",
	".avi",
	".mkv",
	".zip",
	".gz",
	".tar",
	".wasm",
	".pb",
]);

interface FileFingerprint {
	mtimeNs: bigint;
	size: bigint;
	sha256: string;
}

interface TrackedFileEntry {
	fingerprint: FileFingerprint;
	ranges: Array<[number, number]>;
}

interface TextSnapshot {
	fingerprint: FileFingerprint;
	totalLines: number;
}

interface ResolvedSnapshot {
	pathKey: string;
	snapshot: TextSnapshot;
}

interface ReadRange {
	offset: number;
	limit: number | null;
}

interface RecordReadResult {
	isError: boolean;
	hasImage: boolean;
	details: unknown;
}

const trackedFiles = new Map<string, TrackedFileEntry>();

function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readPath(input: Record<string, unknown>): string | null {
	const path = input.path;
	return typeof path === "string" && path.trim().length > 0 ? path : null;
}

function parseReadRange(input: Record<string, unknown>): ReadRange | null {
	const offsetRaw = input.offset;
	let offset = 1;
	if (offsetRaw !== undefined) {
		if (typeof offsetRaw !== "number" || !Number.isInteger(offsetRaw)) return null;
		offset = Math.max(1, offsetRaw);
	}
	let limit: number | null = null;
	if (input.limit !== undefined) {
		if (typeof input.limit !== "number" || !Number.isInteger(input.limit) || input.limit < 0) return null;
		limit = input.limit;
	}
	return { offset, limit };
}

function expandHome(rawPath: string): string {
	if (rawPath === "~") return homedir();
	if (rawPath.startsWith("~/")) return resolve(homedir(), rawPath.slice(2));
	return rawPath;
}

function resolveReadPath(rawPath: string, cwd: string): string {
	const normalized = rawPath.startsWith("@") ? rawPath.slice(1) : rawPath;
	const expanded = expandHome(normalized);
	return isAbsolute(expanded) ? expanded : resolve(cwd, expanded);
}

function countLines(text: string): number {
	if (text.length === 0) return 0;
	const lines = text.split("\n");
	if (text.endsWith("\n")) lines.pop();
	return lines.length;
}

function loadSnapshot(rawPath: string, cwd: string): ResolvedSnapshot | null {
	const target = resolveReadPath(rawPath, cwd);
	if (target === "/tmp" || target.startsWith("/tmp/")) return null;
	let stat;
	try {
		stat = statSync(target, { bigint: true });
	} catch {
		return null;
	}
	if (!stat.isFile() || stat.size <= 0n || stat.size > MAX_TRACKED_FILE_BYTES) return null;
	if (NON_TEXT_EXTENSIONS.has(extname(target).toLowerCase())) return null;
	let raw: Buffer;
	try {
		raw = readFileSync(target);
	} catch {
		return null;
	}
	if (raw.subarray(0, 8192).includes(0)) return null;
	const totalLines = countLines(raw.toString("utf8"));
	if (totalLines === 0) return null;
	let pathKey: string;
	try {
		pathKey = realpathSync(target);
	} catch {
		pathKey = target;
	}
	return {
		pathKey,
		snapshot: {
			fingerprint: {
				mtimeNs: stat.mtimeNs,
				size: stat.size,
				sha256: createHash("sha256").update(raw).digest("hex"),
			},
			totalLines,
		},
	};
}

function sameFingerprint(a: FileFingerprint, b: FileFingerprint): boolean {
	return a.mtimeNs === b.mtimeNs && a.size === b.size && a.sha256 === b.sha256;
}

function mergeIntervals(ranges: Array<[number, number]>): Array<[number, number]> {
	if (ranges.length === 0) return [];
	const ordered = [...ranges].sort((a, b) => a[0] - b[0] || a[1] - b[1]);
	const first = ordered[0];
	const merged: Array<[number, number]> = [[first[0], first[1]]];
	for (const [start, end] of ordered.slice(1)) {
		const last = merged[merged.length - 1];
		if (start <= last[1] + 1) {
			last[1] = Math.max(last[1], end);
		} else {
			merged.push([start, end]);
		}
	}
	return merged;
}

function subtractIntervals(start: number, end: number, covered: Array<[number, number]>): Array<[number, number]> {
	const unread: Array<[number, number]> = [];
	let cursor = start;
	for (const [coveredStart, coveredEnd] of mergeIntervals(covered)) {
		if (coveredEnd < cursor) continue;
		if (coveredStart > end) break;
		if (coveredStart > cursor) {
			unread.push([cursor, Math.min(end, coveredStart - 1)]);
		}
		cursor = Math.max(cursor, coveredEnd + 1);
		if (cursor > end) break;
	}
	if (cursor <= end) unread.push([cursor, end]);
	return unread;
}

function truncationOutputLines(details: unknown): { hasTruncation: boolean; outputLines: number | null } {
	if (!isRecord(details) || !("truncation" in details)) {
		return { hasTruncation: false, outputLines: null };
	}
	const truncation = details.truncation;
	if (!isRecord(truncation)) return { hasTruncation: true, outputLines: null };
	if (truncation.firstLineExceedsLimit === true) return { hasTruncation: true, outputLines: null };
	const outputLines = truncation.outputLines;
	if (typeof outputLines !== "number" || !Number.isInteger(outputLines) || outputLines < 0) {
		return { hasTruncation: true, outputLines: null };
	}
	return { hasTruncation: true, outputLines };
}

export function resetReadGuard(): void {
	trackedFiles.clear();
}

export function forgetReadGuardFile(input: Record<string, unknown>, cwd: string): void {
	const rawPath = readPath(input);
	if (rawPath === null) return;
	const target = resolveReadPath(rawPath, cwd);
	let pathKey: string;
	try {
		pathKey = realpathSync(target);
	} catch {
		pathKey = target;
	}
	trackedFiles.delete(pathKey);
}

export function evaluateWriteToolCall(
	input: Record<string, unknown>,
	cwd: string,
): { block: true; reason: string } | null {
	const rawPath = readPath(input);
	if (rawPath === null) return null;
	const loaded = loadSnapshot(rawPath, cwd);
	if (loaded === null) return null;
	const { pathKey, snapshot } = loaded;
	const entry = trackedFiles.get(pathKey);
	if (entry === undefined) {
		return {
			block: true,
			reason: `Blocked: read the entire file ${rawPath} before overwriting it.`,
		};
	}
	if (!sameFingerprint(entry.fingerprint, snapshot.fingerprint)) {
		trackedFiles.delete(pathKey);
		return {
			block: true,
			reason: `Blocked: ${rawPath} changed on disk; read the entire file before overwriting it.`,
		};
	}
	const unread = subtractIntervals(1, snapshot.totalLines, entry.ranges);
	if (unread.length === 0) return null;
	const missingStart = unread[0][0];
	const missingEnd = unread[unread.length - 1][1];
	return {
		block: true,
		reason: `Blocked: read the entire file ${rawPath} before overwriting it (unread L${missingStart}-L${missingEnd}).`,
	};
}

export function evaluateReadToolCall(
	input: Record<string, unknown>,
	cwd: string,
): { block: true; reason: string } | null {
	const rawPath = readPath(input);
	if (rawPath === null) return null;
	const range = parseReadRange(input);
	if (range === null || range.limit === 0) return null;
	const loaded = loadSnapshot(rawPath, cwd);
	if (loaded === null) return null;
	const { pathKey, snapshot } = loaded;
	const entry = trackedFiles.get(pathKey);
	if (entry === undefined) return null;
	if (!sameFingerprint(entry.fingerprint, snapshot.fingerprint)) {
		trackedFiles.delete(pathKey);
		return null;
	}
	const reqStart = range.offset;
	if (reqStart > snapshot.totalLines) return null;
	const requestedEnd =
		range.limit === null
			? snapshot.totalLines
			: Math.min(snapshot.totalLines, reqStart + range.limit - 1);
	const reqEnd = Math.min(requestedEnd, reqStart + MAX_READ_LINES - 1);
	if (reqEnd < reqStart) return null;
	const unread = subtractIntervals(reqStart, reqEnd, entry.ranges);
	if (unread.length === 0) {
		return {
			block: true,
			reason: `Blocked: ${rawPath} L${reqStart}-L${reqEnd} already in context (unchanged).`,
		};
	}
	const newStart = unread[0][0];
	const newEnd = unread[unread.length - 1][1];
	const trimmedLines = (newStart - reqStart) + (reqEnd - newEnd);
	if (trimmedLines < MIN_EDGE_TRIM_LINES) return null;
	input.offset = newStart;
	input.limit = newEnd - newStart + 1;
	return null;
}

export function recordReadToolResult(
	input: Record<string, unknown>,
	cwd: string,
	result: RecordReadResult,
): void {
	if (result.isError || result.hasImage) return;
	const rawPath = readPath(input);
	if (rawPath === null) return;
	const range = parseReadRange(input);
	if (range === null || range.limit === 0) return;
	const loaded = loadSnapshot(rawPath, cwd);
	if (loaded === null) return;
	const { pathKey, snapshot } = loaded;
	const start = range.offset;
	if (start > snapshot.totalLines) return;
	const truncation = truncationOutputLines(result.details);
	if (truncation.hasTruncation && truncation.outputLines === null) return;
	let returnedLines: number;
	if (truncation.hasTruncation) {
		returnedLines = truncation.outputLines ?? 0;
	} else {
		const available = snapshot.totalLines - start + 1;
		returnedLines = range.limit === null ? available : Math.min(range.limit, available);
	}
	if (returnedLines <= 0) return;
	const end = Math.min(snapshot.totalLines, start + returnedLines - 1);
	if (end < start) return;
	const newRange: [number, number] = [start, end];
	const existing = trackedFiles.get(pathKey);
	let ranges: Array<[number, number]>;
	if (existing !== undefined && sameFingerprint(existing.fingerprint, snapshot.fingerprint)) {
		ranges = mergeIntervals([...existing.ranges, newRange]);
	} else {
		ranges = [newRange];
	}
	trackedFiles.set(pathKey, { fingerprint: snapshot.fingerprint, ranges });
}
