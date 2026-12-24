import { statSync } from "node:fs";
import { homedir } from "node:os";
import { resolve, sep } from "node:path";

interface ShellSegment {
	tokens: string[];
	pipelineIndex: number;
	hasStdoutRedirect: boolean;
}

interface GuardSuggestion {
	kind: "read" | "edit";
	files: string[];
	lineRange: [number, number] | null;
}

const STDOUT_REDIRECTS = new Set([">", ">>", ">|", "&>", "&>>", "1>", "1>>", "1>|"]);

function scanSubstitution(cmd: string, start: number): number | null {
	let i = start;
	let depth = 1;
	let single = false;
	let double = false;
	while (i < cmd.length) {
		const ch = cmd[i];
		if (single) {
			if (ch === "'") single = false;
			i++;
			continue;
		}
		if (double) {
			if (ch === "\\" && i + 1 < cmd.length) {
				i += 2;
				continue;
			}
			if (ch === '"') double = false;
			i++;
			continue;
		}
		if (ch === "\\") {
			if (i + 1 >= cmd.length) return null;
			i += 2;
			continue;
		}
		if (ch === "'") {
			single = true;
			i++;
			continue;
		}
		if (ch === '"') {
			double = true;
			i++;
			continue;
		}
		if (ch === "`") {
			const end = scanBacktick(cmd, i);
			if (end === null) return null;
			i = end;
			continue;
		}
		if (ch === "(") depth++;
		else if (ch === ")") {
			depth--;
			if (depth === 0) return i + 1;
		}
		i++;
	}
	return null;
}

function scanBacktick(cmd: string, start: number): number | null {
	let i = start + 1;
	while (i < cmd.length) {
		if (cmd[i] === "\\") {
			if (i + 1 >= cmd.length) return null;
			i += 2;
			continue;
		}
		if (cmd[i] === "`") return i + 1;
		i++;
	}
	return null;
}

function skipHeredocs(cmd: string, start: number, pending: Array<{ delim: string; stripTabs: boolean }>): number | null {
	let i = start;
	for (const { delim, stripTabs } of pending) {
		let found = false;
		while (i < cmd.length) {
			const nl = cmd.indexOf("\n", i);
			const line = (nl === -1 ? cmd.slice(i) : cmd.slice(i, nl)).replace(/\r$/, "");
			i = nl === -1 ? cmd.length : nl + 1;
			const candidate = stripTabs ? line.replace(/^\t+/, "") : line;
			if (candidate === delim) {
				found = true;
				break;
			}
		}
		if (!found) return null;
	}
	return i;
}

