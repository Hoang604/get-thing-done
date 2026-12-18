import { createHash } from "node:crypto";
import {
	existsSync,
	mkdirSync,
	readFileSync,
	readdirSync,
	renameSync,
	statSync,
	writeFileSync,
} from "node:fs";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

const CONFIG_PATHS = [".gtd/config.yml", ".gtd/config.yaml"];
const DEFAULT_DECISIONS_DIR = ".gtd/decisions";
const DEFAULT_EVERY_N_MESSAGES = 5;
const MANAGED_BLOCK_START = "<!-- GTD-DECISIONS:START -->";
const MANAGED_BLOCK_END = "<!-- GTD-DECISIONS:END -->";
const FRONTMATTER_RE = /^---\s*\r?\n([\s\S]*?)\r?\n---\s*(?:\r?\n|$)/;
const LEADING_WHEN_RE = /^(?:\*\*)?when(?:\*\*)?(?:\s*:)?\s+/i;
const READ_ONLY_TOOLS = new Set(["read", "grep", "find", "ls"]);

interface DecisionFileEntry {
	relPath: string;
	// Null when an existing .md file lacks valid frontmatter `when`.
	when: string | null;
	ageDays: number;
}

interface DecisionHarvesterConfig {
	enabled: boolean;
	everyNMessages: number;
	decisionsDir: string;
	replaceFull: Record<string, string>;
	replaceReminder: Record<string, string>;
	injectSlots: Record<string, string>;
}

interface YamlFrame {
	indent: number;
	obj: Record<string, unknown>;
}

function parseYamlScalar(raw: string): unknown {
	const trimmed = raw.trim();
	if (
		(trimmed.startsWith('"') && trimmed.endsWith('"')) ||
		(trimmed.startsWith("'") && trimmed.endsWith("'"))
	) {
		return trimmed.slice(1, -1);
	}
	if (trimmed.toLowerCase() === "true") return true;
	if (trimmed.toLowerCase() === "false") return false;
	if (/^\d+$/.test(trimmed)) return Number.parseInt(trimmed, 10);
	if (/^-?\d+\.\d+$/.test(trimmed)) return Number.parseFloat(trimmed);
	return trimmed;
}

function parseSimpleYaml(text: string): Record<string, unknown> {
	const root: Record<string, unknown> = {};
	const stack: YamlFrame[] = [{ indent: -1, obj: root }];
	const lines = text.split(/\r?\n/);
	let i = 0;
	while (i < lines.length) {
		const rawLine = lines[i];
		const stripped = rawLine.trim();
		i++;
		if (!stripped || stripped.startsWith("#")) continue;
		if (!stripped.includes(":")) continue;
		const indent = rawLine.length - rawLine.trimStart().length;
		while (stack.length > 1 && indent <= stack[stack.length - 1].indent) stack.pop();
		const colon = stripped.indexOf(":");
		const key = stripped.slice(0, colon).trim();
		const rawValue = stripped.slice(colon + 1).trim();
		if (!key) continue;
		const parent = stack[stack.length - 1].obj;
		if (["|", "|-", "|+", ">", ">-", ">+"].includes(rawValue)) {
			const block: string[] = [];
			while (i < lines.length) {
				const cont = lines[i];
				if (cont.trim() && cont.length - cont.trimStart().length <= indent) break;
				block.push(cont.trim());
				i++;
			}
			const joined = rawValue.startsWith(">") ? block.join(" ") : block.join("\n");
			parent[key] = joined;
			continue;
		}
		if (rawValue === "") {
			const child: Record<string, unknown> = {};
			parent[key] = child;
			stack.push({ indent, obj: child });
			continue;
		}
		parent[key] = parseYamlScalar(rawValue);
	}
	return root;
}

function stringMap(raw: unknown): Record<string, string> {
	const out: Record<string, string> = {};
	if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return out;
	for (const [key, value] of Object.entries(raw)) {
		if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
			out[key] = String(value);
		}
	}
	return out;
}

