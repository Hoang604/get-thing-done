import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { calculateContextTokens } from "@earendil-works/pi-coding-agent";
import { DecisionHarvester } from "./decision.ts";
import { evaluateReadToolCall, evaluateWriteToolCall, forgetReadGuardFile, recordReadToolResult, resetReadGuard } from "./read-guard.ts";
import { evaluateShellCommandGuard } from "./shell.ts";

const TOKEN_GROWTH = 40_000;

const CRITICAL_INSTRUCTIONS = `<critical_instructions>
Apply the following operational constraints silently; do not narrate them unless explicitly asked.

**When** planning tool calls, exhaustively map the complete frontier of all independent operations (searches, confirmed reads, commands, and file mutations across or within files) whose parameters and need are already established by facts in context, and dispatch all mapped calls simultaneously in one turn. Defer a call to a subsequent turn if and only if its arguments—or, for a read/mutating call, its relevance or target span—are not yet established in context (dispatch the locating/sizing or upstream call now and defer the dependent call); never pad a batch with speculative or unbounded reads alongside a search or confirmed target.

<tool_mechanics>
- **read**:
  - **When** a known pattern or field projection answers the question without reading skipped lines, reduce the file outside context via \`bash\` (\`rg\` for text, \`jq\`/\`python3\` for structured data). Otherwise, before dispatching \`read\`, classify each target file by what context already establishes: read strictly the established line range(s) via \`offset\`/\`limit\` whenever target lines are already known (never widening or merging disjoint spans across unread gaps into a full-file read to cut call count); read unbounded only when the task requires the whole file or context already confirms the relevant scope spans it; otherwise dispatch \`bash\` (\`rg -n\`) first to anchor the target spans before calling \`read\`—never guessing line ranges or issuing an unbounded read on an unsized file with unknown target lines.
  - **When** the facts a planned read would fetch are already present or determinable from active context and nothing since has made what context holds absent or stale against the source, read only the strictly unshown span (or skip the call when none remains).
  - **When** reading a source in successive chunks, stop advancing once the slice already seen shows the remaining portion lies outside the target scope or repeats the same noise—if the question is still open, tighten the query filter or filter outside context via \`bash\` instead of pulling more raw chunks.
  - **When** tracing an effect, start at its direct trigger or observation site—verifying concrete inputs and state there—and follow only data or call edges confirmed by that evidence, covering every confirmed source rather than reading speculatively across unrelated layers or neighboring files.
- **bash**: **When** searching files or paths via shell, use \`rg\` and \`fd\` instead of \`grep\`, \`find\`, or \`ls\`:
  - **\`rg\`**: Pass \`-n\` whenever reading matched lines (omit \`-n\` with \`-l\`) and \`--hidden\` when targets may live inside dot-directories (\`rg\` skips hidden paths by default). **When** searching multiple known patterns in the same scope, combine them into one call using regex alternation (\`'A|B'\`). **When** locating a unique definition in a narrowed scope whose body you also need, pass \`-A N\` to read it in one pass instead of \`rg\` then \`read\` separately. **When** match count is unknown, cap output with \`-m\` or \`| head -n\` so broad matches do not flood context.
  - **\`fd\`**: Specify \`-t f\` (appending \`-X wc -l\` when sizing files before reading) or \`-t d\`, and pass \`-H\` when targets may live inside dot-directories (\`fd\` skips hidden paths by default).
  - **Scope narrowing**: **When** target directories, file types, or duplicate/generated paths to exclude are known from context, pass explicit paths and \`-g\`/\`-t\` filters rather than scanning the workspace root.
</tool_mechanics>
</critical_instructions>`;


interface HookState {
	compactionCount: number;
	lastTokens: number;
	criticalInitialized: boolean;
	criticalLastInjectTokens: number;
	criticalLastCompaction: number;
	pendingPostCompactCritical: boolean;
}

function initialGuardState(): HookState {
	return {
		compactionCount: 0,
		lastTokens: 0,
		criticalInitialized: false,
		criticalLastInjectTokens: 0,
		criticalLastCompaction: 0,
		pendingPostCompactCritical: false,
	};
}

function getCurrentTokens(ctx: ExtensionContext, state: HookState): number {
	const usage = ctx.getContextUsage();
	if (usage?.tokens !== null && usage?.tokens !== undefined) return usage.tokens;
	return state.lastTokens;
}

function shouldInjectCritical(state: HookState, tokens: number): boolean {
	if ((state.criticalLastInjectTokens === 0 || (tokens > 0 && tokens < state.criticalLastInjectTokens)) && tokens > 0) {
		state.criticalLastInjectTokens = tokens;
	}
	return (
		!state.criticalInitialized ||
		tokens - state.criticalLastInjectTokens >= TOKEN_GROWTH ||
		state.compactionCount > state.criticalLastCompaction
	);
}

