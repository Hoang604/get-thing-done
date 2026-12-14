"""Report aggregation, distribution stats, factor breakdowns, subagent multipliers, and anomalies."""

from __future__ import annotations

import math
import sqlite3
import statistics
from pathlib import Path
from typing import Callable, Sequence

from .intervals import (
    MergedStep,
    build_intervals,
    build_known_tier_map,
    load_merged_gemini_steps,
)
from .models import (
    DEFAULT_DB_PATH,
    FRACTION_EPSILON,
    GEMINI_BUCKETS,
    AgentSpendRow,
    AnomalyRecord,
    BucketReport,
    DistributionStats,
    FactorRow,
    ModelPricing,
    QuantizationSummary,
    QuotaInterval,
    SubagentMultiplierSummary,
    compute_step_cost_breakdown,
    lookup_gemini_pricing,
)
from .storage import connect_db


def _cache_ratio_bucket(ratio: float) -> str:
    pct: float = ratio * 100.0
    if pct <= 0.0:
        return "0%"
    if pct < 50.0:
        return "1-50%"
    if pct < 85.0:
        return "50-85%"
    return "85-100%"


def _output_ratio_bucket(ratio: float) -> str:
    pct: float = ratio * 100.0
    if pct < 5.0:
        return "<5%"
    if pct < 20.0:
        return "5-20%"
    if pct < 50.0:
        return "20-50%"
    return ">=50%"


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    n: int = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos: float = (n - 1) * p
    lo: int = math.floor(pos)
    hi: int = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _compute_distribution(values: Sequence[float]) -> DistributionStats | None:
    if not values:
        return None
    ordered: list[float] = sorted(values)
    mean_v: float = statistics.fmean(ordered)
    cv: float | None = None
    if len(ordered) >= 2 and mean_v > 0.0:
        cv = (statistics.stdev(ordered) / mean_v) * 100.0
    return DistributionStats(
        count=len(ordered),
        min_val=ordered[0],
        p10=_percentile(ordered, 0.10),
        median=_percentile(ordered, 0.50),
        mean=mean_v,
        p90=_percentile(ordered, 0.90),
        max_val=ordered[-1],
        cv_pct=cv,
    )


def _build_factor_rows(
    intervals: Sequence[QuotaInterval], key_fn: Callable[[QuotaInterval], str]
) -> tuple[FactorRow, ...]:
    grouped: dict[str, list[QuotaInterval]] = {}
    for iv in intervals:
        if iv.usd_per_pct is None or iv.cost_usd is None:
            continue
        label: str = key_fn(iv)
        grouped.setdefault(label, []).append(iv)

    rows: list[FactorRow] = []
    for label, items in sorted(
        grouped.items(), key=lambda pair: (-len(pair[1]), pair[0])
    ):
        usd_vals: list[float] = sorted(
            iv.usd_per_pct for iv in items if iv.usd_per_pct is not None
        )
        tok_vals: list[float] = sorted(iv.tokens_per_pct for iv in items)
        rows.append(
            FactorRow(
                label=label,
                count=len(items),
                median_usd_per_pct=_percentile(usd_vals, 0.50),
                p10_usd_per_pct=_percentile(usd_vals, 0.10),
                p90_usd_per_pct=_percentile(usd_vals, 0.90),
                median_tokens_per_pct=_percentile(tok_vals, 0.50),
                total_delta_pct=sum(iv.delta_pct for iv in items),
                total_cost_usd=sum(
                    iv.cost_usd for iv in items if iv.cost_usd is not None
                ),
            )
        )
    return tuple(rows)


def _compute_quantization(intervals: Sequence[QuotaInterval]) -> QuantizationSummary:
    deltas: list[float] = sorted(iv.delta_pct for iv in intervals if iv.delta_pct > 0.0)
    if not deltas:
        return QuantizationSummary(
            sample_count=0,
            min_delta_pct=None,
            median_delta_pct=None,
            distinct_rounded_steps=0,
            top_steps=(),
        )
    freq: dict[float, int] = {}
    for d in deltas:
        key: float = round(d, 4)
        freq[key] = freq.get(key, 0) + 1
    top: tuple[tuple[float, int], ...] = tuple(
        sorted(freq.items(), key=lambda item: (-item[1], item[0]))[:5]
    )
    return QuantizationSummary(
        sample_count=len(deltas),
        min_delta_pct=deltas[0],
        median_delta_pct=_percentile(deltas, 0.50),
        distinct_rounded_steps=len(freq),
        top_steps=top,
    )


