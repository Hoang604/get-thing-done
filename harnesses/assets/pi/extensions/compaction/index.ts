// Replaces Pi's default compaction prompt with the GTD protocol, precomputes summaries asynchronously, and reloads active skill and guide files after compaction.

import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { readFile, realpath, stat } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { basename, isAbsolute, join, relative, resolve, sep } from "node:path";
import { contentText, uuidv7, type Api, type Model } from "@earendil-works/pi-ai";
import type { AgentMessage, ThinkingLevel } from "@earendil-works/pi-agent-core";
import type {
	CompactionResult,
	ExtensionAPI,
	ExtensionContext,
	SessionBeforeCompactEvent,
	SessionBeforeCompactResult,
} from "@earendil-works/pi-coding-agent";
import { calculateContextTokens, convertToLlm, getAgentDir, loadSkills, serializeConversation } from "@earendil-works/pi-coding-agent";
import type { AsyncCompactionAdapter } from "./vendor/pi-async-compaction/src/adapter.ts";
import { BUILTIN_ADAPTER_ID } from "./vendor/pi-async-compaction/src/constants.ts";
import { registerAsyncCompaction, type RegisteredAsyncCompaction } from "./vendor/pi-async-compaction/src/core.ts";
import { prepareAsyncCompaction } from "./vendor/pi-async-compaction/src/preparation.ts";
import { createLocalMetrics } from "./vendor/pi-async-compaction/src/local-metrics.ts";
import type { LocalCompactionPreparation } from "./vendor/pi-async-compaction/src/types.ts";
import { getThinkingLevel, modelKey, settingsKey } from "./vendor/pi-async-compaction/src/utils.ts";

const COMPACTION_SYSTEM_PROMPT = `You are a context summarization assistant. Your task is to read a conversation between a user and an AI assistant, then produce a GTD state-handoff summary following the exact format specified.

Do NOT continue the conversation. Do NOT respond to any questions in the conversation. ONLY output the structured summary.`;

const COMPACTION_RULE = `Write a state handoff so a fresh turn seeing the current system/user rules, this summary, the loaded skill and guide files, and disk files can finish the remaining work without asking back or repeating work. Record only state that disk files do not already hold, pointing to governing files rather than restating their contents. When a user message triggered /compact, apply inside the summary only directives that govern which context survives compaction, and for any question or task deliverable in that message preserve only the volatile facts the revived turn needs to execute it—never answer questions or execute task deliverables inside the summary. Before emitting each section, identify every concrete item in the conversation that falls under that section's rule and rule on each item individually while holding the other items fixed, then write the section strictly from those rulings.

Write both blocks with <file>absolute path</file> entries; when a block has no entries, write it as <active-skills></active-skills> or <active-guides></active-guides>.

Write an <active-skills> block listing every skill or reference file whose contents govern how the remaining work is executed or decided (at most 32 files, each an existing SKILL.md or references/*.md file under a skill directory).

Write an <active-guides> block listing every document on disk that defines what the remaining work is or determines its next step (at most 8 files, inside the workspace or /tmp/pi, never an AGENTS.md file).

### 1. Context for governing user requests
Write in full the requirement text of every user request that still governs the remaining work, and under each state what the user was replying to, record the answers the user gave to questions asked about it, and expand every reference or attachment from the conversation into its full concrete content.

### 2. Settled work
Record every state already reached that the remaining work starts from and that the next turn would otherwise redo or decide again, together with the reason for each taken decision that still constrains the remaining work.

### 3. Open state
Record every piece of work not yet closed and state the next step the remaining work starts with. Record every fact the conversation established about the remaining work for which the next turn would otherwise re-derive the fact, contradict it, or rely on it unverified. When the remaining work relies on code already inspected in the conversation, write an <important-context> block here. Every non-empty line inside <important-context> must be exactly one entry matching <absolute-path>:<start>-<end> and nothing else: no backticks, markdown, bullets, list markers, prefixes, labels, relative paths or bare file names, symbol lists, descriptions, conclusions, or prose; never put two entries on one line and never soft-wrap an entry. Each entry's path must be an absolute path starting with / inside the workspace or /tmp/pi, and its 1-based line numbers must satisfy end >= start and stay within the file's current line count. If code cannot be cited with such a valid entry, describe it only in this section's prose outside the block. Omit <important-context> entirely when no slice is needed. Keep the block within 24 slices.

When a governing skill defines compaction state rules, follow them within these sections.

Output shape example:
<active-guides>
<file>/tmp/pi/shelf-plan.md</file>
</active-guides>

### 1. Context for governing user requests
User request: Rearrange the bookshelf by subject.

### 2. Settled work
Shelf plan written at /tmp/pi/shelf-plan.md (progress cursor: step 1 of 3 complete).

### 3. Open state
Step 2 (group books by subject) not started, next step: read the shelf-plan subject list; plan direction alphabetical order ruled out because the user asked for subject order.
<important-context>
/workspace/shelf-plan.md:10-24
</important-context>`;

