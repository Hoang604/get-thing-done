"""Interval reconstruction, reset-window clustering, rebound detection, and local reliability filters."""

from __future__ import annotations

import bisect
import math
import sqlite3
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .models import (
    DEFAULT_DB_PATH,
    FRACTION_EPSILON,
    GEMINI_BUCKETS,
    MIN_RELIABLE_DELTA_PCT,
    RESET_TIME_JITTER_SECONDS,
    QuotaInterval,
    WindowReconciliation,
    compute_step_cost_breakdown,
    lookup_gemini_pricing,
    parse_iso_epoch,
)
from .storage import connect_db

_CROSS_BUCKET_MIN_PAIRED_SAMPLES: int = 3
_CROSS_BUCKET_RATIO_LOW_MULT: float = 0.90
_CROSS_BUCKET_RATIO_HIGH_MULT: float = 1.10
_CROSS_BUCKET_CLUSTER_HALF_WIDTH: float = 0.05
_CONSENSUS_MIN_SAMPLES: int = 5
_CONSENSUS_CLUSTER_HALF_WIDTH: float = 0.08
_CONSENSUS_MAD_SIGMA_MULT: float = 3.0 * 1.4826
_CONSENSUS_MIN_REL_TOL: float = 0.25
_IMMEDIATE_DIP_LOOKAHEAD: int = 4


def _quota_zone_label(start_fraction: float) -> str:
    pct: float = start_fraction * 100.0
    if pct >= 80.0:
        return "80-100%"
    if pct >= 50.0:
        return "50-80%"
    if pct >= 20.0:
        return "20-50%"
    return "0-20%"


def _window_key(reset_time: str | None, fallback_ts: float) -> str:
    if reset_time is not None and reset_time.strip():
        ep: float | None = parse_iso_epoch(reset_time)
        if ep is not None:
            # Bucket to 5-minute precision so minor server reset_time jitter stays in one window.
            rounded: int = int(round(ep / 300.0) * 300)
            return datetime.fromtimestamp(rounded, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%MZ"
            )
        return reset_time.strip()
    return datetime.fromtimestamp(fallback_ts, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%MZ"
    )


@dataclass(frozen=True)
class MergedStep:
    ts: float
    email: str
    plan_tier: str
    conversation_id: str
    model_name: str
    effort: str
    input_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    output_tokens: int
    exceeds_200k: int
    running_subagents: int
    agent_kind: str
    agent_type: str


@dataclass(frozen=True)
class _IntervalCandidate:
    interval: QuotaInterval
    had_rebound_dip: bool
    # None when the sibling Gemini bucket lacks paired readings in the same reset window.
    paired_other_delta_pct: float | None


