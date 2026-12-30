import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import { getAgentDir } from "@earendil-works/pi-coding-agent";

export type PersistedSubagentStatus = "running" | "idle" | "failed" | "stopped" | "killed";

export interface OwnerIdentity {
	pid: number;
	bootId: string;
	startTicks: string;
}

export interface SubagentRecord {
	id: string;
	agent: string;
	task: string;
	cwd: string;
	sessionFile: string;
	parentSessionId: string;
	// Empty when the subagent inherits the parent model.
	model?: string;
	// Empty when the subagent inherits the parent thinking level.
	thinkingLevel?: string;
	approveProject: boolean;
	status: PersistedSubagentStatus;
	createdAt: number;
	updatedAt: number;
	owner: OwnerIdentity;
}

interface LeaseRecord {
	token: string;
	owner: OwnerIdentity;
}

const ROOT_DIR = path.join(getAgentDir(), "subagents");
const REGISTRY_DIR = path.join(ROOT_DIR, "registry");
const LOCK_DIR = path.join(ROOT_DIR, "locks");
const SESSIONS_DIR = path.join(ROOT_DIR, "sessions");
const ID_PATTERN = /^[A-Za-z0-9_-]+$/;

export function getSubagentRootDir(): string {
	return ROOT_DIR;
}

export function getSubagentSessionsDir(): string {
	return SESSIONS_DIR;
}

export function ensureSubagentDirs(): void {
	for (const dir of [ROOT_DIR, REGISTRY_DIR, LOCK_DIR, SESSIONS_DIR]) {
		fs.mkdirSync(dir, { recursive: true });
	}
}

function readText(filePath: string): string | undefined {
	try {
		return fs.readFileSync(filePath, "utf-8");
	} catch {
		return undefined;
	}
}

function currentBootId(): string {
	return readText("/proc/sys/kernel/random/boot_id")?.trim() ?? "";
}

function processStartTicks(pid: number): string {
	const stat = readText(`/proc/${pid}/stat`);
	if (!stat) return "";
	const endComm = stat.lastIndexOf(")");
	if (endComm < 0) return "";
	const fields = stat.slice(endComm + 1).trim().split(/\s+/);
	return fields[19] ?? "";
}

export function currentOwner(): OwnerIdentity {
	return { pid: process.pid, bootId: currentBootId(), startTicks: processStartTicks(process.pid) };
}

export function isOwnerAlive(owner: OwnerIdentity): boolean {
	if (!Number.isInteger(owner.pid) || owner.pid <= 0) return false;
	const bootId = currentBootId();
	if (owner.bootId && bootId && owner.bootId !== bootId) return false;
	if (owner.startTicks) {
		const ticks = processStartTicks(owner.pid);
		if (ticks) return ticks === owner.startTicks;
	}
	try {
		process.kill(owner.pid, 0);
		return true;
	} catch {
		return false;
	}
}

function recordPath(id: string): string {
	if (!ID_PATTERN.test(id)) throw new Error(`Invalid subagent id: ${id}`);
	return path.join(REGISTRY_DIR, `${id}.json`);
}

function lockPath(id: string): string {
	if (!ID_PATTERN.test(id)) throw new Error(`Invalid subagent id: ${id}`);
	return path.join(LOCK_DIR, `${id}.lock`);
}

function atomicWrite(filePath: string, content: string): void {
	fs.mkdirSync(path.dirname(filePath), { recursive: true });
	const tmp = `${filePath}.${process.pid}.${randomUUID()}.tmp`;
	try {
		const fd = fs.openSync(tmp, "wx", 0o600);
		try {
			fs.writeFileSync(fd, content, "utf-8");
			fs.fsyncSync(fd);
		} finally {
			fs.closeSync(fd);
		}
		fs.renameSync(tmp, filePath);
	} catch (error) {
		try {
			fs.unlinkSync(tmp);
		} catch {
			/* ignore */
		}
		throw error;
	}
}

function asObject(value: unknown): Record<string, unknown> | null {
	return typeof value === "object" && value !== null && !Array.isArray(value)
		? (value as Record<string, unknown>)
		: null;
}

function parseOwner(value: unknown): OwnerIdentity | null {
	const obj = asObject(value);
	if (!obj) return null;
	if (
		typeof obj.pid !== "number" ||
		!Number.isInteger(obj.pid) ||
		typeof obj.bootId !== "string" ||
		typeof obj.startTicks !== "string"
	) {
		return null;
	}
	return { pid: obj.pid, bootId: obj.bootId, startTicks: obj.startTicks };
}

function parseRecord(value: unknown): SubagentRecord | null {
	const obj = asObject(value);
	if (!obj) return null;
	const statuses: PersistedSubagentStatus[] = ["running", "idle", "failed", "stopped", "killed"];
	if (
		typeof obj.id !== "string" ||
		typeof obj.agent !== "string" ||
		typeof obj.task !== "string" ||
		typeof obj.cwd !== "string" ||
		typeof obj.sessionFile !== "string" ||
		typeof obj.parentSessionId !== "string" ||
		typeof obj.approveProject !== "boolean" ||
		typeof obj.status !== "string" ||
		!statuses.includes(obj.status as PersistedSubagentStatus) ||
		typeof obj.createdAt !== "number" ||
		typeof obj.updatedAt !== "number"
	) {
		return null;
	}
	const owner = parseOwner(obj.owner);
	if (!owner) return null;
	if (obj.model !== undefined && typeof obj.model !== "string") return null;
	if (obj.thinkingLevel !== undefined && typeof obj.thinkingLevel !== "string") return null;
	return {
		id: obj.id,
		agent: obj.agent,
		task: obj.task,
		cwd: obj.cwd,
		sessionFile: obj.sessionFile,
		parentSessionId: obj.parentSessionId,
		model: obj.model as string | undefined,
		thinkingLevel: obj.thinkingLevel as string | undefined,
		approveProject: obj.approveProject,
		status: obj.status as PersistedSubagentStatus,
		createdAt: obj.createdAt,
		updatedAt: obj.updatedAt,
		owner,
	};
}

