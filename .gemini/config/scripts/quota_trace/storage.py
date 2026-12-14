"""SQLite persistence and atomic write-serialized ingestion for quota tracing."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .models import (
    DEFAULT_DB_PATH,
    FRACTION_EPSILON,
    SUBAGENT_LOG_INTERVAL_SECONDS,
    IngestPayload,
    reset_time_changed,
)

_SCHEMA_SQL: str = """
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
    usage_sig TEXT NOT NULL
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


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Use manual transaction control so writers acquire RESERVED locks via BEGIN IMMEDIATE.
    conn: sqlite3.Connection = sqlite3.connect(
        str(db_path), timeout=5.0, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA_SQL)
    return conn


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _resolve_plan_tier_for_ingest(
    conn: sqlite3.Connection, email: str, raw_tier: str
) -> str:
    if raw_tier:
        return raw_tier
    rows: list[sqlite3.Row] = conn.execute(
        "SELECT DISTINCT plan_tier FROM quota_cursors WHERE email = ? AND plan_tier != ''",
        (email,),
    ).fetchall()
    if len(rows) == 1:
        return str(rows[0]["plan_tier"])
    return raw_tier


def ingest_payload(
    payload: IngestPayload,
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    """Persist new usage steps, quota changes, and subagent activity; return True if any row was inserted."""
    inserted: bool = False
    conn: sqlite3.Connection = connect_db(db_path)
    try:
        with immediate_transaction(conn):
            effective_tier: str = _resolve_plan_tier_for_ingest(
                conn, payload.email, payload.plan_tier
            )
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
                        running_subagents, usage_sig
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload.ts,
                        payload.email,
                        effective_tier,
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
                    ),
                )
                new_sig = payload.usage.usage_sig
                inserted = True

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
                    (payload.email, effective_tier, q.bucket),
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
                        or reset_time_changed(prev_rt, q.reset_time)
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
                            effective_tier,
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
                            effective_tier,
                            q.bucket,
                            q.remaining_fraction,
                            q.reset_time,
                        ),
                    )
                    inserted = True
    finally:
        conn.close()
    return inserted


def clear_trace_data(db_path: Path = DEFAULT_DB_PATH) -> None:
    if db_path.is_file():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar: Path = Path(f"{db_path}{suffix}")
        if sidecar.is_file():
            sidecar.unlink()
