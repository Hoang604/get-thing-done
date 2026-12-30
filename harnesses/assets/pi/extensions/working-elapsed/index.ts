import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function formatElapsed(ms: number): string {
	const totalSeconds = Math.floor(ms / 1000);
	const seconds = totalSeconds % 60;
	const minutes = Math.floor(totalSeconds / 60);
	return minutes > 0 ? `${minutes}m${seconds}s` : `${seconds}s`;
}

export default function workingElapsedExtension(pi: ExtensionAPI): void {
	let startedAt: number | null = null;
	let timer: ReturnType<typeof setInterval> | null = null;

	const stop = (): void => {
		if (timer !== null) {
			clearInterval(timer);
			timer = null;
		}
		startedAt = null;
	};

	pi.on("agent_start", async (_event, ctx) => {
		stop();
		const start = Date.now();
		startedAt = start;
		const update = (): void => {
			if (startedAt !== start) return;
			ctx.ui.setWorkingMessage(`Working ${formatElapsed(Date.now() - start)}`);
		};
		update();
		timer = setInterval(update, 1000);
	});

	pi.on("agent_settled", async (_event, ctx) => {
		stop();
		ctx.ui.setWorkingMessage();
	});

	pi.on("session_shutdown", () => {
		stop();
	});
}
