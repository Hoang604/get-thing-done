import { statSync } from "node:fs";
import { homedir } from "node:os";
import { resolve, sep } from "node:path";

interface ShellSegment {
	tokens: string[];
	pipelineIndex: number;
	writeRedirectTargets: string[];
}

interface GuardSuggestion {
	files: string[];
	source: string;
}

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
			if (c === ">" || c === "<") {
				// Numeric fd prefixes like 2> bind to the redirect instead of becoming command args.
				if (!hadQuote && buf.length > 0 && /^\d+$/.test(buf.join(""))) {
					const fd = buf.join("");
					buf.length = 0;
					if (c === ">" && i + 1 < cmd.length && [">", "&", "|"].includes(cmd[i + 1])) {
						items.push({ kind: "redir", text: fd + cmd.slice(i, i + 2) });
						i += 2;
					} else if (c === "<" && cmd[i + 1] === "&") {
						items.push({ kind: "redir", text: fd + "<&" });
						i += 2;
					} else {
						items.push({ kind: "redir", text: fd + c });
						i += 1;
					}
				}
				break;
			}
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
	let writeRedirectTargets: string[] = [];
	let expectRedirTarget = false;
	let expectWriteTarget = false;
	const envRe = /^[A-Za-z_][A-Za-z0-9_]*=/;
	const flush = (trailingOp: string) => {
		if (tokens.length > 0 || writeRedirectTargets.length > 0) {
			segments.push({
				tokens: [...tokens],
				pipelineIndex,
				writeRedirectTargets: [...writeRedirectTargets],
			});
			if (trailingOp !== "|") pipelineIndex++;
		}
		tokens = [];
		writeRedirectTargets = [];
		expectRedirTarget = false;
		expectWriteTarget = false;
	};
	for (const item of items) {
		if (item.kind === "op") {
			flush(item.text);
			continue;
		}
		if (item.kind === "redir") {
			expectRedirTarget = true;
			expectWriteTarget = item.text.includes(">") && !item.text.endsWith("&");
			continue;
		}
		if (expectRedirTarget) {
			expectRedirTarget = false;
			if (expectWriteTarget) writeRedirectTargets.push(item.text);
			expectWriteTarget = false;
			continue;
		}
		if (tokens.length === 0 && envRe.test(item.text)) continue;
		tokens.push(item.text);
	}
	flush("");
	return segments;
}

function parseSed(args: string[]): { isInPlace: boolean; files: string[] } {
	let isInPlace = false;
	let hasScriptOpt = false;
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
		if (tok === "-e" || tok === "--expression") {
			hasScriptOpt = true;
			idx += 2;
			continue;
		}
		if (tok.startsWith("--expression=")) {
			hasScriptOpt = true;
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
				if (ch === "e") {
					hasScriptOpt = true;
					if (j + 1 >= short.length && idx + 1 < args.length) idx++;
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
	const rawFiles = hasScriptOpt ? positionals : positionals.slice(1);
	return { isInPlace, files: rawFiles.filter((file) => file !== "-") };
}

function formatEditSuggestion(files: string[], source: string): string {
	return files.map((file) => `edit(path="${file}", edits=[...]) instead of ${source}`).join("; ");
}

function isExemptTarget(file: string, cwd: string): boolean {
	const target = resolve(cwd, file);
	return target === "/tmp" || target.startsWith(`/tmp${sep}`) || target === "/dev/null";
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

function sedWriteSuggestion(tokens: string[]): GuardSuggestion | null {
	const parsed = parseSed(tokens.slice(1));
	if (!parsed.isInPlace || parsed.files.length === 0) return null;
	return { files: parsed.files, source: "sed -i" };
}

function pipelineSuggestions(stages: ShellSegment[]): GuardSuggestion[] {
	const suggestions: GuardSuggestion[] = [];
	for (const stage of stages) {
		if (stage.tokens.length === 0) continue;
		const exe = stage.tokens[0];
		if (stage.writeRedirectTargets.length > 0 && (exe === "cat" || exe === "sed")) {
			suggestions.push({ files: stage.writeRedirectTargets, source: `${exe} redirect` });
		}
		if (exe === "sed") {
			const suggestion = sedWriteSuggestion(stage.tokens);
			if (suggestion !== null) suggestions.push(suggestion);
		}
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
			const guardedFiles = suggestion.files.filter((file) => !isExemptTarget(file, currentCwd));
			if (guardedFiles.length === 0) continue;
			suggestions.push(formatEditSuggestion(guardedFiles, suggestion.source));
		}
	}
	if (suggestions.length === 0) return null;
	return {
		block: true,
		reason: [
			"Blocked: use Pi's native `edit` tool instead of shell `cat`/`sed` writes on files:",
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
		if (segment.writeRedirectTargets.length > 0) return false;
		if (cmd === "sed" && parseSed(segment.tokens.slice(1)).isInPlace) return false;
	}
	return true;
}