function loadConfig(workspaceRoot: string): DecisionHarvesterConfig {
	let configPath: string | null = null;
	for (const rel of CONFIG_PATHS) {
		const candidate = join(workspaceRoot, rel);
		if (existsSync(candidate)) {
			configPath = candidate;
			break;
		}
	}
	const empty: DecisionHarvesterConfig = {
		enabled: false,
		everyNMessages: DEFAULT_EVERY_N_MESSAGES,
		decisionsDir: DEFAULT_DECISIONS_DIR,
		replaceFull: {},
		replaceReminder: {},
		injectSlots: {},
	};
	if (configPath === null) return empty;
	let parsed: Record<string, unknown>;
	try {
		parsed = parseSimpleYaml(readFileSync(configPath, "utf8"));
	} catch {
		return empty;
	}
	const enabled = parsed.enabled === true;
	const rawN = parsed.every_n_messages ?? parsed.interval ?? parsed.n_messages;
	const n =
		typeof rawN === "number" && Number.isFinite(rawN) && rawN >= 1
			? Math.trunc(rawN)
			: typeof rawN === "string" && /^\d+$/.test(rawN) && Number.parseInt(rawN, 10) >= 1
				? Number.parseInt(rawN, 10)
				: DEFAULT_EVERY_N_MESSAGES;
	const decisionsRaw = parsed.decisions_dir;
	const decisionsDir =
		typeof decisionsRaw === "string" && decisionsRaw.trim().length > 0
			? decisionsRaw.trim()
			: DEFAULT_DECISIONS_DIR;
	const replaceFull = stringMap(parsed.replace_full);
	const replaceReminder = stringMap(parsed.replace_reminder);
	const injectSlots = stringMap(parsed.inject);
	const promptObj = parsed.prompt;
	if (typeof promptObj === "object" && promptObj !== null && !Array.isArray(promptObj)) {
		const prompt = promptObj as Record<string, unknown>;
		const replaceObj = prompt.replace;
		if (typeof replaceObj === "object" && replaceObj !== null && !Array.isArray(replaceObj)) {
			const replace = replaceObj as Record<string, unknown>;
			Object.assign(replaceFull, stringMap(replace.full));
			Object.assign(replaceReminder, stringMap(replace.reminder));
		}
		Object.assign(injectSlots, stringMap(prompt.inject));
	}
	return {
		enabled,
		everyNMessages: n,
		decisionsDir,
		replaceFull,
		replaceReminder,
		injectSlots,
	};
}

function defaultFullSections(decisionsDir: string): Record<string, string> {
	const cleanDir = decisionsDir.replace(/\/+$/, "");
	return {
		header:
			"Handle the following decision sync alongside your current task without referencing this hook.",
		what_to_capture: `### 1. Inclusion Principle (\`${cleanDir}/\`)
An item belongs in \`${cleanDir}/\` if and only if it satisfies both conditions:
1. **User origin**: The user directly stated it or explicitly confirmed an option for it (not code details, structures, or conclusions introduced by the agent on its own).
2. **Beyond-code future constraint**: It constrains or keeps open a direction for future work beyond the current task, in a way a fresh run reading only the current codebase cannot know or guarantee to preserve.

**When** evaluating whether to update \`${cleanDir}/\` in this turn, first list each candidate user statement or confirmation since the last sync individually (never grouped), rule on both conditions (\`Keep\` with the user quote/confirmation, or \`Drop\`), and omit every item that fails either condition or is already accurately recorded in \`${cleanDir}/\`. **When** no \`Keep\` item remains, stop and touch nothing in \`${cleanDir}/\`. **When** items remain, state to the user each decision being added or updated, its target \`${cleanDir}/<topic>.md\` file, and whether it enters \`Confirmed\` or \`Unconfirmed\` before writing.
{{extra_capture_rules}}`,
		partitioning: `### 2. Partitioning (\`${cleanDir}/<topic>.md\`)
Current \`${cleanDir}/\` snapshot (complete list on disk — no need to list the directory; read a matching file before deduplicating or editing it since \`when\` does not summarize its decisions):

{{existing_decisions}}

Route each \`Keep\` item individually by matching its trigger context against each existing file's frontmatter \`when\` condition:
- **When** an existing file covers the same work area, read it first, omit items already accurately recorded there, update that file in place, remove any prior entry reversed or superseded by the user's latest ruling, and adjust its \`when\` condition if the trigger boundary changed (or repair it if missing).
- **When** no existing file covers that work area without widening an unrelated topic, create a new \`${cleanDir}/<topic>.md\` file.

{{partition_hints}}`,
		file_contract: `### 3. File Contract
Write each \`${cleanDir}/<topic>.md\` file to this structure:

\`\`\`markdown
---
when: "modifying order pricing or discount calculation"
---

## Confirmed
- Compute discounts on integer minor units; never round intermediate line totals.

## Unconfirmed
- Keep promo stacking open for future checkout campaigns.
\`\`\`

Construct every entry strictly from the \`Keep\` items and the user's terms:
- Write \`when\` solely as the observable task, subsystem, or boundary condition that a future run can see **before** opening the file—continuing directly after \`When \` without repeating \`When\` and without summarizing any settled decision, rule, or implementation detail inside the file.
- Place finalized choices under \`## Confirmed\`, and directions the user left open under \`## Unconfirmed\`.
- **When** the user's statement points to an earlier conversation item, replace the pointer with that item's content and location so a cold read stands alone.
- **When** the user names a set or category for future work to act on, keep the category in the user's own words with where its members live, leaving member enumeration to future runs.
- Include only concepts, targets, and conditions present in the user's statement/confirmation or its expanded reference.
{{extra_file_rules}}`,
	};
}

