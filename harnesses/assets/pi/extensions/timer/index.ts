import { randomUUID } from "node:crypto";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const SUBAGENT_SETTLED_EVENT = "gtd:subagent-settled";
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

interface ScheduledTimer {
	id: string;
	// Undefined when the timer has no subagent cancellation condition.
	condition: string | undefined;
	timeout: ReturnType<typeof setTimeout>;
}

interface RecurringJob {
	id: string;
	intervalSeconds: number;
	interval: ReturnType<typeof setInterval>;
}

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

export default function timerExtension(pi: ExtensionAPI): void {
	const timers = new Map<string, ScheduledTimer>();
	const crons = new Map<string, RecurringJob>();
	const settledSubagents = new Set<string>();

	const rememberSettled = (id: string) => {
		if (settledSubagents.has(id)) return;
		if (settledSubagents.size >= MAX_SETTLED_SUBAGENT_IDS) {
			const oldest = settledSubagents.values().next().value;
			if (oldest !== undefined) settledSubagents.delete(oldest);
		}
		settledSubagents.add(id);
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
			}
		}
	});

	pi.on("session_shutdown", () => {
		for (const timer of timers.values()) {
			clearTimeout(timer.timeout);
		}
		timers.clear();
		for (const cron of crons.values()) {
			clearInterval(cron.interval);
		}
		crons.clear();
		unsubscribeSettled();
	});

	pi.registerTool({
		name: "schedule",
		label: "Schedule Timer",
		description:
			"Schedule a one-shot timer that sends Prompt to the agent after DurationSeconds. If TimerCondition names a subagent that settles before the deadline, the timer cancels automatically.",
		parameters: ScheduleParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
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

			if (condition !== undefined && settledSubagents.has(condition)) {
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
			const timeout = setTimeout(() => {
				if (!timers.has(id)) return;
				timers.delete(id);
				sendWakeup(pi, "timer", params.Prompt);
			}, params.DurationSeconds * 1000);
			timers.set(id, { id, condition, timeout });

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
			"Schedule a recurring cron-like wake-up that sends Prompt to the agent every IntervalSeconds until the session shuts down.",
		parameters: CronParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, _ctx) {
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
			const interval = setInterval(() => {
				sendWakeup(pi, "cron", params.Prompt);
			}, params.IntervalSeconds * 1000);
			crons.set(id, { id, intervalSeconds: params.IntervalSeconds, interval });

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
