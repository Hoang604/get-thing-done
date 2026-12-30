#!/usr/bin/env node
import { formatReport, formatSummary, parseReportArgs, runReport, usageText } from "./report.ts";

function errorMessage(error: unknown): string {
	return error instanceof Error ? error.message : String(error);
}

try {
	const options = parseReportArgs(process.argv.slice(2));
	if (options.help) {
		console.log(usageText());
	} else {
		const result = runReport(options);
		if (options.json) console.log(JSON.stringify(result, null, 2));
		else if (options.summaryOnly) console.log(formatSummary(result));
		else console.log(formatReport(result));
	}
} catch (error) {
	console.error(`pi-usage-report: ${errorMessage(error)}`);
	console.error(usageText());
	process.exit(1);
}