def build_known_tier_map(conn: sqlite3.Connection) -> dict[str, str]:
    """Map email -> single known non-empty plan_tier so transient empty-tier ticks stay unified."""
    tiers_by_email: dict[str, set[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT email, plan_tier FROM quota_snapshots WHERE plan_tier != ''"
    ).fetchall():
        tiers_by_email.setdefault(str(row["email"]), set()).add(str(row["plan_tier"]))
    return {
        email: next(iter(tiers))
        for email, tiers in tiers_by_email.items()
        if len(tiers) == 1
    }


def normalize_tier(email: str, raw_tier: str, known_tiers: dict[str, str]) -> str:
    if raw_tier:
        return raw_tier
    return known_tiers.get(email, raw_tier)


def load_merged_gemini_steps(
    conn: sqlite3.Connection,
    email_filter: str | None,
    since_ts: float | None,
    known_tiers: dict[str, str],
) -> list[MergedStep]:
    usage_clauses: list[str] = ["model_family = 'gemini'"]
    usage_params: list[object] = []
    if email_filter is not None:
        usage_clauses.append("email = ?")
        usage_params.append(email_filter)
    if since_ts is not None:
        usage_clauses.append("ts >= ?")
        usage_params.append(since_ts)

    usage_rows: list[sqlite3.Row] = conn.execute(
        f"SELECT ts, email, plan_tier, conversation_id, model_name, effort, "
        f"input_tokens, cache_read_tokens, cache_create_tokens, output_tokens, "
        f"exceeds_200k, running_subagents, usage_sig "
        f"FROM usage_steps WHERE {' AND '.join(usage_clauses)} ORDER BY ts, id",
        usage_params,
    ).fetchall()

    # Deduplicate consecutive identical usage_sig per conversation from pre-fix concurrent ingest races.
    last_sig_by_conv: dict[str, str] = {}
    usage_cids: set[str] = set()
    merged: list[MergedStep] = []
    for r in usage_rows:
        cid: str = str(r["conversation_id"])
        sig: str = str(r["usage_sig"])
        if last_sig_by_conv.get(cid) == sig:
            continue
        last_sig_by_conv[cid] = sig
        usage_cids.add(cid)
        em: str = str(r["email"])
        merged.append(
            MergedStep(
                ts=float(r["ts"]),
                email=em,
                plan_tier=normalize_tier(em, str(r["plan_tier"]), known_tiers),
                conversation_id=cid,
                model_name=str(r["model_name"]),
                effort=str(r["effort"]),
                input_tokens=int(r["input_tokens"]),
                cache_read_tokens=int(r["cache_read_tokens"]),
                cache_create_tokens=int(r["cache_create_tokens"]),
                output_tokens=int(r["output_tokens"]),
                exceeds_200k=int(r["exceeds_200k"]),
                running_subagents=int(r["running_subagents"]),
                agent_kind="main",
                agent_type="main",
            )
        )

    t_clauses: list[str] = ["model_family = 'gemini'"]
    t_params: list[object] = []
    if email_filter is not None:
        t_clauses.append("email = ?")
        t_params.append(email_filter)
    if since_ts is not None:
        t_clauses.append("ts >= ?")
        t_params.append(since_ts)

    t_rows: list[sqlite3.Row] = conn.execute(
        f"SELECT ts, email, plan_tier, conversation_id, agent_kind, agent_type, "
        f"model_name, effort, input_tokens, cache_read_tokens, output_tokens, "
        f"exceeds_200k "
        f"FROM transcript_steps WHERE {' AND '.join(t_clauses)} ORDER BY ts, step_index",
        t_params,
    ).fetchall()

    for r in t_rows:
        cid = str(r["conversation_id"])
        if cid in usage_cids:
            continue
        em = str(r["email"])
        merged.append(
            MergedStep(
                ts=float(r["ts"]),
                email=em,
                plan_tier=normalize_tier(em, str(r["plan_tier"]), known_tiers),
                conversation_id=cid,
                model_name=str(r["model_name"]),
                effort=str(r["effort"]),
                input_tokens=int(r["input_tokens"]),
                cache_read_tokens=int(r["cache_read_tokens"]),
                cache_create_tokens=0,
                output_tokens=int(r["output_tokens"]),
                exceeds_200k=int(r["exceeds_200k"]),
                running_subagents=0,
                agent_kind=str(r["agent_kind"]),
                agent_type=str(r["agent_type"]),
            )
        )

    merged.sort(key=lambda item: item.ts)
    return merged


def _partition_reset_windows(
    raw_group: Sequence[sqlite3.Row],
) -> list[list[sqlite3.Row]]:
    """Cluster snapshots by reset_time so 1-off glitch reset_times cannot discard valid windows."""
    rt_clusters: list[tuple[float, list[sqlite3.Row]]] = []
    no_rt_windows: list[list[sqlite3.Row]] = []
    curr_no_rt: list[sqlite3.Row] = []
    no_rt_min_f: float = 1.0

    for row in raw_group:
        ts: float = float(row["ts"])
        frac: float = float(row["remaining_fraction"])
        rt_str: str | None = (
            str(row["reset_time"]) if row["reset_time"] is not None else None
        )
        rt_ep: float | None = parse_iso_epoch(rt_str)

        if rt_ep is not None:
            # Discard stale-tab polls arriving after their own reset_time has expired.
            if ts > rt_ep + RESET_TIME_JITTER_SECONDS:
                continue
            placed: bool = False
            for rep_ep, cluster_rows in rt_clusters:
                if abs(rt_ep - rep_ep) <= RESET_TIME_JITTER_SECONDS:
                    cluster_rows.append(row)
                    placed = True
                    break
            if not placed:
                rt_clusters.append((rt_ep, [row]))
        else:
            if not curr_no_rt:
                curr_no_rt.append(row)
                no_rt_min_f = frac
            elif frac > no_rt_min_f + 0.05:
                no_rt_windows.append(curr_no_rt)
                curr_no_rt = [row]
                no_rt_min_f = frac
            else:
                curr_no_rt.append(row)
                if frac < no_rt_min_f:
                    no_rt_min_f = frac

    if curr_no_rt:
        no_rt_windows.append(curr_no_rt)

    if not rt_clusters:
        return no_rt_windows

    rt_clusters.sort(key=lambda item: item[0])
    ordered_rt_windows: list[tuple[float, list[sqlite3.Row]]] = [
        (
            rep_ep,
            sorted(
                cluster_rows,
                key=lambda r: (float(r["ts"]), int(r["id"])),
            ),
        )
        for rep_ep, cluster_rows in rt_clusters
    ]

    # Drop late stale polls from an older window arriving after a confirmed newer window (>=2 snaps) began.
    confirmed_later_start: list[float | None] = [None] * len(ordered_rt_windows)
    min_later_ts: float | None = None
    for idx in range(len(ordered_rt_windows) - 1, -1, -1):
        confirmed_later_start[idx] = min_later_ts
        win_rows: list[sqlite3.Row] = ordered_rt_windows[idx][1]
        if len(win_rows) >= 2:
            win_first_ts: float = float(win_rows[0]["ts"])
            if min_later_ts is None or win_first_ts < min_later_ts:
                min_later_ts = win_first_ts

    result: list[list[sqlite3.Row]] = []
    for idx, (_, win_rows) in enumerate(ordered_rt_windows):
        cutoff_ts: float | None = confirmed_later_start[idx]
        if cutoff_ts is not None:
            filtered: list[sqlite3.Row] = [
                r for r in win_rows if float(r["ts"]) <= cutoff_ts
            ]
        else:
            filtered = win_rows
        if filtered:
            result.append(filtered)

    # Interleave any reset_time-less windows chronologically by first snapshot timestamp.
    if no_rt_windows:
        result.extend(no_rt_windows)
        result.sort(key=lambda w: float(w[0]["ts"]))
    return result


def _dense_cluster_center(
    vals: Sequence[float], rel_half_width: float
) -> tuple[float, bool]:
    """Return (center, has_dense_cluster) from the highest-density multiplicative cluster."""
    pos: list[float] = sorted(v for v in vals if v > 0.0)
    if len(pos) < 3:
        return (statistics.median(pos) if pos else 0.0), False
    logs: list[float] = [math.log(v) for v in pos]
    width: float = 2.0 * math.log(1.0 + rel_half_width)
    best_lo: int = 0
    best_hi: int = 0
    best_span: float = float("inf")
    hi: int = 0
    for lo in range(len(logs)):
        while hi < len(logs) and (logs[hi] - logs[lo]) <= width:
            hi += 1
        cnt: int = hi - lo
        best_cnt: int = best_hi - best_lo
        span: float = logs[hi - 1] - logs[lo]
        if cnt > best_cnt or (cnt == best_cnt and span < best_span):
            best_lo = lo
            best_hi = hi
            best_span = span
    if (best_hi - best_lo) >= 3:
        return statistics.median(pos[best_lo:best_hi]), True
    return statistics.median(pos), False


def _analyze_window_rebounds(
    win_group: Sequence[sqlite3.Row],
) -> tuple[list[bool], list[bool], dict[str, float]]:
    """Return (is_immediate_dip, is_confirmed_rebound, last_ts_by_conv) without wiping prior hold plateaus."""
    n: int = len(win_group)
    min_seen_by_conv: dict[str, float] = {}
    confirmed_rebound: list[bool] = [False] * n
    last_ts_by_conv: dict[str, float] = {}
    for idx, row in enumerate(win_group):
        cid: str = str(row["conversation_id"])
        frac: float = float(row["remaining_fraction"])
        last_ts_by_conv[cid] = float(row["ts"])
        # Same-conversation upward movement proves a fresh server-side rebound rather than a stale cache.
        if cid in min_seen_by_conv and frac > min_seen_by_conv[cid] + FRACTION_EPSILON:
            confirmed_rebound[idx] = True
        if cid not in min_seen_by_conv or frac < min_seen_by_conv[cid]:
            min_seen_by_conv[cid] = frac

    # Only skip an isolated dip whose very next same-conversation reading rebounds upward.
    is_immediate_dip: list[bool] = [False] * n
    for idx in range(n):
        cid = str(win_group[idx]["conversation_id"])
        frac = float(win_group[idx]["remaining_fraction"])
        limit: int = min(n, idx + _IMMEDIATE_DIP_LOOKAHEAD)
        for nxt in range(idx + 1, limit):
            if str(win_group[nxt]["conversation_id"]) == cid:
                if float(win_group[nxt]["remaining_fraction"]) > frac + FRACTION_EPSILON:
                    is_immediate_dip[idx] = True
                break
    return is_immediate_dip, confirmed_rebound, last_ts_by_conv


def _apply_local_reliability_filters(
    candidates: list[_IntervalCandidate],
) -> list[QuotaInterval]:
    """Tag intervals inconsistent across paired Gemini buckets or outside tight per-model local consensus."""
    if not candidates:
        return []

    extra_confs: list[list[str]] = [[] for _ in candidates]

    # 1. Cross-bucket ratio consistency using highest-density log cluster (resists >50% holds in short windows).
    paired_core_ratios: list[float] = [
        c.interval.delta_pct / c.paired_other_delta_pct
        for c in candidates
        if c.interval.is_clean
        and not c.had_rebound_dip
        and c.paired_other_delta_pct is not None
        and c.paired_other_delta_pct >= MIN_RELIABLE_DELTA_PCT
    ]
    if len(paired_core_ratios) < _CROSS_BUCKET_MIN_PAIRED_SAMPLES:
        paired_core_ratios = [
            c.interval.delta_pct / c.paired_other_delta_pct
            for c in candidates
            if c.interval.is_clean
            and c.paired_other_delta_pct is not None
            and c.paired_other_delta_pct >= MIN_RELIABLE_DELTA_PCT
        ]

    if len(paired_core_ratios) >= _CROSS_BUCKET_MIN_PAIRED_SAMPLES:
        med_ratio, _ = _dense_cluster_center(
            paired_core_ratios, _CROSS_BUCKET_CLUSTER_HALF_WIDTH
        )
        lo_ratio: float = med_ratio * _CROSS_BUCKET_RATIO_LOW_MULT
        hi_ratio: float = med_ratio * _CROSS_BUCKET_RATIO_HIGH_MULT
        for idx, cand in enumerate(candidates):
            other_d: float | None = cand.paired_other_delta_pct
            if other_d is None:
                continue
            if other_d <= FRACTION_EPSILON:
                extra_confs[idx].append("cross_bucket_inconsistent")
            else:
                ratio: float = cand.interval.delta_pct / other_d
                if ratio < lo_ratio or ratio > hi_ratio:
                    extra_confs[idx].append("cross_bucket_inconsistent")

    # 2. Per-model robust consensus filter using highest-density log cluster + MAD.
    by_model: dict[str, list[int]] = {}
    for idx, cand in enumerate(candidates):
        iv: QuotaInterval = cand.interval
        if (
            iv.is_clean
            and not extra_confs[idx]
            and iv.usd_per_pct is not None
            and iv.cost_usd is not None
            and iv.cost_usd > 0.0
        ):
            by_model.setdefault(iv.model_label, []).append(idx)

    for idxs in by_model.values():
        if len(idxs) < _CONSENSUS_MIN_SAMPLES:
            continue
        core_rates: list[float] = [
            candidates[i].interval.usd_per_pct
            for i in idxs
            if not candidates[i].had_rebound_dip
            and candidates[i].interval.usd_per_pct is not None
        ]
        ref_rates: list[float] = (
            core_rates
            if len(core_rates) >= _CONSENSUS_MIN_SAMPLES
            else [
                candidates[i].interval.usd_per_pct
                for i in idxs
                if candidates[i].interval.usd_per_pct is not None
            ]
        )
        if not ref_rates:
            continue
        center_rate, has_cluster = _dense_cluster_center(
            ref_rates, _CONSENSUS_CLUSTER_HALF_WIDTH
        )
        if center_rate <= 0.0:
            continue
        if has_cluster:
            inlier_rates: list[float] = [
                v for v in ref_rates if abs(v - center_rate) <= _CONSENSUS_MIN_REL_TOL * center_rate
            ]
            mad_source: list[float] = inlier_rates if inlier_rates else ref_rates
        else:
            mad_source = ref_rates
        mad: float = statistics.median([abs(v - center_rate) for v in mad_source])
        tol: float = max(
            _CONSENSUS_MAD_SIGMA_MULT * mad,
            _CONSENSUS_MIN_REL_TOL * center_rate,
        )
        for i in idxs:
            rate: float | None = candidates[i].interval.usd_per_pct
            if rate is not None and abs(rate - center_rate) > tol:
                extra_confs[i].append("external_or_hold_outlier")

    finalized: list[QuotaInterval] = []
    for idx, cand in enumerate(candidates):
        if extra_confs[idx]:
            finalized.append(
                replace(
                    cand.interval,
                    confounders=cand.interval.confounders + tuple(extra_confs[idx]),
                )
            )
        else:
            finalized.append(cand.interval)
    return finalized


def build_intervals(
    db_path: Path = DEFAULT_DB_PATH,
    email_filter: str | None = None,
    buckets: Sequence[str] = GEMINI_BUCKETS,
    since_ts: float | None = None,
) -> tuple[list[QuotaInterval], dict[tuple[str, str, str], list[WindowReconciliation]]]:
    if not db_path.is_file():
        return [], {}

    requested_buckets: set[str] = set(buckets)
    # Load sibling Gemini buckets too so single-window reports still benefit from cross-bucket hold checks.
    query_buckets: tuple[str, ...] = tuple(
        sorted(
            requested_buckets
            | (set(GEMINI_BUCKETS) if requested_buckets & set(GEMINI_BUCKETS) else set())
        )
    )
    if not query_buckets:
        return [], {}

    conn: sqlite3.Connection = connect_db(db_path)
    try:
        known_tiers: dict[str, str] = build_known_tier_map(conn)
        bucket_placeholders: str = ",".join("?" for _ in query_buckets)
        params: list[object] = list(query_buckets)
        where_clauses: list[str] = [f"bucket IN ({bucket_placeholders})"]
        if email_filter is not None:
            where_clauses.append("email = ?")
            params.append(email_filter)
        if since_ts is not None:
            where_clauses.append("ts >= ?")
            params.append(since_ts)

        snaps: list[sqlite3.Row] = conn.execute(
            f"SELECT * FROM quota_snapshots WHERE {' AND '.join(where_clauses)} "
            "ORDER BY email, bucket, ts, id",
            params,
        ).fetchall()

        merged_steps: list[MergedStep] = load_merged_gemini_steps(
            conn, email_filter, since_ts, known_tiers
        )

        sub_clauses: list[str] = []
        sub_params: list[object] = []
        if email_filter is not None:
            sub_clauses.append("email = ?")
            sub_params.append(email_filter)
        if since_ts is not None:
            sub_clauses.append("ts >= ?")
            sub_params.append(since_ts)
        sub_where: str = f"WHERE {' AND '.join(sub_clauses)}" if sub_clauses else ""
        sub_rows: list[sqlite3.Row] = conn.execute(
            f"SELECT ts, email FROM subagent_ticks {sub_where} ORDER BY ts",
            sub_params,
        ).fetchall()
    finally:
        conn.close()

    steps_by_email: dict[str, list[MergedStep]] = {}
    step_ts_by_email: dict[str, list[float]] = {}
    for step in merged_steps:
        steps_by_email.setdefault(step.email, []).append(step)
        step_ts_by_email.setdefault(step.email, []).append(step.ts)

    subs_by_email: dict[str, list[float]] = {}
    for row in sub_rows:
        subs_by_email.setdefault(str(row["email"]), []).append(float(row["ts"]))

    pair_lookup: dict[
        tuple[str, str, str], dict[tuple[float, str], tuple[float, float | None]]
    ] = {}
    grouped_snaps: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    for row in snaps:
        em: str = str(row["email"])
        tier: str = normalize_tier(em, str(row["plan_tier"]), known_tiers)
        bk: str = str(row["bucket"])
        rt_ep: float | None = parse_iso_epoch(
            str(row["reset_time"]) if row["reset_time"] is not None else None
        )
        pair_lookup.setdefault((em, tier, bk), {})[
            (round(float(row["ts"]), 2), str(row["conversation_id"]))
        ] = (float(row["remaining_fraction"]), rt_ep)
        if bk in requested_buckets:
            grouped_snaps.setdefault((em, tier, bk), []).append(row)

    all_intervals: list[QuotaInterval] = []
    windows_map: dict[tuple[str, str, str], list[WindowReconciliation]] = {}

    for (email, plan_tier, bucket), raw_group in sorted(grouped_snaps.items()):
        email_steps: list[MergedStep] = steps_by_email.get(email, [])
        email_step_ts: list[float] = step_ts_by_email.get(email, [])
        email_subs: list[float] = subs_by_email.get(email, [])
        other_bucket: str | None = (
            "gemini-weekly"
            if bucket == "gemini-5h"
            else ("gemini-5h" if bucket == "gemini-weekly" else None)
        )
        other_map: dict[tuple[float, str], tuple[float, float | None]] = (
            pair_lookup.get((email, plan_tier, other_bucket), {})
            if other_bucket is not None
            else {}
        )

        windows_snaps: list[list[sqlite3.Row]] = _partition_reset_windows(raw_group)
        bucket_candidates: list[_IntervalCandidate] = []
        win_bounds: list[tuple[str, sqlite3.Row, sqlite3.Row, int, int]] = []

        for win_group in windows_snaps:
            is_dip, confirmed_rebound, last_conv_ts_in_win = _analyze_window_rebounds(
                win_group
            )
            first_idx: int | None = next(
                (idx for idx in range(len(win_group)) if not is_dip[idx]),
                None,
            )
            if first_idx is None:
                continue
            first_snap: sqlite3.Row = win_group[first_idx]
            last_snap: sqlite3.Row = win_group[-1]
            w_key: str = _window_key(
                str(last_snap["reset_time"])
                if last_snap["reset_time"] is not None
                else None,
                float(first_snap["ts"]),
            )

            win_start_cand_idx: int = len(bucket_candidates)
            anchor_snap: sqlite3.Row = first_snap
            anchor_f: float = float(anchor_snap["remaining_fraction"])
            stale_conv_ids: set[str] = {
                str(win_group[idx]["conversation_id"]) for idx in range(first_idx)
            }
            skipped_subagent: bool = any(
                int(win_group[idx]["running_subagents"]) > 0 for idx in range(first_idx)
            )
            skipped_dip_count: int = 0

            for curr_idx in range(first_idx + 1, len(win_group)):
                curr_s: sqlite3.Row = win_group[curr_idx]
                curr_f: float = float(curr_s["remaining_fraction"])
                curr_conv: str = str(curr_s["conversation_id"])
                if is_dip[curr_idx]:
                    stale_conv_ids.add(curr_conv)
                    skipped_dip_count += 1
                    if int(curr_s["running_subagents"]) > 0:
                        skipped_subagent = True
                    continue
                if curr_f > anchor_f + FRACTION_EPSILON:
                    if confirmed_rebound[curr_idx]:
                        # Confirmed server-side hold release: re-anchor to track subsequent drops cleanly.
                        anchor_snap = curr_s
                        anchor_f = curr_f
                        stale_conv_ids.clear()
                        skipped_subagent = False
                        skipped_dip_count = 0
                    else:
                        stale_conv_ids.add(curr_conv)
                        if int(curr_s["running_subagents"]) > 0:
                            skipped_subagent = True
                    continue
                delta_f: float = anchor_f - curr_f
                if delta_f <= FRACTION_EPSILON:
                    continue
                delta_pct: float = delta_f * 100.0
                start_ts: float = float(anchor_snap["ts"])
                end_ts: float = float(curr_s["ts"])

                lo_step: int = bisect.bisect_right(email_step_ts, start_ts)
                hi_step: int = bisect.bisect_right(email_step_ts, end_ts)
                iv_steps: list[MergedStep] = email_steps[lo_step:hi_step]

                lo_sub: int = bisect.bisect_left(email_subs, start_ts)
                sub_in_range: bool = (
                    lo_sub < len(email_subs) and email_subs[lo_sub] <= end_ts
                )

                confounders: list[str] = []
                if not iv_steps:
                    confounders.append("zero_observed_usage")

                conv_ids: tuple[str, ...] = tuple(
                    sorted({s.conversation_id for s in iv_steps})
                )
                all_active_convs: set[str] = set(conv_ids) | stale_conv_ids
                anc_conv: str = str(anchor_snap["conversation_id"])
                if iv_steps:
                    all_active_convs.add(curr_conv)
                    if anc_conv != curr_conv and last_conv_ts_in_win[anc_conv] > start_ts:
                        all_active_convs.add(anc_conv)
                if len(all_active_convs) > 1:
                    confounders.append("concurrent_conversations")

                has_sub_steps: bool = any(
                    s.agent_kind in ("custom_sub", "builtin_sub") for s in iv_steps
                )
                if (
                    sub_in_range
                    or skipped_subagent
                    or has_sub_steps
                    or int(curr_s["running_subagents"]) > 0
                    or any(s.running_subagents > 0 for s in iv_steps)
                ):
                    confounders.append("subagent_active")

                if delta_pct < MIN_RELIABLE_DELTA_PCT:
                    confounders.append("sub_quantization_delta")

                in_tok: int = sum(s.input_tokens for s in iv_steps)
                cr_tok: int = sum(s.cache_read_tokens for s in iv_steps)
                cc_tok: int = sum(s.cache_create_tokens for s in iv_steps)
                out_tok: int = sum(s.output_tokens for s in iv_steps)
                total_tok: int = in_tok + cr_tok + cc_tok + out_tok

                unpriced: set[str] = set()
                in_cost_acc: float = 0.0
                cr_cost_acc: float = 0.0
                out_cost_acc: float = 0.0
                main_cost_acc: float = 0.0
                csub_cost_acc: float = 0.0
                csub_nc_acc: float = 0.0
                bsub_cost_acc: float = 0.0
                untracked_cost_acc: float = 0.0

                for s in iv_steps:
                    parts: tuple[float, float, float] | None = (
                        compute_step_cost_breakdown(
                            s.model_name,
                            s.input_tokens,
                            s.cache_read_tokens,
                            s.output_tokens,
                        )
                    )
                    if parts is None:
                        unpriced.add(s.model_name or "<unknown>")
                    else:
                        s_in_usd, s_cr_usd, s_out_usd = parts
                        s_tot_usd: float = s_in_usd + s_cr_usd + s_out_usd
                        in_cost_acc += s_in_usd
                        cr_cost_acc += s_cr_usd
                        out_cost_acc += s_out_usd
                        if s.agent_kind == "custom_sub":
                            csub_cost_acc += s_tot_usd
                            csub_nc_acc += s_in_usd + s_out_usd
                        elif s.agent_kind == "builtin_sub":
                            bsub_cost_acc += s_tot_usd
                        elif s.agent_kind == "untracked_main":
                            untracked_cost_acc += s_tot_usd
                        else:
                            main_cost_acc += s_tot_usd

                if unpriced:
                    confounders.append("unpriced_model")
                    cost_usd: float | None = None
                    in_cost_usd: float | None = None
                    cr_cost_usd: float | None = None
                    out_cost_usd: float | None = None
                    non_cache_cost_usd: float | None = None
                    usd_per_pct: float | None = None
                    non_cache_usd_per_pct: float | None = None
                    custom_sub_share: float = 0.0
                else:
                    cost_usd = in_cost_acc + cr_cost_acc + out_cost_acc
                    in_cost_usd = in_cost_acc
                    cr_cost_usd = cr_cost_acc
                    out_cost_usd = out_cost_acc
                    non_cache_cost_usd = in_cost_acc + out_cost_acc
                    usd_per_pct = cost_usd / delta_pct
                    non_cache_usd_per_pct = non_cache_cost_usd / delta_pct
                    custom_sub_share = (
                        (csub_cost_acc / cost_usd) if cost_usd > 0.0 else 0.0
                    )

                models_set: set[str] = {
                    (
                        pricing.canonical_name
                        if (pricing := lookup_gemini_pricing(s.model_name)) is not None
                        else s.model_name or "<unknown>"
                    )
                    for s in iv_steps
                }
                if not models_set:
                    model_label: str = "<none>"
                elif len(models_set) == 1:
                    model_label = next(iter(models_set))
                else:
                    model_label = "<mixed>"

                efforts_set: set[str] = {
                    (s.effort or "<unspecified>") for s in iv_steps
                }
                if not efforts_set:
                    effort_label: str = "<none>"
                elif len(efforts_set) == 1:
                    effort_label = next(iter(efforts_set))
                else:
                    effort_label = "<mixed>"

                ex_vals: set[int] = {s.exceeds_200k for s in iv_steps}
                if not ex_vals:
                    ex_label: str = "<none>"
                elif ex_vals == {1}:
                    ex_label = "yes"
                elif ex_vals == {0}:
                    ex_label = "no"
                else:
                    ex_label = "mixed"

                in_denom: int = in_tok + cr_tok + cc_tok
                cache_ratio: float = (cr_tok / in_denom) if in_denom > 0 else 0.0
                output_ratio: float = (out_tok / total_tok) if total_tok > 0 else 0.0

                other_start: tuple[float, float | None] | None = other_map.get(
                    (round(start_ts, 2), anc_conv)
                )
                other_end: tuple[float, float | None] | None = other_map.get(
                    (round(end_ts, 2), curr_conv)
                )
                paired_other_delta: float | None = None
                if (
                    other_start is not None
                    and other_end is not None
                    and other_start[1] is not None
                    and other_end[1] is not None
                    and abs(other_start[1] - other_end[1]) <= RESET_TIME_JITTER_SECONDS
                ):
                    paired_other_delta = (other_start[0] - other_end[0]) * 100.0

                interval = QuotaInterval(
                    email=email,
                    plan_tier=plan_tier,
                    bucket=bucket,
                    window_reset_time=w_key,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    start_fraction=anchor_f,
                    end_fraction=curr_f,
                    delta_pct=delta_pct,
                    step_count=len(iv_steps),
                    conversation_ids=conv_ids,
                    model_label=model_label,
                    effort_label=effort_label,
                    exceeds_200k_label=ex_label,
                    input_tokens=in_tok,
                    cache_read_tokens=cr_tok,
                    cache_create_tokens=cc_tok,
                    output_tokens=out_tok,
                    total_tokens=total_tok,
                    cost_usd=cost_usd,
                    input_cost_usd=in_cost_usd,
                    cache_cost_usd=cr_cost_usd,
                    output_cost_usd=out_cost_usd,
                    non_cache_cost_usd=non_cache_cost_usd,
                    usd_per_pct=usd_per_pct,
                    non_cache_usd_per_pct=non_cache_usd_per_pct,
                    tokens_per_pct=total_tok / delta_pct,
                    cache_ratio=cache_ratio,
                    output_ratio=output_ratio,
                    quota_zone=_quota_zone_label(anchor_f),
                    main_cost_usd=main_cost_acc,
                    custom_sub_cost_usd=csub_cost_acc,
                    builtin_sub_cost_usd=bsub_cost_acc,
                    untracked_cost_usd=untracked_cost_acc,
                    custom_sub_non_cache_usd=csub_nc_acc,
                    custom_sub_share=custom_sub_share,
                    confounders=tuple(confounders),
                    unpriced_models=tuple(sorted(unpriced)),
                )
                bucket_candidates.append(
                    _IntervalCandidate(
                        interval=interval,
                        had_rebound_dip=skipped_dip_count > 0,
                        paired_other_delta_pct=paired_other_delta,
                    )
                )
                anchor_snap = curr_s
                anchor_f = curr_f
                stale_conv_ids.clear()
                skipped_subagent = False
                skipped_dip_count = 0

            win_end_cand_idx: int = len(bucket_candidates)
            total_w_delta: float = (
                float(first_snap["remaining_fraction"]) - anchor_f
            ) * 100.0
            if (
                total_w_delta > FRACTION_EPSILON * 100.0
                or win_end_cand_idx > win_start_cand_idx
            ):
                win_bounds.append(
                    (w_key, first_snap, anchor_snap, win_start_cand_idx, win_end_cand_idx)
                )

        bucket_finalized: list[QuotaInterval] = _apply_local_reliability_filters(
            bucket_candidates
        )
        all_intervals.extend(bucket_finalized)

        win_reconciliations: list[WindowReconciliation] = []
        for w_key, first_snap, anchor_snap, start_i, end_i in win_bounds:
            win_intervals: list[QuotaInterval] = bucket_finalized[start_i:end_i]
            anchor_f = float(anchor_snap["remaining_fraction"])
            total_w_delta = (
                float(first_snap["remaining_fraction"]) - anchor_f
            ) * 100.0
            priced_ivs: list[QuotaInterval] = [
                iv for iv in win_intervals if iv.cost_usd is not None
            ]
            priced_cost: float = sum(
                iv.cost_usd for iv in priced_ivs if iv.cost_usd is not None
            )
            win_in_cost: float = sum(
                iv.input_cost_usd
                for iv in priced_ivs
                if iv.input_cost_usd is not None
            )
            win_cr_cost: float = sum(
                iv.cache_cost_usd
                for iv in priced_ivs
                if iv.cache_cost_usd is not None
            )
            win_out_cost: float = sum(
                iv.output_cost_usd
                for iv in priced_ivs
                if iv.output_cost_usd is not None
            )
            win_main_cost: float = sum(iv.main_cost_usd for iv in priced_ivs)
            win_csub_cost: float = sum(iv.custom_sub_cost_usd for iv in priced_ivs)
            win_bsub_cost: float = sum(iv.builtin_sub_cost_usd for iv in priced_ivs)
            win_untracked_cost: float = sum(
                iv.untracked_cost_usd for iv in priced_ivs
            )
            total_w_tokens: int = sum(iv.total_tokens for iv in win_intervals)
            clean_cnt: int = sum(1 for iv in win_intervals if iv.is_clean)
            unpriced_cnt: int = sum(
                1 for iv in win_intervals if "unpriced_model" in iv.confounders
            )
            conf_cnt: int = len(win_intervals) - clean_cnt
            win_usd_per_pct: float | None = (
                (priced_cost / total_w_delta) if total_w_delta > 0.0 else None
            )
            win_nc_per_pct: float | None = (
                ((win_in_cost + win_out_cost) / total_w_delta)
                if total_w_delta > 0.0
                else None
            )
            win_reconciliations.append(
                WindowReconciliation(
                    window_reset_time=w_key,
                    first_ts=float(first_snap["ts"]),
                    last_ts=float(anchor_snap["ts"]),
                    start_fraction=float(first_snap["remaining_fraction"]),
                    end_fraction=anchor_f,
                    total_delta_pct=max(0.0, total_w_delta),
                    total_cost_usd=priced_cost,
                    input_cost_usd=win_in_cost,
                    cache_cost_usd=win_cr_cost,
                    output_cost_usd=win_out_cost,
                    main_cost_usd=win_main_cost,
                    custom_sub_cost_usd=win_csub_cost,
                    builtin_sub_cost_usd=win_bsub_cost,
                    untracked_cost_usd=win_untracked_cost,
                    total_tokens=total_w_tokens,
                    clean_intervals=clean_cnt,
                    confounded_intervals=conf_cnt,
                    unpriced_intervals=unpriced_cnt,
                    window_usd_per_pct=win_usd_per_pct,
                    window_non_cache_usd_per_pct=win_nc_per_pct,
                )
            )

        windows_map[(email, plan_tier, bucket)] = win_reconciliations

    return all_intervals, windows_map