function lexShell(cmd: string): Array<{ kind: "word" | "op" | "redir"; text: string }> | null {
	const items: Array<{ kind: "word" | "op" | "redir"; text: string }> = [];
	const pending: Array<{ delim: string; stripTabs: boolean }> = [];
	let awaitingHeredoc: boolean | null = null;
	let i = 0;
	while (i < cmd.length) {
		const ch = cmd[i];
		if (ch === " " || ch === "\t" || ch === "\r") {
			i++;
			continue;
		}
		if (ch === "#") {
			while (i < cmd.length && cmd[i] !== "\n") i++;
			continue;
		}
		if (ch === "\n") {
			if (awaitingHeredoc !== null) return null;
			items.push({ kind: "op", text: "\n" });
			i++;
			if (pending.length > 0) {
				const next = skipHeredocs(cmd, i, pending);
				if (next === null) return null;
				pending.length = 0;
				i = next;
			}
			continue;
		}
		if (ch === ";") {
			items.push({ kind: "op", text: ";" });
			i++;
			continue;
		}
		if (ch === "|") {
			if (cmd[i + 1] === "|") {
				items.push({ kind: "op", text: "||" });
				i += 2;
			} else {
				items.push({ kind: "op", text: "|" });
				i++;
			}
			continue;
		}
		if (ch === "&") {
			if (cmd[i + 1] === "&") {
				items.push({ kind: "op", text: "&&" });
				i += 2;
			} else if (cmd[i + 1] === ">") {
				if (cmd[i + 2] === ">") {
					items.push({ kind: "redir", text: "&>>" });
					i += 3;
				} else {
					items.push({ kind: "redir", text: "&>" });
					i += 2;
				}
			} else {
				items.push({ kind: "op", text: "&" });
				i++;
			}
			continue;
		}
		if (ch === ">" || ch === "<") {
			if (awaitingHeredoc !== null) return null;
			if (ch === ">" && i + 1 < cmd.length && [">", "&", "|"].includes(cmd[i + 1])) {
				items.push({ kind: "redir", text: cmd.slice(i, i + 2) });
				i += 2;
			} else if (ch === "<" && cmd[i + 1] === "<") {
				if (cmd[i + 2] === "<") {
					items.push({ kind: "redir", text: "<<<" });
					i += 3;
				} else if (cmd[i + 2] === "-") {
					items.push({ kind: "redir", text: "<<-" });
					awaitingHeredoc = true;
					i += 3;
				} else {
					items.push({ kind: "redir", text: "<<" });
					awaitingHeredoc = false;
					i += 2;
				}
			} else if (ch === "<" && cmd[i + 1] === "&") {
				items.push({ kind: "redir", text: "<&" });
				i += 2;
			} else if (ch === "<" && cmd[i + 1] === "(") {
				const end = scanSubstitution(cmd, i);
				if (end === null) return null;
				items.push({ kind: "word", text: cmd.slice(i, end) });
				i = end;
			} else {
				items.push({ kind: "redir", text: ch });
				i++;
			}
			continue;
		}

		const buf: string[] = [];
		let hadQuote = false;
		while (i < cmd.length) {
			const c = cmd[i];
			if ([" ", "\t", "\r", "\n", ";", "|", "&"].includes(c)) break;
			if (c === ">" || c === "<") break;
			if (c === "'") {
				hadQuote = true;
				i++;
				const end = cmd.indexOf("'", i);
				if (end === -1) return null;
				buf.push(cmd.slice(i, end));
				i = end + 1;
				continue;
			}
			if (c === '"') {
				hadQuote = true;
				i++;
				let closed = false;
				while (i < cmd.length) {
					const dc = cmd[i];
					if (dc === "\\") {
						if (i + 1 >= cmd.length) return null;
						const nxt = cmd[i + 1];
						if (['"', "\\", "$", "`"].includes(nxt)) buf.push(nxt);
						else if (nxt !== "\n") buf.push("\\" + nxt);
						i += 2;
						continue;
					}
					if (dc === '"') {
						i++;
						closed = true;
						break;
					}
					if (dc === "$" && cmd[i + 1] === "(") {
						const end = scanSubstitution(cmd, i);
						if (end === null) return null;
						buf.push(cmd.slice(i, end));
						i = end;
						continue;
					}
					if (dc === "`") {
						const end = scanBacktick(cmd, i);
						if (end === null) return null;
						buf.push(cmd.slice(i, end));
						i = end;
						continue;
					}
					buf.push(dc);
					i++;
				}
				if (!closed) return null;
				continue;
			}
			if (c === "\\") {
				if (i + 1 >= cmd.length) return null;
				if (cmd[i + 1] !== "\n") buf.push(cmd[i + 1]);
				i += 2;
				continue;
			}
			if (c === "$" && cmd[i + 1] === "(") {
				const end = scanSubstitution(cmd, i);
				if (end === null) return null;
				buf.push(cmd.slice(i, end));
				i = end;
				continue;
			}
			if (c === "`") {
				const end = scanBacktick(cmd, i);
				if (end === null) return null;
				buf.push(cmd.slice(i, end));
				i = end;
				continue;
			}
			buf.push(c);
			i++;
		}
		if (buf.length > 0 || hadQuote) {
			const text = buf.join("");
			if (awaitingHeredoc !== null) {
				pending.push({ delim: text, stripTabs: awaitingHeredoc });
				awaitingHeredoc = null;
			}
			items.push({ kind: "word", text });
		}
	}
	if (awaitingHeredoc !== null || pending.length > 0) return null;
	return items;
}