function markCriticalInjected(state: HookState, tokens: number): void {
	state.criticalInitialized = true;
	state.criticalLastInjectTokens = tokens;
	state.criticalLastCompaction = state.compactionCount;
}


export default function gtdHooksExtension(pi: ExtensionAPI): void {
	const state = initialGuardState();
	const harvester = new DecisionHarvester();

	pi.on("session_start", (_event, ctx) => {
		resetReadGuard();
		harvester.onSessionStart(ctx.cwd);
	});

	pi.on("session_compact", (_event, ctx) => {
		state.compactionCount += 1;
		state.lastTokens = 0;
		state.pendingPostCompactCritical = true;
		resetReadGuard();
		harvester.onCompaction(ctx.cwd);
	});

	pi.on("message_end", (event, _ctx) => {
		if (event.message.role !== "assistant") return;
		const assistant = event.message;
		if (assistant.stopReason !== "aborted" && assistant.stopReason !== "error" && assistant.usage) {
			const tokens = calculateContextTokens(assistant.usage);
			if (tokens > 0) state.lastTokens = tokens;
		}
	});

	pi.on("before_agent_start", (event, ctx) => {
		if (event.messageType === "user") {
			const decisionPrompt = harvester.onUserPrompt(ctx.cwd, event.prompt);
			const tokens = getCurrentTokens(ctx, state);
			const messages: string[] = [];
			if (shouldInjectCritical(state, tokens)) {
				markCriticalInjected(state, tokens);
				messages.push(CRITICAL_INSTRUCTIONS);
			}
			if (decisionPrompt !== null) messages.push(decisionPrompt);
			if (messages.length > 0) {
				return {
					message: {
						customType: "gtd-hooks",
						content: messages.join("\n\n"),
						display: false,
					},
				};
			}
		}
	});

	pi.on("context", (event, ctx) => {
		if (!state.pendingPostCompactCritical) return;
		const tokens = getCurrentTokens(ctx, state);
		state.pendingPostCompactCritical = false;
		const message = {
			role: "custom" as const,
			customType: "gtd-critical-instructions",
			content: CRITICAL_INSTRUCTIONS,
			display: false,
			timestamp: Date.now(),
		};
		return { messages: [...event.messages, message] };
	});

	pi.on("tool_call", async (event, ctx) => {
		const input =
			typeof event.input === "object" && event.input !== null ? (event.input as Record<string, unknown>) : {};
		if (event.toolName === "bash") {
			const command = typeof input.command === "string" ? input.command : "";
			const blocked = evaluateShellCommandGuard(command, ctx.cwd);
			if (blocked !== null) return { block: true, reason: blocked.reason };
		}
		if (event.toolName === "read") {
			const blocked = evaluateReadToolCall(input, ctx.cwd);
			if (blocked !== null) return { block: true, reason: blocked.reason };
		}
		if (event.toolName === "write") {
			const blocked = evaluateWriteToolCall(input, ctx.cwd);
			if (blocked !== null) return { block: true, reason: blocked.reason };
		}
	});

	pi.on("tool_result", (event, ctx) => {
		const input =
			typeof event.input === "object" && event.input !== null ? (event.input as Record<string, unknown>) : {};
		if (event.toolName === "read") {
			const hasImage = event.content.some((part) => part.type === "image");
			recordReadToolResult(input, ctx.cwd, { isError: event.isError, hasImage, details: event.details });
		}
		if (event.toolName === "edit" || event.toolName === "write") {
			forgetReadGuardFile(input, ctx.cwd);
		}
		harvester.onToolResult(ctx.cwd, event.toolName, input, event.isError);
	});

	pi.on("turn_end", (event, ctx) => {
		const assistant =
			event.message.role === "assistant" ? event.message : undefined;
		let tokens = state.lastTokens;
		if (assistant?.usage && assistant.stopReason !== "aborted" && assistant.stopReason !== "error") {
			const computed = calculateContextTokens(assistant.usage);
			if (computed > 0) {
				tokens = computed;
				state.lastTokens = computed;
			}
		}
		tokens = Math.max(tokens, getCurrentTokens(ctx, state));
		const entries = [...event.entries];
		if (shouldInjectCritical(state, tokens)) {
			markCriticalInjected(state, tokens);
			entries.push({
				type: "custom_message",
				customType: "gtd-critical-instructions",
				content: CRITICAL_INSTRUCTIONS,
				display: false,
			});
		}
		if (entries.length !== event.entries.length) {
			return { entries, continue: event.continue };
		}
	});
}
