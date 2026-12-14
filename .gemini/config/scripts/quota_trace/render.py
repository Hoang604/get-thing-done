"""Text, compact table, JSON, and CSV rendering for quota trace reports."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Sequence

from .models import (
    BucketReport,
    DistributionStats,
    FactorRow,
    QuantizationSummary,
    QuotaInterval,
    SubagentMultiplierSummary,
)


def _stability_label(cv_pct: float | None) -> str:
    if cv_pct is None:
        return "insufficient samples (n<2)"
    if cv_pct < 15.0:
        return f"linear / stable (CV={cv_pct:.1f}%)"
    if cv_pct < 35.0:
        return f"moderate variance (CV={cv_pct:.1f}%)"
    return f"high variance / non-linear (CV={cv_pct:.1f}%)"


def _fmt_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths: list[int] = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))
    header_line: str = " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_line: str = "-+-".join("-" * w for w in widths)
    out: list[str] = [header_line, sep_line]
    for row in rows:
        out.append(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return out


def _compact_bucket_header(bucket: str) -> str:
    if bucket == "gemini-5h":
        return "5h API USD"
    if bucket == "gemini-weekly":
        return "Weekly API USD"
    return f"{bucket} API USD"


def _bucket_sort_key(bucket: str) -> tuple[int, str]:
    if bucket == "gemini-5h":
        return (0, bucket)
    if bucket == "gemini-weekly":
        return (1, bucket)
    return (2, bucket)


def _render_compact_report(
    reports: Sequence[BucketReport], include_confounded: bool = False
) -> str:
    by_account: dict[tuple[str, str], list[BucketReport]] = {}
    for rep in reports:
        by_account.setdefault((rep.email, rep.plan_tier), []).append(rep)

    lines: list[str] = []
    mode_tag: str = " [incl. confounded]" if include_confounded else ""

    for idx, ((email, plan_tier), acct_reports) in enumerate(by_account.items()):
        if idx > 0:
            lines.append("")
        tier_part: str = f" ({plan_tier})" if plan_tier else ""
        lines.append(f"{email}{tier_part}{mode_tag}")

        ordered_reports: list[BucketReport] = sorted(
            acct_reports, key=lambda r: _bucket_sort_key(r.bucket)
        )
        buckets: list[str] = [r.bucket for r in ordered_reports]

        model_rows: dict[str, dict[str, FactorRow]] = {}
        model_counts: dict[str, int] = {}
        for rep in ordered_reports:
            for row in rep.factor_breakdowns["Model"]:
                if row.label == "<none>":
                    continue
                model_rows.setdefault(row.label, {})[rep.bucket] = row
                model_counts[row.label] = model_counts.get(row.label, 0) + row.count

        if not model_rows:
            has_confounded: bool = any(r.confounded_intervals > 0 for r in ordered_reports)
            if not include_confounded and has_confounded:
                lines.append(
                    "  No clean priced model intervals yet (use --include-confounded or --verbose)."
                )
            else:
                lines.append("  No priced model intervals yet.")
            continue

        sorted_models: list[str] = sorted(
            model_rows.keys(),
            key=lambda m: (
                1 if (m.startswith("<") and m.endswith(">")) else 0,
                -model_counts[m],
                m,
            ),
        )
        headers: list[str] = ["Model", *(_compact_bucket_header(b) for b in buckets)]
        tbl_rows: list[list[str]] = []
        for model_name in sorted_models:
            per_bucket: dict[str, FactorRow] = model_rows[model_name]
            cells: list[str] = [model_name]
            for b in buckets:
                if b in per_bucket:
                    row = per_bucket[b]
                    cells.append(f"~${row.median_usd_per_pct * 100.0:.2f} (n={row.count})")
                else:
                    cells.append("-")
            tbl_rows.append(cells)

        lines.extend(_fmt_table(headers, tbl_rows))

    return "\n".join(lines)


def render_text_report(
    reports: Sequence[BucketReport],
    include_confounded: bool = False,
    verbose: bool = False,
) -> str:
    if not reports:
        return "No Gemini quota trace data found matching the filters."
    if not verbose:
        return _render_compact_report(reports, include_confounded=include_confounded)

    lines: list[str] = []
    mode_str: str = (
        "ALL priced intervals (incl. confounded)"
        if include_confounded
        else "CLEAN intervals only"
    )
    lines.append(f"Gemini Quota-to-USD Trace Report [{mode_str}]")
    lines.append("=" * 72)

    for rep in reports:
        tier_part: str = f" ({rep.plan_tier})" if rep.plan_tier else ""
        lines.append("")
        lines.append(f"Account: {rep.email}{tier_part}  |  Bucket: {rep.bucket}")
        lines.append(
            f"Intervals: total={rep.total_intervals}, clean={rep.clean_intervals}, "
            f"confounded={rep.confounded_intervals}, unpriced={rep.unpriced_intervals}"
        )

        if rep.usd_per_pct_stats is not None:
            u: DistributionStats = rep.usd_per_pct_stats
            lines.append(
                f"  $/1% quota  (n={u.count}): median=${u.median:.4f} | mean=${u.mean:.4f} | "
                f"p10-p90=${u.p10:.4f}-${u.p90:.4f} | min-max=${u.min_val:.4f}-${u.max_val:.4f} | "
                f"{_stability_label(u.cv_pct)}"
            )
            lines.append(
                f"  Implied 100% bucket value (from median): ~${u.median * 100:.2f}"
            )
        else:
            lines.append("  $/1% quota: no priced intervals available yet.")

        if rep.tokens_per_pct_stats is not None:
            t: DistributionStats = rep.tokens_per_pct_stats
            lines.append(
                f"  tokens/1%   (n={t.count}): median={t.median:,.0f} | "
                f"p10-p90={t.p10:,.0f}-{t.p90:,.0f} | min-max={t.min_val:,.0f}-{t.max_val:,.0f}"
            )

        q: QuantizationSummary = rep.quantization
        if q.sample_count > 0 and q.min_delta_pct is not None and q.median_delta_pct is not None:
            top_str: str = ", ".join(f"{step:.4f}% (x{cnt})" for step, cnt in q.top_steps)
            lines.append(
                f"  Step granularity: min Δ={q.min_delta_pct:.4f}% | median Δ={q.median_delta_pct:.4f}% | "
                f"distinct={q.distinct_rounded_steps}/{q.sample_count} | top: {top_str}"
            )

        for factor_name, factor_rows in rep.factor_breakdowns.items():
            if not factor_rows:
                continue
            lines.append(f"\n  Breakdown by {factor_name}:")
            tbl_rows: list[list[str]] = [
                [
                    r.label,
                    str(r.count),
                    f"${r.median_usd_per_pct:.4f}",
                    f"${r.p10_usd_per_pct:.4f}-${r.p90_usd_per_pct:.4f}",
                    f"{r.median_tokens_per_pct:,.0f}",
                    f"{r.total_delta_pct:.3f}%",
                    f"${r.total_cost_usd:.4f}",
                ]
                for r in factor_rows
            ]
            for tl in _fmt_table(
                ["Group", "n", "Med $/1%", "p10-p90 $/1%", "Med tok/1%", "Σ Δ%", "Σ USD"],
                tbl_rows,
            ):
                lines.append("    " + tl)

        if rep.windows:
            has_untracked: bool = any(
                w.untracked_cost_usd > 0.0 for w in rep.windows[-10:]
            )
            lines.append(
                "\n  Window Reconciliation (local machine main + synced subagents vs account quota drop):"
            )
            w_rows: list[list[str]] = [
                [
                    w.window_reset_time,
                    f"{w.start_fraction * 100:.2f}%->{w.end_fraction * 100:.2f}%",
                    f"{w.total_delta_pct:.3f}%",
                    f"${w.total_cost_usd:.2f} (${w.input_cost_usd:.2f}/${w.cache_cost_usd:.2f}/${w.output_cost_usd:.2f})",
                    (
                        f"${w.main_cost_usd:.2f}/${w.custom_sub_cost_usd:.2f}/${w.builtin_sub_cost_usd:.2f}/${w.untracked_cost_usd:.2f}"
                        if has_untracked
                        else f"${w.main_cost_usd:.2f}/${w.custom_sub_cost_usd:.2f}/${w.builtin_sub_cost_usd:.2f}"
                    ),
                    f"${w.window_usd_per_pct:.3f}" if w.window_usd_per_pct is not None else "n/a",
                    f"${w.window_non_cache_usd_per_pct:.3f}"
                    if w.window_non_cache_usd_per_pct is not None
                    else "n/a",
                ]
                for w in rep.windows[-10:]
            ]
            for tl in _fmt_table(
                [
                    "Window Reset",
                    "Quota",
                    "Σ Δ%",
                    "Σ USD (In/Cache/Out)",
                    "Main/CSub/BSub/Oth" if has_untracked else "Main/CSub/BSub",
                    "Win $/1%",
                    "(In+Out)/1%",
                ],
                w_rows,
            ):
                lines.append("    " + tl)

        if rep.agent_spend:
            tot_agent_usd: float = sum(r.total_cost_usd for r in rep.agent_spend)
            lines.append("\n  Spend by Agent Source (separated In / Cache / Out):")
            a_rows: list[list[str]] = [
                [
                    r.label,
                    str(r.step_count),
                    f"{r.input_tokens:,} (${r.input_cost_usd:.3f})",
                    f"{r.cache_read_tokens:,} (${r.cache_cost_usd:.3f})",
                    f"{r.output_tokens:,} (${r.output_cost_usd:.3f})",
                    f"${r.total_cost_usd:.3f}",
                    f"{(r.total_cost_usd / tot_agent_usd * 100.0):.1f}%"
                    if tot_agent_usd > 0.0
                    else "0.0%",
                ]
                for r in rep.agent_spend
            ]
            for tl in _fmt_table(
                ["Source", "Steps", "Input (tok / $)", "Cache (tok / $)", "Output (tok / $)", "Σ USD", "Share"],
                a_rows,
            ):
                lines.append("    " + tl)

        if rep.agent_type_spend:
            lines.append("\n  Subagent Breakdown by TypeName:")
            st_rows: list[list[str]] = [
                [
                    r.label,
                    r.agent_kind,
                    str(r.step_count),
                    f"${r.input_cost_usd:.3f}",
                    f"${r.cache_cost_usd:.3f}",
                    f"${r.output_cost_usd:.3f}",
                    f"${r.total_cost_usd:.3f}",
                ]
                for r in rep.agent_type_spend
            ]
            for tl in _fmt_table(
                ["TypeName", "Kind", "Steps", "In $", "Cache $", "Out $", "Σ USD"],
                st_rows,
            ):
                lines.append("    " + tl)

        if rep.subagent_multiplier is not None:
            sm: SubagentMultiplierSummary = rep.subagent_multiplier
            lines.append("\n  Custom Subagent Multiplier Check (same-window paired, parallel-safe):")
            lines.append(f"    Verdict: {sm.verdict}")
            if sm.windows_used > 0 and sm.baseline_usd_per_pct is not None:
                k_tot_s: str = (
                    f"{sm.implied_k_total:.2f}x"
                    if sm.implied_k_total is not None
                    else "n/a"
                )
                k_nc_s: str = (
                    f"{sm.implied_k_non_cache:.2f}x"
                    if sm.implied_k_non_cache is not None
                    else "n/a"
                )
                exp1_s: str = (
                    f"{sm.expected_delta_1x:.3f}%"
                    if sm.expected_delta_1x is not None
                    else "n/a"
                )
                exp4_s: str = (
                    f"{sm.expected_delta_4x:.3f}%"
                    if sm.expected_delta_4x is not None
                    else "n/a"
                )
                base_nc_s: str = (
                    f"${sm.baseline_non_cache_usd_per_pct:.3f}/1%"
                    if sm.baseline_non_cache_usd_per_pct is not None
                    else "n/a"
                )
                lines.append(
                    f"    Paired windows={sm.windows_used} | median baseline (no custom sub, n={sm.baseline_intervals}): "
                    f"${sm.baseline_usd_per_pct:.3f}/1% (in+out={base_nc_s})"
                )
                lines.append(
                    f"    Custom-sub phases: custom_sub=${sm.custom_sub_usd:.2f} + other=${sm.other_usd_in_custom_phases:.2f} | "
                    f"actual Δ={sm.custom_phase_delta_pct:.3f}% vs expected(1x={exp1_s}, 4x={exp4_s})"
                )
                lines.append(
                    f"    Implied custom_sub multiplier: k(total USD)={k_tot_s} | k(in+out USD)={k_nc_s}"
                )
            else:
                lines.append(
                    f"    Observed custom_sub=${sm.custom_sub_usd:.2f} across {sm.custom_sub_intervals} intervals, "
                    "but no paired non-custom baseline intervals in the same reset window yet."
                )

        if rep.anomalies:
            lines.append(f"\n  Anomalies ({len(rep.anomalies)}):")
            for a in rep.anomalies[-10:]:
                ts_s: str = datetime.fromtimestamp(a.ts, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S UTC"
                )
                lines.append(
                    f"    - [{a.kind}] {ts_s} | {a.model_label} | Δ={a.delta_pct:.4f}% | {a.detail}"
                )

    return "\n".join(lines)


def export_intervals(
    intervals: Sequence[QuotaInterval],
    reports: Sequence[BucketReport],
    fmt: str,
) -> str:
    if fmt == "json":
        payload: dict[str, object] = {
            "reports": [asdict(r) for r in reports],
            "intervals": [asdict(iv) for iv in intervals],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)
    if fmt == "csv":
        buf = io.StringIO()
        fieldnames: list[str] = [
            "email",
            "plan_tier",
            "bucket",
            "window_reset_time",
            "start_ts",
            "end_ts",
            "start_fraction",
            "end_fraction",
            "delta_pct",
            "step_count",
            "model_label",
            "effort_label",
            "exceeds_200k_label",
            "input_tokens",
            "cache_read_tokens",
            "cache_create_tokens",
            "output_tokens",
            "total_tokens",
            "cost_usd",
            "input_cost_usd",
            "cache_cost_usd",
            "output_cost_usd",
            "non_cache_cost_usd",
            "usd_per_pct",
            "non_cache_usd_per_pct",
            "main_cost_usd",
            "custom_sub_cost_usd",
            "builtin_sub_cost_usd",
            "untracked_cost_usd",
            "custom_sub_share",
            "tokens_per_pct",
            "cache_ratio",
            "output_ratio",
            "quota_zone",
            "is_clean",
            "confounders",
            "unpriced_models",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for iv in intervals:
            writer.writerow(
                {
                    "email": iv.email,
                    "plan_tier": iv.plan_tier,
                    "bucket": iv.bucket,
                    "window_reset_time": iv.window_reset_time,
                    "start_ts": f"{iv.start_ts:.3f}",
                    "end_ts": f"{iv.end_ts:.3f}",
                    "start_fraction": f"{iv.start_fraction:.7f}",
                    "end_fraction": f"{iv.end_fraction:.7f}",
                    "delta_pct": f"{iv.delta_pct:.6f}",
                    "step_count": iv.step_count,
                    "model_label": iv.model_label,
                    "effort_label": iv.effort_label,
                    "exceeds_200k_label": iv.exceeds_200k_label,
                    "input_tokens": iv.input_tokens,
                    "cache_read_tokens": iv.cache_read_tokens,
                    "cache_create_tokens": iv.cache_create_tokens,
                    "output_tokens": iv.output_tokens,
                    "total_tokens": iv.total_tokens,
                    "cost_usd": f"{iv.cost_usd:.6f}" if iv.cost_usd is not None else "",
                    "input_cost_usd": (
                        f"{iv.input_cost_usd:.6f}"
                        if iv.input_cost_usd is not None
                        else ""
                    ),
                    "cache_cost_usd": (
                        f"{iv.cache_cost_usd:.6f}"
                        if iv.cache_cost_usd is not None
                        else ""
                    ),
                    "output_cost_usd": (
                        f"{iv.output_cost_usd:.6f}"
                        if iv.output_cost_usd is not None
                        else ""
                    ),
                    "non_cache_cost_usd": (
                        f"{iv.non_cache_cost_usd:.6f}"
                        if iv.non_cache_cost_usd is not None
                        else ""
                    ),
                    "usd_per_pct": (
                        f"{iv.usd_per_pct:.6f}" if iv.usd_per_pct is not None else ""
                    ),
                    "non_cache_usd_per_pct": (
                        f"{iv.non_cache_usd_per_pct:.6f}"
                        if iv.non_cache_usd_per_pct is not None
                        else ""
                    ),
                    "main_cost_usd": f"{iv.main_cost_usd:.6f}",
                    "custom_sub_cost_usd": f"{iv.custom_sub_cost_usd:.6f}",
                    "builtin_sub_cost_usd": f"{iv.builtin_sub_cost_usd:.6f}",
                    "untracked_cost_usd": f"{iv.untracked_cost_usd:.6f}",
                    "custom_sub_share": f"{iv.custom_sub_share:.4f}",
                    "tokens_per_pct": f"{iv.tokens_per_pct:.2f}",
                    "cache_ratio": f"{iv.cache_ratio:.4f}",
                    "output_ratio": f"{iv.output_ratio:.4f}",
                    "quota_zone": iv.quota_zone,
                    "is_clean": "true" if iv.is_clean else "false",
                    "confounders": ";".join(iv.confounders),
                    "unpriced_models": ";".join(iv.unpriced_models),
                }
            )
        return buf.getvalue()
    raise ValueError(f"unsupported export format: {fmt}")