function parseLease(value: unknown): LeaseRecord | null {
	const obj = asObject(value);
	if (!obj || typeof obj.token !== "string") return null;
	const owner = parseOwner(obj.owner);
	if (!owner) return null;
	return { token: obj.token, owner };
}

export function saveSubagentRecord(record: SubagentRecord): void {
	ensureSubagentDirs();
	atomicWrite(recordPath(record.id), `${JSON.stringify(record, null, 2)}\n`);
}

export function updateSubagentRecord(id: string, patch: Partial<SubagentRecord>): SubagentRecord | undefined {
	if (!ID_PATTERN.test(id)) return undefined;
	const existing = readSubagentRecord(id);
	if (!existing) return undefined;
	const next: SubagentRecord = { ...existing, ...patch, id: existing.id, updatedAt: Date.now() };
	saveSubagentRecord(next);
	return next;
}

export function readSubagentRecord(id: string): SubagentRecord | undefined {
	if (!ID_PATTERN.test(id)) return undefined;
	const raw = readText(recordPath(id));
	if (raw === undefined) return undefined;
	try {
		return parseRecord(JSON.parse(raw)) ?? undefined;
	} catch {
		return undefined;
	}
}

export function listSubagentRecords(): SubagentRecord[] {
	ensureSubagentDirs();
	let names: string[];
	try {
		names = fs.readdirSync(REGISTRY_DIR);
	} catch {
		return [];
	}
	const records: SubagentRecord[] = [];
	for (const name of names) {
		if (!name.endsWith(".json")) continue;
		const raw = readText(path.join(REGISTRY_DIR, name));
		if (raw === undefined) continue;
		try {
			const record = parseRecord(JSON.parse(raw));
			if (record) records.push(record);
		} catch {
			/* ignore corrupt record */
		}
	}
	return records.sort((a, b) => b.updatedAt - a.updatedAt);
}

export function acquireSubagentLease(id: string): string | null {
	ensureSubagentDirs();
	const file = lockPath(id);
	for (let attempt = 0; attempt < 3; attempt++) {
		const token = randomUUID();
		const lease: LeaseRecord = { token, owner: currentOwner() };
		try {
			const fd = fs.openSync(file, "wx", 0o600);
			try {
				fs.writeFileSync(fd, `${JSON.stringify(lease)}\n`, "utf-8");
				fs.fsyncSync(fd);
			} finally {
				fs.closeSync(fd);
			}
			return token;
		} catch (error) {
			if (!(error instanceof Error) || !("code" in error) || error.code !== "EEXIST") throw error;
			const currentRaw = readText(file);
			let current: LeaseRecord | null = null;
			if (currentRaw !== undefined) {
				try {
					current = parseLease(JSON.parse(currentRaw));
				} catch {
					current = null;
				}
			}
			if (current && isOwnerAlive(current.owner)) return null;
			try {
				fs.unlinkSync(file);
			} catch {
				/* another owner changed the lock; retry */
			}
		}
	}
	return null;
}

export function releaseSubagentLease(id: string, token: string): void {
	let file: string;
	try {
		file = lockPath(id);
	} catch {
		return;
	}
	const raw = readText(file);
	if (raw === undefined) return;
	try {
		const lease = parseLease(JSON.parse(raw));
		if (lease?.token === token) fs.unlinkSync(file);
	} catch {
		/* leave unreadable lock for stale cleanup */
	}
}

function removeSessionFile(sessionFile: string): void {
	if (!sessionFile) return;
	const root = path.resolve(SESSIONS_DIR);
	const candidate = path.resolve(sessionFile);
	const insideRoot = (target: string, base: string): boolean =>
		target !== base && target.startsWith(`${base}${path.sep}`);
	if (!insideRoot(candidate, root)) return;
	let target = candidate;
	try {
		const realRoot = fs.realpathSync(root);
		const realTarget = fs.realpathSync(candidate);
		if (!insideRoot(realTarget, realRoot)) return;
		target = realTarget;
	} catch {
		/* target may already be absent */
	}
	try {
		fs.unlinkSync(target);
	} catch (error) {
		if (!(error instanceof Error) || !("code" in error) || error.code !== "ENOENT") throw error;
	}
}

export function removeSubagentRecord(id: string): void {
	if (!ID_PATTERN.test(id)) throw new Error(`Invalid subagent id: ${id}`);
	ensureSubagentDirs();
	const record = readSubagentRecord(id);
	if (record) removeSessionFile(record.sessionFile);
	try {
		fs.unlinkSync(recordPath(id));
	} catch (error) {
		if (!(error instanceof Error) || !("code" in error) || error.code !== "ENOENT") throw error;
	}
	try {
		fs.unlinkSync(lockPath(id));
	} catch (error) {
		if (!(error instanceof Error) || !("code" in error) || error.code !== "ENOENT") throw error;
	}
}
