"""Incremental local brain-transcript discovery and subagent usage sync."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from pathlib import Path

from .models import (
    BUILTIN_SUBAGENT_TYPES,
    CONV_ID_RE,
    CREATED_SUBAGENT_MARKER,
    DEFAULT_BRAIN_DIR,
    DEFAULT_DB_PATH,
    EFFORT_SUFFIXES,
    UUID_RE,
    SyncSummary,
    classify_model_family,
    parse_iso_epoch,
    parse_non_negative_int,
)
from .storage import connect_db, immediate_transaction


def _extract_effort_from_model(model_name: str) -> str:
    lowered: str = model_name.strip().lower()
    if not lowered:
        return ""
    for suffix in EFFORT_SUFFIXES:
        if lowered.endswith(f"-{suffix}") or lowered.endswith(f"({suffix})"):
            return suffix
    return ""


def _resolve_brain_log_path(
    brain_dir: Path, conversation_id: str, filename: str
) -> Path | None:
    if not CONV_ID_RE.match(conversation_id):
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
    marker_pos: int = content.find(CREATED_SUBAGENT_MARKER)
    if marker_pos < 0:
        return None
    tail: str = content[marker_pos + len(CREATED_SUBAGENT_MARKER) :]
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
                    and CONV_ID_RE.match(cid_obj.strip())
                    and cid_obj.strip() != parent_cid
                ):
                    return cid_obj.strip()
        except json.JSONDecodeError:
            pass
    for match in UUID_RE.findall(tail):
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
                    if CREATED_SUBAGENT_MARKER not in content:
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
            ts_val: float | None = parse_iso_epoch(
                str(obj.get("created_at"))
                if isinstance(obj.get("created_at"), str)
                else None
            )
            if ts_val is None:
                continue
            in_tok: int | None = parse_non_negative_int(obj.get("input_tokens", 0))
            cr_tok: int | None = parse_non_negative_int(
                obj.get("cache_read_tokens", 0)
            )
            out_tok: int | None = parse_non_negative_int(obj.get("output_tokens", 0))
            if in_tok is None or cr_tok is None or out_tok is None:
                continue
            if (in_tok + cr_tok + out_tok) <= 0:
                continue
            step_idx_val: int | None = parse_non_negative_int(obj.get("step_index"))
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

    conn: sqlite3.Connection = connect_db(db_path)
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
            # Collapse empty-tier rows when the same email has a single known non-empty tier.
            distinct_emails: set[str] = {str(a["email"]) for a in accounts}
            if len(distinct_emails) == 1:
                only_email: str = next(iter(distinct_emails))
                non_empty_tiers: list[str] = sorted(
                    {str(a["plan_tier"]) for a in accounts if str(a["plan_tier"])}
                )
                if len(non_empty_tiers) <= 1:
                    only_tier: str = non_empty_tiers[0] if non_empty_tiers else ""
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
                            and CONV_ID_RE.match(untracked_cid)
                        ):
                            untracked_candidates.append(
                                (untracked_cid, only_email, only_tier)
                            )
                else:
                    skipped_untracked_multi_account = True
            elif len(distinct_emails) > 1:
                skipped_untracked_multi_account = True

        scanned_parents: int = 0
        discovered_subagents: int = 0
        synced_conversations: int = 0
        synced_steps: int = 0
        visited: set[str] = set()
        untracked_enqueued: bool = False

        with immediate_transaction(conn):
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
