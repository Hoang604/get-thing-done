#!/usr/bin/env python3
"""Persistent Gemini quota-to-USD tracer and diagnostic CLI (`quota-trace`)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

DEFAULT_DB_PATH: Path = Path.home() / ".gemini" / "quota_trace.sqlite3"
DEFAULT_BRAIN_DIR: Path = Path.home() / ".gemini" / "antigravity-cli" / "brain"
DEFAULT_CACHE_TTL_PATH: Path = Path(
    os.environ.get("AGY_CACHE_TTL_FILE", "/tmp/agy_cache_ttl.json")
)
DEFAULT_REQ_TS_DIR: Path = Path(os.environ.get("AGY_REQ_TS_DIR", "/tmp"))
TTL_MIN_PREV_TOKENS: int = 10_000
TTL_COMPACTION_DROP_RATIO: float = 0.70
TTL_HIT_RATIO_THRESHOLD: float = 0.50
TTL_MISS_RATIO_THRESHOLD: float = 0.20
TTL_NON_TTL_BREAK_MAX_SEC: float = 30.0
TTL_MAX_GAP_SEC: float = 86_400.0
TTL_DEFAULT_WINDOW_DAYS: int = 14
GEMINI_BUCKETS: tuple[str, str] = ("gemini-5h", "gemini-weekly")
FRACTION_EPSILON: float = 1e-9
RESET_TIME_JITTER_SECONDS: float = 120.0
SUBAGENT_LOG_INTERVAL_SECONDS: float = 30.0
BUILTIN_SUBAGENT_TYPES: frozenset[str] = frozenset(
    {"self", "research", "image-generator"}
)
_CONV_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_UUID_RE: re.Pattern[str] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
_CREATED_SUBAGENT_MARKER: str = "Created the following subagent:"
_EFFORT_SUFFIXES: tuple[str, ...] = ("xhigh", "high", "medium", "low")


@dataclass(frozen=True)
class ModelPricing:
    canonical_name: str
    input_per_m: float
    cache_read_per_m: float
    output_per_m: float


# Single canonical USD/1M-token pricing table for Gemini models (Standard API tier).
_GEMINI_PRICING_RULES: tuple[tuple[tuple[str, ...], ModelPricing], ...] = (
    (
        ("3.1 pro", "gemini-3.1-pro"),
        ModelPricing("Gemini 3.1 Pro", 2.00, 0.50, 12.00),
    ),
    (
        ("3.5 flash", "gemini-3.5-flash"),
        ModelPricing("Gemini 3.5 Flash", 1.50, 0.15, 9.00),
    ),
    (
        ("3.7 flash", "gemini-3.7-flash"),
        ModelPricing("Gemini 3.7 Flash", 0.75, 0.075, 3.50),
    ),
    (
        ("4 hydrogen", "gemini-4-hydrogen"),
        ModelPricing("Gemini 4 Hydrogen", 1.50, 0.075, 7.50),
    ),
    (
        ("4 argon", "gemini-4-argon"),
        ModelPricing("Gemini 4 Argon", 2.00, 0.10, 10.00),
    ),
    (
        ("4 carbon", "gemini-4-carbon"),
        ModelPricing("Gemini 4 Carbon", 2.00, 0.10, 10.00),
    ),
    (
        ("4 neon", "gemini-4-neon"),
        ModelPricing("Gemini 4 Neon", 3.00, 0.15, 15.00),
    ),
)

_NON_GEMINI_MARKERS: tuple[str, ...] = ("claude", "gpt-", "o1", "o3", "o4", "codex")


@dataclass(frozen=True)
class QuotaReading:
    bucket: str
    remaining_fraction: float
    # Absent when the upstream quota payload omits an ISO reset timestamp.
    reset_time: str | None
    # Absent when the upstream quota payload omits remaining reset seconds.
    reset_in_seconds: int | None


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    output_tokens: int

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_create_tokens
            + self.output_tokens
        )

    @property
    def usage_sig(self) -> str:
        if self.cache_create_tokens > 0:
            return (
                f"{self.input_tokens}:{self.cache_create_tokens}:"
                f"{self.cache_read_tokens}:{self.output_tokens}"
            )
        return f"{self.input_tokens}:{self.cache_read_tokens}:{self.output_tokens}"


@dataclass(frozen=True)
class IngestPayload:
    ts: float
    email: str
    # Empty when the CLI payload omits plan_tier.
    plan_tier: str
    conversation_id: str
    model_name: str
    model_family: str
    # Empty when the CLI payload omits model.effort.
    effort: str
    exceeds_200k: bool
    running_subagents: int
    # Absent when current_usage is not populated in the statusline tick.
    usage: TokenUsage | None
    quotas: tuple[QuotaReading, ...]
    # Absent when pre_invocation did not record a request start timestamp.
    req_start_ts: float | None = None


@dataclass(frozen=True)
class CacheTtlEstimate:
    model_family: str
    status: str  # "converged" | "bounded" | "lower_bound" | "insufficient"
    # Point estimate in seconds when status == "converged"; None otherwise.
    est_sec: int | None
    # Highest reliable hit gap (p95 when hit_count >= 5, else max) in seconds; None when hit_count == 0.
    low_sec: int | None
    # Lowest reliable miss gap (p05 when miss_count >= 5, else min) in seconds; None when miss_count == 0.
    high_sec: int | None
    hit_count: int
    miss_count: int
    non_ttl_breaks: int


@dataclass(frozen=True)
class SyncSummary:
    scanned_parents: int
    discovered_subagents: int
    synced_conversations: int
    synced_steps: int
    skipped_untracked_multi_account: bool


@dataclass(frozen=True)
class AgentSpendRow:
    label: str
    agent_kind: str
    step_count: int
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    input_cost_usd: float
    cache_cost_usd: float
    output_cost_usd: float
    total_cost_usd: float


@dataclass(frozen=True)
class SubagentMultiplierSummary:
    windows_used: int
    baseline_intervals: int
    custom_sub_intervals: int
    baseline_delta_pct: float
    baseline_total_usd: float
    baseline_non_cache_usd: float
    custom_phase_delta_pct: float
    custom_sub_usd: float
    custom_sub_non_cache_usd: float
    other_usd_in_custom_phases: float
    other_non_cache_usd_in_custom_phases: float
    # None when baseline_delta_pct <= 0.
    baseline_usd_per_pct: float | None
    # None when baseline_delta_pct <= 0.
    baseline_non_cache_usd_per_pct: float | None
    # None when baseline_usd_per_pct is None or <= 0.
    expected_delta_1x: float | None
    # None when baseline_usd_per_pct is None or <= 0.
    expected_delta_4x: float | None
    # None when custom_sub_usd <= 0 or baseline_usd_per_pct is None.
    implied_k_total: float | None
    # None when custom_sub_non_cache_usd <= 0 or baseline_non_cache_usd_per_pct is None.
    implied_k_non_cache: float | None
    verdict: str


@dataclass(frozen=True)
class QuotaInterval:
    email: str
    plan_tier: str
    bucket: str
    window_reset_time: str
    start_ts: float
    end_ts: float
    start_fraction: float
    end_fraction: float
    delta_pct: float
    step_count: int
    conversation_ids: tuple[str, ...]
    model_label: str
    effort_label: str
    exceeds_200k_label: str
    input_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    output_tokens: int
    total_tokens: int
    # None when any Gemini step in the interval uses a model without pricing.
    cost_usd: float | None
    # None when cost_usd is None.
    input_cost_usd: float | None
    # None when cost_usd is None.
    cache_cost_usd: float | None
    # None when cost_usd is None.
    output_cost_usd: float | None
    # None when cost_usd is None.
    non_cache_cost_usd: float | None
    # None when cost_usd is None.
    usd_per_pct: float | None
    # None when non_cache_cost_usd is None.
    non_cache_usd_per_pct: float | None
    tokens_per_pct: float
    cache_ratio: float
    output_ratio: float
    quota_zone: str
    main_cost_usd: float
    custom_sub_cost_usd: float
    builtin_sub_cost_usd: float
    untracked_cost_usd: float
    custom_sub_non_cache_usd: float
    custom_sub_share: float
    confounders: tuple[str, ...]
    unpriced_models: tuple[str, ...]

    @property
    def is_clean(self) -> bool:
        return len(self.confounders) == 0


@dataclass(frozen=True)
class DistributionStats:
    count: int
    min_val: float
    p10: float
    median: float
    mean: float
    p90: float
    max_val: float
    # None when count < 2 or mean == 0.
    cv_pct: float | None


@dataclass(frozen=True)
class FactorRow:
    label: str
    count: int
    median_usd_per_pct: float
    p10_usd_per_pct: float
    p90_usd_per_pct: float
    median_tokens_per_pct: float
    total_delta_pct: float
    total_cost_usd: float


@dataclass(frozen=True)
class WindowReconciliation:
    window_reset_time: str
    first_ts: float
    last_ts: float
    start_fraction: float
    end_fraction: float
    total_delta_pct: float
    total_cost_usd: float
    input_cost_usd: float
    cache_cost_usd: float
    output_cost_usd: float
    main_cost_usd: float
    custom_sub_cost_usd: float
    builtin_sub_cost_usd: float
    untracked_cost_usd: float
    total_tokens: int
    clean_intervals: int
    confounded_intervals: int
    unpriced_intervals: int
    # None when total_delta_pct <= 0.
    window_usd_per_pct: float | None
    # None when total_delta_pct <= 0.
    window_non_cache_usd_per_pct: float | None


@dataclass(frozen=True)
class AnomalyRecord:
    kind: str
    ts: float
    bucket: str
    model_label: str
    delta_pct: float
    # None when interval has an unpriced model.
    cost_usd: float | None
    # None when cost_usd is None.
    usd_per_pct: float | None
    detail: str


@dataclass(frozen=True)
class QuantizationSummary:
    sample_count: int
    # None when sample_count == 0.
    min_delta_pct: float | None
    # None when sample_count == 0.
    median_delta_pct: float | None
    distinct_rounded_steps: int
    top_steps: tuple[tuple[float, int], ...]


@dataclass(frozen=True)
class BucketReport:
    email: str
    plan_tier: str
    bucket: str
    total_intervals: int
    clean_intervals: int
    confounded_intervals: int
    unpriced_intervals: int
    analyzed_intervals: int
    # None when no priced intervals exist in the analyzed set.
    usd_per_pct_stats: DistributionStats | None
    # None when no intervals exist in the analyzed set.
    tokens_per_pct_stats: DistributionStats | None
    factor_breakdowns: dict[str, tuple[FactorRow, ...]]
    windows: tuple[WindowReconciliation, ...]
    agent_spend: tuple[AgentSpendRow, ...]
    agent_type_spend: tuple[AgentSpendRow, ...]
    # None when no custom subagent spend exists in this bucket.
    subagent_multiplier: SubagentMultiplierSummary | None
    anomalies: tuple[AnomalyRecord, ...]
    quantization: QuantizationSummary


def classify_model_family(model_name: str) -> str:
    lowered: str = model_name.strip().lower()
    if not lowered:
        return "other"
    for marker in _NON_GEMINI_MARKERS:
        if marker in lowered:
            return "other"
    if "gemini" in lowered:
        return "gemini"
    for patterns, _ in _GEMINI_PRICING_RULES:
        if any(pat in lowered for pat in patterns):
            return "gemini"
    return "other"


def lookup_gemini_pricing(model_name: str) -> ModelPricing | None:
    lowered: str = model_name.strip().lower()
    if not lowered:
        return None
    for patterns, pricing in _GEMINI_PRICING_RULES:
        if any(pat in lowered for pat in patterns):
            return pricing
    return None


def compute_step_cost_breakdown(
    model_name: str,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
) -> tuple[float, float, float] | None:
    pricing: ModelPricing | None = lookup_gemini_pricing(model_name)
    if pricing is None:
        return None
    return (
        (input_tokens * pricing.input_per_m) / 1_000_000.0,
        (cache_read_tokens * pricing.cache_read_per_m) / 1_000_000.0,
        (output_tokens * pricing.output_per_m) / 1_000_000.0,
    )


def compute_step_cost_usd(
    model_name: str,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
) -> float | None:
    parts: tuple[float, float, float] | None = compute_step_cost_breakdown(
        model_name, input_tokens, cache_read_tokens, output_tokens
    )
    if parts is None:
        return None
    return parts[0] + parts[1] + parts[2]


def _parse_non_negative_int(val: object) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and math.isfinite(val) and val >= 0 and val.is_integer():
        return int(val)
    return None


def _parse_fraction(val: object) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and math.isfinite(val):
        fval: float = float(val)
        if 0.0 <= fval <= 1.0:
            return fval
    return None


def _parse_iso_epoch(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    text: str = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt: datetime = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_ingest_payload(raw_obj: object, now_ts: float | None = None) -> IngestPayload:
    if not isinstance(raw_obj, dict):
        raise ValueError("statusline payload must be a JSON object")

    ts: float = now_ts if now_ts is not None else time.time()

    email_obj: object = raw_obj.get("email")
    if not isinstance(email_obj, str) or not email_obj.strip():
        user_obj: object = raw_obj.get("user")
        if isinstance(user_obj, dict):
            email_obj = user_obj.get("email")
    if not isinstance(email_obj, str) or not email_obj.strip():
        raise ValueError("missing required email")
    email: str = email_obj.strip()

    conv_obj: object = raw_obj.get("conversation_id")
    if not isinstance(conv_obj, str) or not conv_obj.strip():
        raise ValueError("missing required conversation_id")
    conversation_id: str = conv_obj.strip()

    plan_tier_obj: object = raw_obj.get("plan_tier")
    plan_tier: str = (
        plan_tier_obj.strip() if isinstance(plan_tier_obj, str) else ""
    )

    model_name: str = ""
    effort: str = ""
    model_obj: object = raw_obj.get("model")
    if isinstance(model_obj, dict):
        dn: object = model_obj.get("display_name")
        mid: object = model_obj.get("id")
        if isinstance(dn, str) and dn.strip():
            model_name = dn.strip()
        elif isinstance(mid, str) and mid.strip():
            model_name = mid.strip()
        eff: object = model_obj.get("effort")
        if isinstance(eff, str) and eff.strip():
            effort = eff.strip().lower()

    exceeds_200k_obj: object = raw_obj.get("exceeds_200k_tokens")
    exceeds_200k: bool = exceeds_200k_obj is True

    running_subagents: int = 0
    subagents_obj: object = raw_obj.get("subagents")
    if isinstance(subagents_obj, list):
        for item in subagents_obj:
            if isinstance(item, dict) and item.get("status") == "running":
                running_subagents += 1

    usage: TokenUsage | None = None
    ctx_obj: object = raw_obj.get("context_window")
    if isinstance(ctx_obj, dict):
        cu_obj: object = ctx_obj.get("current_usage")
        if isinstance(cu_obj, dict):
            in_tok: int | None = _parse_non_negative_int(cu_obj.get("input_tokens", 0))
            out_tok: int | None = _parse_non_negative_int(cu_obj.get("output_tokens", 0))
            cr_tok: int | None = _parse_non_negative_int(
                cu_obj.get("cache_read_input_tokens", 0)
            )
            cc_tok: int | None = _parse_non_negative_int(
                cu_obj.get("cache_creation_input_tokens", 0)
            )
            if None in (in_tok, out_tok, cr_tok, cc_tok):
                raise ValueError("invalid non-negative integer in current_usage")
            assert (
                in_tok is not None
                and out_tok is not None
                and cr_tok is not None
                and cc_tok is not None
            )
            usage = TokenUsage(
                input_tokens=in_tok,
                cache_read_tokens=cr_tok,
                cache_create_tokens=cc_tok,
                output_tokens=out_tok,
            )

    quotas: list[QuotaReading] = []
    quota_root: object = raw_obj.get("quota")
    if not isinstance(quota_root, dict):
        quota_root = raw_obj.get("quotas")
    if isinstance(quota_root, dict):
        for bucket in GEMINI_BUCKETS:
            entry: object = quota_root.get(bucket)
            if not isinstance(entry, dict):
                continue
            frac: float | None = _parse_fraction(entry.get("remaining_fraction"))
            if frac is None:
                continue
            rt_obj: object = entry.get("reset_time")
            rt: str | None = (
                rt_obj.strip() if isinstance(rt_obj, str) and rt_obj.strip() else None
            )
            rs_obj: object = entry.get("reset_in_seconds")
            rs: int | None = _parse_non_negative_int(rs_obj)
            quotas.append(
                QuotaReading(
                    bucket=bucket,
                    remaining_fraction=frac,
                    reset_time=rt,
                    reset_in_seconds=rs,
                )
            )

    raw_req_ts: object = raw_obj.get("req_start_ts")
    req_start_ts: float | None = None
    if (
        isinstance(raw_req_ts, (int, float))
        and not isinstance(raw_req_ts, bool)
        and math.isfinite(float(raw_req_ts))
        and 0.0 < float(raw_req_ts) <= ts
    ):
        req_start_ts = float(raw_req_ts)
    else:
        req_start_ts = _read_req_start_ts(conversation_id, ts)

    return IngestPayload(
        ts=ts,
        email=email,
        plan_tier=plan_tier,
        conversation_id=conversation_id,
        model_name=model_name,
        model_family=classify_model_family(model_name),
        effort=effort,
        exceeds_200k=exceeds_200k,
        running_subagents=running_subagents,
        usage=usage,
        quotas=tuple(quotas),
        req_start_ts=req_start_ts,
    )


def _read_req_start_ts(
    conversation_id: str,
    resp_ts: float,
    req_ts_dir: Path = DEFAULT_REQ_TS_DIR,
) -> float | None:
    clean_id: str = re.sub(r"[^a-zA-Z0-9_-]", "_", conversation_id) or "default"
    req_file: Path = req_ts_dir / f"agy_req_ts_{clean_id}"
    if not req_file.is_file():
        return None
    try:
        val: float = float(req_file.read_text(encoding="utf-8", errors="ignore").strip())
    except (OSError, ValueError):
        return None
    if math.isfinite(val) and 0.0 < val <= resp_ts:
        return val
    return None


def _connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS usage_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            email TEXT NOT NULL,
            plan_tier TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_family TEXT NOT NULL,
            effort TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_create_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            exceeds_200k INTEGER NOT NULL,
            running_subagents INTEGER NOT NULL,
            usage_sig TEXT NOT NULL,
            req_start_ts REAL
        );
        CREATE INDEX IF NOT EXISTS idx_usage_email_ts
            ON usage_steps(email, ts);

        CREATE TABLE IF NOT EXISTS quota_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            email TEXT NOT NULL,
            plan_tier TEXT NOT NULL,
            bucket TEXT NOT NULL,
            remaining_fraction REAL NOT NULL,
            reset_time TEXT,
            reset_in_seconds INTEGER,
            conversation_id TEXT NOT NULL,
            running_subagents INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_quota_acct_bucket_ts
            ON quota_snapshots(email, plan_tier, bucket, ts, id);

        CREATE TABLE IF NOT EXISTS subagent_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            email TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            running_subagents INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_subagent_email_ts
            ON subagent_ticks(email, ts);

        CREATE TABLE IF NOT EXISTS conv_cursors (
            conversation_id TEXT PRIMARY KEY,
            last_usage_sig TEXT NOT NULL,
            last_running_subagents INTEGER NOT NULL,
            last_subagent_log_ts REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quota_cursors (
            email TEXT NOT NULL,
            plan_tier TEXT NOT NULL,
            bucket TEXT NOT NULL,
            last_fraction REAL NOT NULL,
            last_reset_time TEXT,
            PRIMARY KEY (email, plan_tier, bucket)
        );

        CREATE TABLE IF NOT EXISTS transcript_convs (
            conversation_id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            plan_tier TEXT NOT NULL,
            parent_conversation_id TEXT NOT NULL,
            agent_kind TEXT NOT NULL,
            agent_type TEXT NOT NULL,
            role TEXT NOT NULL,
            last_mtime REAL NOT NULL,
            last_size INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS transcript_steps (
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            ts REAL NOT NULL,
            email TEXT NOT NULL,
            plan_tier TEXT NOT NULL,
            agent_kind TEXT NOT NULL,
            agent_type TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_family TEXT NOT NULL,
            effort TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            exceeds_200k INTEGER NOT NULL,
            PRIMARY KEY (conversation_id, step_index)
        );
        CREATE INDEX IF NOT EXISTS idx_transcript_steps_email_ts
            ON transcript_steps(email, ts);
        """
    )
    usage_cols: set[str] = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info(usage_steps)")
    }
    if "req_start_ts" not in usage_cols:
        conn.execute("ALTER TABLE usage_steps ADD COLUMN req_start_ts REAL")
    return conn