function defaultReminderSections(decisionsDir: string): Record<string, string> {
	const cleanDir = decisionsDir.replace(/\/+$/, "");
	return {
		header:
			"Handle the following decision sync alongside your current task without referencing this hook.",
		reminder: `Check user statements and confirmations since the last sync individually against both tests: (1) **User origin** (directly stated or confirmed by the user) and (2) **Beyond-code future constraint** (constrains or keeps open future work in a way reading the codebase alone cannot guarantee). **When** none pass, do nothing. **When** items pass, route each against the complete \`${cleanDir}/\` snapshot below (no need to list the directory; read any matching file first to skip already-recorded items or remove superseded entries), state each decision being added or updated, its target \`${cleanDir}/<topic>.md\`, and \`Confirmed\`/\`Unconfirmed\` before writing (updating \`when\` if shifted or missing, or creating a new file rather than widening an unrelated topic), keep \`when\` strictly an observable pre-read trigger without summarizing the decisions inside, expand pointers for a cold read, keep open categories unenumerated in the user's words, and write only what came from the user.

{{existing_decisions}}

{{extra_reminder_rules}}`,
	};
}

function applySlots(text: string, slots: Record<string, string>): string {
	const withoutLineSlots = text.replace(/^[ \t]*\{\{([a-zA-Z0-9_]+)\}\}[ \t]*\r?\n?/gm, (full, name: string) => {
		const value = (slots[name] ?? "").trim();
		if (!value) return "";
		return full.endsWith("\n") ? `${value}\n` : value;
	});
	return withoutLineSlots.replace(/\{\{([a-zA-Z0-9_]+)\}\}/g, (_full, name: string) => (slots[name] ?? "").trim()).trim();
}

function extractDecisionWhen(mdFile: string): string | null {
	if (!existsSync(mdFile)) return null;
	let head: string;
	try {
		head = readFileSync(mdFile, "utf8").slice(0, 8192);
	} catch {
		return null;
	}
	const fm = head.match(FRONTMATTER_RE);
	if (!fm) return null;
	const parsed = parseSimpleYaml(fm[1]);
	const raw = parsed.when;
	if (typeof raw !== "string") return null;
	let value = raw.trim().split(/\r?\n/).join(" ").trim();
	value = value.replace(LEADING_WHEN_RE, "").trim();
	value = value.replace(/[.,\s]+$/, "").trim();
	return value.length > 0 ? value : null;
}

function collectDecisionEntries(workspaceRoot: string, decisionsDirRaw: string, now = Date.now()): DecisionFileEntry[] {
	const decisionsDir = isAbsolute(decisionsDirRaw)
		? decisionsDirRaw
		: join(workspaceRoot, decisionsDirRaw);
	if (!existsSync(decisionsDir)) return [];
	const entries: DecisionFileEntry[] = [];
	let names: string[];
	try {
		names = readdirSync(decisionsDir).filter((name) => name.endsWith(".md")).sort();
	} catch {
		return [];
	}
	for (const name of names) {
		const file = join(decisionsDir, name);
		let stat;
		try {
			stat = statSync(file);
		} catch {
			continue;
		}
		if (!stat.isFile()) continue;
		const when = extractDecisionWhen(file);
		const relPath = relative(workspaceRoot, file).split(sep).join("/");
		const ageMs = now - stat.mtimeMs;
		const ageDays = ageMs >= 86_400_000 ? Math.floor(ageMs / 86_400_000) : 0;
		entries.push({ relPath, when, ageDays });
	}
	return entries;
}

function computeFingerprint(workspaceRoot: string, decisionsDirRaw: string): string {
	const decisionsDir = isAbsolute(decisionsDirRaw)
		? decisionsDirRaw
		: join(workspaceRoot, decisionsDirRaw);
	const hash = createHash("sha256");
	if (existsSync(decisionsDir)) {
		let names: string[];
		try {
			names = readdirSync(decisionsDir).filter((name) => name.endsWith(".md")).sort();
		} catch {
			names = [];
		}
		for (const name of names) {
			const file = join(decisionsDir, name);
			try {
				const stat = statSync(file, { bigint: true });
				if (!stat.isFile()) continue;
				const when = extractDecisionWhen(file) ?? "";
				hash.update(`${name}:${stat.mtimeNs}:${stat.size}:${when}\n`);
			} catch {
				continue;
			}
		}
	}
	return hash.digest("hex");
}

