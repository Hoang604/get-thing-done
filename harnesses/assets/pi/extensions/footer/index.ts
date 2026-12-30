import { isAbsolute, relative, resolve, sep } from "node:path";
import type { Usage } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { truncateToWidth, visibleWidth } from "@earendil-works/pi-tui";

interface UsageTotals {
	input: number;
	output: number;
	cacheRead: number;
	cacheWrite: number;
	cost: number;
}

function createUsageTotals(): UsageTotals {
	return { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0 };
}

function addUsage(totals: UsageTotals, usage: Usage): void {
	totals.input += usage.input;
	totals.output += usage.output;
	totals.cacheRead += usage.cacheRead;
	totals.cacheWrite += usage.cacheWrite;
	totals.cost += usage.cost.total;
}

function formatTokens(count: number): string {
	if (count < 1000) return count.toString();
	if (count < 10000) return `${(count / 1000).toFixed(1)}k`;
	if (count < 1000000) return `${Math.round(count / 1000)}k`;
	if (count < 10000000) return `${(count / 1000000).toFixed(1)}M`;
	return `${Math.round(count / 1000000)}M`;
}

function formatCwdForFooter(cwd: string, home: string | undefined): string {
	if (!home) return cwd;
	const resolvedCwd = resolve(cwd);
	const resolvedHome = resolve(home);
	const relativeToHome = relative(resolvedHome, resolvedCwd);
	const isInsideHome =
		relativeToHome === "" ||
		(relativeToHome !== ".." && !relativeToHome.startsWith(`..${sep}`) && !isAbsolute(relativeToHome));
	if (!isInsideHome) return cwd;
	return relativeToHome === "" ? "~" : `~${sep}${relativeToHome}`;
}

export default function (pi: ExtensionAPI): void {
	pi.on("session_start", (_event, ctx) => {
		if (ctx.mode !== "tui") return;

		ctx.ui.setFooter((tui, theme, footerData) => {
			const unsubscribeBranch = footerData.onBranchChange(() => tui.requestRender());
			let cached:
				| {
						sessionManager: typeof ctx.sessionManager;
						key: string;
						totals: UsageTotals;
						netInput: number;
						cacheHitRate: number | undefined;
				  }
				| undefined;

			return {
				dispose() {
					unsubscribeBranch();
				},
				invalidate() {},
				render(width: number): string[] {
					const sessionId = ctx.sessionManager.getSessionId();
					const leafId = ctx.sessionManager.getLeafId();
					const key = `${sessionId}\0${leafId ?? ""}`;

					if (!cached || cached.sessionManager !== ctx.sessionManager || cached.key !== key) {
						const totals = createUsageTotals();
						let netInput = 0;
						let prevStepInput = 0;
						let prevStepOutput = 0;
						for (const entry of ctx.sessionManager.getEntries()) {
							if (entry.type === "usage") {
								addUsage(totals, entry.usage);
							} else if (entry.type === "message" && entry.message.role === "assistant") {
								const usage = entry.message.usage;
								addUsage(totals, usage);
								const stepInput = usage.input + usage.cacheRead + usage.cacheWrite;
								if (stepInput > 0) {
									if (prevStepInput <= 0) {
										netInput += stepInput;
									} else if (stepInput > prevStepInput) {
										netInput += Math.max(0, stepInput - prevStepInput - prevStepOutput);
									}
									prevStepInput = stepInput;
									prevStepOutput = usage.output;
								}
							} else if (entry.type === "message" && entry.message.role === "toolResult" && entry.message.usage) {
								addUsage(totals, entry.message.usage);
							} else if ((entry.type === "branch_summary" || entry.type === "compaction") && entry.usage) {
								addUsage(totals, entry.usage);
							}
						}
						let cacheReadTotal = 0;
						let baselineTotal = 0;
						let prevStepTokens = 0;
						for (const entry of ctx.sessionManager.getBranch()) {
							if (entry.type === "compaction" || entry.type === "branch_summary") {
								prevStepTokens = 0;
								continue;
							}
							if (entry.type !== "message" || entry.message.role !== "assistant") continue;
							const usage = entry.message.usage;
							const stepInput = usage.input + usage.cacheRead + usage.cacheWrite;
							if (stepInput <= 0) continue;
							if (prevStepTokens > 0) {
								cacheReadTotal += usage.cacheRead;
								baselineTotal += prevStepTokens;
							}
							prevStepTokens = stepInput + usage.output;
						}
						const cacheHitRate = baselineTotal > 0 ? (cacheReadTotal / baselineTotal) * 100 : undefined;
						cached = { sessionManager: ctx.sessionManager, key, totals, netInput, cacheHitRate };
					}

					const { totals, netInput, cacheHitRate } = cached;
					const usage = ctx.getContextUsage();
					const contextWindow = usage?.contextWindow ?? ctx.model?.contextWindow ?? 0;
					const contextPercent =
						usage?.percent !== null && usage?.percent !== undefined ? `${usage.percent.toFixed(1)}%` : "?";
					const autoCompaction = pi.getSettings().compaction?.enabled ?? true;

					let pwd = formatCwdForFooter(
						ctx.sessionManager.getCwd(),
						process.env.HOME || process.env.USERPROFILE,
					);
					const branch = footerData.getGitBranch();
					if (branch) pwd = `${pwd} (${branch})`;

					const stats = [
						`input ${formatTokens(totals.input)}`,
						`output ${formatTokens(totals.output)}`,
						`cache ${formatTokens(totals.cacheRead)}`,
						cacheHitRate === undefined ? "hit --" : `hit ${cacheHitRate.toFixed(2)}%`,
					];
					if (totals.cacheWrite > 0) stats.push(`write ${formatTokens(totals.cacheWrite)}`);
					stats.push(`cost $${totals.cost.toFixed(3)}`);
					stats.push(`ctx ${contextPercent}/${formatTokens(contextWindow)}${autoCompaction ? " (auto)" : ""}`);
					stats.push(`out/in ${(netInput > 0 ? totals.output / netInput : 0).toFixed(2)}`);

					const model = ctx.model
						? `(${ctx.model.provider}) ${ctx.model.id} • ${ctx.thinkingLevel ?? "off"}`
						: "no-model";
					const left = `${pwd} | ${stats.join("  ")}`;
					const right = model;
					const gap = width - visibleWidth(left) - visibleWidth(right);
					if (gap >= 2) {
						return [theme.fg("dim", left + " ".repeat(gap) + right)];
					}
					const minGap = 2;
					const rightClipped = truncateToWidth(right, Math.max(0, width - minGap), "…");
					const leftMax = Math.max(0, width - visibleWidth(rightClipped) - minGap);
					if (leftMax > 0) {
						const leftClipped = truncateToWidth(left, leftMax, "…");
						const pad = " ".repeat(
							Math.max(minGap, width - visibleWidth(leftClipped) - visibleWidth(rightClipped)),
						);
						return [theme.fg("dim", truncateToWidth(leftClipped + pad + rightClipped, width, "…"))];
					}
					return [theme.fg("dim", truncateToWidth(right, width, "…"))];
				},
			};
		});
	});
}