export function parseShellSegments(commandLine: string): ShellSegment[] | null {
	if (!commandLine.trim()) return [];
	const items = lexShell(commandLine);
	if (items === null) return null;
	const segments: ShellSegment[] = [];
	let tokens: string[] = [];
	let pipelineIndex = 0;
	let hasStdoutRedirect = false;
	let expectRedirTarget = false;
	const envRe = /^[A-Za-z_][A-Za-z0-9_]*=/;
	const flush = (trailingOp: string) => {
		if (tokens.length > 0 || hasStdoutRedirect) {
			segments.push({ tokens: [...tokens], pipelineIndex, hasStdoutRedirect });
			if (trailingOp !== "|") pipelineIndex++;
		}
		tokens = [];
		hasStdoutRedirect = false;
	};
	for (const item of items) {
		if (item.kind === "op") {
			expectRedirTarget = false;
			flush(item.text);
			continue;
		}
		if (item.kind === "redir") {
			if (STDOUT_REDIRECTS.has(item.text)) hasStdoutRedirect = true;
			expectRedirTarget = true;
			continue;
		}
		if (expectRedirTarget) {
			expectRedirTarget = false;
			continue;
		}
		if (tokens.length === 0 && envRe.test(item.text)) continue;
		tokens.push(item.text);
	}
	flush("");
	return segments;
}

const CAT_EXEMPT_FLAGS = new Set(["-A", "-v", "-e", "-E", "-t", "-T", "--show-all", "--show-nonprinting"]);
const CAT_EXEMPT_SHORT = new Set(["A", "v", "e", "E", "t", "T"]);
const SED_PRINT_RE = /^(\d+)(?:,(\d+))?p$/;
const SED_QUIT_RE = /^(\d+)q$/;
const SED_KEEP_RANGE_RE = /^(\d+)(?:,(\d+))?!d$/;

function extractCatFiles(args: string[]): string[] | null {
	const files: string[] = [];
	let idx = 0;
	while (idx < args.length) {
		const tok = args[idx];
		if (tok === "--") {
			files.push(...args.slice(idx + 1));
			break;
		}
		if (CAT_EXEMPT_FLAGS.has(tok) || tok === "-") return null;
		if (tok.startsWith("-")) {
			if (!tok.startsWith("--") && Array.from(tok.slice(1)).some((ch) => CAT_EXEMPT_SHORT.has(ch))) return null;
			idx++;
			continue;
		}
		files.push(tok);
		idx++;
	}
	if (files.length === 0 || files.includes("-")) return null;
	return files;
}

