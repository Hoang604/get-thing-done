import { randomUUID } from "node:crypto";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { readSubagentRecord } from "../subagent/registry.ts";

const SUBAGENT_SETTLED_EVENT = "gtd:subagent-settled";
const SUBAGENT_REPORTING_EVENT = "gtd:subagent-reporting";
const TIMER_ENTRY_TYPE = "gtd-timer";
const MAX_ACTIVE_SCHEDULES = 64;
const MAX_SETTLED_SUBAGENT_IDS = 256;
const MAX_TIMEOUT_MS = 2_147_483_647;

const ScheduleParams = Type.Object({
	DurationSeconds: Type.Number({
		description: "Seconds before the timer fires; must be finite and greater than 0",
	}),
	TimerCondition: Type.Optional(
		Type.String({
			description:
				"Subagent ID that cancels this timer if that subagent settles before the deadline; omit when no cancellation condition applies",
		}),
	),
	Prompt: Type.String({ description: "Message delivered to the agent when the timer fires" }),
});

const CronParams = Type.Object({
	IntervalSeconds: Type.Number({
		description: "Seconds between recurring wake-up messages; must be finite and at least 1",
	}),
	Prompt: Type.String({ description: "Message delivered to the agent on each wake-up" }),
});

type TimerEntry =
	| { event: "add"; id: string; kind: "timer"; fireAt: number; prompt: string; condition?: string }
	| { event: "add"; id: string; kind: "cron"; anchorAt: number; intervalSeconds: number; prompt: string }
	| { event: "remove"; id: string };

interface ScheduledTimer {
	id: string;
	// Undefined when the timer has no subagent cancellation condition.
	condition: string | undefined;
	timeout: ReturnType<typeof setTimeout>;
}

interface RecurringJob {
	id: string;
	anchorAt: number;
	intervalSeconds: number;
	prompt: string;
	timeout: ReturnType<typeof setTimeout> | null;
}

type PersistedSchedule =
	| { kind: "timer"; fireAt: number; prompt: string; condition?: string }
	| { kind: "cron"; anchorAt: number; intervalSeconds: number; prompt: string };

function errorResult(text: string) {
	return {
		content: [{ type: "text" as const, text }],
		details: { isError: true },
	};
}

function sendWakeup(pi: ExtensionAPI, customType: "timer" | "cron", prompt: string): void {
	pi.sendMessage(
		{ customType, content: prompt, display: true },
		{ triggerTurn: true, deliverAs: "steer" },
	);
}