function resolveTargetRulesFile(workspaceRoot: string): string {
	return join(workspaceRoot, "AGENTS.md");
}

function renderManagedDecisionsBlock(entries: DecisionFileEntry[]): string {
	const lines = [MANAGED_BLOCK_START, "## System Decisions", ""];
	for (const entry of entries) {
		if (entry.when === null) continue;
		lines.push(`- **When** ${entry.when}, read [\`${entry.relPath}\`](${entry.relPath}) before acting.`);
	}
	lines.push(MANAGED_BLOCK_END);
	return lines.join("\n");
}

function syncDecisionsIndex(workspaceRoot: string, decisionsDirRaw: string): string | null {
	const entries = collectDecisionEntries(workspaceRoot, decisionsDirRaw).filter((entry) => entry.when !== null);
	const target = resolveTargetRulesFile(workspaceRoot);
	const existingExists = existsSync(target);
	if (entries.length === 0 && !existingExists) return null;
	let existing = "";
	if (existingExists) {
		try {
			existing = readFileSync(target, "utf8");
		} catch {
			return null;
		}
	}
	const blockPattern = new RegExp(
		`${MANAGED_BLOCK_START.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}[\\s\\S]*?${MANAGED_BLOCK_END.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`,
	);
	const hasBlock = blockPattern.test(existing);
	let nextContent: string;
	if (entries.length === 0) {
		if (!hasBlock) return null;
		const stripped = existing.replace(blockPattern, "").replace(/\s+$/, "");
		nextContent = stripped ? `${stripped}\n` : "";
	} else {
		const rendered = renderManagedDecisionsBlock(entries);
		if (hasBlock) {
			nextContent = existing.replace(blockPattern, () => rendered);
		} else if (existing.trim()) {
			nextContent = `${existing.replace(/\s+$/, "")}\n\n${rendered}\n`;
		} else {
			nextContent = `${rendered}\n`;
		}
	}
	if (nextContent !== existing || !existingExists) {
		try {
			mkdirSync(dirname(target), { recursive: true });
			const tmp = `${target}.tmp`;
			writeFileSync(tmp, nextContent, "utf8");
			renameSync(tmp, target);
		} catch {
			return null;
		}
	}
	return target;
}

function renderExistingDecisionsSummary(entries: DecisionFileEntry[], decisionsDir: string): string {
	const cleanDir = decisionsDir.replace(/\/+$/, "");
	if (entries.length === 0) return `Existing decision files in \`${cleanDir}/\` (0): none.`;
	const lines = [`Existing decision files in \`${cleanDir}/\` (${entries.length}):`];
	for (const entry of entries) {
		const ageSuffix = entry.ageDays >= 1 ? ` (updated ${entry.ageDays}d ago)` : "";
		if (entry.when !== null) {
			lines.push(`- \`${entry.relPath}\`${ageSuffix} — \`when\`: ${JSON.stringify(entry.when)}`);
		} else {
			lines.push(`- \`${entry.relPath}\`${ageSuffix} — missing valid \`when\` frontmatter`);
		}
	}
	return lines.join("\n");
}

function buildPrompt(
	config: DecisionHarvesterConfig,
	entries: DecisionFileEntry[],
	full: boolean,
): string {
	const sections = full ? defaultFullSections(config.decisionsDir) : defaultReminderSections(config.decisionsDir);
	const overrides = full ? config.replaceFull : config.replaceReminder;
	const order = full
		? ["header", "what_to_capture", "partitioning", "file_contract"]
		: ["header", "reminder"];
	const slots: Record<string, string> = {
		existing_decisions: renderExistingDecisionsSummary(entries, config.decisionsDir),
		existing_decisions_count: String(entries.length),
		...config.injectSlots,
	};
	const parts: string[] = [];
	for (const name of order) {
		const raw = overrides[name] ?? sections[name];
		if (raw === undefined) continue;
		const rendered = applySlots(raw, slots);
		if (rendered) parts.push(rendered);
	}
	for (const [name, body] of Object.entries(overrides)) {
		if (order.includes(name)) continue;
		const rendered = applySlots(body, slots);
		if (rendered) parts.push(rendered);
	}
	return `<critical_instructions>\n${parts.join("\n\n")}\n</critical_instructions>`;
}

function findWorkspaceRoot(cwd: string): string {
	let current = resolve(cwd);
	while (true) {
		if (existsSync(join(current, ".gtd"))) return current;
		const parent = dirname(current);
		if (parent === current) return resolve(cwd);
		current = parent;
	}
}