def _detect_anomalies(
    all_bucket_intervals: Sequence[QuotaInterval],
    analyzed_priced: Sequence[QuotaInterval],
    usd_stats: DistributionStats | None,
) -> tuple[AnomalyRecord, ...]:
    anomalies: list[AnomalyRecord] = []

    for iv in all_bucket_intervals:
        if "zero_observed_usage" in iv.confounders:
            anomalies.append(
                AnomalyRecord(
                    kind="zero_usd_drop",
                    ts=iv.end_ts,
                    bucket=iv.bucket,
                    model_label=iv.model_label,
                    delta_pct=iv.delta_pct,
                    cost_usd=iv.cost_usd,
                    usd_per_pct=iv.usd_per_pct,
                    detail="Quota dropped with 0 observed CLI tokens (external client/IDE or missed tick)",
                )
            )
        if "unpriced_model" in iv.confounders:
            anomalies.append(
                AnomalyRecord(
                    kind="unpriced_model",
                    ts=iv.end_ts,
                    bucket=iv.bucket,
                    model_label=",".join(iv.unpriced_models),
                    delta_pct=iv.delta_pct,
                    cost_usd=None,
                    usd_per_pct=None,
                    detail="Excluded from $/1% stats until model pricing is added",
                )
            )

    if usd_stats is not None and len(analyzed_priced) >= 3 and usd_stats.median > 0.0:
        ordered_vals: list[float] = sorted(
            iv.usd_per_pct for iv in analyzed_priced if iv.usd_per_pct is not None
        )
        q1: float = _percentile(ordered_vals, 0.25)
        q3: float = _percentile(ordered_vals, 0.75)
        iqr: float = q3 - q1
        low_bound: float = min(usd_stats.median * 0.5, q1 - 1.5 * iqr)
        high_bound: float = max(usd_stats.median * 2.0, q3 + 1.5 * iqr)

        # Surface outliers from both analyzed_priced and consensus-excluded intervals.
        seen_ids: set[int] = set()
        candidates_to_check: list[QuotaInterval] = list(analyzed_priced) + [
            iv
            for iv in all_bucket_intervals
            if "external_or_hold_outlier" in iv.confounders
            and iv.usd_per_pct is not None
        ]
        for iv in candidates_to_check:
            if id(iv) in seen_ids or iv.usd_per_pct is None:
                continue
            seen_ids.add(id(iv))
            if iv.usd_per_pct < low_bound or iv.usd_per_pct > high_bound:
                direction: str = "high" if iv.usd_per_pct > high_bound else "low"
                anomalies.append(
                    AnomalyRecord(
                        kind=f"outlier_{direction}",
                        ts=iv.end_ts,
                        bucket=iv.bucket,
                        model_label=iv.model_label,
                        delta_pct=iv.delta_pct,
                        cost_usd=iv.cost_usd,
                        usd_per_pct=iv.usd_per_pct,
                        detail=(
                            f"$/1%={iv.usd_per_pct:.4f} vs median={usd_stats.median:.4f} "
                            f"(effort={iv.effort_label}, >200k={iv.exceeds_200k_label}, "
                            f"cache={iv.cache_ratio * 100:.0f}%, out={iv.output_ratio * 100:.0f}%)"
                        ),
                    )
                )

    return tuple(sorted(anomalies, key=lambda a: a.ts))