const UPDATE_RULE = `Update the existing structured summary so that every entry in it holds for the remaining work at the end of the conversation and sits in the section whose rule it meets.`;

const MAX_ACTIVE_SKILL_FILES = 32;
const MAX_ACTIVE_GUIDE_FILES = 8;
const MAX_GUIDE_FILE_BYTES = 256 * 1024;
const MAX_IMPORTANT_CONTEXT_SLICES = 24;
const MAX_IMPORTANT_CONTEXT_BYTES = 256 * 1024;
const GTD_PROMPT_VERSION = "gtd-compaction-v7";
const COMPACT_THRESHOLD_TOKENS = 450_000;
const MAX_REFERENCE_BYTES = 256 * 1024;
const PLAN_ARTIFACT_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*-implementation-plan(?:-round-\d+)?\.md$/;
const LEDGER_ARTIFACT_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*-implementation-ledger\.md$/;
const PHASE_MARKER_RE = /\b(boundary-plan|execute)\b/gi;
const REFERENCE_PATH_RE = /(?:file:\/\/)?((?:~|\/)[^\s`'"<>()[\]]+\/references\/[A-Za-z0-9._-]+\.md)/g;
const CHECKPOINT_RE = /^\s*-\s+\*\*Pre-Compaction Checkpoint \(([^()\r\n]+)\):\*\*\s+(.+?)\s*$/m;
const PREMATURE_TAG_RE = /^[ \t]*<\/?summary>[ \t]*$|(?:^|\n)[ \t]*<summary>[ \t]*\r?\n[ \t]*(?:#{1,6}|\d+[\.)]|[-*]|\*\*)/im;
const PREMATURE_HEADING_RE =
	/^[ \t]*(?:#{1,6}[ \t]*(?:\d+[\.)][ \t]*)?|(?:\d+[\.)]|[-*])[ \t]+\*{0,2}|\*\*)(?:Context for governing[ \t]+`?#?[ \t]*User Requests`?|Settled work|Open state)\b|<important-context>/im;

interface ActiveFile {
	path: string;
	content: string;
}

interface LoadOutcome {
	readonly files: ActiveFile[];
	readonly issues: string[];
}

interface DiscoveredSkillRoot {
	skillFile: string;
	referencesDir: string;
}

interface GtdSummaryResult {
	readonly summary: string;
	readonly usage: CompactionResult["usage"];
}

interface GtdPreparationSource {
	readonly messagesToSummarize: readonly AgentMessage[];
	readonly turnPrefixMessages: readonly AgentMessage[];
	readonly tokensBefore: number;
	readonly previousSummary?: string;
}

interface GtdPreparedCompaction {
	readonly preparation: LocalCompactionPreparation;
	readonly model: Model<Api>;
	readonly thinkingLevel: ThinkingLevel;
	readonly snapshotLeafId: string;
}

type GuardMode = "default" | "boundary-plan";

interface GuardSpec {
	mode: string;
	heading: string;
	body: string;
}

interface CompactionGuardState {
	currentTurn: number;
	lastTokens: number;
	warned: boolean;
	// Null until a threshold warning arms the guaranteed post-warning turn.
	guaranteedTurn: number | null;
	compactionStarted: boolean;
	lastPrematureSummary: boolean;
	postResumedAtTurn: number;
	stopResumedAtTurn: number;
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

function initialCompactionGuardState(): CompactionGuardState {
	return {
		currentTurn: 0,
		lastTokens: 0,
		warned: false,
		guaranteedTurn: null,
		compactionStarted: false,
		lastPrematureSummary: false,
		postResumedAtTurn: 0,
		stopResumedAtTurn: 0,
		activeMode: "default",
		allowExecuteExit: false,
		subagentCheckpoint: null,
	};
}

function resetCompactionWarningCycle(state: CompactionGuardState): void {
	state.warned = false;
	state.guaranteedTurn = null;
	state.compactionStarted = false;
	state.lastPrematureSummary = false;
	state.postResumedAtTurn = 0;
	state.stopResumedAtTurn = 0;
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
		let statValue;
		try {
			statValue = statSync(real);
		} catch {
			continue;
		}
		if (!statValue.isFile() || statValue.size > MAX_REFERENCE_BYTES) continue;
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

function resolveGuardSpec(state: CompactionGuardState): GuardSpec {
	if (state.subagentCheckpoint !== null) return state.subagentCheckpoint;
	return state.activeMode === "boundary-plan" ? BOUNDARY_PLAN_GUARD_SPEC : DEFAULT_GUARD_SPEC;
}

function buildWarningMessage(tokens: number, threshold: number, spec: GuardSpec): string {
	return `<critical_instructions>
Context usage reached the async compaction threshold (${tokens} / ${threshold} tokens). You have one turn before async compaction starts. Execute in order:
1. **Context-Usage Notice**: **When** 100% of the user's request is already completed on disk, omit any context notice and deliver your normal final response; otherwise, in this response only, state a one-sentence notice in the user's language reporting that context reached the compaction threshold (${tokens} / ${threshold} tokens) and naming any files being saved in this step—never mentioning context usage or save status again and never estimating or inventing a token count on any step that did not just receive a new compaction threshold message.
${spec.body}3. **Continue Normal Task Execution**: **When** all changes passing Step 2 are on disk (immediately in this response if none passed, or on the very next step as soon as Step 2's \`write\`/\`edit\` calls return), advance or finish the request by the exact same task-completion and user-interaction conditions as an unwarned turn—silently dispatching the next required tool calls whenever unblocked task work remains, ending the turn only when the task reaches a genuine completion or user-input boundary, and writing \`<summary>\` (or \`Compaction Summary Protocol\` headings) only when the harness explicitly prompts for a compaction summary while the conversation is still in context. *Completion criterion*: execution continues without stopping after a save or emitting a premature \`<summary>\` until either the user's request reaches a real completion/input boundary or subsequent turns trigger async compaction.
</critical_instructions>`;
}

function buildPrematureMessage(tokens: number, threshold: number, spec: GuardSpec): string {
	return `<critical_instructions>
PREMATURE COMPACTION SUMMARY DETECTED (${tokens} / ${threshold} tokens — async compaction has NOT occurred and the harness has NOT prompted for \`<summary>\`).
**When** resuming from this premature summary, apply **${spec.heading}** and **Continue Normal Task Execution** from the compaction threshold instruction earlier in this cycle immediately in this turn—never apologizing, explaining why \`<summary>\` was emitted, or outputting another summary or status recap.
</critical_instructions>`;
}

function isPrematureSummaryText(text: string): boolean {
	return PREMATURE_TAG_RE.test(text) || PREMATURE_HEADING_RE.test(text);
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

function getCurrentTokens(ctx: ExtensionContext, state: CompactionGuardState): number {
	const usage = ctx.getContextUsage();
	if (usage?.tokens !== null && usage?.tokens !== undefined) return usage.tokens;
	return state.lastTokens;
}

function maybeThresholdWarning(ctx: ExtensionContext, state: CompactionGuardState): string | null {
	const tokens = getCurrentTokens(ctx, state);
	if (tokens < COMPACT_THRESHOLD_TOKENS || state.warned) return null;
	state.warned = true;
	state.guaranteedTurn = state.currentTurn + 1;
	state.compactionStarted = false;
	return buildWarningMessage(tokens, COMPACT_THRESHOLD_TOKENS, resolveGuardSpec(state));
}

function shouldStartCompactionAfterTurn(state: CompactionGuardState): boolean {
	return (
		state.warned &&
		!state.compactionStarted &&
		state.guaranteedTurn !== null &&
		state.currentTurn >= state.guaranteedTurn
	);
}

function applyPlanToolCall(state: CompactionGuardState, toolName: string, input: Record<string, unknown>, cwd: string): void {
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

function decodeXmlText(value: string): string {
	return value
		.replaceAll("&lt;", "<")
		.replaceAll("&gt;", ">")
		.replaceAll("&quot;", '"')
		.replaceAll("&apos;", "'")
		.replaceAll("&amp;", "&");
}

function parseActiveFilePaths(summary: string, tag: string, maxFiles: number, label: string): string[] | null {
	const blockPattern = new RegExp(`<${tag}>([\\s\\S]*?)<\\/${tag}>`);
	const block = summary.match(blockPattern);
	if (!block) return null;
	const inner = block[1];
	const filePattern = /<file>\s*([\s\S]*?)\s*<\/file>/g;
	const paths: string[] = [];
	for (const match of inner.matchAll(filePattern)) {
		const value = match[1].trim();
		if (value.length === 0) {
			throw new Error(`Compaction summary <${tag}> contains an empty <file> entry`);
		}
		paths.push(decodeXmlText(value));
	}
	if (inner.replace(filePattern, "").trim().length > 0) {
		throw new Error(`Compaction summary <${tag}> block contains content outside <file> entries`);
	}
	if (paths.length > maxFiles) {
		throw new Error(`Compaction summary lists ${paths.length} ${label}, exceeding the limit of ${maxFiles}`);
	}
	return paths;
}

function parseActiveSkillPaths(summary: string): string[] | null {
	return parseActiveFilePaths(summary, "active-skills", MAX_ACTIVE_SKILL_FILES, "active skill files");
}

function parseActiveGuidePaths(summary: string): string[] | null {
	return parseActiveFilePaths(summary, "active-guides", MAX_ACTIVE_GUIDE_FILES, "active guide files");
}

interface ImportantContextSlice {
	readonly path: string;
	readonly start: number;
	readonly end: number;
}

const IMPORTANT_CONTEXT_ENTRY_RE = /^(\/.+):(\d+)-(\d+)$/;

function parseImportantContextSlices(summary: string): ImportantContextSlice[] | null {
	const block = summary.match(/<important-context>([\s\S]*?)<\/important-context>/);
	if (!block) return null;
	const slices: ImportantContextSlice[] = [];
	const seen = new Set<string>();
	for (const rawLine of block[1].split("\n")) {
		const line = rawLine.trim();
		if (line.length === 0) continue;
		const match = IMPORTANT_CONTEXT_ENTRY_RE.exec(line);
		if (!match) {
			throw new Error(
				`Important context entry must be an absolute path with line range <path>:<start>-<end>: ${line}`,
			);
		}
		const start = Number(match[2]);
		const end = Number(match[3]);
		if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start) {
			throw new Error(`Important context range is invalid: ${line}`);
		}
		const key = `${match[1]}:${start}-${end}`;
		if (seen.has(key)) continue;
		seen.add(key);
		slices.push({ path: match[1], start, end });
	}
	if (slices.length > MAX_IMPORTANT_CONTEXT_SLICES) {
		throw new Error(
			`Important context lists ${slices.length} slices, exceeding the limit of ${MAX_IMPORTANT_CONTEXT_SLICES}`,
		);
	}
	return slices;
}

function isWithin(root: string, target: string): boolean {
	const rel = relative(root, target);
	return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

function formatCaughtError(error: unknown): string {
	return error instanceof Error ? error.message : String(error);
}

async function loadActiveSkillFiles(paths: string[], cwd: string): Promise<LoadOutcome> {
	const issues: string[] = [];
	let discovered;
	try {
		discovered = loadSkills({ cwd, agentDir: getAgentDir(), skillPaths: [], includeDefaults: true }).skills;
	} catch (error) {
		issues.push(`Unable to discover skill files: ${formatCaughtError(error)}`);
		return { files: [], issues };
	}
	const roots: DiscoveredSkillRoot[] = [];
	for (const skill of discovered) {
		try {
			const baseDir = await realpath(skill.baseDir);
			roots.push({
				skillFile: await realpath(skill.filePath),
				referencesDir: join(baseDir, "references"),
			});
		} catch (error) {
			issues.push(`Unable to resolve discovered skill ${skill.filePath}: ${formatCaughtError(error)}`);
		}
	}

	const seen = new Set<string>();
	const files: ActiveFile[] = [];
	for (const requestedPath of paths) {
		if (!isAbsolute(requestedPath)) {
			issues.push(`Active skill path must be absolute: ${requestedPath}`);
			continue;
		}
		let resolvedPath: string;
		try {
			resolvedPath = await realpath(requestedPath);
		} catch {
			issues.push(`Active skill file does not exist: ${requestedPath}`);
			continue;
		}
		let fileStat;
		try {
			fileStat = await stat(resolvedPath);
		} catch (error) {
			issues.push(`Unable to inspect active skill file ${requestedPath}: ${formatCaughtError(error)}`);
			continue;
		}
		if (!fileStat.isFile()) {
			issues.push(`Active skill path is not a regular file: ${requestedPath}`);
			continue;
		}
		const allowed = roots.some(
			(root) => resolvedPath === root.skillFile || isWithin(root.referencesDir, resolvedPath),
		);
		if (!allowed) {
			issues.push(`Active skill path is not a discovered SKILL.md or reference file: ${requestedPath}`);
			continue;
		}
		if (seen.has(resolvedPath)) continue;
		let content: string;
		try {
			content = await readFile(resolvedPath, "utf8");
		} catch (error) {
			issues.push(`Unable to read active skill file ${requestedPath}: ${formatCaughtError(error)}`);
			continue;
		}
		seen.add(resolvedPath);
		files.push({ path: resolvedPath, content });
	}
	return { files, issues };
}

async function loadActiveGuideFiles(paths: string[], cwd: string): Promise<LoadOutcome> {
	const issues: string[] = [];
	const roots: string[] = [];
	try {
		roots.push(await realpath(cwd));
	} catch (error) {
		issues.push(`Unable to resolve workspace directory ${cwd}: ${formatCaughtError(error)}`);
	}
	const artifactDir = join(tmpdir(), "pi");
	try {
		roots.push(await realpath(artifactDir));
	} catch {
		// The artifact directory need not exist until a plan or report is written.
	}

	const seen = new Set<string>();
	const files: ActiveFile[] = [];
	for (const requestedPath of paths) {
		if (!isAbsolute(requestedPath)) {
			issues.push(`Active guide path must be absolute: ${requestedPath}`);
			continue;
		}
		if (basename(requestedPath) === "AGENTS.md") continue;
		let resolvedPath: string;
		try {
			resolvedPath = await realpath(requestedPath);
		} catch {
			issues.push(`Active guide file does not exist: ${requestedPath}`);
			continue;
		}
		if (basename(resolvedPath) === "AGENTS.md") continue;
		let fileStat;
		try {
			fileStat = await stat(resolvedPath);
		} catch (error) {
			issues.push(`Unable to inspect active guide file ${requestedPath}: ${formatCaughtError(error)}`);
			continue;
		}
		if (!fileStat.isFile()) {
			issues.push(`Active guide path is not a regular file: ${requestedPath}`);
			continue;
		}
		if (fileStat.size > MAX_GUIDE_FILE_BYTES) {
			issues.push(`Active guide file exceeds the size limit of ${MAX_GUIDE_FILE_BYTES} bytes: ${requestedPath}`);
			continue;
		}
		if (!roots.some((root) => isWithin(root, resolvedPath))) {
			issues.push(`Active guide path must be inside the workspace or artifact directory: ${requestedPath}`);
			continue;
		}
		if (seen.has(resolvedPath)) continue;
		let content: string;
		try {
			content = await readFile(resolvedPath, "utf8");
		} catch (error) {
			issues.push(`Unable to read active guide file ${requestedPath}: ${formatCaughtError(error)}`);
			continue;
		}
		seen.add(resolvedPath);
		files.push({ path: resolvedPath, content });
	}
	return { files, issues };
}

function formatActiveFiles(label: string, files: ActiveFile[]): string {
	const sections = files.map((file) => `### ${file.path}\n\n${file.content}`);
	return `${label}:\n\n${sections.join("\n\n")}`;
}

function formatActiveSkillFiles(files: ActiveFile[]): string {
	return formatActiveFiles("Active skill files", files);
}

function formatActiveGuideFiles(files: ActiveFile[]): string {
	return formatActiveFiles("Active guide files", files);
}

async function loadImportantContextSlices(
	slices: readonly ImportantContextSlice[],
	cwd: string,
): Promise<LoadOutcome> {
	const issues: string[] = [];
	const roots: string[] = [];
	try {
		roots.push(await realpath(cwd));
	} catch (error) {
		issues.push(`Unable to resolve workspace directory ${cwd}: ${formatCaughtError(error)}`);
	}
	const artifactDir = join(tmpdir(), "pi");
	try {
		roots.push(await realpath(artifactDir));
	} catch {
		// The artifact directory need not exist until a plan or report is written.
	}

	const encoder = new TextEncoder();
	const files: ActiveFile[] = [];
	let totalBytes = 0;
	for (const slice of slices) {
		let resolvedPath: string;
		try {
			resolvedPath = await realpath(slice.path);
		} catch {
			issues.push(`Important context file does not exist: ${slice.path}`);
			continue;
		}
		let fileStat;
		try {
			fileStat = await stat(resolvedPath);
		} catch (error) {
			issues.push(`Unable to inspect important context file ${slice.path}: ${formatCaughtError(error)}`);
			continue;
		}
		if (!fileStat.isFile()) {
			issues.push(`Important context path is not a regular file: ${slice.path}`);
			continue;
		}
		if (!roots.some((root) => isWithin(root, resolvedPath))) {
			issues.push(`Important context path must be inside the workspace or artifact directory: ${slice.path}`);
			continue;
		}
		let content: string;
		try {
			content = await readFile(resolvedPath, "utf8");
		} catch (error) {
			issues.push(`Unable to read important context file ${slice.path}: ${formatCaughtError(error)}`);
			continue;
		}
		const lines = content.split("\n");
		if (content.endsWith("\n")) lines.pop();
		if (slice.end > lines.length) {
			issues.push(
				`Important context range ${slice.start}-${slice.end} exceeds the current line count ${lines.length} of ${slice.path}`,
			);
			continue;
		}
		const sliceContent = lines.slice(slice.start - 1, slice.end).join("\n");
		const sliceBytes = encoder.encode(sliceContent).length;
		if (totalBytes + sliceBytes > MAX_IMPORTANT_CONTEXT_BYTES) {
			issues.push(
				`Important context slice ${slice.path}:${slice.start}-${slice.end} exceeds the total size limit of ${MAX_IMPORTANT_CONTEXT_BYTES} bytes`,
			);
			continue;
		}
		totalBytes += sliceBytes;
		files.push({ path: `${resolvedPath}:${slice.start}-${slice.end}`, content: sliceContent });
	}
	return { files, issues };
}

function buildSummaryPrompt(
	conversationText: string,
	previousSummary: string | undefined,
	customInstructions: string | undefined,
): string {
	let prompt = `<conversation>\n${conversationText}\n</conversation>\n\n`;
	if (previousSummary !== undefined) {
		prompt += `<previous-summary>\n${previousSummary}\n</previous-summary>\n\n`;
	}
	prompt += COMPACTION_RULE;
	if (previousSummary !== undefined) {
		prompt += `\n\n${UPDATE_RULE}`;
	}
	if (customInstructions !== undefined && customInstructions.length > 0) {
		prompt += `\n\nAdditional focus: ${customInstructions}`;
	}
	return prompt;
}

async function generateGtdSummary(
	preparation: GtdPreparationSource,
	model: Model<Api>,
	ctx: ExtensionContext,
	customInstructions: string | undefined,
	signal: AbortSignal,
): Promise<GtdSummaryResult> {
	const discardedMessages = [...preparation.messagesToSummarize, ...preparation.turnPrefixMessages];
	const conversationText = serializeConversation(convertToLlm(discardedMessages));
	const prompt = buildSummaryPrompt(conversationText, preparation.previousSummary, customInstructions);

	const response = await ctx.modelRegistry.complete(
		model,
		{
			systemPrompt: COMPACTION_SYSTEM_PROMPT,
			messages: [
				{
					role: "user",
					content: [{ type: "text", text: prompt }],
					timestamp: Date.now(),
				},
			],
		},
		{
			signal,
			cacheRetention: "none",
			sessionId: uuidv7(),
		},
	);

	if (signal.aborted) {
		throw new Error("Compaction cancelled");
	}
	if (response.stopReason === "error") {
		throw new Error(`GTD compaction summarization failed: ${response.errorMessage ?? "Unknown error"}`);
	}
	if (response.stopReason === "length") {
		throw new Error("GTD compaction summarization failed: generation hit the token cap and the summary is incomplete");
	}
	if (response.content.some((block) => block.type === "toolCall")) {
		throw new Error("GTD compaction summarization attempted to call a tool");
	}

	const summary = contentText(response.content).trim();
	if (summary.length === 0) {
		throw new Error("GTD compaction summarization returned an empty summary");
	}
	const activeSkillPaths = parseActiveSkillPaths(summary);
	if (activeSkillPaths === null) {
		throw new Error("GTD compaction summary is missing an <active-skills> block");
	}
	const activeGuidePaths = parseActiveGuidePaths(summary);
	if (activeGuidePaths === null) {
		throw new Error("GTD compaction summary is missing an <active-guides> block");
	}
	parseImportantContextSlices(summary);
	return { summary, usage: response.usage };
}

async function runGtdCompaction(
	event: SessionBeforeCompactEvent,
	ctx: ExtensionContext,
): Promise<SessionBeforeCompactResult> {
	const model = ctx.model;
	if (!model) {
		throw new Error("Cannot run GTD compaction: no active model is selected");
	}
	const result = await generateGtdSummary(event.preparation, model, ctx, event.customInstructions, event.signal);
	return {
		compaction: {
			summary: result.summary,
			firstKeptEntryId: event.preparation.firstKeptEntryId,
			tokensBefore: event.preparation.tokensBefore,
			usage: result.usage,
		},
	};
}

function createGtdCompactionAdapter(): AsyncCompactionAdapter<GtdPreparedCompaction, GtdSummaryResult> {
	return {
		id: BUILTIN_ADAPTER_ID,
		label: "GTD compaction",
		prepare: ({ ctx, settings }) => {
			const branch = ctx.sessionManager.getBranch();
			const preparation = prepareAsyncCompaction(branch, settings);
			if (!preparation || !ctx.model) return undefined;

			const snapshotLeafId = branch[branch.length - 1]?.id;
			if (!snapshotLeafId) return undefined;

			return {
				preparation,
				model: ctx.model,
				thinkingLevel: getThinkingLevel(branch),
				snapshotLeafId,
			};
		},
		createSnapshot: ({ ctx, jobId, prepared, settings }) => ({
			jobId,
			sessionId: ctx.sessionManager.getSessionId(),
			snapshotLeafId: prepared.snapshotLeafId,
			firstKeptEntryId: prepared.preparation.firstKeptEntryId,
			modelKey: modelKey(prepared.model),
			thinkingLevel: prepared.thinkingLevel,
			settingsKey: settingsKey(settings),
			promptVersion: GTD_PROMPT_VERSION,
		}),
		run: ({ ctx, prepared, signal }) =>
			generateGtdSummary(prepared.preparation, prepared.model, ctx, undefined, signal),
		toCompaction: ({ prepared, snapshot, result }): CompactionResult => ({
			summary: result.summary,
			firstKeptEntryId: snapshot.firstKeptEntryId,
			tokensBefore: prepared.preparation.tokensBefore,
			usage: result.usage,
		}),
	};
}

export default function compactionExtension(pi: ExtensionAPI): void {
	const metrics = createLocalMetrics("pi");
	const guardState = initialCompactionGuardState();
	let compaction: RegisteredAsyncCompaction | undefined;

	pi.on("message_end", (event, _ctx) => {
		if (event.message.role !== "assistant") return;
		const assistant = event.message;
		if (assistant.stopReason !== "aborted" && assistant.stopReason !== "error" && assistant.usage) {
			const tokens = calculateContextTokens(assistant.usage);
			if (tokens > 0) guardState.lastTokens = tokens;
		}
		if (guardState.warned) {
			guardState.lastPrematureSummary = isPrematureSummaryText(assistantText(assistant));
		}
	});

	pi.on("turn_start", () => {
		guardState.currentTurn += 1;
	});

	pi.on("before_agent_start", (event, ctx) => {
		if (event.messageType !== "user") return;
		if (isExplicitUserText(event.prompt)) {
			const applied = applyPhaseMarkers(guardState.activeMode, event.prompt);
			const hadMarker = applied.sawMarker;
			guardState.activeMode = applied.mode;
			guardState.allowExecuteExit = guardState.activeMode === "boundary-plan" ? !hadMarker : false;
			const subagentSpec = loadSubagentCheckpoint(event.prompt, ctx.cwd);
			if (subagentSpec !== null) guardState.subagentCheckpoint = subagentSpec;
		}
		const warning = maybeThresholdWarning(ctx, guardState);
		if (warning === null) return;
		return {
			message: {
				customType: "gtd-context-budget",
				content: warning,
				display: false,
			},
		};
	});

	pi.on("tool_call", (event, ctx) => {
		const input =
			typeof event.input === "object" && event.input !== null ? (event.input as Record<string, unknown>) : {};
		applyPlanToolCall(guardState, event.toolName, input, ctx.cwd);
	});

	pi.on("turn_end", (event, ctx) => {
		const assistant = event.message.role === "assistant" ? event.message : undefined;
		let tokens = guardState.lastTokens;
		if (assistant?.usage && assistant.stopReason !== "aborted" && assistant.stopReason !== "error") {
			const computed = calculateContextTokens(assistant.usage);
			if (computed > 0) {
				tokens = computed;
				guardState.lastTokens = computed;
			}
		}
		tokens = Math.max(tokens, getCurrentTokens(ctx, guardState));
		const entries = [...event.entries];
		let shouldContinue = false;
		if (event.outcome === "completed" && assistant !== undefined) {
			const text = assistantText(assistant);
			const premature = isPrematureSummaryText(text);
			if (guardState.warned) guardState.lastPrematureSummary = premature;
			if (premature && guardState.warned && guardState.postResumedAtTurn !== guardState.currentTurn) {
				guardState.postResumedAtTurn = guardState.currentTurn;
				entries.push({
					type: "custom_message",
					customType: "gtd-premature-summary",
					content: buildPrematureMessage(tokens, COMPACT_THRESHOLD_TOKENS, resolveGuardSpec(guardState)),
					display: false,
				});
				shouldContinue = true;
			}
		}
		if (shouldStartCompactionAfterTurn(guardState)) {
			guardState.compactionStarted = true;
			compaction?.startAsyncJob(ctx, false);
		}
		const warning = maybeThresholdWarning(ctx, guardState);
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
		return undefined;
	});

	pi.on("agent_before_settle", (event, ctx) => {
		if (event.outcome !== "completed") return;
		if (!guardState.lastPrematureSummary) return;
		if (!guardState.warned) return;
		if (guardState.stopResumedAtTurn === guardState.currentTurn) return;
		guardState.stopResumedAtTurn = guardState.currentTurn;
		const tokens = Math.max(guardState.lastTokens, getCurrentTokens(ctx, guardState));
		return {
			entries: [
				...event.entries,
				{
					type: "custom_message" as const,
					customType: "gtd-premature-summary",
					content: buildPrematureMessage(tokens, COMPACT_THRESHOLD_TOKENS, resolveGuardSpec(guardState)),
					display: false,
				},
			],
			continue: true,
		};
	});

	pi.on("session_compact", () => {
		resetCompactionWarningCycle(guardState);
	});

	compaction = registerAsyncCompaction(
		pi,
		createGtdCompactionAdapter(),
		{
			commandName: "async-compact-now",
			commandDescription: "Start async compaction now",
			onLifecycleEvent: metrics?.onLifecycleEvent,
			fallbackCompaction: runGtdCompaction,
		},
		{
			onCommitted: (ctx, source, entryId) => {
				resetCompactionWarningCycle(guardState);
				metrics?.onCommitted?.(ctx, source, entryId);
			},
		},
	);

	const reportedLoadIssues = new Set<string>();
	const reportLoadIssues = (ctx: ExtensionContext, issues: readonly string[]): void => {
		const current = new Set(issues);
		for (const issue of reportedLoadIssues) {
			if (!current.has(issue)) reportedLoadIssues.delete(issue);
		}
		const fresh = issues.filter((issue) => !reportedLoadIssues.has(issue));
		if (fresh.length === 0) return;
		for (const issue of fresh) reportedLoadIssues.add(issue);
		const text = `Compaction context load failures:\n${fresh.map((issue) => `- ${issue}`).join("\n")}`;
		if (ctx.hasUI) ctx.ui.notify(text, "error");
		else console.error(text);
	};

	pi.on("context", async (event, ctx) => {
		const summaryIndex = event.messages.findIndex((message) => message.role === "compactionSummary");
		if (summaryIndex === -1) return;
		const summaryMessage = event.messages[summaryIndex];
		if (summaryMessage.role !== "compactionSummary") return;

		const skillPaths = parseActiveSkillPaths(summaryMessage.summary) ?? [];
		const guidePaths = parseActiveGuidePaths(summaryMessage.summary) ?? [];
		const importantContextSlices = parseImportantContextSlices(summaryMessage.summary) ?? [];
		const [skillOutcome, guideOutcome, sliceOutcome] = await Promise.all([
			skillPaths.length > 0
				? loadActiveSkillFiles(skillPaths, ctx.cwd)
				: Promise.resolve<LoadOutcome>({ files: [], issues: [] }),
			guidePaths.length > 0
				? loadActiveGuideFiles(guidePaths, ctx.cwd)
				: Promise.resolve<LoadOutcome>({ files: [], issues: [] }),
			importantContextSlices.length > 0
				? loadImportantContextSlices(importantContextSlices, ctx.cwd)
				: Promise.resolve<LoadOutcome>({ files: [], issues: [] }),
		]);
		reportLoadIssues(ctx, [...skillOutcome.issues, ...guideOutcome.issues, ...sliceOutcome.issues]);

		const injectedMessages: AgentMessage[] = [];
		if (
			skillOutcome.files.length > 0 &&
			!event.messages.some(
				(message) => message.role === "custom" && message.customType === "gtd-active-skills",
			)
		) {
			injectedMessages.push({
				role: "custom",
				customType: "gtd-active-skills",
				content: formatActiveSkillFiles(skillOutcome.files),
				display: false,
				timestamp: Date.now(),
			});
		}
		if (
			guideOutcome.files.length > 0 &&
			!event.messages.some(
				(message) => message.role === "custom" && message.customType === "gtd-active-guides",
			)
		) {
			injectedMessages.push({
				role: "custom",
				customType: "gtd-active-guides",
				content: formatActiveGuideFiles(guideOutcome.files),
				display: false,
				timestamp: Date.now(),
			});
		}
		if (
			sliceOutcome.files.length > 0 &&
			!event.messages.some(
				(message) => message.role === "custom" && message.customType === "gtd-important-context",
			)
		) {
			injectedMessages.push({
				role: "custom",
				customType: "gtd-important-context",
				content: formatActiveFiles("Important context slices", sliceOutcome.files),
				display: false,
				timestamp: Date.now(),
			});
		}
		if (injectedMessages.length === 0) return;
		return {
			messages: [
				...event.messages.slice(0, summaryIndex + 1),
				...injectedMessages,
				...event.messages.slice(summaryIndex + 1),
			],
		};
	});
}