function parseSed(args: string[]): { isInPlace: boolean; files: string[]; isSafeRead: boolean } {
	let isInPlace = false;
	let hasN = false;
	let hasScriptOpt = false;
	const exprs: string[] = [];
	let positionals: string[] = [];
	let idx = 0;
	while (idx < args.length) {
		const tok = args[idx];
		if (tok === "--") {
			positionals.push(...args.slice(idx + 1));
			break;
		}
		if (tok === "-i" || tok === "--in-place" || tok.startsWith("--in-place=")) {
			isInPlace = true;
			idx++;
			continue;
		}
		if (tok === "-f" || tok === "--file") {
			hasScriptOpt = true;
			idx += 2;
			continue;
		}
		if (tok.startsWith("--file=")) {
			hasScriptOpt = true;
			idx++;
			continue;
		}
		if (tok === "-n" || tok === "--quiet" || tok === "--silent") {
			hasN = true;
			idx++;
			continue;
		}
		if (tok === "-e" || tok === "--expression") {
			hasScriptOpt = true;
			if (idx + 1 < args.length) exprs.push(args[idx + 1]);
			idx += 2;
			continue;
		}
		if (tok.startsWith("--expression=")) {
			hasScriptOpt = true;
			exprs.push(tok.slice("--expression=".length));
			idx++;
			continue;
		}
		if (tok.startsWith("--")) {
			idx++;
			continue;
		}
		if (tok.startsWith("-") && tok.length > 1) {
			const short = tok.slice(1);
			let j = 0;
			while (j < short.length) {
				const ch = short[j];
				if (ch === "i") {
					isInPlace = true;
					break;
				}
				if (ch === "f") {
					hasScriptOpt = true;
					if (j + 1 >= short.length) idx++;
					break;
				}
				if (ch === "n") {
					hasN = true;
					j++;
					continue;
				}
				if (ch === "e") {
					hasScriptOpt = true;
					const rest = short.slice(j + 1);
					if (rest) exprs.push(rest);
					else if (idx + 1 < args.length) {
						idx++;
						exprs.push(args[idx]);
					}
					break;
				}
				j++;
			}
			idx++;
			continue;
		}
		positionals.push(tok);
		idx++;
	}

	if (isInPlace && !hasScriptOpt && positionals.length >= 3 && positionals[0] === "") {
		positionals = positionals.slice(1);
	}
	let rawFiles: string[];
	if (hasScriptOpt) {
		rawFiles = positionals;
	} else if (positionals.length > 0) {
		exprs.push(positionals[0]);
		rawFiles = positionals.slice(1);
	} else {
		rawFiles = [];
	}
	const files = rawFiles.filter((file) => file !== "-");
	const commands = exprs
		.flatMap((expr) => expr.split(/[;\n]/))
		.map((command) => command.trim())
		.filter((command) => command.length > 0);
	let hasPrint = false;
	let isSafeRead = commands.length > 0;
	for (const command of commands) {
		const print = command.match(SED_PRINT_RE);
		if (print) {
			const start = Number.parseInt(print[1], 10);
			const end = print[2] !== undefined ? Number.parseInt(print[2], 10) : start;
			if (!hasN || start < 1 || end < start) {
				isSafeRead = false;
				break;
			}
			hasPrint = true;
			continue;
		}
		const quit = command.match(SED_QUIT_RE);
		if (quit) {
			const end = Number.parseInt(quit[1], 10);
			if (end < 1) {
				isSafeRead = false;
				break;
			}
			continue;
		}
		const keep = command.match(SED_KEEP_RANGE_RE);
		if (keep) {
			const start = Number.parseInt(keep[1], 10);
			const end = keep[2] !== undefined ? Number.parseInt(keep[2], 10) : start;
			if (hasN || start < 1 || end < start) {
				isSafeRead = false;
				break;
			}
			continue;
		}
		isSafeRead = false;
		break;
	}
	if (hasN && !hasPrint) isSafeRead = false;
	return { isInPlace, files, isSafeRead };
}

function formatReadSuggestion(files: string[], lineRange: [number, number] | null): string {
	if (files.length === 1) {
		if (lineRange !== null) {
			const limit = lineRange[1] - lineRange[0] + 1;
			return `read(path="${files[0]}", offset=${lineRange[0]}, limit=${limit})`;
		}
		return `read(path="${files[0]}")`;
	}
	return `read(...) in parallel for ${files.join(", ")}`;
}

function formatEditSuggestion(files: string[]): string {
	if (files.length === 0) return 'edit(path="<file>", edits=[...]) instead of sed -i';
	return files.map((file) => `edit(path="${file}", edits=[...]) instead of sed -i`).join("; ");
}

function formatSuggestion(suggestion: GuardSuggestion): string {
	return suggestion.kind === "edit"
		? formatEditSuggestion(suggestion.files)
		: formatReadSuggestion(suggestion.files, suggestion.lineRange);
}

function isInsideTmp(file: string, cwd: string): boolean {
	const target = resolve(cwd, file);
	return target === "/tmp" || target.startsWith(`/tmp${sep}`);
}

function nextShellCwd(current: string, args: string[]): string {
	if (args.length === 0) return homedir();
	const target = args[0];
	if (target === "-") return sep;
	let candidate: string;
	if (target === "~") candidate = homedir();
	else if (target.startsWith("~/")) candidate = resolve(homedir(), target.slice(2));
	else if (target.startsWith("-") || target.startsWith("~")) return sep;
	else candidate = resolve(current, target);
	try {
		if (statSync(candidate).isDirectory()) return candidate;
	} catch {
		// Non-existent cd target leaves the shell cwd unchanged.
	}
	return current;
}

function sedSuggestion(tokens: string[]): GuardSuggestion | null {
	if (tokens[0] !== "sed") return null;
	const parsed = parseSed(tokens.slice(1));
	if (parsed.isInPlace) return { kind: "edit", files: parsed.files, lineRange: null };
	if (parsed.files.length > 0 && !parsed.isSafeRead) {
		return { kind: "read", files: parsed.files, lineRange: null };
	}
	return null;
}