def _load_agent_spend_tables(
    db_path: Path,
    email_filter: str | None,
    model_filter: str | None,
    since_ts: float | None,
) -> dict[tuple[str, str], tuple[tuple[AgentSpendRow, ...], tuple[AgentSpendRow, ...]]]:
    if not db_path.is_file():
        return {}
    conn: sqlite3.Connection = connect_db(db_path)
    try:
        known_tiers: dict[str, str] = build_known_tier_map(conn)
        steps: list[MergedStep] = load_merged_gemini_steps(
            conn, email_filter, since_ts, known_tiers
        )
    finally:
        conn.close()

    mf_lower: str | None = (
        model_filter.strip().lower() if model_filter is not None else None
    )
    by_acct: dict[tuple[str, str], list[MergedStep]] = {}
    for s in steps:
        if mf_lower is not None:
            pricing: ModelPricing | None = lookup_gemini_pricing(s.model_name)
            canon: str = pricing.canonical_name if pricing is not None else s.model_name
            if mf_lower not in canon.lower() and mf_lower not in s.model_name.lower():
                continue
        by_acct.setdefault((s.email, s.plan_tier), []).append(s)

    def _aggregate(
        acct_steps: Sequence[MergedStep],
        key_fn: Callable[[MergedStep], tuple[str, str]],
    ) -> tuple[AgentSpendRow, ...]:
        acc: dict[tuple[str, str], list[float | int]] = {}
        for s in acct_steps:
            parts: tuple[float, float, float] | None = compute_step_cost_breakdown(
                s.model_name, s.input_tokens, s.cache_read_tokens, s.output_tokens
            )
            in_u: float = parts[0] if parts is not None else 0.0
            cr_u: float = parts[1] if parts is not None else 0.0
            out_u: float = parts[2] if parts is not None else 0.0
            k: tuple[str, str] = key_fn(s)
            slot: list[float | int] | None = acc.get(k)
            if slot is None:
                acc[k] = [
                    1,
                    s.input_tokens,
                    s.cache_read_tokens,
                    s.output_tokens,
                    in_u,
                    cr_u,
                    out_u,
                ]
            else:
                slot[0] = int(slot[0]) + 1
                slot[1] = int(slot[1]) + s.input_tokens
                slot[2] = int(slot[2]) + s.cache_read_tokens
                slot[3] = int(slot[3]) + s.output_tokens
                slot[4] = float(slot[4]) + in_u
                slot[5] = float(slot[5]) + cr_u
                slot[6] = float(slot[6]) + out_u
        rows: list[AgentSpendRow] = [
            AgentSpendRow(
                label=label,
                agent_kind=kind,
                step_count=int(vals[0]),
                input_tokens=int(vals[1]),
                cache_read_tokens=int(vals[2]),
                output_tokens=int(vals[3]),
                input_cost_usd=float(vals[4]),
                cache_cost_usd=float(vals[5]),
                output_cost_usd=float(vals[6]),
                total_cost_usd=float(vals[4]) + float(vals[5]) + float(vals[6]),
            )
            for (label, kind), vals in sorted(
                acc.items(),
                key=lambda item: (
                    -(float(item[1][4]) + float(item[1][5]) + float(item[1][6])),
                    item[0][0],
                ),
            )
        ]
        return tuple(rows)

    kind_labels: dict[str, str] = {
        "main": "main",
        "custom_sub": "custom_sub (.agents)",
        "builtin_sub": "builtin_sub",
        "untracked_main": "untracked_main",
    }

    result: dict[
        tuple[str, str], tuple[tuple[AgentSpendRow, ...], tuple[AgentSpendRow, ...]]
    ] = {}
    for acct, acct_steps in by_acct.items():
        by_kind: tuple[AgentSpendRow, ...] = _aggregate(
            acct_steps,
            lambda s: (kind_labels.get(s.agent_kind, s.agent_kind), s.agent_kind),
        )
        sub_only: list[MergedStep] = [
            s for s in acct_steps if s.agent_kind in ("custom_sub", "builtin_sub")
        ]
        by_type: tuple[AgentSpendRow, ...] = (
            _aggregate(sub_only, lambda s: (s.agent_type, s.agent_kind))
            if sub_only
            else ()
        )
        result[acct] = (by_kind, by_type)
    return result


