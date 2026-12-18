/**
 * Ask Question Tool - structured user selection UI.
 *
 * Renders one or more questions as selectable options in the TUI instead of
 * printing them as chat text. Multiple questions use tabs; questions flagged
 * `is_multi_select: true` allow toggling multiple options.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import {
	Editor,
	type EditorTheme,
	Key,
	matchesKey,
	Text,
	visibleWidth,
	wrapTextWithAnsi,
} from "@earendil-works/pi-tui";
import { Type } from "typebox";

interface QuestionOption {
	label: string;
	description?: string;
}

type DisplayOption = QuestionOption & { isOther?: boolean };

interface AskQuestionItem {
	header: string;
	prompt: string;
	options: QuestionOption[];
	isMultiSelect: boolean;
}

interface SelectedItem {
	label: string;
	// 1-based option number for options selected from the list; absent for free-text answers.
	index?: number;
	wasCustom: boolean;
}

interface Answer {
	question: string;
	header: string;
	isMultiSelect: boolean;
	items: SelectedItem[];
}

interface AskQuestionResult {
	cancelled: boolean;
	questions: { header: string; question: string; isMultiSelect: boolean }[];
	answers: Answer[];
}

const OptionSchema = Type.Object({
	label: Type.String({ description: "Option label shown to the user and returned when selected" }),
	description: Type.Optional(
		Type.String({ description: "Optional consequence or context shown below the label" }),
	),
});

const QuestionSchema = Type.Object({
	header: Type.Optional(
		Type.String({ description: "Short optional tab label when asking multiple questions" }),
	),
	question: Type.String({ description: "Question text shown to the user" }),
	options: Type.Array(Type.Union([Type.String(), OptionSchema]), {
		description: "Selectable options; either strings or objects with `label` and optional `description`",
	}),
	is_multi_select: Type.Optional(
		Type.Boolean({ description: "Allow selecting multiple options (default false)" }),
	),
});

const AskQuestionParams = Type.Object({
	questions: Type.Array(QuestionSchema, {
		minItems: 1,
		description: "One or more questions to ask; multiple questions render as tabs",
	}),
});

function normalizeOptions(raw: unknown): QuestionOption[] {
	if (!Array.isArray(raw)) return [];
	const options: QuestionOption[] = [];
	for (const entry of raw) {
		if (typeof entry === "string") {
			const label = entry.trim();
			if (label) options.push({ label });
			continue;
		}
		if (typeof entry === "object" && entry !== null) {
			const record = entry as Record<string, unknown>;
			const label = typeof record.label === "string" ? record.label.trim() : "";
			if (!label) continue;
			const description =
				typeof record.description === "string" && record.description.trim()
					? record.description.trim()
					: undefined;
			options.push(description ? { label, description } : { label });
		}
	}
	return options;
}

function errorResult(message: string): {
	content: { type: "text"; text: string }[];
	details: AskQuestionResult;
} {
	return {
		content: [{ type: "text", text: message }],
		details: { cancelled: true, questions: [], answers: [] },
	};
}

function formatSelection(items: SelectedItem[]): string {
	return items
		.map((item) => {
			if (item.wasCustom) return `user wrote: ${item.label}`;
			return item.index !== undefined ? `${item.index}. ${item.label}` : item.label;
		})
		.join(", ");
}

export default function askQuestion(pi: ExtensionAPI) {
	pi.registerTool({
		name: "ask_question",
		label: "Ask Question",
		description:
			"Ask the user one or more structured questions with selectable options. Multiple questions render as tabs; set is_multi_select: true to allow selecting multiple options for a question. Use this tool when a user request leaves unsettled which targets or changes belong in scope, before inspecting or changing files, then act only on the confirmed scope. Prerequisites required to fulfill a settled request stay in scope without asking.",
		parameters: AskQuestionParams,
		executionMode: "sequential",

		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			if (ctx.mode !== "tui") {
				return errorResult("Error: ask_question requires an interactive TUI session");
			}

			const rawQuestions = Array.isArray(params.questions) ? params.questions : [];
			if (rawQuestions.length === 0) {
				return errorResult("Error: ask_question requires at least one question");
			}

			const questions: AskQuestionItem[] = [];
			for (let i = 0; i < rawQuestions.length; i++) {
				const raw = rawQuestions[i];
				const prompt = typeof raw.question === "string" ? raw.question.trim() : "";
				if (!prompt) {
					return errorResult(`Error: question ${i + 1} has no question text`);
				}
				const options = normalizeOptions(raw.options);
				if (options.length === 0) {
					return errorResult(`Error: question ${i + 1} has no options`);
				}
				const header =
					typeof raw.header === "string" && raw.header.trim() ? raw.header.trim() : `Q${i + 1}`;
				questions.push({
					header,
					prompt,
					options,
					isMultiSelect: raw.is_multi_select === true,
				});
			}

			const hasMultiSelect = questions.some((q) => q.isMultiSelect);
			const usesTabs = questions.length > 1 || hasMultiSelect;
			const totalTabs = usesTabs ? questions.length + 1 : 1;
			const questionSummaries = questions.map((q) => ({
				header: q.header,
				question: q.prompt,
				isMultiSelect: q.isMultiSelect,
			}));

			const result = await ctx.ui.custom<AskQuestionResult | null>((tui, theme, _kb, done) => {
				let currentTab = 0;
				let optionIndex = 0;
				let inputMode = false;
				let inputQuestionIndex: number | null = null;
				let cachedLines: string[] | undefined;

				const answers = new Map<number, Answer>();
				const multiSelections = new Map<number, Set<number>>();
				const multiCustom = new Map<number, string[]>();

				const editorTheme: EditorTheme = {
					borderColor: (s) => theme.fg("accent", s),
					selectList: {
						selectedPrefix: (t) => theme.fg("accent", t),
						selectedText: (t) => theme.fg("accent", t),
						description: (t) => theme.fg("muted", t),
						scrollInfo: (t) => theme.fg("dim", t),
						noMatch: (t) => theme.fg("warning", t),
					},
				};
				const editor = new Editor(tui, editorTheme);

				function refresh() {
					cachedLines = undefined;
					tui.requestRender();
				}

				function optionsFor(question: AskQuestionItem): DisplayOption[] {
					return [...question.options, { label: "Type something.", isOther: true }];
				}

				function allAnswered(): boolean {
					return questions.every((_q, i) => answers.has(i));
				}

				function saveSingleAnswer(qIndex: number, item: SelectedItem) {
					const q = questions[qIndex];
					answers.set(qIndex, {
						question: q.prompt,
						header: q.header,
						isMultiSelect: false,
						items: [item],
					});
				}

				function updateMultiAnswer(qIndex: number) {
					const q = questions[qIndex];
					const selected = multiSelections.get(qIndex) ?? new Set<number>();
					const custom = multiCustom.get(qIndex) ?? [];
					const items: SelectedItem[] = [];
					for (const idx of Array.from(selected).sort((a, b) => a - b)) {
						const option = q.options[idx];
						if (option) items.push({ label: option.label, index: idx + 1, wasCustom: false });
					}
					for (const text of custom) {
						items.push({ label: text, wasCustom: true });
					}
					if (items.length > 0) {
						answers.set(qIndex, {
							question: q.prompt,
							header: q.header,
							isMultiSelect: true,
							items,
						});
					} else {
						answers.delete(qIndex);
					}
				}

				function submit(cancelled: boolean) {
					const orderedAnswers: Answer[] = [];
					for (let i = 0; i < questions.length; i++) {
						const answer = answers.get(i);
						if (answer) orderedAnswers.push(answer);
					}
					done({ cancelled, questions: questionSummaries, answers: orderedAnswers });
				}

				function advanceAfterAnswer(qIndex: number) {
					if (!usesTabs) {
						submit(false);
						return;
					}
					currentTab = qIndex < questions.length - 1 ? qIndex + 1 : questions.length;
					optionIndex = 0;
					refresh();
				}

				editor.onSubmit = (value) => {
					if (inputQuestionIndex === null) return;
					const qIndex = inputQuestionIndex;
					const question = questions[qIndex];
					const trimmed = value.trim();
					inputMode = false;
					inputQuestionIndex = null;
					editor.setText("");
					if (!trimmed) {
						refresh();
						return;
					}
					if (question.isMultiSelect) {
						const values = multiCustom.get(qIndex) ?? [];
						values.push(trimmed);
						multiCustom.set(qIndex, values);
						updateMultiAnswer(qIndex);
						refresh();
						return;
					}
					saveSingleAnswer(qIndex, { label: trimmed, wasCustom: true });
					advanceAfterAnswer(qIndex);
				};

				function handleInput(data: string) {
					if (inputMode) {
						if (matchesKey(data, Key.escape)) {
							inputMode = false;
							inputQuestionIndex = null;
							editor.setText("");
							refresh();
							return;
						}
						editor.handleInput(data);
						refresh();
						return;
					}

					if (usesTabs) {
						if (matchesKey(data, Key.tab) || matchesKey(data, Key.right)) {
							currentTab = (currentTab + 1) % totalTabs;
							optionIndex = 0;
							refresh();
							return;
						}
						if (matchesKey(data, Key.shift("tab")) || matchesKey(data, Key.left)) {
							currentTab = (currentTab - 1 + totalTabs) % totalTabs;
							optionIndex = 0;
							refresh();
							return;
						}
					}

					if (usesTabs && currentTab === questions.length) {
						if (matchesKey(data, Key.enter) && allAnswered()) {
							submit(false);
						} else if (matchesKey(data, Key.escape)) {
							submit(true);
						}
						return;
					}

					const question = questions[currentTab];
					if (!question) return;
					const options = optionsFor(question);

					if (matchesKey(data, Key.up)) {
						optionIndex = Math.max(0, optionIndex - 1);
						refresh();
						return;
					}
					if (matchesKey(data, Key.down)) {
						optionIndex = Math.min(options.length - 1, optionIndex + 1);
						refresh();
						return;
					}
					if (matchesKey(data, Key.escape)) {
						submit(true);
						return;
					}

					const option = options[optionIndex];
					if (!option) return;

					if (question.isMultiSelect) {
						if (matchesKey(data, Key.space) || matchesKey(data, Key.enter)) {
							if (option.isOther) {
								inputMode = true;
								inputQuestionIndex = currentTab;
								editor.setText("");
								refresh();
								return;
							}
							const selected = multiSelections.get(currentTab) ?? new Set<number>();
							if (selected.has(optionIndex)) selected.delete(optionIndex);
							else selected.add(optionIndex);
							multiSelections.set(currentTab, selected);
							updateMultiAnswer(currentTab);
							refresh();
						}
						return;
					}

					if (matchesKey(data, Key.enter)) {
						if (option.isOther) {
							inputMode = true;
							inputQuestionIndex = currentTab;
							editor.setText("");
							refresh();
							return;
						}
						saveSingleAnswer(currentTab, {
							label: option.label,
							index: optionIndex + 1,
							wasCustom: false,
						});
						advanceAfterAnswer(currentTab);
					}
				}

				function render(width: number): string[] {
					if (cachedLines) return cachedLines;

					const lines: string[] = [];
					const renderWidth = Math.max(1, width);

					function addWrapped(text: string) {
						lines.push(...wrapTextWithAnsi(text, renderWidth));
					}

					function addWrappedWithPrefix(prefix: string, text: string) {
						const prefixWidth = visibleWidth(prefix);
						if (prefixWidth >= renderWidth) {
							addWrapped(prefix + text);
							return;
						}
						const wrapped = wrapTextWithAnsi(text, renderWidth - prefixWidth);
						const continuationPrefix = " ".repeat(prefixWidth);
						for (let i = 0; i < wrapped.length; i++) {
							lines.push(`${i === 0 ? prefix : continuationPrefix}${wrapped[i]}`);
						}
					}

					lines.push(theme.fg("accent", "─".repeat(renderWidth)));

					if (usesTabs) {
						const tabs: string[] = ["← "];
						for (let i = 0; i < questions.length; i++) {
							const isActive = i === currentTab;
							const isAnswered = answers.has(i);
							const box = isAnswered ? "■" : "□";
							const color = isAnswered ? "success" : "muted";
							const text = ` ${box} ${questions[i].header} `;
							const styled = isActive
								? theme.bg("selectedBg", theme.fg("text", text))
								: theme.fg(color, text);
							tabs.push(`${styled} `);
						}
						const canSubmit = allAnswered();
						const isSubmitTab = currentTab === questions.length;
						const submitText = " ✓ Submit ";
						const submitStyled = isSubmitTab
							? theme.bg("selectedBg", theme.fg("text", submitText))
							: theme.fg(canSubmit ? "success" : "dim", submitText);
						tabs.push(`${submitStyled} →`);
						addWrappedWithPrefix(" ", tabs.join(""));
						lines.push("");
					}

					const question = questions[currentTab];
					const options = question ? optionsFor(question) : [];

					function renderOptions() {
						for (let i = 0; i < options.length; i++) {
							const option = options[i];
							const selected = i === optionIndex;
							const isOther = option.isOther === true;
							const prefix = selected ? theme.fg("accent", "> ") : "  ";
							let marker = "";
							if (question?.isMultiSelect && !isOther) {
								const checked = multiSelections.get(currentTab)?.has(i) === true;
								marker = checked ? "[x] " : "[ ] ";
							}
							const label = `${marker}${i + 1}. ${option.label}${
								isOther && inputMode ? " ✎" : ""
							}`;
							const color = selected || (isOther && inputMode) ? "accent" : "text";
							addWrappedWithPrefix(prefix, theme.fg(color, label));
							if (option.description) {
								addWrappedWithPrefix("     ", theme.fg("muted", option.description));
							}
						}
						if (question?.isMultiSelect) {
							const custom = multiCustom.get(currentTab) ?? [];
							for (const text of custom) {
								addWrappedWithPrefix(
									"  ",
									theme.fg("accent", `[x] (wrote) ${text}`),
								);
							}
						}
					}

					if (inputMode && question) {
						addWrappedWithPrefix(" ", theme.fg("text", question.prompt));
						lines.push("");
						renderOptions();
						lines.push("");
						addWrappedWithPrefix(" ", theme.fg("muted", "Your answer:"));
						for (const line of editor.render(Math.max(1, renderWidth - 2))) {
							lines.push(` ${line}`);
						}
						lines.push("");
						addWrappedWithPrefix(" ", theme.fg("dim", "Enter to submit • Esc to go back"));
					} else if (usesTabs && currentTab === questions.length) {
						addWrappedWithPrefix(" ", theme.fg("accent", theme.bold("Ready to submit")));
						lines.push("");
						for (let i = 0; i < questions.length; i++) {
							const answer = answers.get(i);
							if (answer) {
								const summary = `${theme.fg("muted", `${questions[i].header}: `)}${theme.fg(
									"text",
									formatSelection(answer.items),
								)}`;
								addWrappedWithPrefix(" ", summary);
							}
						}
						lines.push("");
						if (allAnswered()) {
							addWrappedWithPrefix(" ", theme.fg("success", "Press Enter to submit"));
						} else {
							const missing = questions
								.filter((_q, i) => !answers.has(i))
								.map((q) => q.header)
								.join(", ");
							addWrappedWithPrefix(" ", theme.fg("warning", `Unanswered: ${missing}`));
						}
					} else if (question) {
						addWrappedWithPrefix(" ", theme.fg("text", question.prompt));
						lines.push("");
						renderOptions();
					}

					lines.push("");
					if (!inputMode) {
						const multiHint = question?.isMultiSelect
							? "Space/Enter toggle • Tab/→ next • "
							: "";
						const tabsHint = usesTabs ? "Tab/←→ switch tabs • " : "";
						const help = `${tabsHint}${multiHint}↑↓ navigate • Enter select • Esc cancel`;
						addWrappedWithPrefix(" ", theme.fg("dim", help));
					}
					lines.push(theme.fg("accent", "─".repeat(renderWidth)));

					cachedLines = lines;
					return lines;
				}

				return {
					render,
					invalidate: () => {
						cachedLines = undefined;
					},
					handleInput,
				};
			});

			if (!result || result.cancelled) {
				return {
					content: [{ type: "text", text: "User cancelled the selection" }],
					details: {
						cancelled: true,
						questions: questionSummaries,
						answers: [],
					} as AskQuestionResult,
				};
			}

			const answerLines = result.answers.map((answer) => {
				const summary = formatSelection(answer.items);
				return result.questions.length > 1 ? `${answer.header}: ${summary}` : `User selected: ${summary}`;
			});

			return {
				content: [{ type: "text", text: answerLines.join("\n") }],
				details: result,
			};
		},

		renderCall(args, theme, _context) {
			const qs = Array.isArray(args.questions) ? args.questions : [];
			const count = qs.length;
			const headers = qs
				.map((q: { header?: string; question?: string }, i: number) => q?.header || `Q${i + 1}`)
				.join(", ");
			let text =
				theme.fg("toolTitle", theme.bold("ask_question ")) +
				theme.fg("muted", `${count} question${count === 1 ? "" : "s"}`);
			if (count > 1 && headers) {
				text += theme.fg("dim", ` (${headers})`);
			}
			return new Text(text, 0, 0);
		},

		renderResult(result, _options, theme, _context) {
			const details = result.details as AskQuestionResult | undefined;
			if (!details) {
				const text = result.content[0];
				return new Text(text?.type === "text" ? text.text : "", 0, 0);
			}
			if (details.cancelled) {
				return new Text(theme.fg("warning", "Cancelled"), 0, 0);
			}
			const lines = details.answers.map((answer) => {
				const prefix =
					details.questions.length > 1 ? `${theme.fg("accent", answer.header)}: ` : "";
				return `${theme.fg("success", "✓ ")}${prefix}${theme.fg(
					"accent",
					formatSelection(answer.items),
				)}`;
			});
			return new Text(lines.join("\n"), 0, 0);
		},
	});
}
