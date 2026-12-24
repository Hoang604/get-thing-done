import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, isAbsolute, join, relative, resolve, sep } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { calculateContextTokens, getAgentDir, loadSkills } from "@earendil-works/pi-coding-agent";
import { DecisionHarvester } from "./decision.ts";
import { evaluateReadToolCall, evaluateWriteToolCall, forgetReadGuardFile, recordReadToolResult, resetReadGuard } from "./read-guard.ts";
import { evaluateShellCommandGuard, isReadOnlyShellCommand } from "./shell.ts";

const WARN_RATIO = 0.95;
const BLOCK_RATIO = 0.975;
const TOKEN_GROWTH = 40_000;
const MAX_READ_BYTES = 46_080;
const MAX_REFERENCE_BYTES = 256 * 1024;
const PLAN_ARTIFACT_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*-implementation-plan(?:-round-\d+)?\.md$/;
const LEDGER_ARTIFACT_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*-implementation-ledger\.md$/;
const PHASE_MARKER_RE = /\b(boundary-plan|execute)\b/gi;
const REFERENCE_PATH_RE = /(?:file:\/\/)?((?:~|\/)[^\s`'"<>()[\]]+\/references\/[A-Za-z0-9._-]+\.md)/g;
const CHECKPOINT_RE = /^\s*-\s+\*\*Pre-Compaction Checkpoint \(([^()\r\n]+)\):\*\*\s+(.+?)\s*$/m;
const PREMATURE_TAG_RE = /^[ \t]*<\/?summary>[ \t]*$|(?:^|\n)[ \t]*<summary>[ \t]*\r?\n[ \t]*(?:#{1,6}|\d+[\.\)]|[-*]|\*\*)/im;
const PREMATURE_HEADING_RE =
	/^[ \t]*(?:#{1,6}[ \t]*(?:\d+[\.\)][ \t]*)?|(?:\d+[\.\)]|[-*])[ \t]+\*{0,2}|\*\*)(?:Context for governing[ \t]+`?#?[ \t]*User Requests`?|Read-next working set|Settled state and open work)\b/im;

const CRITICAL_INSTRUCTIONS = `<critical_instructions>
Apply the following operational constraints silently; do not narrate them unless explicitly asked.

**When** planning tool calls, exhaustively map the complete frontier of all independent operations (searches, confirmed reads, commands, and file mutations across or within files) whose parameters and need are already established by facts in context, and dispatch all mapped calls simultaneously in one turn. Defer a call to a subsequent turn if and only if its arguments—or, for a read/mutating call, its relevance or target span—are not yet established in context (dispatch the locating/sizing or upstream call now and defer the dependent call); never pad a batch with speculative or unbounded reads alongside a search or confirmed target.

<tool_mechanics>
- **read**:
  - **When** a known pattern or field projection answers the question without reading skipped lines, reduce the file outside context via \`bash\` (\`rg\` for text, \`jq\`/\`python3\` for structured data). Otherwise, before dispatching \`read\`, classify each target file by what context already establishes: read strictly the established line range(s) via \`offset\`/\`limit\` whenever target lines are already known (never widening or merging disjoint spans across unread gaps into a full-file read to cut call count); read unbounded only when the task requires the whole file or context already confirms the relevant scope spans it; otherwise dispatch \`bash\` (\`wc -l\` and \`rg -n\`) first to size and anchor the target spans before calling \`read\`—never guessing line ranges or issuing an unbounded read on an unsized file with unknown target lines.
  - **When** the facts a planned read would fetch are already present or determinable from active context and nothing since has made what context holds absent or stale against the source, read only the strictly unshown span (or skip the call when none remains).
  - **When** reading a source in successive chunks, stop advancing once the slice already seen shows the remaining portion lies outside the target scope or repeats the same noise—if the question is still open, tighten the query filter or filter outside context via \`bash\` instead of pulling more raw chunks.
  - **When** tracing an effect, start at its direct trigger or observation site—verifying concrete inputs and state there—and follow only data or call edges confirmed by that evidence, covering every confirmed source rather than reading speculatively across unrelated layers or neighboring files.
- **bash**: **When** searching files or paths via shell, use \`rg\` and \`fd\` instead of \`grep\`, \`find\`, or \`ls\`:
  - **\`rg\`**: Pass \`-n\` whenever reading matched lines (omit \`-n\` with \`-l\`) and \`--hidden\` when targets may live inside dot-directories (\`rg\` skips hidden paths by default). **When** searching multiple known patterns in the same scope, combine them into one call using regex alternation (\`'A|B'\`). **When** locating a unique definition in a narrowed scope whose body you also need, pass \`-A N\` to read it in one pass instead of \`rg\` then \`read\` separately. **When** match count is unknown, cap output with \`-m\` or \`| head -n\` so broad matches do not flood context.
  - **\`fd\`**: Specify \`-t f\` (appending \`-X wc -l\` when sizing files before reading) or \`-t d\`, and pass \`-H\` when targets may live inside dot-directories (\`fd\` skips hidden paths by default).
  - **Scope narrowing**: **When** target directories, file types, or duplicate/generated paths to exclude are known from context, pass explicit paths and \`-g\`/\`-t\` filters rather than scanning the workspace root.
</tool_mechanics>
</critical_instructions>`;

type GuardMode = "default" | "boundary-plan";

interface GuardSpec {
	mode: string;
	heading: string;
	body: string;
}

interface HookState {
	compactionCount: number;
	currentTurn: number;
	lastTokens: number;
	pendingTurnTokens: number;
	warnedInCycle: boolean;
	warnedAtTokens: number;
	blockedAtTurn: number;
	postResumedAtTurn: number;
	stopResumedAtTurn: number;
	lastPrematureSummary: boolean;
	criticalInitialized: boolean;
	criticalLastInjectTokens: number;
	criticalLastCompaction: number;
	pendingPostCompactCritical: boolean;
	activeMode: GuardMode;
	allowExecuteExit: boolean;
	subagentCheckpoint: GuardSpec | null;
}

const DEFAULT_GUARD_SPEC: GuardSpec = {
	mode: "default",
	heading: "Persist Every Settled Change First",
	body:
		"2. **Persist Every Settled Change First**: **When** unwritten changes or uncompleted task steps remain, before dispatching any non-persistence tool call, inspect in your thoughts every change already determinable from context to any file whose creation or update is part of the current task under the active user/project rules, and rule on each candidate change individually (holding other changes fixed and citing verified `file:line` facts in context) whether every codebase fact and active rule check required to determine that change is already verified; when any change passes, dispatch only the `write`/`edit` calls for all passing changes in this step (emitting the project's pre-edit ruling first if this is the task's first code edit)—never deferring a verified change until remaining files are read, never writing speculative edits that depend on unread facts. *Completion criterion*: every already-verified change to an authorized task file is written to disk before any non-persistence tool call runs.\n",
};

const BOUNDARY_PLAN_GUARD_SPEC: GuardSpec = {
	mode: "boundary-plan",
	heading: "Persist Settled Plan Parts & Open Targets First",
	body:
		"2. **Persist Settled Plan Parts & Open Targets First**: **When** the implementation plan is not yet finalized under `boundary-plan`, before dispatching any `read`/`rg` or other non-persistence tool call, persist the implementation plan in `.gtd/` (`write` on first checkpoint, `edit` on subsequent checkpoints while any `[OPEN]` marker or `## Open Investigations` item remains):\n" +
		"   - **Each independent plan unit in scope**: Evaluate each unit—a plan-level section, an individual `Canonical Knowledge Rulings` entry, a milestone's Tier 1 block, its `Module & Edge Derivation`, its `Seam Derivation` paired with `Literal Contracts`, or an individual line in `Caller & Sink Audit`, `Retired Forms`, or `File Manifest`—individually while holding the rest fixed. Whenever all upstream decisions and `read` slices a unit depends on are inspected, write that unit literally into its place in the plan body; whenever any slice a unit depends on remains uninspected, mark that missing part `[OPEN: <what remains>]` inline inside a started milestone (or omit an unstarted unit from settled sections) and list its remaining `read`/`rg` targets in `## Open Investigations`.\n" +
		"   - **`## Open Investigations` content**: Record in `## Open Investigations` solely what uninspected `[OPEN]` parts still need: pair each remaining `read`/`rg` target with the exact `[OPEN]` plan unit it resolves, and retain an `Inspected (do not re-read)` entry (with `#L<start>-L<end>` and verbatim source facts passing the deleted-file check) only for already-inspected slices whose facts are still needed to finish an `[OPEN]` unit rather than repeating facts already written into the settled plan body. Keep one slice/target per bullet (no grouped files or prose file summaries).\n" +
		"   *Completion criterion*: every independent plan unit whose own upstream decisions and `read` slices are inspected sits literally in the implementation plan (without waiting on unread sibling items or test files); every still-uninspected part inside a started milestone carries an inline `[OPEN: ...]` marker; `## Open Investigations` lists each remaining target paired with its `[OPEN]` unit plus `Inspected (do not re-read)` entries (one slice per bullet with `#L<start>-L<end>`, passing the deleted-file check) strictly for slices still needed by an `[OPEN]` unit; and non-persistence tool calls run only after this save returns.\n",
};

function initialGuardState(): HookState {
	return {
		compactionCount: 0,
		currentTurn: 0,
		lastTokens: 0,
		pendingTurnTokens: 0,
		warnedInCycle: false,
		warnedAtTokens: 0,
		blockedAtTurn: 0,
		postResumedAtTurn: 0,
		stopResumedAtTurn: 0,
		lastPrematureSummary: false,
		criticalInitialized: false,
		criticalLastInjectTokens: 0,
		criticalLastCompaction: 0,
		pendingPostCompactCritical: false,
		activeMode: "default",
		allowExecuteExit: false,
		subagentCheckpoint: null,
	};
}

function isWithin(root: string, target: string): boolean {
	const rel = relative(root, target);
	return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

function isExplicitUserText(text: string): boolean {
	const stripped = text.trim();
	return (
		stripped.length > 0 &&
		stripped !== "/compact" &&
		!stripped.startsWith("/compact ") &&
		!stripped.includes("<CONTEXT_SUMMARY>") &&
		!stripped.startsWith("<SYSTEM_MESSAGE>")
	);
}

function applyPhaseMarkers(mode: GuardMode, text: string): { mode: GuardMode; sawMarker: boolean } {
	let next = mode;
	let sawMarker = false;
	for (const match of text.matchAll(PHASE_MARKER_RE)) {
		sawMarker = true;
		next = match[1].toLowerCase() === "boundary-plan" ? "boundary-plan" : "default";
	}
	return { mode: next, sawMarker };
}

function allowedReferenceRoots(cwd: string): string[] {
	const home = homedir();
	const raw = [
		join(getAgentDir(), "skills"),
		join(home, ".agents", "skills"),
		join(cwd, ".pi", "skills"),
		join(cwd, ".agents", "skills"),
	];
	try {
		for (const skill of loadSkills({ cwd, agentDir: getAgentDir(), skillPaths: [], includeDefaults: true }).skills) {
			raw.push(skill.baseDir);
		}
	} catch {
		// Ignore discovery failure; static roots still apply.
	}
	const roots: string[] = [];
	for (const path of raw) {
		try {
			const real = realpathSync(path);
			if (!roots.includes(real)) roots.push(real);
		} catch {
			// Non-existent optional root.
		}
	}
	return roots;
}

function loadSubagentCheckpoint(prompt: string, cwd: string): GuardSpec | null {
	const paths = Array.from(prompt.matchAll(REFERENCE_PATH_RE), (match) => match[1]);
	if (paths.length === 0) return null;
	const roots = allowedReferenceRoots(cwd);
	for (const rawPath of paths) {
		const expanded = rawPath.startsWith("~/") ? join(homedir(), rawPath.slice(2)) : rawPath;
		let real: string;
		try {
			real = realpathSync(expanded);
		} catch {
			continue;
		}
		if (!roots.some((root) => isWithin(root, real))) continue;
		let stat;
		try {
			stat = statSync(real);
		} catch {
			continue;
		}
		if (!stat.isFile() || stat.size > MAX_REFERENCE_BYTES) continue;
		let content: string;
		try {
			content = readFileSync(real, "utf8");
		} catch {
			continue;
		}
		const match = content.match(CHECKPOINT_RE);
		if (!match) continue;
		const heading = match[1].trim();
		const bodyText = match[2].trim();
		if (!heading || !bodyText) continue;
		return {
			mode: `subagent:${basename(real).replace(/\.md$/, "")}`,
			heading,
			body: `2. **${heading}**: ${bodyText}\n`,
		};
	}
	return null;
}

function resolveGuardSpec(state: HookState): GuardSpec {
	if (state.subagentCheckpoint !== null) return state.subagentCheckpoint;
	return state.activeMode === "boundary-plan" ? BOUNDARY_PLAN_GUARD_SPEC : DEFAULT_GUARD_SPEC;
}

function buildWarningMessage(tokens: number, threshold: number, spec: GuardSpec): string {
	const pct = threshold > 0 ? (tokens / threshold) * 100 : 95;
	return `<critical_instructions>
Context usage is at ${pct.toFixed(1)}% (${tokens} / ${threshold} tokens). If this message denied a read/search tool call, that call is paused for this single step only and is already unlocked for your next response. Execute in order:
1. **Context-Usage Notice**: **When** 100% of the user's request is already completed on disk, omit any context notice and deliver your normal final response; otherwise, in this response only, state a one-sentence notice in the user's language reporting that context is at ${pct.toFixed(1)}% (${tokens} / ${threshold} tokens) and naming any files being saved in this step—never mentioning context usage or save status again and never estimating or inventing a percentage on any step that did not just receive a new hook budget message.
${spec.body}3. **Continue Normal Task Execution**: **When** all changes passing Step 2 are on disk (immediately in this response if none passed, or on the very next step as soon as Step 2's \`write\`/\`edit\` calls return), advance or finish the request by the exact same task-completion and user-interaction conditions as an unwarned turn—silently dispatching the next required tool calls (including re-dispatching any read/search call paused for 1 step by this guard) whenever unblocked task work remains, ending the turn only when the task reaches a genuine completion or user-input boundary, and writing \`<summary>\` (or \`Compaction Summary Protocol\` headings) only when the harness explicitly prompts for a compaction summary while the conversation is still in context. *Completion criterion*: execution continues without stopping after a save or emitting a premature \`<summary>\` until either the user's request reaches a real completion/input boundary or subsequent tool calls trigger the harness's compaction prompt.
</critical_instructions>`;
}

function buildDeferredMessage(tokens: number, threshold: number, spec: GuardSpec): string {
	const pct = threshold > 0 ? (tokens / threshold) * 100 : 97.5;
	return `DEFERRED FOR 1 STEP (context at ${pct.toFixed(1)}%: ${tokens} / ${threshold} tokens): Paused for this single step alongside the context-budget instruction in this turn, and already unlocked for your next response—apply **${spec.heading}** and **Continue Normal Task Execution** there to re-dispatch this call right after any Step 2 writes return (or immediately in this response if none pass).`;
}

function buildPrematureMessage(tokens: number, threshold: number, spec: GuardSpec): string {
	const pct = threshold > 0 ? (tokens / threshold) * 100 : 97.5;
	return `<critical_instructions>
PREMATURE COMPACTION SUMMARY DETECTED (context is at ${pct.toFixed(1)}%: ${tokens} / ${threshold} tokens — auto-compaction has NOT occurred and the harness has NOT prompted for \`<summary>\`).
**When** resuming from this premature summary, apply **${spec.heading}** and **Continue Normal Task Execution** from the context-budget instruction earlier in this cycle immediately in this turn—never apologizing, explaining why \`<summary>\` was emitted, or outputting another summary or status recap.
</critical_instructions>`;
}

function isPrematureSummaryText(text: string): boolean {
	return PREMATURE_TAG_RE.test(text) || PREMATURE_HEADING_RE.test(text);
}

function getTokenThreshold(ctx: ExtensionContext, pi: ExtensionAPI): number {
	const usage = ctx.getContextUsage();
	const model = ctx.model;
	const windowSize = model?.contextWindow ?? usage?.contextWindow ?? 0;
	if (windowSize <= 0) return 0;
	let reserve = 16_384;
	try {
		const settings = pi.getSettings();
		const compaction = settings.compaction;
		if (compaction) {
			if (typeof compaction.reserveTokens === "number") reserve = compaction.reserveTokens;
			const key = model ? `${model.provider}/${model.id}` : "";
			const override = key && compaction.modelOverrides ? compaction.modelOverrides[key] : undefined;
			if (override?.reserveTokens !== undefined) reserve = override.reserveTokens;
		}
	} catch {
		// Settings unavailable before runtime bind; Pi default reserve applies.
	}
	return Math.max(0, windowSize - reserve);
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

function maybeBudgetWarning(
	ctx: ExtensionContext,
	pi: ExtensionAPI,
	state: HookState,
	tokens: number,
): string | null {
	const threshold = getTokenThreshold(ctx, pi);
	if (threshold <= 0) return null;
	if (tokens < threshold * WARN_RATIO && state.blockedAtTurn === 0) {
		if (state.warnedInCycle) {
			state.warnedInCycle = false;
			state.warnedAtTokens = 0;
			state.postResumedAtTurn = 0;
			state.stopResumedAtTurn = 0;
		}
		return null;
	}
	if (state.warnedInCycle) return null;
	state.warnedInCycle = true;
	state.warnedAtTokens = tokens;
	return buildWarningMessage(tokens, threshold, resolveGuardSpec(state));
}

function assistantText(message: unknown): string {
	if (typeof message !== "object" || message === null || !("content" in message)) return "";
	const content = (message as { content?: unknown }).content;
	if (typeof content === "string") return content;
	if (!Array.isArray(content)) return "";
	return content
		.filter((part): part is { type: "text"; text: string } =>
			typeof part === "object" && part !== null && "type" in part && part.type === "text" && "text" in part && typeof part.text === "string",
		)
		.map((part) => part.text)
		.join("\n");
}

function estimateReadTokens(cwd: string, input: Record<string, unknown>): number {
	const pathRaw = input.path;
	if (typeof pathRaw !== "string" || !pathRaw.trim()) return 0;
	const file = isAbsolute(pathRaw) ? pathRaw : resolve(cwd, pathRaw);
	let stat;
	try {
		stat = statSync(file);
	} catch {
		return 0;
	}
	if (!stat.isFile() || stat.size === 0) return 0;
	const offset = typeof input.offset === "number" && Number.isFinite(input.offset) ? Math.max(1, Math.trunc(input.offset)) : 1;
	const limit = typeof input.limit === "number" && Number.isFinite(input.limit) ? Math.min(800, Math.max(1, Math.trunc(input.limit))) : 800;
	if (stat.size <= 2_000_000) {
		try {
			const lines = readFileSync(file, "utf8").split(/\r?\n/);
			const selected = lines.slice(offset - 1, offset - 1 + limit);
			const chars = selected.reduce((total, line) => total + line.length + 6, 0);
			return Math.floor(Math.min(chars, MAX_READ_BYTES) / 3);
		} catch {
			// Fall through to size-based estimate.
		}
	}
	return Math.floor(Math.min(stat.size, MAX_READ_BYTES) / 3);
}

function estimateBashTokens(cwd: string, command: string): number {
	if (!/\bcat\b/.test(command) || !isReadOnlyShellCommand(command)) return 0;
	let totalChars = 0;
	for (const token of command.match(/[^\s|;&><"']+/g) ?? []) {
		if (token === "cat" || token === "-" || token.startsWith("-")) continue;
		const candidate = isAbsolute(token) ? token : resolve(cwd, token);
		try {
			const stat = statSync(candidate);
			if (stat.isFile()) totalChars += Math.min(stat.size, MAX_READ_BYTES);
		} catch {
			// Non-file operand.
		}
	}
	return Math.floor(totalChars / 3);
}

function isGuardedSearchCall(toolName: string, input: Record<string, unknown>, cwd: string): { incoming: number | null } {
	if (toolName === "read") return { incoming: estimateReadTokens(cwd, input) };
	if (toolName === "grep" || toolName === "find" || toolName === "ls") return { incoming: 0 };
	if (toolName === "bash") {
		const command = typeof input.command === "string" ? input.command : "";
		if (!command.trim() || !isReadOnlyShellCommand(command)) return { incoming: null };
		return { incoming: /\bcat\b/.test(command) ? estimateBashTokens(cwd, command) : 0 };
	}
	return { incoming: null };
}

function applyPlanToolCall(state: HookState, toolName: string, input: Record<string, unknown>, cwd: string): void {
	if (toolName === "read") {
		const pathRaw = typeof input.path === "string" ? input.path.replace(/\\/g, "/") : "";
		if (pathRaw.endsWith("/skills/boundary-plan/SKILL.md")) {
			state.activeMode = "boundary-plan";
			state.allowExecuteExit = false;
		} else if (pathRaw.endsWith("/skills/execute/SKILL.md")) {
			if (state.activeMode === "boundary-plan" && state.allowExecuteExit) {
				state.activeMode = "default";
				state.allowExecuteExit = false;
			}
		}
		return;
	}
	if (toolName === "write" || toolName === "edit") {
		const pathRaw = typeof input.path === "string" ? input.path : "";
		if (!pathRaw.trim()) return;
		const normalized = pathRaw.replace(/\\/g, "/");
		const fileName = basename(normalized);
		if (PLAN_ARTIFACT_RE.test(fileName)) {
			let content = "";
			if (toolName === "write" && typeof input.content === "string") content = input.content;
			if (toolName === "edit" && Array.isArray(input.edits)) {
				content = input.edits
					.map((item) => (typeof item === "object" && item !== null && "newText" in item && typeof item.newText === "string" ? item.newText : ""))
					.join("\n");
			}
			const fullPath = isAbsolute(pathRaw) ? pathRaw : resolve(cwd, pathRaw);
			if (existsSync(fullPath)) {
				try {
					const disk = readFileSync(fullPath, "utf8");
					if (content.length === 0 || disk.includes("## Open Investigations") || disk.includes("[OPEN:")) {
						content = content || disk;
					}
				} catch {
					// Ignore unreadable plan file; use argument content.
				}
			}
			state.activeMode = content.includes("## Open Investigations") || content.includes("[OPEN:") ? "boundary-plan" : "default";
			state.allowExecuteExit = false;
		} else if (state.activeMode === "boundary-plan" && !LEDGER_ARTIFACT_RE.test(fileName) && !normalized.includes("/scratch/")) {
			state.activeMode = "default";
			state.allowExecuteExit = false;
		}
		return;
	}
	if (toolName === "subagent" && state.activeMode === "boundary-plan") {
		const task = typeof input.task === "string" ? input.task : "";
		if (Array.from(task.matchAll(REFERENCE_PATH_RE), (match) => match[1]).some((path) => path.endsWith("/references/boundary-auditor.md"))) {
			state.activeMode = "default";
			state.allowExecuteExit = false;
		}
	}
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
		state.warnedInCycle = false;
		state.warnedAtTokens = 0;
		state.blockedAtTurn = 0;
		state.postResumedAtTurn = 0;
		state.stopResumedAtTurn = 0;
		state.pendingTurnTokens = 0;
		state.lastTokens = 0;
		state.lastPrematureSummary = false;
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
		if (state.warnedInCycle || state.blockedAtTurn > 0) {
			state.lastPrematureSummary = isPrematureSummaryText(assistantText(assistant));
		}
	});

	pi.on("turn_start", () => {
		state.currentTurn += 1;
		state.pendingTurnTokens = 0;
	});

	pi.on("before_agent_start", (event, ctx) => {
		if (event.messageType === "user") {
			if (isExplicitUserText(event.prompt)) {
				const applied = applyPhaseMarkers(state.activeMode, event.prompt);
				const hadMarker = applied.sawMarker;
				state.activeMode = applied.mode;
				if (state.activeMode === "boundary-plan") state.allowExecuteExit = !hadMarker;
				else state.allowExecuteExit = false;
				const subagentSpec = loadSubagentCheckpoint(event.prompt, ctx.cwd);
				if (subagentSpec !== null) state.subagentCheckpoint = subagentSpec;
			}
			const decisionPrompt = harvester.onUserPrompt(ctx.cwd, event.prompt);
			const tokens = getCurrentTokens(ctx, state);
			const messages: string[] = [];
			if (shouldInjectCritical(state, tokens)) {
				markCriticalInjected(state, tokens);
				messages.push(CRITICAL_INSTRUCTIONS);
			}
			const warning = maybeBudgetWarning(ctx, pi, state, tokens);
			if (warning !== null) messages.push(warning);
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
		applyPlanToolCall(state, event.toolName, input, ctx.cwd);

		const guarded = isGuardedSearchCall(event.toolName, input, ctx.cwd);
		if (guarded.incoming === null) return;
		const threshold = getTokenThreshold(ctx, pi);
		if (threshold <= 0) return;
		const currentTokens = Math.max(state.lastTokens, getCurrentTokens(ctx, state));
		const projected = currentTokens + state.pendingTurnTokens + Math.max(0, guarded.incoming);
		const currentTurn = Math.max(state.currentTurn, 1);
		const alreadyBlocked = state.blockedAtTurn === currentTurn;
		const alreadyReminded = state.warnedInCycle || (state.blockedAtTurn > 0 && state.blockedAtTurn < currentTurn);
		if (!alreadyBlocked && (alreadyReminded || projected < Math.floor(threshold * BLOCK_RATIO))) {
			state.pendingTurnTokens += Math.max(0, guarded.incoming);
			return;
		}
		const displayTokens = Math.max(currentTokens + state.pendingTurnTokens, Math.floor(threshold * BLOCK_RATIO));
		const spec = resolveGuardSpec(state);
		state.warnedInCycle = true;
		state.warnedAtTokens = state.warnedAtTokens || displayTokens;
		state.blockedAtTurn = currentTurn;
		return {
			block: true,
			reason: alreadyBlocked
				? buildDeferredMessage(displayTokens, threshold, spec)
				: buildWarningMessage(displayTokens, threshold, spec),
		};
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
		let shouldContinue = false;
		const eventOutcome = event.outcome;
		if (eventOutcome === "completed" && assistant !== undefined) {
			const text = assistantText(assistant);
			const premature = isPrematureSummaryText(text);
			if (state.warnedInCycle || state.blockedAtTurn > 0) state.lastPrematureSummary = premature;
			if (premature && (state.warnedInCycle || state.blockedAtTurn > 0) && state.postResumedAtTurn !== state.currentTurn) {
				state.postResumedAtTurn = state.currentTurn;
				const threshold = getTokenThreshold(ctx, pi);
				entries.push({
					type: "custom_message",
					customType: "gtd-premature-summary",
					content: buildPrematureMessage(tokens, threshold, resolveGuardSpec(state)),
					display: false,
				});
				shouldContinue = true;
			}
		}
		if (shouldInjectCritical(state, tokens)) {
			markCriticalInjected(state, tokens);
			entries.push({
				type: "custom_message",
				customType: "gtd-critical-instructions",
				content: CRITICAL_INSTRUCTIONS,
				display: false,
			});
		}
		const warning = maybeBudgetWarning(ctx, pi, state, tokens);
		if (warning !== null) {
			entries.push({
				type: "custom_message",
				customType: "gtd-context-budget",
				content: warning,
				display: false,
			});
		}
		if (entries.length !== event.entries.length || shouldContinue) {
			return { entries, continue: shouldContinue || event.continue };
		}
	});

	pi.on("agent_before_settle", (event, ctx) => {
		if (event.outcome !== "completed") return;
		if (!state.lastPrematureSummary) return;
		if (!(state.warnedInCycle || state.blockedAtTurn > 0)) return;
		if (state.stopResumedAtTurn === state.currentTurn) return;
		state.stopResumedAtTurn = state.currentTurn;
		const tokens = Math.max(state.lastTokens, getCurrentTokens(ctx, state));
		const threshold = getTokenThreshold(ctx, pi);
		return {
			entries: [
				...event.entries,
				{
					type: "custom_message" as const,
					customType: "gtd-premature-summary",
					content: buildPrematureMessage(tokens, threshold, resolveGuardSpec(state)),
					display: false,
				},
			],
			continue: true,
		};
	});
}