def _reset_time_changed(prev_rt: str | None, curr_rt: str | None) -> bool:
    if prev_rt is None or curr_rt is None:
        return False
    if prev_rt == curr_rt:
        return False
    prev_ep: float | None = _parse_iso_epoch(prev_rt)
    curr_ep: float | None = _parse_iso_epoch(curr_rt)
    if prev_ep is None or curr_ep is None:
        return prev_rt != curr_rt
    return abs(curr_ep - prev_ep) > RESET_TIME_JITTER_SECONDS


def ingest_payload(
    payload: IngestPayload,
    db_path: Path = DEFAULT_DB_PATH,
    *,
    ttl_snapshot_path: Path | None = None,
) -> bool:
    """Persist new usage steps, quota changes, and subagent activity; return True if any row was inserted."""
    inserted: bool = False
    usage_inserted: bool = False
    conn: sqlite3.Connection = _connect_db(db_path)
    try:
        with conn:
            cur_row: sqlite3.Row | None = conn.execute(
                "SELECT last_usage_sig, last_running_subagents, last_subagent_log_ts "
                "FROM conv_cursors WHERE conversation_id = ?",
                (payload.conversation_id,),
            ).fetchone()
            last_sig: str = str(cur_row["last_usage_sig"]) if cur_row else ""
            last_sub: int = int(cur_row["last_running_subagents"]) if cur_row else 0
            last_sub_ts: float = (
                float(cur_row["last_subagent_log_ts"]) if cur_row else 0.0
            )

            new_sig: str = last_sig
            if (
                payload.usage is not None
                and payload.usage.total_tokens > 0
                and payload.usage.usage_sig != last_sig
            ):
                conn.execute(
                    """
                    INSERT INTO usage_steps (
                        ts, email, plan_tier, conversation_id, model_name,
                        model_family, effort, input_tokens, cache_read_tokens,
                        cache_create_tokens, output_tokens, exceeds_200k,
                        running_subagents, usage_sig, req_start_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload.ts,
                        payload.email,
                        payload.plan_tier,
                        payload.conversation_id,
                        payload.model_name,
                        payload.model_family,
                        payload.effort,
                        payload.usage.input_tokens,
                        payload.usage.cache_read_tokens,
                        payload.usage.cache_create_tokens,
                        payload.usage.output_tokens,
                        1 if payload.exceeds_200k else 0,
                        payload.running_subagents,
                        payload.usage.usage_sig,
                        payload.req_start_ts,
                    ),
                )
                new_sig = payload.usage.usage_sig
                inserted = True
                usage_inserted = True

            new_sub_ts: float = last_sub_ts
            if payload.running_subagents > 0 and (
                last_sub == 0
                or (payload.ts - last_sub_ts) >= SUBAGENT_LOG_INTERVAL_SECONDS
            ):
                conn.execute(
                    "INSERT INTO subagent_ticks (ts, email, conversation_id, running_subagents) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        payload.ts,
                        payload.email,
                        payload.conversation_id,
                        payload.running_subagents,
                    ),
                )
                new_sub_ts = payload.ts
                inserted = True

            if (
                cur_row is None
                or new_sig != last_sig
                or payload.running_subagents != last_sub
                or new_sub_ts != last_sub_ts
            ):
                conn.execute(
                    """
                    INSERT INTO conv_cursors (
                        conversation_id, last_usage_sig, last_running_subagents, last_subagent_log_ts
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        last_usage_sig = excluded.last_usage_sig,
                        last_running_subagents = excluded.last_running_subagents,
                        last_subagent_log_ts = excluded.last_subagent_log_ts
                    """,
                    (
                        payload.conversation_id,
                        new_sig,
                        payload.running_subagents,
                        new_sub_ts,
                    ),
                )

            for q in payload.quotas:
                q_row: sqlite3.Row | None = conn.execute(
                    "SELECT last_fraction, last_reset_time FROM quota_cursors "
                    "WHERE email = ? AND plan_tier = ? AND bucket = ?",
                    (payload.email, payload.plan_tier, q.bucket),
                ).fetchone()

                should_record: bool = False
                if q_row is None:
                    should_record = True
                else:
                    prev_frac: float = float(q_row["last_fraction"])
                    prev_rt: str | None = (
                        str(q_row["last_reset_time"])
                        if q_row["last_reset_time"] is not None
                        else None
                    )
                    if (
                        abs(q.remaining_fraction - prev_frac) > FRACTION_EPSILON
                        or _reset_time_changed(prev_rt, q.reset_time)
                    ):
                        should_record = True

                if should_record:
                    conn.execute(
                        """
                        INSERT INTO quota_snapshots (
                            ts, email, plan_tier, bucket, remaining_fraction,
                            reset_time, reset_in_seconds, conversation_id, running_subagents
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            payload.ts,
                            payload.email,
                            payload.plan_tier,
                            q.bucket,
                            q.remaining_fraction,
                            q.reset_time,
                            q.reset_in_seconds,
                            payload.conversation_id,
                            payload.running_subagents,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO quota_cursors (
                            email, plan_tier, bucket, last_fraction, last_reset_time
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(email, plan_tier, bucket) DO UPDATE SET
                            last_fraction = excluded.last_fraction,
                            last_reset_time = excluded.last_reset_time
                        """,
                        (
                            payload.email,
                            payload.plan_tier,
                            q.bucket,
                            q.remaining_fraction,
                            q.reset_time,
                        ),
                    )
                    inserted = True
    finally:
        conn.close()
    if usage_inserted and ttl_snapshot_path is not None:
        try:
            estimates: dict[str, CacheTtlEstimate] = estimate_cache_ttl_by_family(
                db_path=db_path, now_ts=payload.ts
            )
            write_cache_ttl_snapshot(estimates, snapshot_path=ttl_snapshot_path)
        except Exception:
            pass
    return inserted


def _optimal_ttl_threshold(hits: Sequence[float], misses: Sequence[float]) -> float:
    """Return conservative 1D decision-stump threshold minimizing hit/miss errors."""
    points: list[float] = sorted({*hits, *misses})
    if len(points) == 1:
        return points[0]
    candidates: list[float] = [
        (points[idx] + points[idx + 1]) / 2.0 for idx in range(len(points) - 1)
    ]
    best_t: float = candidates[0]
    best_err: int = len(hits) + len(misses) + 1
    for cand in candidates:
        err: int = sum(1 for h in hits if h > cand) + sum(
            1 for m in misses if m <= cand
        )
        # Strict '<' breaks ties toward the shorter, more conservative TTL.
        if err < best_err:
            best_err = err
            best_t = cand
    return best_t


def _canonical_ttl_model(model_name: str, model_family: str) -> str:
    pricing: ModelPricing | None = lookup_gemini_pricing(model_name)
    if pricing is not None:
        return pricing.canonical_name
    cleaned: str = re.sub(
        r"\s*\((?:low|medium|high|xhigh)\)\s*$",
        "",
        model_name.strip(),
        flags=re.IGNORECASE,
    )
    return cleaned or model_family or "Unknown"


def estimate_cache_ttl_by_family(
    db_path: Path = DEFAULT_DB_PATH,
    *,
    now_ts: float | None = None,
    window_days: int = TTL_DEFAULT_WINDOW_DAYS,
) -> dict[str, CacheTtlEstimate]:
    """Estimate per-model-family cache TTL from consecutive same-conversation,
    same-model usage_steps pairs within window_days. Filters prev_total < 10_000,
    compaction drops (cur_total < 0.7 * prev_total), ambiguous hit ratios [0.20, 0.50),
    and <30s non-TTL prefix breaks (counted separately in non_ttl_breaks)."""
    if not db_path.is_file():
        return {}

    ref_ts: float = time.time() if now_ts is None else now_ts
    cutoff_ts: float = ref_ts - max(1, window_days) * 86_400.0

    conn: sqlite3.Connection = _connect_db(db_path)
    try:
        rows: list[sqlite3.Row] = conn.execute(
            """
            SELECT conversation_id, ts, req_start_ts, model_name, model_family,
                   input_tokens, cache_read_tokens, cache_create_tokens
            FROM usage_steps
            WHERE ts >= ?
            ORDER BY conversation_id ASC, ts ASC, id ASC
            """,
            (cutoff_ts,),
        ).fetchall()
    finally:
        conn.close()

    hits_by_family: dict[str, list[float]] = {}
    misses_by_family: dict[str, list[float]] = {}
    breaks_by_family: dict[str, int] = {}
    families: set[str] = set()

    prev_row: sqlite3.Row | None = None
    for row in rows:
        if prev_row is not None and (
            str(prev_row["conversation_id"]) == str(row["conversation_id"])
            and str(prev_row["model_name"]) == str(row["model_name"])
        ):
            prev_total: int = (
                int(prev_row["input_tokens"])
                + int(prev_row["cache_read_tokens"])
                + int(prev_row["cache_create_tokens"])
            )
            cur_in: int = int(row["input_tokens"])
            cur_cr: int = int(row["cache_read_tokens"])
            cur_cc: int = int(row["cache_create_tokens"])
            cur_total: int = cur_in + cur_cr + cur_cc
            if (
                prev_total >= TTL_MIN_PREV_TOKENS
                and cur_total >= prev_total * TTL_COMPACTION_DROP_RATIO
            ):
                prev_ts: float = float(prev_row["ts"])
                cur_ts: float = float(row["ts"])
                raw_req: object = row["req_start_ts"]
                eff_ts: float = (
                    float(raw_req)
                    if isinstance(raw_req, (int, float))
                    and prev_ts < float(raw_req) <= cur_ts
                    else cur_ts
                )
                dt: float = eff_ts - prev_ts
                if 0.0 < dt <= TTL_MAX_GAP_SEC:
                    family: str = _canonical_ttl_model(
                        str(row["model_name"]), str(row["model_family"])
                    )
                    hit_ratio: float = cur_cr / float(prev_total)
                    if hit_ratio >= TTL_HIT_RATIO_THRESHOLD:
                        families.add(family)
                        hits_by_family.setdefault(family, []).append(dt)
                    elif hit_ratio < TTL_MISS_RATIO_THRESHOLD:
                        families.add(family)
                        if dt < TTL_NON_TTL_BREAK_MAX_SEC:
                            breaks_by_family[family] = (
                                breaks_by_family.get(family, 0) + 1
                            )
                        else:
                            misses_by_family.setdefault(family, []).append(dt)
        prev_row = row

    estimates: dict[str, CacheTtlEstimate] = {}
    for family in sorted(families):
        h: list[float] = sorted(hits_by_family.get(family, ()))
        m: list[float] = sorted(misses_by_family.get(family, ()))
        non_ttl: int = breaks_by_family.get(family, 0)
        low_sec: int | None = (
            int(round(_percentile(h, 0.95)))
            if len(h) >= 5
            else (int(round(h[-1])) if h else None)
        )
        high_sec: int | None = (
            int(round(_percentile(m, 0.05)))
            if len(m) >= 5
            else (int(round(m[0])) if m else None)
        )

        status: str
        est_sec: int | None = None
        if (
            len(h) >= 5
            and len(m) >= 3
            and low_sec is not None
            and high_sec is not None
            and high_sec <= max(low_sec * 2.0, low_sec + 180)
        ):
            t_star: float = _optimal_ttl_threshold(h, m)
            lo_bound: int = min(low_sec, high_sec)
            hi_bound: int = max(low_sec, high_sec)
            est_sec = max(lo_bound, min(hi_bound, int(round(t_star))))
            status = "converged"
        elif len(h) >= 1 and len(m) >= 1:
            status = "bounded"
        elif len(h) >= 3 and len(m) == 0 and low_sec is not None and low_sec >= 60:
            status = "lower_bound"
        else:
            status = "insufficient"

        estimates[family] = CacheTtlEstimate(
            model_family=family,
            status=status,
            est_sec=est_sec,
            low_sec=low_sec,
            high_sec=high_sec,
            hit_count=len(h),
            miss_count=len(m),
            non_ttl_breaks=non_ttl,
        )
    return estimates


def write_cache_ttl_snapshot(
    estimates: dict[str, CacheTtlEstimate],
    snapshot_path: Path = DEFAULT_CACHE_TTL_PATH,
) -> None:
    """Atomically write per-family TTL estimates as JSON for statusline.sh."""
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, dict[str, object]] = {
        family: asdict(est) for family, est in sorted(estimates.items())
    }
    serialized: str = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=snapshot_path.parent,
            prefix=f".{snapshot_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
            tmp_fh.write(serialized)
        os.replace(tmp_path, snapshot_path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _fmt_ttl_seconds(sec: int | None) -> str:
    if sec is None:
        return "-"
    if sec >= 3600:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    if sec >= 60:
        return f"{round(sec / 60)}m"
    return f"{sec}s"


def render_ttl_report(estimates: dict[str, CacheTtlEstimate]) -> str:
    """Render a human-readable table of per-family TTL estimates and non-TTL breaks."""
    if not estimates:
        return "No cache TTL samples available."
    rows: list[list[str]] = []
    for family in sorted(estimates):
        est: CacheTtlEstimate = estimates[family]
        rows.append(
            [
                family,
                est.status,
                _fmt_ttl_seconds(est.est_sec),
                f"{_fmt_ttl_seconds(est.low_sec)}..{_fmt_ttl_seconds(est.high_sec)}",
                str(est.hit_count),
                str(est.miss_count),
                str(est.non_ttl_breaks),
            ]
        )
    return "\n".join(
        _fmt_table(
            ("Model Family", "Status", "Est TTL", "Low..High", "Hits", "Misses", "Non-TTL (<30s)"),
            rows,
        )
    )


def _extract_effort_from_model(model_name: str) -> str:
    lowered: str = model_name.strip().lower()
    if not lowered:
        return ""
    for suffix in _EFFORT_SUFFIXES:
        if lowered.endswith(f"-{suffix}") or lowered.endswith(f"({suffix})"):
            return suffix
    return ""


def _resolve_brain_log_path(
    brain_dir: Path, conversation_id: str, filename: str
) -> Path | None:
    if not _CONV_ID_RE.match(conversation_id):
        return None
    base: Path = brain_dir.resolve()
    candidate: Path = (
        base / conversation_id / ".system_generated" / "logs" / filename
    ).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _read_full_line_content(
    full_path: Path | None, line_index: int
) -> str | None:
    if full_path is None:
        return None
    try:
        with full_path.open("r", encoding="utf-8") as fh:
            for idx, raw_line in enumerate(fh):
                if idx == line_index:
                    obj: object = json.loads(raw_line)
                    if isinstance(obj, dict):
                        content_obj: object = obj.get("content")
                        if isinstance(content_obj, str):
                            return content_obj
                    return None
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _extract_child_id_from_content(content: str, parent_cid: str) -> str | None:
    marker_pos: int = content.find(_CREATED_SUBAGENT_MARKER)
    if marker_pos < 0:
        return None
    tail: str = content[marker_pos + len(_CREATED_SUBAGENT_MARKER) :]
    brace_start: int = tail.find("{")
    brace_end: int = tail.rfind("}")
    if 0 <= brace_start < brace_end:
        try:
            payload: object = json.loads(tail[brace_start : brace_end + 1])
            if isinstance(payload, dict):
                cid_obj: object = payload.get("conversationId") or payload.get(
                    "conversation_id"
                )
                if (
                    isinstance(cid_obj, str)
                    and _CONV_ID_RE.match(cid_obj.strip())
                    and cid_obj.strip() != parent_cid
                ):
                    return cid_obj.strip()
        except json.JSONDecodeError:
            pass
    for match in _UUID_RE.findall(tail):
        if match != parent_cid:
            return match
    return None


def _classify_subagent_kind(type_name: str) -> str:
    if type_name.strip().lower() in BUILTIN_SUBAGENT_TYPES:
        return "builtin_sub"
    return "custom_sub"


def _parse_transcript_file(
    transcript_path: Path,
    full_path: Path | None,
    conversation_id: str,
    collect_steps: bool,
) -> tuple[list[tuple[str, str, str]], list[tuple[int, float, str, str, str, int, int, int, int]]]:
    """Return (child_edges[(child_cid, type_name, role)], steps[(step_index, ts, model, fam, effort, in, cr, out, ex200k)])."""
    records: list[tuple[int, dict[str, object]]] = []
    try:
        with transcript_path.open("r", encoding="utf-8") as fh:
            for idx, raw_line in enumerate(fh):
                text: str = raw_line.strip()
                if not text:
                    continue
                try:
                    obj: object = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    records.append((idx, obj))
    except OSError:
        return [], []

    child_edges: list[tuple[str, str, str]] = []
    seen_children: set[str] = set()
    steps: list[tuple[int, float, str, str, str, int, int, int, int]] = []
    last_model: str = ""

    for pos, (line_idx, obj) in enumerate(records):
        rec_type: object = obj.get("type")
        if rec_type == "PLANNER_RESPONSE":
            model_obj: object = obj.get("model")
            if isinstance(model_obj, str) and model_obj.strip():
                last_model = model_obj.strip()

            tcs_obj: object = obj.get("tool_calls")
            invoke_calls: list[tuple[str, str]] = []
            if isinstance(tcs_obj, list):
                for tc in tcs_obj:
                    if not isinstance(tc, dict) or tc.get("name") != "invoke_subagent":
                        continue
                    args_obj: object = tc.get("args")
                    if not isinstance(args_obj, dict):
                        args_obj = tc.get("arguments")
                    if isinstance(args_obj, str):
                        try:
                            args_obj = json.loads(args_obj)
                        except json.JSONDecodeError:
                            args_obj = {}
                    type_name: str = ""
                    role: str = ""
                    if isinstance(args_obj, dict):
                        tn_raw: object = args_obj.get("TypeName") or args_obj.get(
                            "type_name"
                        )
                        if isinstance(tn_raw, str):
                            type_name = tn_raw.strip().strip('"')
                        role_raw: object = args_obj.get("Role") or args_obj.get("role")
                        if isinstance(role_raw, str):
                            role = role_raw.strip().strip('"')
                    invoke_calls.append((type_name, role))

            if invoke_calls:
                child_ids: list[str] = []
                for next_pos in range(pos + 1, len(records)):
                    next_line_idx, next_obj = records[next_pos]
                    if next_obj.get("type") == "PLANNER_RESPONSE":
                        break
                    if next_obj.get("type") != "GENERIC":
                        continue
                    content_obj: object = next_obj.get("content")
                    content: str = content_obj if isinstance(content_obj, str) else ""
                    if _CREATED_SUBAGENT_MARKER not in content:
                        continue
                    child_cid: str | None = _extract_child_id_from_content(
                        content, conversation_id
                    )
                    if child_cid is None:
                        full_content: str | None = _read_full_line_content(
                            full_path, next_line_idx
                        )
                        if full_content is not None:
                            child_cid = _extract_child_id_from_content(
                                full_content, conversation_id
                            )
                    if child_cid is not None:
                        child_ids.append(child_cid)

                for call_idx, (type_name, role) in enumerate(invoke_calls):
                    if call_idx < len(child_ids):
                        cid_found: str = child_ids[call_idx]
                        if cid_found not in seen_children:
                            seen_children.add(cid_found)
                            child_edges.append((cid_found, type_name, role))

        if collect_steps and rec_type in ("PLANNER_RESPONSE", "CHECKPOINT"):
            ts_val: float | None = _parse_iso_epoch(
                str(obj.get("created_at"))
                if isinstance(obj.get("created_at"), str)
                else None
            )
            if ts_val is None:
                continue
            in_tok: int | None = _parse_non_negative_int(obj.get("input_tokens", 0))
            cr_tok: int | None = _parse_non_negative_int(
                obj.get("cache_read_tokens", 0)
            )
            out_tok: int | None = _parse_non_negative_int(obj.get("output_tokens", 0))
            if in_tok is None or cr_tok is None or out_tok is None:
                continue
            if (in_tok + cr_tok + out_tok) <= 0:
                continue
            step_idx_val: int | None = _parse_non_negative_int(obj.get("step_index"))
            step_index: int = step_idx_val if step_idx_val is not None else line_idx
            model_raw: object = obj.get("model")
            model_name: str = (
                model_raw.strip()
                if isinstance(model_raw, str) and model_raw.strip()
                else last_model
            )
            if model_name:
                last_model = model_name
            ex200k: int = 1 if (in_tok + cr_tok) > 200_000 else 0
            steps.append(
                (
                    step_index,
                    ts_val,
                    model_name,
                    classify_model_family(model_name),
                    _extract_effort_from_model(model_name),
                    in_tok,
                    cr_tok,
                    out_tok,
                    ex200k,
                )
            )

    return child_edges, steps


def sync_transcripts(
    db_path: Path = DEFAULT_DB_PATH,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
    include_untracked: bool = False,
) -> SyncSummary:
    """Sync subagent (and optional single-account untracked) transcript usage into SQLite."""
    if not db_path.is_file() or not brain_dir.is_dir():
        return SyncSummary(0, 0, 0, 0, False)

    conn: sqlite3.Connection = _connect_db(db_path)
    try:
        main_convs: dict[str, tuple[str, str]] = {}
        for row in conn.execute(
            """
            SELECT conversation_id, email, plan_tier FROM usage_steps
            UNION
            SELECT conversation_id, email, plan_tier FROM quota_snapshots
            """
        ).fetchall():
            cid: str = str(row["conversation_id"])
            email: str = str(row["email"])
            tier: str = str(row["plan_tier"])
            if cid not in main_convs or (not main_convs[cid][1] and tier):
                main_convs[cid] = (email, tier)

        usage_step_cids: set[str] = {
            str(r["conversation_id"])
            for r in conn.execute(
                "SELECT DISTINCT conversation_id FROM usage_steps"
            ).fetchall()
        }

        existing_meta: dict[str, sqlite3.Row] = {
            str(r["conversation_id"]): r
            for r in conn.execute("SELECT * FROM transcript_convs").fetchall()
        }

        queue: deque[tuple[str, str, str, str, str, str, str]] = deque()
        queued: set[str] = set()

        for cid, (email, tier) in main_convs.items():
            if cid not in queued:
                queued.add(cid)
                queue.append((cid, email, tier, "", "main", "main", ""))

        # Re-enqueue previously discovered subagents so still-running children update even if their parent is idle.
        for cid, row in existing_meta.items():
            if cid not in queued and str(row["parent_conversation_id"]):
                queued.add(cid)
                queue.append(
                    (
                        cid,
                        str(row["email"]),
                        str(row["plan_tier"]),
                        str(row["parent_conversation_id"]),
                        str(row["agent_kind"]),
                        str(row["agent_type"]),
                        str(row["role"]),
                    )
                )

        skipped_untracked_multi_account: bool = False
        untracked_candidates: list[tuple[str, str, str]] = []
        if include_untracked:
            accounts: list[sqlite3.Row] = conn.execute(
                "SELECT DISTINCT email, plan_tier FROM quota_snapshots"
            ).fetchall()
            if len(accounts) == 1:
                only_email: str = str(accounts[0]["email"])
                only_tier: str = str(accounts[0]["plan_tier"])
                ts_row: sqlite3.Row | None = conn.execute(
                    "SELECT MIN(ts) AS min_ts FROM quota_snapshots"
                ).fetchone()
                min_snap_ts: float = (
                    float(ts_row["min_ts"])
                    if ts_row is not None and ts_row["min_ts"] is not None
                    else 0.0
                )
                for log_file in sorted(
                    brain_dir.glob("*/.system_generated/logs/transcript.jsonl")
                ):
                    try:
                        st_mtime: float = log_file.stat().st_mtime
                    except OSError:
                        continue
                    if min_snap_ts > 0.0 and st_mtime < (min_snap_ts - 3600.0):
                        continue
                    untracked_cid: str = log_file.parents[2].name
                    if (
                        untracked_cid not in usage_step_cids
                        and _CONV_ID_RE.match(untracked_cid)
                    ):
                        untracked_candidates.append(
                            (untracked_cid, only_email, only_tier)
                        )
            elif len(accounts) > 1:
                skipped_untracked_multi_account = True

        scanned_parents: int = 0
        discovered_subagents: int = 0
        synced_conversations: int = 0
        synced_steps: int = 0
        visited: set[str] = set()
        untracked_enqueued: bool = False

        with conn:
            while True:
                if not queue:
                    if untracked_enqueued or not untracked_candidates:
                        break
                    untracked_enqueued = True
                    for u_cid, u_email, u_tier in untracked_candidates:
                        if u_cid not in visited:
                            queue.append(
                                (
                                    u_cid,
                                    u_email,
                                    u_tier,
                                    "",
                                    "untracked_main",
                                    "untracked_main",
                                    "",
                                )
                            )
                    if not queue:
                        break

                (
                    cid,
                    email,
                    plan_tier,
                    parent_cid,
                    agent_kind,
                    agent_type,
                    role,
                ) = queue.popleft()
                if cid in visited:
                    continue
                visited.add(cid)

                t_path: Path | None = _resolve_brain_log_path(
                    brain_dir, cid, "transcript.jsonl"
                )
                if t_path is None:
                    continue

                try:
                    stat_res = t_path.stat()
                except OSError:
                    continue
                mtime: float = float(stat_res.st_mtime)
                size: int = int(stat_res.st_size)

                prev_row: sqlite3.Row | None = existing_meta.get(cid)
                unchanged: bool = (
                    prev_row is not None
                    and abs(float(prev_row["last_mtime"]) - mtime) < 1e-6
                    and int(prev_row["last_size"]) == size
                    and str(prev_row["agent_kind"]) == agent_kind
                    and str(prev_row["agent_type"]) == agent_type
                )
                if unchanged:
                    continue

                if agent_kind == "main":
                    scanned_parents += 1

                collect_steps: bool = cid not in usage_step_cids and agent_kind != "main"
                full_path: Path | None = _resolve_brain_log_path(
                    brain_dir, cid, "transcript_full.jsonl"
                )
                child_edges, parsed_steps = _parse_transcript_file(
                    t_path, full_path, cid, collect_steps=collect_steps
                )

                for child_cid, child_type, child_role in child_edges:
                    child_kind: str = _classify_subagent_kind(child_type)
                    if child_cid not in existing_meta:
                        discovered_subagents += 1
                    if child_cid not in visited:
                        queue.append(
                            (
                                child_cid,
                                email,
                                plan_tier,
                                cid,
                                child_kind,
                                child_type or child_kind,
                                child_role,
                            )
                        )

                if collect_steps and parsed_steps:
                    conn.executemany(
                        """
                        INSERT INTO transcript_steps (
                            conversation_id, step_index, ts, email, plan_tier,
                            agent_kind, agent_type, model_name, model_family,
                            effort, input_tokens, cache_read_tokens,
                            output_tokens, exceeds_200k
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(conversation_id, step_index) DO UPDATE SET
                            ts = excluded.ts,
                            email = excluded.email,
                            plan_tier = excluded.plan_tier,
                            agent_kind = excluded.agent_kind,
                            agent_type = excluded.agent_type,
                            model_name = excluded.model_name,
                            model_family = excluded.model_family,
                            effort = excluded.effort,
                            input_tokens = excluded.input_tokens,
                            cache_read_tokens = excluded.cache_read_tokens,
                            output_tokens = excluded.output_tokens,
                            exceeds_200k = excluded.exceeds_200k
                        """,
                        [
                            (
                                cid,
                                step_idx,
                                step_ts,
                                email,
                                plan_tier,
                                agent_kind,
                                agent_type,
                                m_name,
                                m_fam,
                                eff,
                                in_t,
                                cr_t,
                                out_t,
                                ex200k,
                            )
                            for (
                                step_idx,
                                step_ts,
                                m_name,
                                m_fam,
                                eff,
                                in_t,
                                cr_t,
                                out_t,
                                ex200k,
                            ) in parsed_steps
                        ],
                    )
                    synced_steps += len(parsed_steps)

                conn.execute(
                    """
                    INSERT INTO transcript_convs (
                        conversation_id, email, plan_tier, parent_conversation_id,
                        agent_kind, agent_type, role, last_mtime, last_size
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        email = excluded.email,
                        plan_tier = excluded.plan_tier,
                        parent_conversation_id = excluded.parent_conversation_id,
                        agent_kind = excluded.agent_kind,
                        agent_type = excluded.agent_type,
                        role = excluded.role,
                        last_mtime = excluded.last_mtime,
                        last_size = excluded.last_size
                    """,
                    (
                        cid,
                        email,
                        plan_tier,
                        parent_cid,
                        agent_kind,
                        agent_type,
                        role,
                        mtime,
                        size,
                    ),
                )
                synced_conversations += 1

        return SyncSummary(
            scanned_parents=scanned_parents,
            discovered_subagents=discovered_subagents,
            synced_conversations=synced_conversations,
            synced_steps=synced_steps,
            skipped_untracked_multi_account=skipped_untracked_multi_account,
        )
    finally:
        conn.close()


def _quota_zone_label(start_fraction: float) -> str:
    pct: float = start_fraction * 100.0
    if pct >= 80.0:
        return "80-100%"
    if pct >= 50.0:
        return "50-80%"
    if pct >= 20.0:
        return "20-50%"
    return "0-20%"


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


def _window_key(reset_time: str | None, fallback_ts: float) -> str:
    if reset_time is not None and reset_time.strip():
        ep: float | None = _parse_iso_epoch(reset_time)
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
class _MergedStep:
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


def _load_merged_gemini_steps(
    conn: sqlite3.Connection,
    email_filter: str | None,
    since_ts: float | None,
) -> list[_MergedStep]:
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
        f"exceeds_200k, running_subagents "
        f"FROM usage_steps WHERE {' AND '.join(usage_clauses)} ORDER BY ts, id",
        usage_params,
    ).fetchall()

    usage_cids: set[str] = {str(r["conversation_id"]) for r in usage_rows}
    merged: list[_MergedStep] = [
        _MergedStep(
            ts=float(r["ts"]),
            email=str(r["email"]),
            plan_tier=str(r["plan_tier"]),
            conversation_id=str(r["conversation_id"]),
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
        for r in usage_rows
    ]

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
        cid: str = str(r["conversation_id"])
        if cid in usage_cids:
            continue
        merged.append(
            _MergedStep(
                ts=float(r["ts"]),
                email=str(r["email"]),
                plan_tier=str(r["plan_tier"]),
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


def build_intervals(
    db_path: Path = DEFAULT_DB_PATH,
    email_filter: str | None = None,
    buckets: Sequence[str] = GEMINI_BUCKETS,
    since_ts: float | None = None,
) -> tuple[list[QuotaInterval], dict[tuple[str, str, str], list[WindowReconciliation]]]:
    if not db_path.is_file():
        return [], {}

    conn: sqlite3.Connection = _connect_db(db_path)
    try:
        bucket_placeholders: str = ",".join("?" for _ in buckets)
        params: list[object] = list(buckets)
        where_clauses: list[str] = [f"bucket IN ({bucket_placeholders})"]
        if email_filter is not None:
            where_clauses.append("email = ?")
            params.append(email_filter)
        if since_ts is not None:
            where_clauses.append("ts >= ?")
            params.append(since_ts)

        snaps: list[sqlite3.Row] = conn.execute(
            f"SELECT * FROM quota_snapshots WHERE {' AND '.join(where_clauses)} "
            "ORDER BY email, plan_tier, bucket, ts, id",
            params,
        ).fetchall()

        merged_steps: list[_MergedStep] = _load_merged_gemini_steps(
            conn, email_filter, since_ts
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

    steps_by_email: dict[str, list[_MergedStep]] = {}
    for step in merged_steps:
        steps_by_email.setdefault(step.email, []).append(step)

    subs_by_email: dict[str, list[float]] = {}
    for row in sub_rows:
        subs_by_email.setdefault(str(row["email"]), []).append(float(row["ts"]))

    grouped_snaps: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    for row in snaps:
        key: tuple[str, str, str] = (
            str(row["email"]),
            str(row["plan_tier"]),
            str(row["bucket"]),
        )
        grouped_snaps.setdefault(key, []).append(row)

    all_intervals: list[QuotaInterval] = []
    windows_map: dict[tuple[str, str, str], list[WindowReconciliation]] = {}

    for (email, plan_tier, bucket), raw_group in grouped_snaps.items():
        email_steps: list[_MergedStep] = steps_by_email.get(email, [])
        email_subs: list[float] = subs_by_email.get(email, [])

        # Discard stale-tab snapshots carrying an older reset_time after a rollover,
        # then partition into continuous reset windows.
        windows_snaps: list[list[sqlite3.Row]] = []
        latest_rt_ep: float | None = None
        current_win: list[sqlite3.Row] = []
        win_min_f: float = 1.0

        for curr_s in raw_group:
            curr_f: float = float(curr_s["remaining_fraction"])
            curr_rt: str | None = (
                str(curr_s["reset_time"]) if curr_s["reset_time"] is not None else None
            )
            curr_rt_ep: float | None = _parse_iso_epoch(curr_rt)

            if not current_win:
                current_win.append(curr_s)
                win_min_f = curr_f
                if curr_rt_ep is not None:
                    latest_rt_ep = curr_rt_ep
                continue

            if curr_rt_ep is not None and latest_rt_ep is not None:
                if curr_rt_ep < latest_rt_ep - RESET_TIME_JITTER_SECONDS:
                    # Stale tab poll from an expired reset window; ignore to prevent phantom drops.
                    continue
                if curr_rt_ep > latest_rt_ep + RESET_TIME_JITTER_SECONDS:
                    windows_snaps.append(current_win)
                    current_win = [curr_s]
                    win_min_f = curr_f
                    latest_rt_ep = curr_rt_ep
                    continue
                current_win.append(curr_s)
                if curr_f < win_min_f:
                    win_min_f = curr_f
                continue

            prev_s: sqlite3.Row = current_win[-1]
            prev_rt: str | None = (
                str(prev_s["reset_time"]) if prev_s["reset_time"] is not None else None
            )
            rt_changed: bool = _reset_time_changed(prev_rt, curr_rt)
            no_rt_reset: bool = (
                (prev_rt is None or curr_rt is None)
                and curr_f > win_min_f + 0.05
            )
            if rt_changed or no_rt_reset:
                windows_snaps.append(current_win)
                current_win = [curr_s]
                win_min_f = curr_f
                if curr_rt_ep is not None:
                    latest_rt_ep = curr_rt_ep
            else:
                current_win.append(curr_s)
                if curr_f < win_min_f:
                    win_min_f = curr_f
                if curr_rt_ep is not None and (
                    latest_rt_ep is None or curr_rt_ep > latest_rt_ep
                ):
                    latest_rt_ep = curr_rt_ep

        if current_win:
            windows_snaps.append(current_win)

        win_reconciliations: list[WindowReconciliation] = []
        for win_group in windows_snaps:
            first_snap: sqlite3.Row = win_group[0]
            last_snap: sqlite3.Row = win_group[-1]
            w_key: str = _window_key(
                str(last_snap["reset_time"])
                if last_snap["reset_time"] is not None
                else None,
                float(first_snap["ts"]),
            )
            win_intervals: list[QuotaInterval] = []

            anchor_snap: sqlite3.Row = first_snap
            anchor_f: float = float(anchor_snap["remaining_fraction"])
            stale_conv_ids: set[str] = set()

            for curr_s in win_group[1:]:
                curr_f = float(curr_s["remaining_fraction"])
                if curr_f > anchor_f + FRACTION_EPSILON:
                    # Stale out-of-order quota poll within the same reset window; do not double-count.
                    stale_conv_ids.add(str(curr_s["conversation_id"]))
                    continue
                delta_f: float = anchor_f - curr_f
                if delta_f <= FRACTION_EPSILON:
                    continue
                delta_pct: float = delta_f * 100.0
                start_ts: float = float(anchor_snap["ts"])
                end_ts: float = float(curr_s["ts"])

                iv_steps: list[_MergedStep] = [
                    s for s in email_steps if start_ts < s.ts <= end_ts
                ]
                sub_in_range: bool = any(start_ts <= t <= end_ts for t in email_subs)

                confounders: list[str] = []
                if not iv_steps:
                    confounders.append("zero_observed_usage")

                conv_ids: tuple[str, ...] = tuple(
                    sorted({s.conversation_id for s in iv_steps})
                )
                all_active_convs: set[str] = set(conv_ids) | stale_conv_ids
                if len(all_active_convs) > 1:
                    confounders.append("concurrent_conversations")

                has_sub_steps: bool = any(
                    s.agent_kind in ("custom_sub", "builtin_sub") for s in iv_steps
                )
                if (
                    sub_in_range
                    or has_sub_steps
                    or int(curr_s["running_subagents"]) > 0
                    or any(s.running_subagents > 0 for s in iv_steps)
                ):
                    confounders.append("subagent_active")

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
                win_intervals.append(interval)
                all_intervals.append(interval)
                anchor_snap = curr_s
                anchor_f = curr_f
                stale_conv_ids.clear()

            total_w_delta: float = (
                float(first_snap["remaining_fraction"]) - anchor_f
            ) * 100.0
            if total_w_delta > FRACTION_EPSILON * 100.0 or win_intervals:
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

        for iv in analyzed_priced:
            if iv.usd_per_pct is None:
                continue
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
    conn: sqlite3.Connection = _connect_db(db_path)
    try:
        steps: list[_MergedStep] = _load_merged_gemini_steps(
            conn, email_filter, since_ts
        )
    finally:
        conn.close()

    mf_lower: str | None = (
        model_filter.strip().lower() if model_filter is not None else None
    )
    by_acct: dict[tuple[str, str], list[_MergedStep]] = {}
    for s in steps:
        if mf_lower is not None:
            pricing: ModelPricing | None = lookup_gemini_pricing(s.model_name)
            canon: str = pricing.canonical_name if pricing is not None else s.model_name
            if mf_lower not in canon.lower() and mf_lower not in s.model_name.lower():
                continue
        by_acct.setdefault((s.email, s.plan_tier), []).append(s)

    def _aggregate(
        acct_steps: Sequence[_MergedStep],
        key_fn: Callable[[_MergedStep], tuple[str, str]],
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
            acct_steps, lambda s: (kind_labels.get(s.agent_kind, s.agent_kind), s.agent_kind)
        )
        sub_only: list[_MergedStep] = [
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


def _stability_label(cv_pct: float | None) -> str:
    if cv_pct is None:
        return "insufficient samples (n<2)"
    if cv_pct < 15.0:
        return f"stable (CV={cv_pct:.1f}%)"
    if cv_pct < 35.0:
        return f"moderate variance (CV={cv_pct:.1f}%)"
    return f"high variance / non-linear (CV={cv_pct:.1f}%)"


def _fmt_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths: list[int] = [len(h) for h in headers]
    for r in rows:
        for idx, cell in enumerate(r):
            widths[idx] = max(widths[idx], len(cell))
    header_line: str = " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_line: str = "-+-".join("-" * w for w in widths)
    out: list[str] = [header_line, sep_line]
    for r in rows:
        out.append(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)))
    return out


def render_text_report(
    reports: Sequence[BucketReport], include_confounded: bool = False
) -> str:
    if not reports:
        return "No Gemini quota trace data found matching the filters."

    lines: list[str] = []
    mode_str: str = "ALL priced intervals (incl. confounded)" if include_confounded else "CLEAN intervals only"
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
                "\n  Window Reconciliation (parallel-safe: main + synced subagents vs total quota drop):"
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


def parse_since_arg(raw: str, now_ts: float | None = None) -> float:
    text: str = raw.strip().lower()
    now: float = now_ts if now_ts is not None else time.time()
    if text.endswith("h") and text[:-1].isdigit():
        return now - int(text[:-1]) * 3600.0
    if text.endswith("d") and text[:-1].isdigit():
        return now - int(text[:-1]) * 86400.0
    if text.endswith("w") and text[:-1].isdigit():
        return now - int(text[:-1]) * 7 * 86400.0
    try:
        dt: datetime = datetime.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"invalid --since value '{raw}' (use e.g. 24h, 7d, 2w, or YYYY-MM-DD)"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def clear_trace_data(db_path: Path = DEFAULT_DB_PATH) -> None:
    if db_path.is_file():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar: Path = Path(f"{db_path}{suffix}")
        if sidecar.is_file():
            sidecar.unlink()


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
            ttl_snapshot_path=DEFAULT_CACHE_TTL_PATH,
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
        choices=("report", "sync", "ingest", "ttl", "clear"),
        help="Subcommand: report (default), sync (import subagent transcripts), ingest (stdin JSON), ttl (estimated cache TTL), or clear (delete trace DB).",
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

    if args.command == "ttl":
        estimates: dict[str, CacheTtlEstimate] = estimate_cache_ttl_by_family(
            db_path=args.db
        )
        print(render_ttl_report(estimates))
        return 0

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

    print(render_text_report(reports, include_confounded=args.include_confounded))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
