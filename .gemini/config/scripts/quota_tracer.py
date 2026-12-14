#!/usr/bin/env python3
"""Persistent Gemini quota-to-USD tracer and diagnostic CLI (`quota-trace`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

# Ensure sibling `quota_trace` package resolves through symlinks and importlib loaders.
_SCRIPT_DIR: str = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from quota_trace.intervals import build_intervals
from quota_trace.reports import build_reports
from quota_trace.models import (
    BUILTIN_SUBAGENT_TYPES,
    DEFAULT_BRAIN_DIR,
    DEFAULT_DB_PATH,
    FRACTION_EPSILON,
    GEMINI_BUCKETS,
    MIN_RELIABLE_DELTA_PCT,
    RESET_TIME_JITTER_SECONDS,
    SUBAGENT_LOG_INTERVAL_SECONDS,
    AgentSpendRow,
    AnomalyRecord,
    BucketReport,
    DistributionStats,
    FactorRow,
    IngestPayload,
    ModelPricing,
    QuantizationSummary,
    QuotaInterval,
    QuotaReading,
    SubagentMultiplierSummary,
    SyncSummary,
    TokenUsage,
    WindowReconciliation,
    classify_model_family,
    compute_step_cost_breakdown,
    compute_step_cost_usd,
    lookup_gemini_pricing,
    parse_ingest_payload,
    parse_since_arg,
)
from quota_trace.render import export_intervals, render_text_report
from quota_trace.storage import clear_trace_data, ingest_payload
from quota_trace.transcripts import sync_transcripts

__all__ = [
    "BUILTIN_SUBAGENT_TYPES",
    "DEFAULT_BRAIN_DIR",
    "DEFAULT_DB_PATH",
    "FRACTION_EPSILON",
    "GEMINI_BUCKETS",
    "MIN_RELIABLE_DELTA_PCT",
    "RESET_TIME_JITTER_SECONDS",
    "SUBAGENT_LOG_INTERVAL_SECONDS",
    "AgentSpendRow",
    "AnomalyRecord",
    "BucketReport",
    "DistributionStats",
    "FactorRow",
    "IngestPayload",
    "ModelPricing",
    "QuantizationSummary",
    "QuotaInterval",
    "QuotaReading",
    "SubagentMultiplierSummary",
    "SyncSummary",
    "TokenUsage",
    "WindowReconciliation",
    "build_intervals",
    "build_reports",
    "classify_model_family",
    "clear_trace_data",
    "compute_step_cost_breakdown",
    "compute_step_cost_usd",
    "export_intervals",
    "ingest_payload",
    "lookup_gemini_pricing",
    "main",
    "parse_ingest_payload",
    "parse_since_arg",
    "render_text_report",
    "sync_transcripts",
]


def _cmd_ingest(db_path: Path) -> int:
    try:
        raw_text: str = sys.stdin.read()
        if not raw_text.strip():
            return 0
        raw_obj: object = json.loads(raw_text)
        payload: IngestPayload = parse_ingest_payload(raw_obj)
        ingest_payload(
            payload,
            db_path=db_path,
        )
    except Exception:
        # Passive background ingestion must never disrupt statusline rendering.
        return 0
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quota-trace",
        description="Analyze Gemini 5h/weekly quota burn vs API token USD.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="report",
        choices=("report", "sync", "ingest", "clear"),
        help="Subcommand: report (default), sync (import subagent transcripts), ingest (stdin JSON), or clear (delete trace DB).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite trace database path (default: {DEFAULT_DB_PATH}).",
    )
    parser.add_argument(
        "--brain-dir",
        type=Path,
        default=DEFAULT_BRAIN_DIR,
        help=f"Antigravity CLI brain directory for subagent transcript sync (default: {DEFAULT_BRAIN_DIR}).",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip automatic subagent transcript sync before building the report.",
    )
    parser.add_argument(
        "--include-untracked",
        action="store_true",
        help="Single-account machines only: also import brain transcripts not seen on statusline.",
    )
    parser.add_argument(
        "--window",
        choices=("5h", "weekly", "both"),
        default="both",
        help="Quota bucket window to report (default: both).",
    )
    parser.add_argument("--model", type=str, default=None, help="Filter by model substring.")
    parser.add_argument("--email", type=str, default=None, help="Filter by account email.")
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Filter start time (e.g. 24h, 7d, 2w, or YYYY-MM-DD).",
    )
    parser.add_argument(
        "--include-confounded",
        action="store_true",
        help="Include confounded intervals in $/1%% statistics and factor breakdowns.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show full diagnostic report instead of the minimal per-model API USD estimate.",
    )
    parser.add_argument(
        "--export",
        choices=("json", "csv"),
        default=None,
        help="Export raw intervals and report as json or csv.",
    )
    parser.add_argument(
        "--export-path",
        type=Path,
        default=None,
        help="Write --export output to file instead of stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser: argparse.ArgumentParser = _build_arg_parser()
    args: argparse.Namespace = parser.parse_args(argv)

    if args.command == "ingest":
        return _cmd_ingest(args.db)

    if args.command == "clear":
        clear_trace_data(args.db)
        print(f"Cleared quota trace database at {args.db}")
        return 0

    if args.command == "sync":
        summary: SyncSummary = sync_transcripts(
            db_path=args.db,
            brain_dir=args.brain_dir,
            include_untracked=args.include_untracked,
        )
        print(
            f"Synced transcripts: parents_scanned={summary.scanned_parents}, "
            f"new_subagents={summary.discovered_subagents}, "
            f"convs_updated={summary.synced_conversations}, "
            f"steps_upserted={summary.synced_steps}"
        )
        if summary.skipped_untracked_multi_account:
            print(
                "Note: skipped --include-untracked because DB contains multiple accounts "
                "(transcripts do not carry email)."
            )
        return 0

    if not args.no_sync:
        sync_transcripts(
            db_path=args.db,
            brain_dir=args.brain_dir,
            include_untracked=args.include_untracked,
        )

    since_ts: float | None = (
        parse_since_arg(args.since) if args.since is not None else None
    )
    if args.window == "5h":
        selected_buckets: tuple[str, ...] = ("gemini-5h",)
    elif args.window == "weekly":
        selected_buckets = ("gemini-weekly",)
    else:
        selected_buckets = GEMINI_BUCKETS

    reports, intervals = build_reports(
        db_path=args.db,
        email_filter=args.email,
        model_filter=args.model,
        buckets=selected_buckets,
        since_ts=since_ts,
        include_confounded=args.include_confounded,
    )

    if args.export is not None:
        exported: str = export_intervals(intervals, reports, args.export)
        if args.export_path is not None:
            args.export_path.parent.mkdir(parents=True, exist_ok=True)
            args.export_path.write_text(exported, encoding="utf-8")
            print(f"Exported {len(intervals)} intervals to {args.export_path}")
        else:
            print(exported)
        return 0

    print(
        render_text_report(
            reports,
            include_confounded=args.include_confounded,
            verbose=args.verbose,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