function isObject(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseTimerEntry(value: unknown): TimerEntry | null {
	if (!isObject(value) || typeof value.event !== "string" || typeof value.id !== "string" || !value.id) return null;
	if (value.event === "remove") return { event: "remove", id: value.id };
	if (value.event !== "add") return null;
	if (value.kind === "timer") {
		if (typeof value.fireAt !== "number" || !Number.isFinite(value.fireAt) || typeof value.prompt !== "string") return null;
		if (value.condition !== undefined && typeof value.condition !== "string") return null;
		return {
			event: "add",
			id: value.id,
			kind: "timer",
			fireAt: value.fireAt,
			prompt: value.prompt,
			condition: value.condition as string | undefined,
		};
	}
	if (value.kind === "cron") {
		if (
			typeof value.anchorAt !== "number" ||
			!Number.isFinite(value.anchorAt) ||
			typeof value.intervalSeconds !== "number" ||
			!Number.isFinite(value.intervalSeconds) ||
			value.intervalSeconds < 1 ||
			typeof value.prompt !== "string"
		) {
			return null;
		}
		return {
			event: "add",
			id: value.id,
			kind: "cron",
			anchorAt: value.anchorAt,
			intervalSeconds: value.intervalSeconds,
			prompt: value.prompt,
		};
	}
	return null;
}

export default function timerExtension(pi: ExtensionAPI): void {
	const timers = new Map<string, ScheduledTimer>();
	const crons = new Map<string, RecurringJob>();
	const settledSubagents = new Set<string>();
	let terminating = false;

	const mentionSettled = (id: string): boolean => {
		if (settledSubagents.has(id)) return true;
		const record = readSubagentRecord(id);
		return record === undefined || ["idle", "failed", "killed"].includes(record.status);
	};

	const rememberSettled = (id: string) => {
		if (settledSubagents.has(id)) return;
		if (settledSubagents.size >= MAX_SETTLED_SUBAGENT_IDS) {
			const oldest = settledSubagents.values().next().value;
			if (oldest !== undefined) settledSubagents.delete(oldest);
		}
		settledSubagents.add(id);
	};

	const appendEntry = (entry: TimerEntry): void => {
		pi.appendEntry(TIMER_ENTRY_TYPE, entry);
	};

	const cancelAllSchedules = (appendRemoves: boolean): void => {
		for (const [id, timer] of timers) {
			clearTimeout(timer.timeout);
			if (appendRemoves) appendEntry({ event: "remove", id });
		}
		timers.clear();
		for (const [id, cron] of crons) {
			if (cron.timeout) clearTimeout(cron.timeout);
			if (appendRemoves) appendEntry({ event: "remove", id });
		}
		crons.clear();
	};

	const clearLocalHandles = (): void => {
		for (const timer of timers.values()) clearTimeout(timer.timeout);
		timers.clear();
		for (const cron of crons.values()) {
			if (cron.timeout) clearTimeout(cron.timeout);
		}
		crons.clear();
	};

	const armTimer = (id: string, fireAt: number, prompt: string, condition: string | undefined): void => {
		const delay = Math.max(0, Math.min(fireAt - Date.now(), MAX_TIMEOUT_MS));
		const timeout = setTimeout(() => {
			if (!timers.has(id)) return;
			timers.delete(id);
			appendEntry({ event: "remove", id });
			sendWakeup(pi, "timer", prompt);
		}, delay);
		timers.set(id, { id, condition, timeout });
	};

	const armCron = (job: RecurringJob, delayMs: number): void => {
		const timeout = setTimeout(() => {
			if (crons.get(job.id) !== job) return;
			sendWakeup(pi, "cron", job.prompt);
			armCron(job, job.intervalSeconds * 1000);
		}, Math.max(0, Math.min(delayMs, MAX_TIMEOUT_MS)));
		job.timeout = timeout;
	};

	const unsubscribeSettled = pi.events.on(SUBAGENT_SETTLED_EVENT, (data) => {
		if (typeof data !== "object" || data === null || !("id" in data) || typeof data.id !== "string") {
			return;
		}
		const id = data.id;
		rememberSettled(id);
		for (const [timerId, timer] of timers) {
			if (timer.condition === id) {
				clearTimeout(timer.timeout);
				timers.delete(timerId);
				appendEntry({ event: "remove", id: timerId });
			}
		}
	});

	const restoreFromSession = (entries: readonly unknown[]): void => {
		terminating = false;
		const persisted = new Map<string, PersistedSchedule>();
		for (const raw of entries) {
			if (!isObject(raw) || raw.type !== "custom" || raw.customType !== TIMER_ENTRY_TYPE) continue;
			const entry = parseTimerEntry(raw.data);
			if (!entry) continue;
			if (entry.event === "remove") {
				persisted.delete(entry.id);
			} else if (entry.kind === "timer") {
				persisted.set(entry.id, {
					kind: "timer",
					fireAt: entry.fireAt,
					prompt: entry.prompt,
					condition: entry.condition,
				});
			} else {
				persisted.set(entry.id, {
					kind: "cron",
					anchorAt: entry.anchorAt,
					intervalSeconds: entry.intervalSeconds,
					prompt: entry.prompt,
				});
			}
		}

		clearLocalHandles();
		for (const [id, schedule] of persisted) {
			if (timers.size + crons.size >= MAX_ACTIVE_SCHEDULES) break;
			if (schedule.kind === "timer") {
				if (schedule.condition !== undefined && mentionSettled(schedule.condition)) {
					appendEntry({ event: "remove", id });
					continue;
				}
				armTimer(id, schedule.fireAt, schedule.prompt, schedule.condition);
			} else {
				const intervalMs = schedule.intervalSeconds * 1000;
				const now = Date.now();
				const steps = now <= schedule.anchorAt ? 0 : Math.ceil((now - schedule.anchorAt) / intervalMs);
				const next = schedule.anchorAt + steps * intervalMs;
				const job: RecurringJob = {
					id,
					anchorAt: schedule.anchorAt,
					intervalSeconds: schedule.intervalSeconds,
					prompt: schedule.prompt,
					timeout: null,
				};
				crons.set(id, job);
				armCron(job, Math.max(0, next - now));
			}
		}
	};

	pi.on("session_start", async (_event, ctx) => {
		restoreFromSession(ctx.sessionManager.getEntries());
	});

	const unsubscribeReporting = pi.events.on(SUBAGENT_REPORTING_EVENT, () => {
		terminating = true;
		cancelAllSchedules(true);
	});

	pi.on("session_shutdown", () => {
		clearLocalHandles();
		unsubscribeSettled();
		unsubscribeReporting();
	});

	pi.registerTool({
		name: "schedule",
		label: "Schedule Timer",
		description:
			"Schedule a one-shot timer that sends Prompt to the agent after DurationSeconds. If TimerCondition names a subagent that settles before the deadline, the timer cancels automatically.",
		parameters: ScheduleParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
			if (terminating) return errorResult("Subagent has reported to parent and cannot schedule new timers.");
			if (!Number.isFinite(params.DurationSeconds) || params.DurationSeconds <= 0) {
				return errorResult("DurationSeconds must be a finite number greater than 0.");
			}
			if (params.DurationSeconds * 1000 > MAX_TIMEOUT_MS) {
				return errorResult(`DurationSeconds exceeds the maximum supported delay of ${Math.floor(MAX_TIMEOUT_MS / 1000)} seconds.`);
			}
			if (params.Prompt.trim().length === 0) {
				return errorResult("Prompt must be a non-empty string.");
			}

			let condition: string | undefined;
			if (params.TimerCondition !== undefined) {
				const trimmed = params.TimerCondition.trim();
				if (trimmed.length === 0) {
					return errorResult("TimerCondition must be a non-empty string when provided.");
				}
				condition = trimmed;
			}

			if (condition !== undefined && mentionSettled(condition)) {
				return {
					content: [
						{
							type: "text" as const,
							text: `Timer cancelled immediately: subagent ${condition} has already settled.`,
						},
					],
					details: { isError: false, cancelled: true, condition },
				};
			}

			if (timers.size + crons.size >= MAX_ACTIVE_SCHEDULES) {
				return errorResult(`Cannot schedule more than ${MAX_ACTIVE_SCHEDULES} active timers/jobs.`);
			}

			const id = `timer-${randomUUID()}`;
			const fireAt = Date.now() + params.DurationSeconds * 1000;
			appendEntry({
				event: "add",
				id,
				kind: "timer",
				fireAt,
				prompt: params.Prompt,
				condition,
			});
			armTimer(id, fireAt, params.Prompt, condition);

			const conditionNote = condition === undefined ? "" : ` (cancels when subagent ${condition} settles)`;
			return {
				content: [
					{
						type: "text" as const,
						text: `Timer ${id} scheduled for ${params.DurationSeconds}s${conditionNote}.`,
					},
				],
				details:
					condition === undefined
						? { isError: false, id, durationSeconds: params.DurationSeconds }
						: { isError: false, id, durationSeconds: params.DurationSeconds, condition },
			};
		},
	});

	pi.registerTool({
		name: "cron",
		label: "Cron Job",
		description:
			"Schedule a recurring wake-up that sends Prompt to the agent every IntervalSeconds; pending intervals resume with the session.",
		parameters: CronParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
			if (terminating) return errorResult("Subagent has reported to parent and cannot schedule new timers.");
			if (!Number.isFinite(params.IntervalSeconds) || params.IntervalSeconds < 1) {
				return errorResult("IntervalSeconds must be a finite number greater than or equal to 1.");
			}
			if (params.IntervalSeconds * 1000 > MAX_TIMEOUT_MS) {
				return errorResult(`IntervalSeconds exceeds the maximum supported delay of ${Math.floor(MAX_TIMEOUT_MS / 1000)} seconds.`);
			}
			if (params.Prompt.trim().length === 0) {
				return errorResult("Prompt must be a non-empty string.");
			}
			if (timers.size + crons.size >= MAX_ACTIVE_SCHEDULES) {
				return errorResult(`Cannot schedule more than ${MAX_ACTIVE_SCHEDULES} active timers/jobs.`);
			}

			const id = `cron-${randomUUID()}`;
			const intervalMs = params.IntervalSeconds * 1000;
			const anchorAt = Date.now() + intervalMs;
			appendEntry({
				event: "add",
				id,
				kind: "cron",
				anchorAt,
				intervalSeconds: params.IntervalSeconds,
				prompt: params.Prompt,
			});
			const job: RecurringJob = {
				id,
				anchorAt,
				intervalSeconds: params.IntervalSeconds,
				prompt: params.Prompt,
				timeout: null,
			};
			crons.set(id, job);
			armCron(job, intervalMs);

			return {
				content: [
					{
						type: "text" as const,
						text: `Cron job ${id} scheduled every ${params.IntervalSeconds}s.`,
					},
				],
				details: { isError: false, id, intervalSeconds: params.IntervalSeconds },
			};
		},
	});
}