def _compute_subagent_multiplier(
    bucket_ivs: Sequence[QuotaInterval],
) -> SubagentMultiplierSummary | None:
    valid_ivs: list[QuotaInterval] = [
        iv
        for iv in bucket_ivs
        if iv.cost_usd is not None
        and iv.non_cache_cost_usd is not None
        and "zero_observed_usage" not in iv.confounders
        and "unpriced_model" not in iv.confounders
        and "sub_quantization_delta" not in iv.confounders
        and "cross_bucket_inconsistent" not in iv.confounders
    ]
    total_csub_seen: float = sum(iv.custom_sub_cost_usd for iv in valid_ivs)
    if total_csub_seen <= 0.0:
        return None

    by_win: dict[str, list[QuotaInterval]] = {}
    for iv in valid_ivs:
        by_win.setdefault(iv.window_reset_time, []).append(iv)

    windows_used: int = 0
    base_iv_cnt: int = 0
    csub_iv_cnt: int = 0
    base_delta_tot: float = 0.0
    base_usd_tot: float = 0.0
    base_nc_tot: float = 0.0
    csub_phase_delta_tot: float = 0.0
    csub_usd_tot: float = 0.0
    csub_nc_tot: float = 0.0
    other_usd_tot: float = 0.0
    other_nc_tot: float = 0.0
    exp_1x_tot: float = 0.0
    exp_4x_tot: float = 0.0
    eff_csub_usd_tot: float = 0.0
    eff_csub_nc_tot: float = 0.0
    all_base_rates: list[float] = []
    all_base_nc_rates: list[float] = []

    for w_ivs in by_win.values():
        non_csub_all: list[QuotaInterval] = [
            iv
            for iv in w_ivs
            if iv.custom_sub_cost_usd <= 0.0
            and "external_or_hold_outlier" not in iv.confounders
            and iv.cost_usd is not None
            and iv.cost_usd > 0.0
            and iv.usd_per_pct is not None
            and iv.usd_per_pct > 0.0
        ]
        # Prefer pure CLEAN intervals for the window baseline so concurrent/external noise cannot drag $/1% down.
        non_csub_clean: list[QuotaInterval] = [iv for iv in non_csub_all if iv.is_clean]
        b_ivs: list[QuotaInterval] = non_csub_clean if non_csub_clean else non_csub_all
        c_ivs: list[QuotaInterval] = [
            iv for iv in w_ivs if iv.custom_sub_cost_usd > 0.0 and iv.cost_usd is not None
        ]
        if not b_ivs or not c_ivs:
            continue

        w_b_delta: float = sum(iv.delta_pct for iv in b_ivs)
        w_b_usd: float = sum(iv.cost_usd for iv in b_ivs if iv.cost_usd is not None)
        w_b_nc: float = sum(
            iv.non_cache_cost_usd for iv in b_ivs if iv.non_cache_cost_usd is not None
        )
        b_rates: list[float] = sorted(
            iv.usd_per_pct for iv in b_ivs if iv.usd_per_pct is not None
        )
        b_nc_rates: list[float] = sorted(
            iv.non_cache_usd_per_pct
            for iv in b_ivs
            if iv.non_cache_usd_per_pct is not None
        )
        if not b_rates or w_b_delta <= FRACTION_EPSILON or w_b_usd <= 0.0:
            continue

        r_w: float = _percentile(b_rates, 0.50)
        r_nc_w: float = _percentile(b_nc_rates, 0.50) if b_nc_rates else 0.0
        if r_w <= FRACTION_EPSILON:
            continue

        w_c_delta: float = sum(iv.delta_pct for iv in c_ivs)
        w_c_tot: float = sum(iv.cost_usd for iv in c_ivs if iv.cost_usd is not None)
        w_c_nc_tot: float = sum(
            iv.non_cache_cost_usd for iv in c_ivs if iv.non_cache_cost_usd is not None
        )
        w_csub_usd: float = sum(iv.custom_sub_cost_usd for iv in c_ivs)
        w_csub_nc: float = sum(iv.custom_sub_non_cache_usd for iv in c_ivs)
        w_other_usd: float = max(0.0, w_c_tot - w_csub_usd)
        w_other_nc: float = max(0.0, w_c_nc_tot - w_csub_nc)

        windows_used += 1
        base_iv_cnt += len(b_ivs)
        csub_iv_cnt += len(c_ivs)
        base_delta_tot += w_b_delta
        base_usd_tot += w_b_usd
        base_nc_tot += w_b_nc
        all_base_rates.extend(b_rates)
        all_base_nc_rates.extend(b_nc_rates)
        csub_phase_delta_tot += w_c_delta
        csub_usd_tot += w_csub_usd
        csub_nc_tot += w_csub_nc
        other_usd_tot += w_other_usd
        other_nc_tot += w_other_nc
        exp_1x_tot += (w_other_usd + w_csub_usd) / r_w
        exp_4x_tot += (w_other_usd + 4.0 * w_csub_usd) / r_w
        eff_csub_usd_tot += w_c_delta * r_w - w_other_usd
        eff_csub_nc_tot += w_c_delta * r_nc_w - w_other_nc

    if windows_used == 0:
        all_c: list[QuotaInterval] = [
            iv for iv in valid_ivs if iv.custom_sub_cost_usd > 0.0
        ]
        all_c_tot: float = sum(iv.cost_usd for iv in all_c if iv.cost_usd is not None)
        all_c_nc_tot: float = sum(
            iv.non_cache_cost_usd for iv in all_c if iv.non_cache_cost_usd is not None
        )
        all_csub_nc: float = sum(iv.custom_sub_non_cache_usd for iv in all_c)
        return SubagentMultiplierSummary(
            windows_used=0,
            baseline_intervals=0,
            custom_sub_intervals=len(all_c),
            baseline_delta_pct=0.0,
            baseline_total_usd=0.0,
            baseline_non_cache_usd=0.0,
            custom_phase_delta_pct=sum(iv.delta_pct for iv in all_c),
            custom_sub_usd=total_csub_seen,
            custom_sub_non_cache_usd=all_csub_nc,
            other_usd_in_custom_phases=max(0.0, all_c_tot - total_csub_seen),
            other_non_cache_usd_in_custom_phases=max(0.0, all_c_nc_tot - all_csub_nc),
            baseline_usd_per_pct=None,
            baseline_non_cache_usd_per_pct=None,
            expected_delta_1x=None,
            expected_delta_4x=None,
            implied_k_total=None,
            implied_k_non_cache=None,
            verdict="insufficient paired baseline in same window",
        )

    base_r: float | None = (
        _percentile(sorted(all_base_rates), 0.50) if all_base_rates else None
    )
    base_r_nc: float | None = (
        _percentile(sorted(all_base_nc_rates), 0.50) if all_base_nc_rates else None
    )
    k_tot: float | None = (
        (eff_csub_usd_tot / csub_usd_tot) if csub_usd_tot > FRACTION_EPSILON else None
    )
    k_nc: float | None = (
        (eff_csub_nc_tot / csub_nc_tot) if csub_nc_tot > FRACTION_EPSILON else None
    )

    if (
        k_tot is None
        or csub_usd_tot < 0.50
        or base_usd_tot < 0.50
        or csub_phase_delta_tot < 0.10
    ):
        verdict: str = "insufficient sample volume (need >=$0.50 custom_sub & baseline)"
    elif k_tot >= 2.5:
        verdict = "ELEVATED (~4x multiplier suspected)"
    elif k_tot >= 1.6:
        verdict = "MODERATELY ELEVATED (monitor)"
    else:
        verdict = "NORMAL (~1x, no 4x penalty detected)"

    return SubagentMultiplierSummary(
        windows_used=windows_used,
        baseline_intervals=base_iv_cnt,
        custom_sub_intervals=csub_iv_cnt,
        baseline_delta_pct=base_delta_tot,
        baseline_total_usd=base_usd_tot,
        baseline_non_cache_usd=base_nc_tot,
        custom_phase_delta_pct=csub_phase_delta_tot,
        custom_sub_usd=csub_usd_tot,
        custom_sub_non_cache_usd=csub_nc_tot,
        other_usd_in_custom_phases=other_usd_tot,
        other_non_cache_usd_in_custom_phases=other_nc_tot,
        baseline_usd_per_pct=base_r,
        baseline_non_cache_usd_per_pct=base_r_nc,
        expected_delta_1x=exp_1x_tot,
        expected_delta_4x=exp_4x_tot,
        implied_k_total=k_tot,
        implied_k_non_cache=k_nc,
        verdict=verdict,
    )