function pathTargetsDecisions(rawPath: string, cwd: string, workspaceRoot: string, decisionsDirRaw: string): boolean {
	const resolved = isAbsolute(rawPath) ? rawPath : resolve(cwd, rawPath);
	const decisionsDir = isAbsolute(decisionsDirRaw)
		? decisionsDirRaw
		: join(workspaceRoot, decisionsDirRaw);
	const rel = relative(decisionsDir, resolved);
	return rel === "" || (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel));
}

export class DecisionHarvester {
	private initialized = false;
	private messagesSinceCycleStart = 0;
	private injectedInCycle = false;
	private decisionsFingerprint = "";
	private workspaceRoot = "";

	onSessionStart(cwd: string): void {
		this.workspaceRoot = findWorkspaceRoot(cwd);
		const config = loadConfig(this.workspaceRoot);
		const decisionsDir = join(this.workspaceRoot, config.decisionsDir);
		if (config.enabled || existsSync(decisionsDir)) {
			syncDecisionsIndex(this.workspaceRoot, config.decisionsDir);
		}
		this.decisionsFingerprint = computeFingerprint(this.workspaceRoot, config.decisionsDir);
	}

	onCompaction(cwd: string): void {
		this.workspaceRoot = findWorkspaceRoot(cwd);
		const config = loadConfig(this.workspaceRoot);
		this.messagesSinceCycleStart = 0;
		this.injectedInCycle = false;
		const decisionsDir = join(this.workspaceRoot, config.decisionsDir);
		if (config.enabled || existsSync(decisionsDir)) {
			syncDecisionsIndex(this.workspaceRoot, config.decisionsDir);
		}
		this.decisionsFingerprint = computeFingerprint(this.workspaceRoot, config.decisionsDir);
	}

	onUserPrompt(cwd: string, prompt: string): string | null {
		const stripped = prompt.trim();
		if (
			!stripped ||
			stripped === "/compact" ||
			stripped.startsWith("/compact ") ||
			stripped.includes("<CONTEXT_SUMMARY>") ||
			stripped.startsWith("<SYSTEM_MESSAGE>")
		) {
			return null;
		}
		this.workspaceRoot = findWorkspaceRoot(cwd);
		const config = loadConfig(this.workspaceRoot);
		const entries = collectDecisionEntries(this.workspaceRoot, config.decisionsDir);
		const fingerprint = computeFingerprint(this.workspaceRoot, config.decisionsDir);
		if (!this.initialized) {
			const hasIndexed = entries.some((entry) => entry.when !== null);
			const target = resolveTargetRulesFile(this.workspaceRoot);
			const missingBlock =
				hasIndexed && (!existsSync(target) || !readFileSync(target, "utf8").includes(MANAGED_BLOCK_START));
			if (fingerprint !== this.decisionsFingerprint || missingBlock) {
				syncDecisionsIndex(this.workspaceRoot, config.decisionsDir);
			}
			this.initialized = true;
		}
		this.messagesSinceCycleStart += 1;
		let injected: string | null = null;
		if (
			config.enabled &&
			this.messagesSinceCycleStart >= config.everyNMessages &&
			this.messagesSinceCycleStart % config.everyNMessages === 0
		) {
			injected = buildPrompt(config, entries, !this.injectedInCycle);
			this.injectedInCycle = true;
		}
		this.decisionsFingerprint = fingerprint;
		return injected;
	}

	onToolResult(cwd: string, toolName: string, input: Record<string, unknown>, isError: boolean): void {
		if (isError) return;
		const workspace = findWorkspaceRoot(cwd);
		const config = loadConfig(workspace);
		const decisionsDir = join(workspace, config.decisionsDir);
		if (!config.enabled && !existsSync(decisionsDir)) return;
		const fingerprint = computeFingerprint(workspace, config.decisionsDir);
		let mutatedViaTool = false;
		if (!READ_ONLY_TOOLS.has(toolName)) {
			for (const key of ["path", "file_path", "target_file"]) {
				const raw = input[key];
				if (typeof raw === "string" && pathTargetsDecisions(raw, cwd, workspace, config.decisionsDir)) {
					mutatedViaTool = true;
					break;
				}
			}
		}
		const fingerprintChanged =
			this.decisionsFingerprint.length > 0 && fingerprint !== this.decisionsFingerprint;
		if (fingerprintChanged || mutatedViaTool) {
			this.messagesSinceCycleStart = 0;
			this.decisionsFingerprint = fingerprint;
			this.workspaceRoot = workspace;
		}
	}
}
