"""Domain models, pricing table, and entry payload parsers for quota tracing."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH: Path = Path.home() / ".gemini" / "quota_trace.sqlite3"
DEFAULT_BRAIN_DIR: Path = Path.home() / ".gemini" / "antigravity-cli" / "brain"
GEMINI_BUCKETS: tuple[str, str] = ("gemini-5h", "gemini-weekly")
FRACTION_EPSILON: float = 1e-9
MIN_RELIABLE_DELTA_PCT: float = 0.001
RESET_TIME_JITTER_SECONDS: float = 120.0
SUBAGENT_LOG_INTERVAL_SECONDS: float = 30.0
BUILTIN_SUBAGENT_TYPES: frozenset[str] = frozenset(
    {"self", "research", "image-generator"}
)
CONV_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
UUID_RE: re.Pattern[str] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
CREATED_SUBAGENT_MARKER: str = "Created the following subagent:"
EFFORT_SUFFIXES: tuple[str, ...] = ("xhigh", "high", "medium", "low")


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
    # None when no paired same-window non-custom baseline exists.
    baseline_usd_per_pct: float | None
    # None when no paired same-window non-custom baseline exists.
    baseline_non_cache_usd_per_pct: float | None
    # None when baseline_usd_per_pct is None.
    expected_delta_1x: float | None
    # None when baseline_usd_per_pct is None.
    expected_delta_4x: float | None
    # None when baseline_usd_per_pct is None or custom_sub_usd == 0.
    implied_k_total: float | None
    # None when baseline_non_cache_usd_per_pct is None or custom_sub_non_cache_usd == 0.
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


def parse_non_negative_int(val: object) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and math.isfinite(val) and val >= 0 and val.is_integer():
        return int(val)
    return None


def parse_fraction(val: object) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and math.isfinite(val):
        fval: float = float(val)
        if 0.0 <= fval <= 1.0:
            return fval
    return None


def parse_iso_epoch(raw: str | None) -> float | None:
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


def reset_time_changed(prev_rt: str | None, curr_rt: str | None) -> bool:
    if prev_rt is None or curr_rt is None:
        return False
    if prev_rt == curr_rt:
        return False
    prev_ep: float | None = parse_iso_epoch(prev_rt)
    curr_ep: float | None = parse_iso_epoch(curr_rt)
    if prev_ep is None or curr_ep is None:
        return prev_rt != curr_rt
    return abs(curr_ep - prev_ep) > RESET_TIME_JITTER_SECONDS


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
            in_tok: int | None = parse_non_negative_int(cu_obj.get("input_tokens", 0))
            out_tok: int | None = parse_non_negative_int(cu_obj.get("output_tokens", 0))
            cr_tok: int | None = parse_non_negative_int(
                cu_obj.get("cache_read_input_tokens", 0)
            )
            cc_tok: int | None = parse_non_negative_int(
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
            frac: float | None = parse_fraction(entry.get("remaining_fraction"))
            if frac is None:
                continue
            rt_obj: object = entry.get("reset_time")
            rt: str | None = (
                rt_obj.strip() if isinstance(rt_obj, str) and rt_obj.strip() else None
            )
            rs_obj: object = entry.get("reset_in_seconds")
            rs: int | None = parse_non_negative_int(rs_obj)
            quotas.append(
                QuotaReading(
                    bucket=bucket,
                    remaining_fraction=frac,
                    reset_time=rt,
                    reset_in_seconds=rs,
                )
            )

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
    )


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