def _custom_sub_share_bucket(share: float) -> str:
    if share <= 0.0:
        return "0% (no custom sub)"
    if share < 0.40:
        return "1-40% custom sub"
    return ">=40% custom sub"


def build_reports(
    db_path: Path = DEFAULT_DB_PATH,
    email_filter: str | None = None,
    model_filter: str | None = None,
    buckets: Sequence[str] = GEMINI_BUCKETS,
    since_ts: float | None = None,
    include_confounded: bool = False,
) -> tuple[list[BucketReport], list[QuotaInterval]]:
    intervals, windows_map = build_intervals(
        db_path=db_path,
        email_filter=email_filter,
        buckets=buckets,
        since_ts=since_ts,
    )
    agent_spend_map = _load_agent_spend_tables(
        db_path=db_path,
        email_filter=email_filter,
        model_filter=model_filter,
        since_ts=since_ts,
    )
    if model_filter is not None:
        mf_lower: str = model_filter.strip().lower()
        intervals = [
            iv
            for iv in intervals
            if mf_lower in iv.model_label.lower()
            or any(mf_lower in um.lower() for um in iv.unpriced_models)
        ]

    by_key: dict[tuple[str, str, str], list[QuotaInterval]] = {}
    for iv in intervals:
        by_key.setdefault((iv.email, iv.plan_tier, iv.bucket), []).append(iv)
    for key in windows_map:
        if model_filter is None:
            by_key.setdefault(key, [])

    reports: list[BucketReport] = []
    for (email, plan_tier, bucket), bucket_ivs in sorted(by_key.items()):
        clean_ivs: list[QuotaInterval] = [iv for iv in bucket_ivs if iv.is_clean]
        unpriced_ivs: list[QuotaInterval] = [
            iv for iv in bucket_ivs if "unpriced_model" in iv.confounders
        ]
        analyzed: list[QuotaInterval] = (
            [iv for iv in bucket_ivs if "unpriced_model" not in iv.confounders]
            if include_confounded
            else clean_ivs
        )
        analyzed_priced: list[QuotaInterval] = [
            iv
            for iv in analyzed
            if iv.usd_per_pct is not None and iv.cost_usd is not None
        ]

        usd_stats: DistributionStats | None = _compute_distribution(
            [iv.usd_per_pct for iv in analyzed_priced if iv.usd_per_pct is not None]
        )
        tok_stats: DistributionStats | None = _compute_distribution(
            [iv.tokens_per_pct for iv in analyzed]
        )

        breakdowns: dict[str, tuple[FactorRow, ...]] = {
            "Model": _build_factor_rows(analyzed_priced, lambda iv: iv.model_label),
            "Effort": _build_factor_rows(analyzed_priced, lambda iv: iv.effort_label),
            "Context >200k": _build_factor_rows(
                analyzed_priced, lambda iv: iv.exceeds_200k_label
            ),
            "Cache Hit Ratio": _build_factor_rows(
                analyzed_priced, lambda iv: _cache_ratio_bucket(iv.cache_ratio)
            ),
            "Output/Total Ratio": _build_factor_rows(
                analyzed_priced, lambda iv: _output_ratio_bucket(iv.output_ratio)
            ),
            "Quota Remaining Zone": _build_factor_rows(
                analyzed_priced, lambda iv: iv.quota_zone
            ),
            "Custom Subagent Share": _build_factor_rows(
                [
                    iv
                    for iv in bucket_ivs
                    if iv.usd_per_pct is not None
                    and "zero_observed_usage" not in iv.confounders
                    and "unpriced_model" not in iv.confounders
                    and "sub_quantization_delta" not in iv.confounders
                    and "cross_bucket_inconsistent" not in iv.confounders
                ],
                lambda iv: _custom_sub_share_bucket(iv.custom_sub_share),
            ),
        }

        anomalies: tuple[AnomalyRecord, ...] = _detect_anomalies(
            bucket_ivs, analyzed_priced, usd_stats
        )
        quant: QuantizationSummary = _compute_quantization(bucket_ivs)
        acct_spend, acct_type_spend = agent_spend_map.get((email, plan_tier), ((), ()))
        sub_mult: SubagentMultiplierSummary | None = _compute_subagent_multiplier(
            bucket_ivs
        )

        reports.append(
            BucketReport(
                email=email,
                plan_tier=plan_tier,
                bucket=bucket,
                total_intervals=len(bucket_ivs),
                clean_intervals=len(clean_ivs),
                confounded_intervals=len(bucket_ivs) - len(clean_ivs),
                unpriced_intervals=len(unpriced_ivs),
                analyzed_intervals=len(analyzed_priced),
                usd_per_pct_stats=usd_stats,
                tokens_per_pct_stats=tok_stats,
                factor_breakdowns=breakdowns,
                windows=tuple(windows_map.get((email, plan_tier, bucket), [])),
                agent_spend=acct_spend,
                agent_type_spend=acct_type_spend,
                subagent_multiplier=sub_mult,
                anomalies=anomalies,
                quantization=quant,
            )
        )

    return reports, intervals
