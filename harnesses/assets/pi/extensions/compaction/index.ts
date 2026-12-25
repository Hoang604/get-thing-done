// Replaces Pi's default compaction prompt with the GTD protocol, precomputes summaries asynchronously, and reloads active skill and guide files after compaction.

import { readFile, realpath, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { isAbsolute, join, relative, sep } from "node:path";
import { contentText, uuidv7, type Api, type Model } from "@earendil-works/pi-ai";
import type { AgentMessage, ThinkingLevel } from "@earendil-works/pi-agent-core";
import type {
	CompactionResult,
	ExtensionAPI,
	ExtensionContext,
	SessionBeforeCompactEvent,
	SessionBeforeCompactResult,
} from "@earendil-works/pi-coding-agent";
import { convertToLlm, getAgentDir, loadSkills, serializeConversation } from "@earendil-works/pi-coding-agent";
import type { AsyncCompactionAdapter } from "./vendor/pi-async-compaction/src/adapter.ts";
import { BUILTIN_ADAPTER_ID } from "./vendor/pi-async-compaction/src/constants.ts";
import { registerAsyncCompaction } from "./vendor/pi-async-compaction/src/core.ts";
import { prepareAsyncCompaction } from "./vendor/pi-async-compaction/src/preparation.ts";
import { createLocalMetrics } from "./vendor/pi-async-compaction/src/local-metrics.ts";
import type { LocalCompactionPreparation } from "./vendor/pi-async-compaction/src/types.ts";
import { getThinkingLevel, modelKey, settingsKey } from "./vendor/pi-async-compaction/src/utils.ts";

const COMPACTION_SYSTEM_PROMPT = `You are a context summarization assistant. Your task is to read a conversation between a user and an AI assistant, then produce a GTD state-handoff summary following the exact format specified.

Do NOT continue the conversation. Do NOT respond to any questions in the conversation. ONLY output the structured summary.`;

const COMPACTION_RULE = `Write a state handoff passing the cold read—using strictly the active-skills and active-guides blocks and the two sections below—so a fresh turn seeing the current system/user rules, this summary, the active-skill and active-guide files listed in those blocks, and disk files can continue without asking back or repeating work. Record only volatile state not already on disk, pointing to governing skills and guiding documents on disk rather than restating their contents. When a user message triggered /compact, apply inside the summary only directives that govern which context survives compaction, and for any question or task deliverable in that message preserve only the volatile facts the revived turn needs to execute it—never answer questions or execute task deliverables inside the summary:

Write an <active-skills> block containing <file>absolute path</file> entries: for every skill whose instructions currently govern remaining work, include the absolute path of its SKILL.md, and include the absolute path of every reference file whose contents currently directly govern how the remaining work is executed or decided. When none applies, write <active-skills></active-skills>.

Write an <active-guides> block containing <file>absolute path</file> entries: for every guiding document on disk that defines what remaining work is or how its next step is determined (such as an implementation plan, round plan, implementation ledger, checkpoint, audit report, or specification), include its absolute path, listed in the order they govern the work. When none applies, write <active-guides></active-guides>.

### 1. Context for governing user requests
Identify each user request that still governs remaining work, write its requirement text in full, and under each state what the user was replying to and expand every reference or attachment from the summarized conversation into its full concrete content (omitting superseded or completed requests).

### 2. Settled state and open work
Record every live subagent or background-task handle, unresolved failure, and falsified approach with the evidence that ruled it out (omitting resolved transient errors), together with workspace state by regime:
- **When** the governing skill defines compaction state rules: follow that skill's rules.
- **When** a guiding document on disk defines the work: record only the progress cursor (completed milestones, steps, and \`file:line\` edits on disk, plus post-save distilled code findings or deviations not yet written to disk) and reference the guiding document path for remaining work without restating or summarizing uncompleted steps.
- **When** no guiding document exists on disk: assert as settled only completed disk edits, explicit user decisions not already recorded in Section 1, every verified runtime observation not on disk, and every conclusion, contract, and \`file:line\` site distilled from already-inspected target code slices that remaining work needs to decide, rule, plan, or answer without re-running or re-opening them; record any unverified conclusion as an open claim under judgment with its observations so far; and carry over any open target category in the user's own words with where its members live, separating already-inspected members from the open search rather than listing found members as if complete.`;

const UPDATE_RULE = `Update the existing structured summary with new information from the conversation above while keeping the same format.

Rules:
- PRESERVE all existing information from the previous summary
- ADD new progress, decisions, and context from the new messages
- UPDATE Section 2 as work completes and new work appears
- UPDATE <active-skills> so it lists only the skill and reference files whose contents currently govern remaining work
- UPDATE <active-guides> so it lists only the guiding documents that currently define remaining work
- PRESERVE exact file paths, function names, and error messages
- If something is no longer relevant, you may remove it`;

const MAX_ACTIVE_SKILL_FILES = 32;
const MAX_ACTIVE_GUIDE_FILES = 8;
const MAX_GUIDE_FILE_BYTES = 256 * 1024;
const GTD_PROMPT_VERSION = "gtd-compaction-v2";

interface ActiveFile {
	path: string;
	content: string;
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

function isWithin(root: string, target: string): boolean {
	const rel = relative(root, target);
	return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

async function loadActiveSkillFiles(paths: string[], cwd: string): Promise<ActiveFile[]> {
	const discovered = loadSkills({ cwd, agentDir: getAgentDir(), skillPaths: [], includeDefaults: true }).skills;
	const roots: DiscoveredSkillRoot[] = await Promise.all(
		discovered.map(async (skill) => {
			const baseDir = await realpath(skill.baseDir);
			return {
				skillFile: await realpath(skill.filePath),
				referencesDir: join(baseDir, "references"),
			};
		}),
	);

	const seen = new Set<string>();
	const files: ActiveFile[] = [];
	for (const requestedPath of paths) {
		if (!isAbsolute(requestedPath)) {
			throw new Error(`Active skill path must be absolute: ${requestedPath}`);
		}
		let resolvedPath: string;
		try {
			resolvedPath = await realpath(requestedPath);
		} catch {
			throw new Error(`Active skill file does not exist: ${requestedPath}`);
		}
		const fileStat = await stat(resolvedPath);
		if (!fileStat.isFile()) {
			throw new Error(`Active skill path is not a regular file: ${requestedPath}`);
		}
		const allowed = roots.some(
			(root) => resolvedPath === root.skillFile || isWithin(root.referencesDir, resolvedPath),
		);
		if (!allowed) {
			throw new Error(`Active skill path is not a discovered SKILL.md or reference file: ${requestedPath}`);
		}
		if (seen.has(resolvedPath)) continue;
		seen.add(resolvedPath);
		files.push({ path: resolvedPath, content: await readFile(resolvedPath, "utf8") });
	}
	return files;
}

async function loadActiveGuideFiles(paths: string[], cwd: string): Promise<ActiveFile[]> {
	const roots = [await realpath(cwd)];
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
			throw new Error(`Active guide path must be absolute: ${requestedPath}`);
		}
		let resolvedPath: string;
		try {
			resolvedPath = await realpath(requestedPath);
		} catch {
			throw new Error(`Active guide file does not exist: ${requestedPath}`);
		}
		const fileStat = await stat(resolvedPath);
		if (!fileStat.isFile()) {
			throw new Error(`Active guide path is not a regular file: ${requestedPath}`);
		}
		if (fileStat.size > MAX_GUIDE_FILE_BYTES) {
			throw new Error(
				`Active guide file exceeds the size limit of ${MAX_GUIDE_FILE_BYTES} bytes: ${requestedPath}`,
			);
		}
		if (!roots.some((root) => isWithin(root, resolvedPath))) {
			throw new Error(
				`Active guide path must be inside the workspace or artifact directory: ${requestedPath}`,
			);
		}
		if (seen.has(resolvedPath)) continue;
		seen.add(resolvedPath);
		files.push({ path: resolvedPath, content: await readFile(resolvedPath, "utf8") });
	}
	return files;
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
	await loadActiveSkillFiles(activeSkillPaths, ctx.cwd);
	await loadActiveGuideFiles(activeGuidePaths, ctx.cwd);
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
	registerAsyncCompaction(
		pi,
		createGtdCompactionAdapter(),
		{
			commandName: "async-compact-now",
			commandDescription: "Start async compaction now",
			onLifecycleEvent: metrics?.onLifecycleEvent,
			fallbackCompaction: runGtdCompaction,
		},
		{ onCommitted: metrics?.onCommitted },
	);

	pi.on("context", async (event, ctx) => {
		const summaryIndex = event.messages.findIndex((message) => message.role === "compactionSummary");
		if (summaryIndex === -1) return;
		const summaryMessage = event.messages[summaryIndex];
		if (summaryMessage.role !== "compactionSummary") return;

		const skillPaths = parseActiveSkillPaths(summaryMessage.summary) ?? [];
		const guidePaths = parseActiveGuidePaths(summaryMessage.summary) ?? [];
		const injectedMessages: AgentMessage[] = [];
		if (
			skillPaths.length > 0 &&
			!event.messages.some(
				(message) => message.role === "custom" && message.customType === "gtd-active-skills",
			)
		) {
			const files = await loadActiveSkillFiles(skillPaths, ctx.cwd);
			injectedMessages.push({
				role: "custom",
				customType: "gtd-active-skills",
				content: formatActiveSkillFiles(files),
				display: false,
				timestamp: Date.now(),
			});
		}
		if (
			guidePaths.length > 0 &&
			!event.messages.some(
				(message) => message.role === "custom" && message.customType === "gtd-active-guides",
			)
		) {
			const files = await loadActiveGuideFiles(guidePaths, ctx.cwd);
			injectedMessages.push({
				role: "custom",
				customType: "gtd-active-guides",
				content: formatActiveGuideFiles(files),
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