function pipelineSuggestions(stages: ShellSegment[]): GuardSuggestion[] {
	const suggestions: GuardSuggestion[] = [];
	if (stages.length === 1) {
		const seg = stages[0];
		if (seg.tokens.length === 0) return suggestions;
		const exe = seg.tokens[0];
		if (exe === "cat" && !seg.hasStdoutRedirect) {
			const files = extractCatFiles(seg.tokens.slice(1));
			if (files !== null) suggestions.push({ kind: "read", files, lineRange: null });
			return suggestions;
		}
		if (exe === "sed") {
			const suggestion = sedSuggestion(seg.tokens);
			if (suggestion !== null) suggestions.push(suggestion);
			return suggestions;
		}
		return suggestions;
	}

	if (
		stages.length === 2 &&
		stages[0].tokens.length > 0 &&
		stages[1].tokens.length > 0 &&
		!stages[0].hasStdoutRedirect &&
		stages[0].tokens[0] === "cat" &&
		stages[1].tokens[0] === "sed"
	) {
		const catFiles = extractCatFiles(stages[0].tokens.slice(1));
		if (catFiles !== null && catFiles.length === 1) {
			const parsedSed = parseSed(stages[1].tokens.slice(1));
			if (parsedSed.isInPlace) {
				suggestions.push({
					kind: "edit",
					files: parsedSed.files.length > 0 ? parsedSed.files : catFiles,
					lineRange: null,
				});
			} else if (parsedSed.isSafeRead) {
				return suggestions;
			} else if (parsedSed.files.length === 0) {
				suggestions.push({ kind: "read", files: catFiles, lineRange: null });
			} else {
				suggestions.push({ kind: "read", files: parsedSed.files, lineRange: null });
			}
			return suggestions;
		}
	}

	for (const stage of stages) {
		const suggestion = sedSuggestion(stage.tokens);
		if (suggestion !== null) suggestions.push(suggestion);
	}
	return suggestions;
}

export function evaluateShellCommandGuard(commandLine: string, cwd: string): { block: true; reason: string } | null {
	const segments = parseShellSegments(commandLine);
	if (!segments || segments.length === 0) return null;
	const pipelines = new Map<number, ShellSegment[]>();
	for (const segment of segments) {
		const list = pipelines.get(segment.pipelineIndex) ?? [];
		list.push(segment);
		pipelines.set(segment.pipelineIndex, list);
	}
	const suggestions: string[] = [];
	let currentCwd = cwd;
	for (const index of Array.from(pipelines.keys()).sort((a, b) => a - b)) {
		const stages = pipelines.get(index) ?? [];
		if (stages.length === 1 && stages[0].tokens[0] === "cd") {
			currentCwd = nextShellCwd(currentCwd, stages[0].tokens.slice(1));
		}
		for (const suggestion of pipelineSuggestions(stages)) {
			if (suggestion.files.length === 0) {
				suggestions.push(formatSuggestion(suggestion));
				continue;
			}
			const guardedFiles = suggestion.files.filter((file) => !isInsideTmp(file, currentCwd));
			if (guardedFiles.length === 0) continue;
			suggestions.push(formatSuggestion({ ...suggestion, files: guardedFiles }));
		}
	}
	if (suggestions.length === 0) return null;
	return {
		block: true,
		reason: [
			"Blocked: use Pi's native `read`/`edit` tools instead of shell `cat`/`sed` on files:",
			...Array.from(new Set(suggestions)).map((item) => `- ${item}`),
		].join("\n"),
	};
}

export function isReadOnlyShellCommand(commandLine: string): boolean {
	const segments = parseShellSegments(commandLine);
	if (!segments || segments.length === 0) return false;
	const readCommands = new Set([
		"rg",
		"grep",
		"cat",
		"sed",
		"head",
		"tail",
		"wc",
		"ls",
		"find",
		"fd",
		"tree",
		"jq",
		"sort",
		"uniq",
		"cut",
		"tr",
	]);
	for (const segment of segments) {
		const cmd = segment.tokens[0];
		if (!cmd || !readCommands.has(cmd)) return false;
		if (segment.hasStdoutRedirect) return false;
		if (cmd === "sed" && parseSed(segment.tokens.slice(1)).isInPlace) return false;
	}
	return true;
}
