import contextlib
import csv
import dataclasses
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / ".gemini"
    / "config"
    / "scripts"
    / "quota_tracer.py"
)
spec = importlib.util.spec_from_file_location("quota_tracer", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
quota_tracer = importlib.util.module_from_spec(spec)
sys.modules["quota_tracer"] = quota_tracer
spec.loader.exec_module(quota_tracer)


def _make_payload(
    *,
    email: str = "alice@example.com",
    plan_tier: str = "Google AI Ultra",
    conv_id: str = "conv-1",
    model_name: str = "Gemini 4 Neon (High)",
    effort: str = "high",
    in_tok: int = 0,
    cache_read: int = 0,
    cache_create: int = 0,
    out_tok: int = 0,
    exceeds_200k: bool = False,
    q5h: float | None = None,
    q5h_reset: str = "2026-11-22T12:00:00Z",
    qwk: float | None = None,
    qwk_reset: str = "2026-11-29T12:00:00Z",
    q3p_5h: float | None = None,
    running_subagents: int = 0,
) -> dict[str, object]:
    quota: dict[str, object] = {}
    if q5h is not None:
        quota["gemini-5h"] = {
            "remaining_fraction": q5h,
            "reset_time": q5h_reset,
            "reset_in_seconds": 3600,
        }
    if qwk is not None:
        quota["gemini-weekly"] = {
            "remaining_fraction": qwk,
            "reset_time": qwk_reset,
            "reset_in_seconds": 86400,
        }
    if q3p_5h is not None:
        quota["3p-5h"] = {
            "remaining_fraction": q3p_5h,
            "reset_time": q5h_reset,
            "reset_in_seconds": 3600,
        }
    subagents = [
        {"name": f"sub-{i}", "status": "running"} for i in range(running_subagents)
    ]
    return {
        "email": email,
        "plan_tier": plan_tier,
        "conversation_id": conv_id,
        "model": {"id": model_name, "display_name": model_name, "effort": effort},
        "exceeds_200k_tokens": exceeds_200k,
        "context_window": {
            "current_usage": {
                "input_tokens": in_tok,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
                "output_tokens": out_tok,
            }
        },
        "quota": quota,
        "subagents": subagents,
    }


class TestQuotaTracer(unittest.TestCase):
    def test_entry_validation_and_gemini_bucket_filtering(self) -> None:
        with self.assertRaises(ValueError):
            quota_tracer.parse_ingest_payload("not-a-dict", now_ts=100.0)
        with self.assertRaises(ValueError):
            quota_tracer.parse_ingest_payload({"conversation_id": "c1"}, now_ts=100.0)
        with self.assertRaises(ValueError):
            quota_tracer.parse_ingest_payload({"email": "a@b.com"}, now_ts=100.0)
        with self.assertRaises(ValueError):
            quota_tracer.parse_ingest_payload(
                _make_payload(in_tok=-5, q5h=0.9), now_ts=100.0
            )

        parsed = quota_tracer.parse_ingest_payload(
            _make_payload(
                model_name="Gemini 4 Neon (High)",
                in_tok=100_000,
                cache_read=50_000,
                out_tok=10_000,
                q5h=0.95,
                qwk=0.80,
                q3p_5h=0.90,
            ),
            now_ts=100.0,
        )
        self.assertEqual(parsed.model_family, "gemini")
        self.assertEqual(
            [q.bucket for q in parsed.quotas], ["gemini-5h", "gemini-weekly"]
        )
        self.assertIsNotNone(parsed.usage)
        assert parsed.usage is not None
        self.assertEqual(parsed.usage.total_tokens, 160_000)

        claude_parsed = quota_tracer.parse_ingest_payload(
            _make_payload(model_name="Claude Opus 4.6", q5h=0.95), now_ts=101.0
        )
        self.assertEqual(claude_parsed.model_family, "other")

    def test_dedup_lagged_quota_non_gemini_exclusion_and_reset_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            # Tick 1: initial baseline quota = 1.00
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=1.00), now_ts=100.0),
                db_path=db,
            )
            # Tick 2: Gemini 4 Neon step (1M input = $3.00, 1M cache = $0.15, 0.2M output = $3.00 -> $6.15), quota still 1.00 (lagged)
            step1 = _make_payload(
                in_tok=1_000_000, cache_read=1_000_000, out_tok=200_000, q5h=1.00
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(step1, now_ts=110.0), db_path=db
            )
            # Tick 3: identical statusline tick must be deduplicated
            self.assertFalse(
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(step1, now_ts=111.0), db_path=db
                )
            )
            # Tick 4: non-Gemini Claude step on same email must be excluded from Gemini USD
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="conv-claude",
                        model_name="Claude Opus 4.6",
                        in_tok=500_000,
                        out_tok=100_000,
                        q5h=1.00,
                    ),
                    now_ts=115.0,
                ),
                db_path=db,
            )
            # Tick 5: quota drops by 1.0% (1.00 -> 0.99)
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        in_tok=1_000_000,
                        cache_read=1_000_000,
                        out_tok=200_000,
                        q5h=0.99,
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )
            # Tick 6: quota resets upward to 1.00 in new window
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        q5h=1.00, q5h_reset="2026-11-22T17:00:00Z"
                    ),
                    now_ts=200.0,
                ),
                db_path=db,
            )
            # Tick 7: new window step + same-tick drop of 2.0% ($3.00 / 2.0% = $1.50/1%)
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        in_tok=1_000_000,
                        out_tok=0,
                        q5h=0.98,
                        q5h_reset="2026-11-22T17:00:00Z",
                    ),
                    now_ts=210.0,
                ),
                db_path=db,
            )

            intervals, windows_map = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-5h",)
            )
            self.assertEqual(len(intervals), 2)
            self.assertEqual(len(windows_map[("alice@example.com", "Google AI Ultra", "gemini-5h")]), 2)

            first, second = intervals[0], intervals[1]
            self.assertTrue(first.is_clean)
            self.assertAlmostEqual(first.delta_pct, 1.0, places=6)
            self.assertEqual(first.total_tokens, 2_200_000)
            self.assertAlmostEqual(first.cost_usd, 6.15, places=6)
            self.assertAlmostEqual(first.usd_per_pct, 6.15, places=6)

            self.assertTrue(second.is_clean)
            self.assertAlmostEqual(second.delta_pct, 2.0, places=6)
            self.assertAlmostEqual(second.cost_usd, 3.00, places=6)
            self.assertAlmostEqual(second.usd_per_pct, 1.50, places=6)

    def test_confounder_tagging_and_clean_default_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            # Baseline
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=1.00), now_ts=100.0),
                db_path=db,
            )
            # Interval 1 (clean): $3.00 / 1% = $3.00
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", in_tok=1_000_000, q5h=0.99),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Interval 2 (subagent ran mid-interval and finished before drop tick):
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", running_subagents=1, q5h=0.99),
                    now_ts=115.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=200_000, running_subagents=0, q5h=0.97
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )
            # Interval 3 (concurrent conversations c1 + c2 on same email):
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", in_tok=300_000, q5h=0.97),
                    now_ts=125.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c2", in_tok=300_000, q5h=0.95),
                    now_ts=130.0,
                ),
                db_path=db,
            )
            # Interval 4 (zero observed CLI usage -> external drop):
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c2", in_tok=300_000, q5h=0.94),
                    now_ts=140.0,
                ),
                db_path=db,
            )

            reports_clean, intervals = quota_tracer.build_reports(
                db_path=db, buckets=("gemini-5h",), include_confounded=False
            )
            self.assertEqual(len(intervals), 4)
            self.assertTrue(intervals[0].is_clean)
            self.assertIn("subagent_active", intervals[1].confounders)
            self.assertIn("concurrent_conversations", intervals[2].confounders)
            self.assertIn("zero_observed_usage", intervals[3].confounders)

            rep = reports_clean[0]
            self.assertEqual(rep.clean_intervals, 1)
            self.assertEqual(rep.confounded_intervals, 3)
            self.assertIsNotNone(rep.usd_per_pct_stats)
            assert rep.usd_per_pct_stats is not None
            self.assertEqual(rep.usd_per_pct_stats.count, 1)
            self.assertAlmostEqual(rep.usd_per_pct_stats.median, 3.00, places=6)
            self.assertAlmostEqual(rep.windows[0].total_delta_pct, 6.0, places=6)
            self.assertTrue(
                any(a.kind == "zero_usd_drop" for a in rep.anomalies)
            )

            reports_all, _ = quota_tracer.build_reports(
                db_path=db, buckets=("gemini-5h",), include_confounded=True
            )
            assert reports_all[0].usd_per_pct_stats is not None
            self.assertEqual(reports_all[0].usd_per_pct_stats.count, 4)

    def test_unpriced_gemini_model_isolated_and_raw_tokens_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=1.00), now_ts=100.0),
                db_path=db,
            )
            # Priced interval: Gemini 4 Carbon ($2/1M input) -> $2.00 / 1% = $2.00
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        model_name="Gemini 4 Carbon (High)", in_tok=1_000_000, q5h=0.99
                    ),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Unpriced future Gemini model: must NOT pollute $/1% as $0.00
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        model_name="Gemini 4 Krypton (High)",
                        in_tok=500_000,
                        out_tok=50_000,
                        q5h=0.98,
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )

            reports, intervals = quota_tracer.build_reports(
                db_path=db, buckets=("gemini-5h",), include_confounded=True
            )
            unpriced_iv = intervals[1]
            self.assertIsNone(unpriced_iv.cost_usd)
            self.assertIsNone(unpriced_iv.usd_per_pct)
            self.assertEqual(unpriced_iv.total_tokens, 550_000)
            self.assertIn("unpriced_model", unpriced_iv.confounders)

            rep = reports[0]
            self.assertEqual(rep.unpriced_intervals, 1)
            assert rep.usd_per_pct_stats is not None
            self.assertEqual(rep.usd_per_pct_stats.count, 1)
            self.assertAlmostEqual(rep.usd_per_pct_stats.median, 2.00, places=6)
            self.assertTrue(
                any(a.kind == "unpriced_model" for a in rep.anomalies)
            )

    def test_multi_account_breakdowns_outliers_and_cli_export_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            # Account A: 3 baseline intervals (~$3/1%) + 1 extreme outlier ($15/1%)
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(email="a@example.com", q5h=1.00), now_ts=100.0
                ),
                db_path=db,
            )
            for idx, (in_tok, ex200k, frac) in enumerate(
                [
                    (1_000_000, False, 0.99),  # $3 / 1% = $3
                    (1_000_001, False, 0.98),  # ~$3 / 1% = $3
                    (1_000_002, False, 0.97),  # ~$3 / 1% = $3
                    (5_000_000, True, 0.96),   # $15 / 1% = $15 (high outlier)
                ],
                1,
            ):
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            email="a@example.com",
                            in_tok=in_tok,
                            exceeds_200k=ex200k,
                            q5h=frac,
                        ),
                        now_ts=100.0 + idx * 10.0,
                    ),
                    db_path=db,
                )

            # Account B on different email with Gemini 4 Hydrogen ($1.50/1M input)
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="b@example.com",
                        plan_tier="Google AI Pro",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        q5h=1.00,
                    ),
                    now_ts=200.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="b@example.com",
                        plan_tier="Google AI Pro",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=1_000_000,
                        q5h=0.99,
                    ),
                    now_ts=210.0,
                ),
                db_path=db,
            )

            json_out = Path(tmp_dir) / "out.json"
            rc = quota_tracer.main(
                [
                    "report",
                    "--db",
                    str(db),
                    "--email",
                    "a@example.com",
                    "--window",
                    "5h",
                    "--export",
                    "json",
                    "--export-path",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            exported = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(len(exported["reports"]), 1)
            rep_a = exported["reports"][0]
            self.assertEqual(rep_a["email"], "a@example.com")
            self.assertAlmostEqual(rep_a["quantization"]["min_delta_pct"], 1.0, places=5)
            self.assertTrue(
                any(a["kind"] == "outlier_high" for a in rep_a["anomalies"])
            )
            ex_rows = {
                r["label"]: r for r in rep_a["factor_breakdowns"]["Context >200k"]
            }
            self.assertAlmostEqual(ex_rows["no"]["median_usd_per_pct"], 3.0, places=4)
            self.assertAlmostEqual(ex_rows["yes"]["median_usd_per_pct"], 15.0, places=4)

            csv_out = Path(tmp_dir) / "out.csv"
            rc_csv = quota_tracer.main(
                [
                    "report",
                    "--db",
                    str(db),
                    "--model",
                    "Hydrogen",
                    "--export",
                    "csv",
                    "--export-path",
                    str(csv_out),
                ]
            )
            self.assertEqual(rc_csv, 0)
            rows = list(csv.DictReader(io.StringIO(csv_out.read_text(encoding="utf-8"))))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["email"], "b@example.com")
            self.assertAlmostEqual(float(rows[0]["usd_per_pct"]), 1.5, places=5)

            rc_clear = quota_tracer.main(["clear", "--db", str(db)])
            self.assertEqual(rc_clear, 0)
            self.assertFalse(db.exists())

    def test_stale_higher_poll_within_same_reset_window_does_not_split_or_double_count(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            rt = "2026-11-22T14:35:00Z"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", q5h=0.985, q5h_reset=rt), now_ts=100.0
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=1_000_000, q5h=0.980, q5h_reset=rt
                    ),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Stale poll from concurrent terminal c2 reports older higher fraction 0.983
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c2", q5h=0.983, q5h_reset=rt), now_ts=115.0
                ),
                db_path=db,
            )
            # Next real monotonic drop below 0.980 to 0.975
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=1_000_001, q5h=0.975, q5h_reset=rt
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )

            intervals, windows_map = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-5h",)
            )
            wins = windows_map[("alice@example.com", "Google AI Ultra", "gemini-5h")]
            self.assertEqual(len(wins), 1)
            self.assertAlmostEqual(wins[0].total_delta_pct, 1.0, places=6)
            self.assertEqual(len(intervals), 2)
            self.assertAlmostEqual(intervals[0].delta_pct, 0.5, places=6)
            self.assertAlmostEqual(intervals[1].delta_pct, 0.5, places=6)
            self.assertIn("concurrent_conversations", intervals[1].confounders)

    def test_stale_older_reset_time_poll_after_rollover_does_not_create_phantom_drop(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            rt_old = "2026-11-28T06:05:00Z"
            rt_new = "2026-11-28T11:05:00Z"
            # Window 1 drops 1.00 -> 0.70
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab1", q5h=1.00, q5h_reset=rt_old),
                    now_ts=100.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="tab1", in_tok=1_000_000, q5h=0.70, q5h_reset=rt_old
                    ),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Window 2 starts after 5h reset at 0.99
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab2", q5h=0.99, q5h_reset=rt_new),
                    now_ts=200.0,
                ),
                db_path=db,
            )
            # Stale poll from tab1 still reports old reset_time and old fraction 0.70
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab1", q5h=0.70, q5h_reset=rt_old),
                    now_ts=205.0,
                ),
                db_path=db,
            )
            # Real usage in Window 2 drops 0.99 -> 0.98 ($3.00 for 1%)
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="tab2", in_tok=1_000_000, q5h=0.98, q5h_reset=rt_new
                    ),
                    now_ts=210.0,
                ),
                db_path=db,
            )

            intervals, windows_map = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-5h",)
            )
            wins = windows_map[("alice@example.com", "Google AI Ultra", "gemini-5h")]
            self.assertEqual(len(wins), 2)
            self.assertAlmostEqual(wins[0].total_delta_pct, 30.0, places=5)
            self.assertAlmostEqual(wins[1].total_delta_pct, 1.0, places=5)
            self.assertEqual(len(intervals), 2)
            self.assertAlmostEqual(intervals[1].delta_pct, 1.0, places=5)
            self.assertAlmostEqual(intervals[1].cost_usd, 3.0, places=5)

    def test_sync_transcripts_parallel_subagents_truncated_fallback_checkpoint_and_incremental(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            db = root / "trace.sqlite3"
            brain = root / "brain"
            rt = "2026-11-28T11:05:00Z"
            # Parent main conversation in DB
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="parent-1", q5h=1.00, q5h_reset=rt),
                    now_ts=1700000000.0,
                ),
                db_path=db,
            )
            # Parent step ($3.00 in) + quota drops 2% at ts=1700000100
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="parent-1",
                        in_tok=1_000_000,
                        q5h=0.98,
                        q5h_reset=rt,
                    ),
                    now_ts=1700000100.0,
                ),
                db_path=db,
            )

            def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
                )

            csub_id = "11111111-1111-1111-1111-111111111111"
            bsub_id = "22222222-2222-2222-2222-222222222222"
            # Parent transcript: update_steps + 2 parallel invoke_subagent + traversal attempt
            parent_compact: list[dict[str, object]] = [
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2023-11-14T22:13:30Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1_000_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                    "tool_calls": [
                        {"name": "update_steps", "args": {}},
                        {
                            "name": "invoke_subagent",
                            "args": {
                                "TypeName": '"boundary-auditor"',
                                "Role": '"Auditor"',
                            },
                        },
                        {
                            "name": "invoke_subagent",
                            "args": {"TypeName": '"self"', "Role": '"Helper"'},
                        },
                        {
                            "name": "invoke_subagent",
                            "args": {"TypeName": '"evil"', "Role": '"Escape"'},
                        },
                    ],
                },
                {"step_index": 1, "type": "GENERIC", "content": "OK"},
                # Truncated before conversationId in compact transcript.jsonl!
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "content": "Created the following subagent:\n{\n  \"convers",
                    "truncated_fields": ["content"],
                },
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "content": (
                        "Created the following subagent:\n"
                        + json.dumps({"conversationId": bsub_id})
                    ),
                },
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "content": (
                        "Created the following subagent:\n"
                        + json.dumps({"conversationId": "../escape"})
                    ),
                },
            ]
            parent_full = list(parent_compact)
            parent_full[2] = {
                "step_index": 2,
                "type": "GENERIC",
                "content": (
                    "Created the following subagent:\n"
                    + json.dumps({"conversationId": csub_id})
                ),
            }
            p_logs = brain / "parent-1" / ".system_generated" / "logs"
            _write_jsonl(p_logs / "transcript.jsonl", parent_compact)
            _write_jsonl(p_logs / "transcript_full.jsonl", parent_full)

            # Custom subagent: 1 PLANNER_RESPONSE ($3 in + $0.15 cache + $1.50 out = $4.65)
            # + 1 CHECKPOINT with model=None inheriting gemini-4-neon-high ($1.50 out)
            csub_rows: list[dict[str, object]] = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2023-11-14T22:13:40Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1_000_000,
                    "cache_read_tokens": 1_000_000,
                    "output_tokens": 100_000,
                },
                {
                    "step_index": 2,
                    "type": "CHECKPOINT",
                    "created_at": "2023-11-14T22:13:50Z",
                    "model": None,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 100_000,
                },
            ]
            c_logs = brain / csub_id / ".system_generated" / "logs"
            _write_jsonl(c_logs / "transcript.jsonl", csub_rows)

            # Builtin subagent: $1.50 out
            b_logs = brain / bsub_id / ".system_generated" / "logs"
            _write_jsonl(
                b_logs / "transcript.jsonl",
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2023-11-14T22:13:45Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 100_000,
                    }
                ],
            )
            # Traversal target outside brain/ must never be read
            _write_jsonl(
                root / "escape" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2023-11-14T22:13:46Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 9_000_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                    }
                ],
            )

            s1 = quota_tracer.sync_transcripts(db_path=db, brain_dir=brain)
            self.assertEqual(s1.discovered_subagents, 2)
            self.assertEqual(s1.synced_steps, 3)

            # Re-running with unchanged files must be an incremental no-op
            s2 = quota_tracer.sync_transcripts(db_path=db, brain_dir=brain)
            self.assertEqual(s2.synced_steps, 0)

            intervals, windows_map = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-5h",)
            )
            self.assertEqual(len(intervals), 1)
            iv = intervals[0]
            # Parent ($3 in) + csub ($3 in, $0.15 cr, $3 out) + bsub ($1.50 out)
            self.assertAlmostEqual(iv.input_cost_usd, 6.0, places=5)
            self.assertAlmostEqual(iv.cache_cost_usd, 0.15, places=5)
            self.assertAlmostEqual(iv.output_cost_usd, 4.50, places=5)
            self.assertAlmostEqual(iv.non_cache_cost_usd, 10.50, places=5)
            self.assertAlmostEqual(iv.cost_usd, 10.65, places=5)
            self.assertAlmostEqual(iv.main_cost_usd, 3.00, places=5)
            self.assertAlmostEqual(iv.custom_sub_cost_usd, 6.15, places=5)
            self.assertAlmostEqual(iv.builtin_sub_cost_usd, 1.50, places=5)
            self.assertAlmostEqual(iv.non_cache_usd_per_pct, 5.25, places=5)
            self.assertIn("subagent_active", iv.confounders)

            win = windows_map[("alice@example.com", "Google AI Ultra", "gemini-5h")][0]
            self.assertAlmostEqual(win.input_cost_usd, 6.0, places=5)
            self.assertAlmostEqual(win.cache_cost_usd, 0.15, places=5)
            self.assertAlmostEqual(win.output_cost_usd, 4.50, places=5)
            self.assertAlmostEqual(win.custom_sub_cost_usd, 6.15, places=5)
            self.assertAlmostEqual(win.window_non_cache_usd_per_pct, 5.25, places=5)

            # Append a new step to child while parent transcript stays untouched
            csub_rows.append(
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2023-11-14T22:13:55Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 100_000,
                }
            )
            _write_jsonl(c_logs / "transcript.jsonl", csub_rows)
            s3 = quota_tracer.sync_transcripts(db_path=db, brain_dir=brain)
            self.assertEqual(s3.synced_steps, 3)

            intervals_after, _ = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-5h",)
            )
            self.assertAlmostEqual(intervals_after[0].custom_sub_cost_usd, 7.65, places=5)
            self.assertAlmostEqual(intervals_after[0].output_cost_usd, 6.00, places=5)

    def test_sync_transcripts_untracked_fail_closed_multi_account_and_single_account_import(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            brain = root / "brain"
            rt = "2026-11-28T11:05:00Z"
            untracked_log = (
                brain / "untracked-conv" / ".system_generated" / "logs" / "transcript.jsonl"
            )
            untracked_log.parent.mkdir(parents=True, exist_ok=True)
            untracked_log.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2023-11-14T22:13:40Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1_000_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            # Single-account DB -> imports untracked transcript
            db_single = root / "single.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(email="only@example.com", conv_id="m1", q5h=1.00, q5h_reset=rt),
                    now_ts=1700000000.0,
                ),
                db_path=db_single,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(email="only@example.com", conv_id="m1", q5h=0.99, q5h_reset=rt),
                    now_ts=1700000100.0,
                ),
                db_path=db_single,
            )
            res_single = quota_tracer.sync_transcripts(
                db_path=db_single, brain_dir=brain, include_untracked=True
            )
            self.assertFalse(res_single.skipped_untracked_multi_account)
            self.assertEqual(res_single.synced_steps, 1)
            ivs_single, _ = quota_tracer.build_intervals(
                db_path=db_single, buckets=("gemini-5h",)
            )
            self.assertAlmostEqual(ivs_single[0].untracked_cost_usd, 3.0, places=5)

            # Multi-account DB -> must fail closed and refuse untracked import
            db_multi = root / "multi.sqlite3"
            for acct in ("a@example.com", "b@example.com"):
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(email=acct, conv_id=f"m-{acct}", q5h=1.00, q5h_reset=rt),
                        now_ts=1700000000.0,
                    ),
                    db_path=db_multi,
                )
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(email=acct, conv_id=f"m-{acct}", q5h=0.99, q5h_reset=rt),
                        now_ts=1700000100.0,
                    ),
                    db_path=db_multi,
                )
            res_multi = quota_tracer.sync_transcripts(
                db_path=db_multi, brain_dir=brain, include_untracked=True
            )
            self.assertTrue(res_multi.skipped_untracked_multi_account)
            self.assertEqual(res_multi.synced_steps, 0)

    def test_subagent_multiplier_detects_1x_vs_4x_across_drifting_windows_and_cli_export(
        self,
    ) -> None:
        def _run_scenario(csub_mult: float) -> tuple[quota_tracer.BucketReport, list[dict[str, str]]]:
            with tempfile.TemporaryDirectory() as tmp_dir:
                root = Path(tmp_dir)
                db = root / "trace.sqlite3"
                brain = root / "brain"
                csub_1 = "aaaa1111-1111-1111-1111-111111111111"
                csub_2 = "bbbb2222-2222-2222-2222-222222222222"

                # Window 1 baseline: $2/1% (main $6 in -> 3% drop)
                # Window 1 custom phase: main $1.50 (in) + csub $3.00 (out)
                rt1 = "2026-11-28T06:00:00Z"
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(conv_id="p1", q5h=1.00, q5h_reset=rt1),
                        now_ts=1700000000.0,
                    ),
                    db_path=db,
                )
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(conv_id="p1", in_tok=2_000_000, q5h=0.97, q5h_reset=rt1),
                        now_ts=1700000020.0,
                    ),
                    db_path=db,
                )
                # Custom phase in window 1: expected delta = (1.50 + csub_mult * 3.00) / 2.0
                d1 = (1.50 + csub_mult * 3.00) / 2.0
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="p1",
                            in_tok=500_000,
                            q5h=0.97 - d1 / 100.0,
                            q5h_reset=rt1,
                        ),
                        now_ts=1700000060.0,
                    ),
                    db_path=db,
                )

                # Window 2 baseline drifts to $1/1% (main $3 in -> 3% drop)
                # Window 2 custom phase: main $1.50 (in) + csub $6.00 (out)
                rt2 = "2026-11-28T11:00:00Z"
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(conv_id="p1", q5h=1.00, q5h_reset=rt2),
                        now_ts=1700001000.0,
                    ),
                    db_path=db,
                )
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(conv_id="p1", in_tok=1_000_000, q5h=0.97, q5h_reset=rt2),
                        now_ts=1700001020.0,
                    ),
                    db_path=db,
                )
                d2 = (1.50 + csub_mult * 6.00) / 1.0
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="p1",
                            in_tok=500_000,
                            q5h=0.97 - d2 / 100.0,
                            q5h_reset=rt2,
                        ),
                        now_ts=1700001060.0,
                    ),
                    db_path=db,
                )

                # Write parent + 2 custom subagent transcripts
                p_log = brain / "p1" / ".system_generated" / "logs" / "transcript.jsonl"
                p_log.parent.mkdir(parents=True, exist_ok=True)
                p_log.write_text(
                    "\n".join(
                        json.dumps(r)
                        for r in [
                            {
                                "step_index": 0,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2023-11-14T22:13:45Z",
                                "model": "gemini-4-neon-high",
                                "tool_calls": [
                                    {
                                        "name": "invoke_subagent",
                                        "args": {"TypeName": '"security-reviewer"', "Role": '"R1"'},
                                    }
                                ],
                            },
                            {
                                "step_index": 1,
                                "type": "GENERIC",
                                "content": "Created the following subagent:\n"
                                + json.dumps({"conversationId": csub_1}),
                            },
                            {
                                "step_index": 2,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2023-11-14T22:30:25Z",
                                "model": "gemini-4-neon-high",
                                "tool_calls": [
                                    {
                                        "name": "invoke_subagent",
                                        "args": {"TypeName": '"boundary-auditor"', "Role": '"R2"'},
                                    }
                                ],
                            },
                            {
                                "step_index": 3,
                                "type": "GENERIC",
                                "content": "Created the following subagent:\n"
                                + json.dumps({"conversationId": csub_2}),
                            },
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                for cid, iso_ts, out_tok in [
                    (csub_1, "2023-11-14T22:13:50Z", 200_000),  # $3.00 out
                    (csub_2, "2023-11-14T22:30:40Z", 400_000),  # $6.00 out
                ]:
                    c_log = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    c_log.parent.mkdir(parents=True, exist_ok=True)
                    c_log.write_text(
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": iso_ts,
                                "model": "gemini-4-neon-high",
                                "input_tokens": 0,
                                "cache_read_tokens": 0,
                                "output_tokens": out_tok,
                            }
                        )
                        + "\n",
                        encoding="utf-8",
                    )

                self.assertEqual(
                    quota_tracer.main(["sync", "--db", str(db), "--brain-dir", str(brain)]),
                    0,
                )
                csv_out = root / "out.csv"
                self.assertEqual(
                    quota_tracer.main(
                        [
                            "report",
                            "--db",
                            str(db),
                            "--brain-dir",
                            str(brain),
                            "--window",
                            "5h",
                            "--export",
                            "csv",
                            "--export-path",
                            str(csv_out),
                        ]
                    ),
                    0,
                )
                csv_rows = list(csv.DictReader(io.StringIO(csv_out.read_text(encoding="utf-8"))))
                reports, _ = quota_tracer.build_reports(db_path=db, buckets=("gemini-5h",))
                return reports[0], csv_rows

        rep_1x, rows_1x = _run_scenario(1.0)
        self.assertIsNotNone(rep_1x.subagent_multiplier)
        assert rep_1x.subagent_multiplier is not None
        self.assertEqual(rep_1x.subagent_multiplier.windows_used, 2)
        self.assertAlmostEqual(rep_1x.subagent_multiplier.implied_k_total, 1.0, places=4)
        self.assertAlmostEqual(rep_1x.subagent_multiplier.implied_k_non_cache, 1.0, places=4)
        self.assertAlmostEqual(
            rep_1x.subagent_multiplier.custom_phase_delta_pct,
            rep_1x.subagent_multiplier.expected_delta_1x,
            places=4,
        )
        self.assertEqual(len(rows_1x), 4)
        self.assertAlmostEqual(float(rows_1x[1]["custom_sub_cost_usd"]), 3.0, places=4)
        self.assertAlmostEqual(float(rows_1x[1]["input_cost_usd"]), 1.5, places=4)
        self.assertAlmostEqual(float(rows_1x[1]["output_cost_usd"]), 3.0, places=4)
        self.assertEqual({r.label for r in rep_1x.agent_type_spend}, {"security-reviewer", "boundary-auditor"})

        rep_4x, _ = _run_scenario(4.0)
        self.assertIsNotNone(rep_4x.subagent_multiplier)
        assert rep_4x.subagent_multiplier is not None
        self.assertEqual(rep_4x.subagent_multiplier.windows_used, 2)
        self.assertAlmostEqual(rep_4x.subagent_multiplier.implied_k_total, 4.0, places=4)
        self.assertAlmostEqual(rep_4x.subagent_multiplier.implied_k_non_cache, 4.0, places=4)
        self.assertAlmostEqual(
            rep_4x.subagent_multiplier.custom_phase_delta_pct,
            rep_4x.subagent_multiplier.expected_delta_4x,
            places=4,
        )

    def test_subagent_multiplier_baseline_resists_external_burn_outlier_in_same_window(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            db = root / "trace.sqlite3"
            brain = root / "brain"
            rt = "2026-11-28T11:05:00Z"
            csub_id = "cccc3333-3333-3333-3333-333333333333"

            # Anchor
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="p1", q5h=1.00, q5h_reset=rt),
                    now_ts=1700000000.0,
                ),
                db_path=db,
            )
            # 3 clean baseline intervals at exactly $6.00/1% ($0.60 in -> 0.10% drop each)
            cur_f = 1.00
            for idx in range(1, 4):
                cur_f -= 0.001
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="p1",
                            in_tok=200_000 + idx,
                            q5h=cur_f,
                            q5h_reset=rt,
                        ),
                        now_ts=1700000000.0 + idx * 10.0,
                    ),
                    db_path=db,
                )
            # 1 huge external-burn outlier in same window: CLI only $0.20 in, but quota drops 2.00% ($0.10/1%)
            cur_f -= 0.020
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="p1",
                        in_tok=66_667,
                        q5h=cur_f,
                        q5h_reset=rt,
                    ),
                    now_ts=1700000040.0,
                ),
                db_path=db,
            )
            # Custom subagent phase billed at 4x: main $0.60 (0.10%) + custom_sub $3.00 (4x -> 2.00%) = 2.10%
            cur_f -= 0.021
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="p1",
                        in_tok=200_000,
                        q5h=cur_f,
                        q5h_reset=rt,
                    ),
                    now_ts=1700000060.0,
                ),
                db_path=db,
            )

            p_log = brain / "p1" / ".system_generated" / "logs" / "transcript.jsonl"
            p_log.parent.mkdir(parents=True, exist_ok=True)
            p_log.write_text(
                "\n".join(
                    json.dumps(r)
                    for r in [
                        {
                            "step_index": 0,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2023-11-14T22:14:05Z",
                            "model": "gemini-4-neon-high",
                            "tool_calls": [
                                {
                                    "name": "invoke_subagent",
                                    "args": {
                                        "TypeName": '"boundary-auditor"',
                                        "Role": '"Auditor"',
                                    },
                                }
                            ],
                        },
                        {
                            "step_index": 1,
                            "type": "GENERIC",
                            "content": "Created the following subagent:\n"
                            + json.dumps({"conversationId": csub_id}),
                        },
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            c_log = brain / csub_id / ".system_generated" / "logs" / "transcript.jsonl"
            c_log.parent.mkdir(parents=True, exist_ok=True)
            c_log.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2023-11-14T22:14:10Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 200_000,  # $3.00 out
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            quota_tracer.sync_transcripts(db_path=db, brain_dir=brain)
            reports, _ = quota_tracer.build_reports(db_path=db, buckets=("gemini-5h",))
            sm = reports[0].subagent_multiplier
            self.assertIsNotNone(sm)
            assert sm is not None
            self.assertAlmostEqual(sm.baseline_usd_per_pct, 6.0, places=2)
            self.assertAlmostEqual(sm.implied_k_total, 4.0, places=2)
            self.assertAlmostEqual(sm.expected_delta_4x, 2.10, places=2)

    def test_cli_report_compact_default_and_verbose_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "trace.sqlite3"
            reset_5h = "2026-04-08T17:00:00Z"
            reset_wk = "2026-04-14T00:00:00Z"
            # Baseline snapshot.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="alice@example.com",
                        plan_tier="Google AI Ultra",
                        conv_id="c-neon",
                        model_name="Gemini 4 Neon (High)",
                        q5h=1.00,
                        q5h_reset=reset_5h,
                        qwk=1.00,
                        qwk_reset=reset_wk,
                    ),
                    now_ts=100.0,
                ),
                db_path=db,
            )
            # Neon: $3.00 across 1% 5h ($300.00/100%) and 0.5% weekly ($600.00/100%).
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="alice@example.com",
                        plan_tier="Google AI Ultra",
                        conv_id="c-neon",
                        model_name="Gemini 4 Neon (High)",
                        in_tok=1_000_000,
                        q5h=0.99,
                        q5h_reset=reset_5h,
                        qwk=0.995,
                        qwk_reset=reset_wk,
                    ),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Hydrogen: $1.50 across 1% 5h ($150.00/100%), no weekly drop.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="alice@example.com",
                        plan_tier="Google AI Ultra",
                        conv_id="c-hydro",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=1_000_000,
                        q5h=0.98,
                        q5h_reset=reset_5h,
                        qwk=0.995,
                        qwk_reset=reset_wk,
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )

            def _run_cli(argv: list[str]) -> tuple[int, str]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = quota_tracer.main(argv)
                return rc, buf.getvalue()

            rc_compact, compact_out = _run_cli(["report", "--db", str(db), "--no-sync"])
            rc_verbose, verbose_out = _run_cli(
                ["report", "--db", str(db), "--no-sync", "--verbose"]
            )
            rc_short_v, short_v_out = _run_cli(
                ["report", "--db", str(db), "--no-sync", "-v"]
            )
            rc_5h, only_5h_out = _run_cli(
                ["report", "--db", str(db), "--no-sync", "--window", "5h"]
            )

            self.assertEqual(rc_compact, 0)
            self.assertEqual(rc_verbose, 0)
            self.assertEqual(rc_short_v, 0)
            self.assertEqual(rc_5h, 0)

            reports, _ = quota_tracer.build_reports(db_path=db)
            self.assertEqual(
                compact_out.rstrip("\n"),
                quota_tracer.render_text_report(reports, verbose=False),
            )
            self.assertEqual(
                verbose_out.rstrip("\n"),
                quota_tracer.render_text_report(reports, verbose=True),
            )
            self.assertEqual(short_v_out, verbose_out)
            self.assertLess(len(compact_out.splitlines()), len(verbose_out.splitlines()))

            self.assertIn("alice@example.com", compact_out)
            self.assertIn("Google AI Ultra", compact_out)
            self.assertIn("Gemini 4 Neon", compact_out)
            self.assertIn("Gemini 4 Hydrogen", compact_out)
            self.assertIn("300.00", compact_out)
            self.assertIn("600.00", compact_out)
            self.assertIn("150.00", compact_out)
            window_key_5h = reports[0].windows[0].window_reset_time
            self.assertNotIn(window_key_5h, compact_out)
            self.assertIn(window_key_5h, verbose_out)

            neon_line = next(
                line for line in compact_out.splitlines() if "Gemini 4 Neon" in line
            )
            hydro_line = next(
                line for line in compact_out.splitlines() if "Gemini 4 Hydrogen" in line
            )
            self.assertLess(neon_line.index("300.00"), neon_line.index("600.00"))
            self.assertIn("150.00", hydro_line)
            self.assertNotIn("600.00", hydro_line)
            self.assertEqual(len(neon_line.split("|")), len(hydro_line.split("|")))
            self.assertEqual(
                quota_tracer.render_text_report(list(reversed(reports)), verbose=False),
                compact_out.rstrip("\n"),
            )

            self.assertIn("300.00", only_5h_out)
            self.assertIn("150.00", only_5h_out)
            self.assertNotIn("600.00", only_5h_out)

    def test_compact_report_multi_account_empty_tier_and_empty_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            empty_db = Path(tmp_dir) / "empty.sqlite3"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_empty = quota_tracer.main(
                    ["report", "--db", str(empty_db), "--no-sync"]
                )
            self.assertEqual(rc_empty, 0)
            empty_out = buf.getvalue().strip()
            self.assertTrue(empty_out)
            self.assertEqual(
                empty_out, quota_tracer.render_text_report([], verbose=False)
            )
            self.assertEqual(
                empty_out, quota_tracer.render_text_report([], verbose=True)
            )

            db = Path(tmp_dir) / "multi.sqlite3"
            # Account A with empty plan_tier.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="a@example.com",
                        plan_tier="",
                        conv_id="conv-a",
                        q5h=1.00,
                    ),
                    now_ts=100.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="a@example.com",
                        plan_tier="",
                        conv_id="conv-a",
                        model_name="Gemini 4 Neon (High)",
                        in_tok=1_000_000,
                        q5h=0.99,
                    ),
                    now_ts=110.0,
                ),
                db_path=db,
            )
            # Account B with non-empty plan_tier.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="b@example.com",
                        plan_tier="Google AI Pro",
                        conv_id="conv-b",
                        q5h=1.00,
                    ),
                    now_ts=200.0,
                ),
                db_path=db,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email="b@example.com",
                        plan_tier="Google AI Pro",
                        conv_id="conv-b",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=1_000_000,
                        q5h=0.99,
                    ),
                    now_ts=210.0,
                ),
                db_path=db,
            )

            reports, _ = quota_tracer.build_reports(db_path=db, buckets=("gemini-5h",))
            out = quota_tracer.render_text_report(reports, verbose=False)
            self.assertNotIn("()", out)
            self.assertIn("a@example.com", out)
            self.assertIn("b@example.com", out)
            self.assertIn("Google AI Pro", out)
            blocks = out.split("\n\n")
            self.assertEqual(len(blocks), 2)
            self.assertIn("300.00", blocks[0])
            self.assertNotIn("150.00", blocks[0])
            self.assertIn("150.00", blocks[1])
            self.assertNotIn("300.00", blocks[1])

            custom_bucket_rep = dataclasses.replace(reports[0], bucket="gemini-custom")
            custom_out = quota_tracer.render_text_report(
                [custom_bucket_rep], verbose=False
            )
            self.assertIn("gemini-custom", custom_out)
            self.assertIn("300.00", custom_out)

    def test_compact_report_confounded_and_synthetic_model_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            # DB 1: confounded priced interval + zero_observed_usage drop.
            db1 = Path(tmp_dir) / "confounded.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=1.00), now_ts=100.0),
                db_path=db1,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        model_name="Gemini 4 Neon (High)",
                        in_tok=1_000_000,
                        q5h=0.99,
                        running_subagents=1,
                    ),
                    now_ts=110.0,
                ),
                db_path=db1,
            )
            # Zero observed usage drop (produces synthetic empty-model label).
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        model_name="Gemini 4 Neon (High)",
                        in_tok=1_000_000,
                        q5h=0.98,
                        running_subagents=0,
                    ),
                    now_ts=120.0,
                ),
                db_path=db1,
            )

            buf_clean = io.StringIO()
            with contextlib.redirect_stdout(buf_clean):
                rc_clean = quota_tracer.main(
                    ["report", "--db", str(db1), "--no-sync", "--window", "5h"]
                )
            buf_conf = io.StringIO()
            with contextlib.redirect_stdout(buf_conf):
                rc_conf = quota_tracer.main(
                    [
                        "report",
                        "--db",
                        str(db1),
                        "--no-sync",
                        "--window",
                        "5h",
                        "--include-confounded",
                    ]
                )
            self.assertEqual(rc_clean, 0)
            self.assertEqual(rc_conf, 0)
            clean_out = buf_clean.getvalue().strip()
            conf_out = buf_conf.getvalue().strip()

            reports_conf, _ = quota_tracer.build_reports(
                db_path=db1, buckets=("gemini-5h",), include_confounded=True
            )
            none_label = next(
                r.label
                for r in reports_conf[0].factor_breakdowns["Model"]
                if r.label != "Gemini 4 Neon"
            )
            self.assertNotIn("Gemini 4 Neon", clean_out)
            self.assertNotIn("300.00", clean_out)
            self.assertIn("Gemini 4 Neon", conf_out)
            self.assertIn("300.00", conf_out)
            self.assertNotIn(none_label, conf_out)
            self.assertNotEqual(
                clean_out.splitlines()[0], conf_out.splitlines()[0]
            )

            # DB 2: zero_observed_usage only -> clean notice vs include_confounded notice differ, neither fabricates 0.00.
            db2 = Path(tmp_dir) / "zero_only.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=1.00), now_ts=100.0),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(_make_payload(q5h=0.99), now_ts=110.0),
                db_path=db2,
            )
            reps2_clean, _ = quota_tracer.build_reports(
                db_path=db2, buckets=("gemini-5h",), include_confounded=False
            )
            reps2_conf, _ = quota_tracer.build_reports(
                db_path=db2, buckets=("gemini-5h",), include_confounded=True
            )
            out2_clean = quota_tracer.render_text_report(
                reps2_clean, include_confounded=False, verbose=False
            )
            out2_conf = quota_tracer.render_text_report(
                reps2_conf, include_confounded=True, verbose=False
            )
            self.assertNotIn("0.00", out2_clean)
            self.assertNotIn("0.00", out2_conf)
            self.assertNotEqual(out2_clean.splitlines()[1], out2_conf.splitlines()[1])

            # DB 3: concrete model (n=1) vs synthetic mixed-model (n=2) -> concrete model still listed first.
            db3 = Path(tmp_dir) / "mixed.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", q5h=1.00), now_ts=100.0
                ),
                db_path=db3,
            )
            # Interval 1: mixed (Neon + Hydrogen in same interval, q5h 1.00 -> 0.99).
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        model_name="Gemini 4 Neon (High)",
                        in_tok=1_000_000,
                        q5h=1.00,
                    ),
                    now_ts=110.0,
                ),
                db_path=db3,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=2_000_000,
                        q5h=0.99,
                    ),
                    now_ts=120.0,
                ),
                db_path=db3,
            )
            # Interval 2: mixed again (Neon + Hydrogen in same interval, q5h 0.99 -> 0.98).
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        model_name="Gemini 4 Neon (High)",
                        in_tok=3_000_000,
                        q5h=0.99,
                    ),
                    now_ts=130.0,
                ),
                db_path=db3,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=4_000_000,
                        q5h=0.98,
                    ),
                    now_ts=140.0,
                ),
                db_path=db3,
            )
            # Interval 3: concrete Hydrogen only (n=1, q5h 0.98 -> 0.97).
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        model_name="Gemini 4 Hydrogen (Low)",
                        effort="low",
                        in_tok=5_000_000,
                        q5h=0.97,
                    ),
                    now_ts=150.0,
                ),
                db_path=db3,
            )
            reps3, _ = quota_tracer.build_reports(db_path=db3, buckets=("gemini-5h",))
            mixed_label = next(
                r.label
                for r in reps3[0].factor_breakdowns["Model"]
                if r.label != "Gemini 4 Hydrogen"
            )
            out3 = quota_tracer.render_text_report(reps3, verbose=False)
            self.assertIn("Gemini 4 Hydrogen", out3)
            self.assertIn(mixed_label, out3)
            self.assertLess(out3.index("Gemini 4 Hydrogen"), out3.index(mixed_label))

    def test_same_conv_transient_dip_rebound_does_not_ratchet_or_corrupt_rate(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Scenario 1: leading dip at window start + mid-window dip & rebound on same conv.
            db1 = Path(tmp_dir) / "rebound.sqlite3"
            rt = "2026-12-12T22:15:00Z"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", qwk=0.860, qwk_reset=rt), now_ts=100.0
                ),
                db_path=db1,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", qwk=0.870, qwk_reset=rt), now_ts=105.0
                ),
                db_path=db1,
            )
            # Transient dip (-1.5%) while burning $3.00, later rebounds to 0.8675.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=1_000_000, qwk=0.855, qwk_reset=rt
                    ),
                    now_ts=110.0,
                ),
                db_path=db1,
            )
            # Settled drop: 0.870 -> 0.8675 (-0.25%) across $6.00 total -> $24.00/1%.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=1_000_001, qwk=0.8675, qwk_reset=rt
                    ),
                    now_ts=120.0,
                ),
                db_path=db1,
            )

            ivs1, wins1_map = quota_tracer.build_intervals(
                db_path=db1, buckets=("gemini-weekly",)
            )
            self.assertEqual(len(ivs1), 1)
            self.assertTrue(ivs1[0].is_clean)
            self.assertAlmostEqual(ivs1[0].delta_pct, 0.25, places=6)
            self.assertAlmostEqual(ivs1[0].cost_usd or 0.0, 6.000003, places=4)
            self.assertAlmostEqual(ivs1[0].usd_per_pct or 0.0, 24.000012, places=3)
            wins1 = wins1_map[("alice@example.com", "Google AI Ultra", "gemini-weekly")]
            self.assertEqual(len(wins1), 1)
            self.assertAlmostEqual(wins1[0].start_fraction, 0.870, places=6)
            self.assertAlmostEqual(wins1[0].total_delta_pct, 0.25, places=6)

            # Scenario 2: skipped transient dip from a concurrent tab still marks next interval confounded.
            db2 = Path(tmp_dir) / "rebound_concurrent.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c1", q5h=0.90, q5h_reset=rt), now_ts=200.0
                ),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c2", q5h=0.88, q5h_reset=rt), now_ts=205.0
                ),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="c2", q5h=0.90, q5h_reset=rt), now_ts=207.0
                ),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", in_tok=1_000_000, q5h=0.89, q5h_reset=rt
                    ),
                    now_ts=210.0,
                ),
                db_path=db2,
            )
            ivs2, _ = quota_tracer.build_intervals(db_path=db2, buckets=("gemini-5h",))
            self.assertEqual(len(ivs2), 1)
            self.assertAlmostEqual(ivs2[0].delta_pct, 1.0, places=6)
            self.assertFalse(ivs2[0].is_clean)

    def test_cross_tab_snapshot_pair_confounded_only_when_tabs_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rt = "2026-12-12T22:15:00Z"

            # Case 1: steps on tab-a, closing drop snapshot from tab-b -> confounded.
            db1 = Path(tmp_dir) / "case1.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab-a", qwk=0.90, qwk_reset=rt), now_ts=100.0
                ),
                db_path=db1,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="tab-a", in_tok=1_000_000, qwk=0.90, qwk_reset=rt
                    ),
                    now_ts=105.0,
                ),
                db_path=db1,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab-b", qwk=0.89, qwk_reset=rt), now_ts=110.0
                ),
                db_path=db1,
            )
            ivs1, _ = quota_tracer.build_intervals(
                db_path=db1, buckets=("gemini-weekly",)
            )
            self.assertEqual(len(ivs1), 1)
            self.assertFalse(ivs1[0].is_clean)

            # Case 2: anchor from tab-a, steps+drop on tab-b, tab-a polls again later -> confounded.
            db2 = Path(tmp_dir) / "case2.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab-a", qwk=0.90, qwk_reset=rt), now_ts=200.0
                ),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="tab-b", in_tok=1_000_000, qwk=0.89, qwk_reset=rt
                    ),
                    now_ts=210.0,
                ),
                db_path=db2,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab-a", qwk=0.90, qwk_reset=rt), now_ts=220.0
                ),
                db_path=db2,
            )
            ivs2, _ = quota_tracer.build_intervals(
                db_path=db2, buckets=("gemini-weekly",)
            )
            self.assertEqual(len(ivs2), 1)
            self.assertFalse(ivs2[0].is_clean)

            # Case 3: sequential handoff (tab-a finishes, never appears again; tab-b runs) -> clean.
            db3 = Path(tmp_dir) / "case3.sqlite3"
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(conv_id="tab-a", qwk=0.90, qwk_reset=rt), now_ts=300.0
                ),
                db_path=db3,
            )
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="tab-b", in_tok=1_000_000, qwk=0.89, qwk_reset=rt
                    ),
                    now_ts=310.0,
                ),
                db_path=db3,
            )
            ivs3, _ = quota_tracer.build_intervals(
                db_path=db3, buckets=("gemini-weekly",)
            )
            self.assertEqual(len(ivs3), 1)
            self.assertTrue(ivs3[0].is_clean)

    def test_concurrent_ingest_serializes_usage_dedup_and_unifies_empty_plan_tier(
        self,
    ) -> None:
        import sqlite3
        import threading

        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "concurrent.sqlite3"
            rt = "2026-12-19T22:15:00Z"
            email = "multi@example.com"
            tier = "Google AI Ultra"

            # Anchor snapshot with known tier.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email=email,
                        plan_tier=tier,
                        conv_id="c1",
                        q5h=0.95,
                        q5h_reset=rt,
                    ),
                    now_ts=100.0,
                ),
                db_path=db,
            )

            # Two concurrent writers racing with identical (conv_id, usage_sig).
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def _worker(ts_val: float) -> None:
                try:
                    barrier.wait()
                    quota_tracer.ingest_payload(
                        quota_tracer.parse_ingest_payload(
                            _make_payload(
                                email=email,
                                plan_tier=tier,
                                conv_id="c1",
                                in_tok=1_000_000,
                                q5h=0.945,
                                q5h_reset=rt,
                            ),
                            now_ts=ts_val,
                        ),
                        db_path=db,
                    )
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_worker, args=(110.0,))
            t2 = threading.Thread(target=_worker, args=(110.1,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(errors, [])

            # Follow-up tick omits plan_tier; must inherit known tier instead of splitting account.
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        email=email,
                        plan_tier="",
                        conv_id="c1",
                        in_tok=1_000_001,
                        q5h=0.940,
                        q5h_reset=rt,
                    ),
                    now_ts=120.0,
                ),
                db_path=db,
            )

            conn = sqlite3.connect(str(db))
            try:
                step_count = conn.execute("SELECT COUNT(*) FROM usage_steps").fetchone()[0]
                self.assertEqual(step_count, 2)
                # Inject a legacy duplicate usage_step and empty-tier snapshot to verify read-time healing.
                conn.execute(
                    """
                    INSERT INTO usage_steps (
                        ts, email, plan_tier, conversation_id, model_name,
                        model_family, effort, input_tokens, cache_read_tokens,
                        cache_create_tokens, output_tokens, exceeds_200k,
                        running_subagents, usage_sig
                    ) SELECT ts + 0.05, email, '', conversation_id, model_name,
                             model_family, effort, input_tokens, cache_read_tokens,
                             cache_create_tokens, output_tokens, exceeds_200k,
                             running_subagents, usage_sig
                      FROM usage_steps ORDER BY id DESC LIMIT 1
                    """
                )
                conn.execute(
                    """
                    INSERT INTO quota_snapshots (
                        ts, email, plan_tier, bucket, remaining_fraction,
                        reset_time, reset_in_seconds, conversation_id, running_subagents
                    ) VALUES (130.0, ?, '', 'gemini-5h', 0.935, ?, 3600, 'c1', 0)
                    """,
                    (email, rt),
                )
                conn.execute(
                    """
                    INSERT INTO usage_steps (
                        ts, email, plan_tier, conversation_id, model_name,
                        model_family, effort, input_tokens, cache_read_tokens,
                        cache_create_tokens, output_tokens, exceeds_200k,
                        running_subagents, usage_sig
                    ) VALUES (
                        129.0, ?, '', 'c1', 'Gemini 4 Neon (High)', 'gemini', 'high',
                        1000002, 0, 0, 0, 0, 0, '1000002:0:0'
                    )
                    """,
                    (email,),
                )
                conn.commit()
            finally:
                conn.close()

            reports, ivs = quota_tracer.build_reports(db_path=db, buckets=("gemini-5h",))
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0].email, email)
            self.assertEqual(reports[0].plan_tier, tier)
            self.assertEqual(len(ivs), 3)
            for iv in ivs:
                self.assertAlmostEqual(iv.cost_usd or 0.0, 3.0, places=3)
                self.assertAlmostEqual(iv.usd_per_pct or 0.0, 6.0, places=3)

    def test_glitch_future_reset_time_does_not_drop_active_window_and_expired_poll_ignored(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "glitch_rt.sqlite3"
            # Base epoch: 2026-12-07T15:00:00Z = 1796655600
            base_ts = 1796655600.0
            rt_expired = "2026-12-03T07:00:00Z"
            rt_active = "2026-12-12T22:15:00Z"
            rt_glitch_future = "2026-12-14T08:50:00Z"

            events = [
                (base_ts, "c1", 0, 0.90, rt_active),
                (base_ts + 60.0, "c1", 1_000_000, 0.88, rt_active),
                # Single spurious future-reset_time snapshot must not cut off rt_active.
                (base_ts + 120.0, "c1", 0, 1.00, rt_glitch_future),
                (base_ts + 180.0, "c1", 1_500_000, 0.85, rt_active),
                # Expired stale poll from days ago must be ignored.
                (base_ts + 240.0, "old-tab", 0, 0.10, rt_expired),
                (base_ts + 300.0, "c1", 1_500_001, 0.82, rt_active),
            ]
            for ts_v, cid, in_t, frac, rt_v in events:
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id=cid,
                            in_tok=in_t,
                            qwk=frac,
                            qwk_reset=rt_v,
                        ),
                        now_ts=ts_v,
                    ),
                    db_path=db,
                )

            ivs, wmap = quota_tracer.build_intervals(
                db_path=db, buckets=("gemini-weekly",)
            )
            wins = wmap[("alice@example.com", "Google AI Ultra", "gemini-weekly")]
            self.assertEqual(len(wins), 1)
            self.assertAlmostEqual(wins[0].start_fraction, 0.90, places=6)
            self.assertAlmostEqual(wins[0].end_fraction, 0.82, places=6)
            self.assertAlmostEqual(wins[0].total_delta_pct, 8.0, places=6)
            self.assertEqual(len(ivs), 3)
            self.assertAlmostEqual(wins[0].total_cost_usd, 12.0, places=3)

    def test_cross_conv_confirmed_rebound_unfreezes_anchor_without_breaking_stale_poll(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "cross_conv_rebound.sqlite3"
            rt = "2026-12-14T06:01:45Z"
            events = [
                (100.0, "conv-a", 0, 0.95),
                (110.0, "conv-a", 1_000_000, 0.90),
                # Transient dip on conv-a right before conv-a goes silent forever.
                (120.0, "conv-a", 0, 0.85),
                # conv-b observes a hold then rebounds upward (0.84 -> 0.89), proving 0.85 was transient.
                (130.0, "conv-b", 0, 0.84),
                (140.0, "conv-b", 0, 0.89),
                # Settled drop after rebound: 0.89 -> 0.88 (1.0%) for $6.00 -> $6.00/1%.
                (150.0, "conv-b", 2_000_000, 0.88),
            ]
            for ts_v, cid, in_t, frac in events:
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id=cid,
                            in_tok=in_t,
                            q5h=frac,
                            q5h_reset=rt,
                        ),
                        now_ts=ts_v,
                    ),
                    db_path=db,
                )

            ivs, wmap = quota_tracer.build_intervals(db_path=db, buckets=("gemini-5h",))
            wins = wmap[("alice@example.com", "Google AI Ultra", "gemini-5h")]
            self.assertEqual(len(wins), 1)
            self.assertAlmostEqual(wins[0].end_fraction, 0.88, places=6)
            self.assertAlmostEqual(wins[0].total_delta_pct, 7.0, places=6)
            self.assertGreaterEqual(len(ivs), 2)
            self.assertAlmostEqual(ivs[-1].delta_pct, 1.0, places=6)
            self.assertAlmostEqual(ivs[-1].usd_per_pct or 0.0, 6.0, places=4)

    def test_local_reliability_filters_reject_sub_quantization_cross_bucket_holds_and_external_burn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "reliability.sqlite3"
            rt5 = "2026-12-14T06:01:45Z"
            rtw = "2026-12-19T22:15:07Z"
            q5 = 0.95
            qw = 0.90
            ts = 100.0

            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", q5h=q5, q5h_reset=rt5, qwk=qw, qwk_reset=rtw
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # 6 clean paired intervals: exactly $6.00/1% on 5h and 4:1 ratio with weekly.
            for idx in range(1, 7):
                ts += 10.0
                q5 -= 0.001  # 0.10%
                qw -= 0.00025  # 0.025% (4:1 ratio)
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="c1",
                            in_tok=200_000 + idx,  # ~$0.60 -> $6.00/1%
                            q5h=q5,
                            q5h_reset=rt5,
                            qwk=qw,
                            qwk_reset=rtw,
                        ),
                        now_ts=ts,
                    ),
                    db_path=db,
                )

            # (a) Sub-quantization noise: Δ5h = 0.0003% with $1.50 spend -> $5000/1%.
            ts += 10.0
            q5 -= 0.000003
            qw -= 0.00000075
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=500_000,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # (b) Provisional 1% hold on both buckets (1:1 ratio vs 4:1 consensus).
            ts += 10.0
            q5 -= 0.01
            qw -= 0.01
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=200_099,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # (c) Concurrent external-machine burn keeping 4:1 ratio (Δ5h=1.0%, Δwk=0.25%)
            # while local machine only spends $0.60 -> $0.60/1% outlier.
            ts += 10.0
            q5 -= 0.01
            qw -= 0.0025
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=200_199,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # Query single bucket ("gemini-5h") to verify sibling weekly data still protects it.
            reports, ivs = quota_tracer.build_reports(
                db_path=db, buckets=("gemini-5h",)
            )
            self.assertEqual(len(reports), 1)
            rep = reports[0]
            self.assertEqual(rep.total_intervals, 9)
            self.assertEqual(rep.clean_intervals, 6)
            self.assertIsNotNone(rep.usd_per_pct_stats)
            assert rep.usd_per_pct_stats is not None
            self.assertAlmostEqual(rep.usd_per_pct_stats.median, 6.0, places=3)
            self.assertAlmostEqual(rep.usd_per_pct_stats.mean, 6.0, places=3)
            self.assertLess(rep.usd_per_pct_stats.cv_pct or 100.0, 1.0)
            self.assertFalse(ivs[-1].is_clean)
            self.assertFalse(ivs[-2].is_clean)
            self.assertFalse(ivs[-3].is_clean)
            self.assertTrue(
                any(
                    a.usd_per_pct is not None and abs(a.usd_per_pct - 0.60) < 0.05
                    for a in rep.anomalies
                )
            )

    def test_long_hold_plateau_release_preserves_mid_plateau_intervals_and_short_window_consensus(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = Path(tmp_dir) / "plateau_release.sqlite3"
            rt5 = "2026-12-14T06:01:45Z"
            rtw = "2026-12-19T22:15:07Z"
            q5 = 0.95
            qw = 0.90
            ts = 100.0

            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", q5h=q5, q5h_reset=rt5, qwk=qw, qwk_reset=rtw
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # Initial 1% hold placed on both buckets (1:1 ratio vs 4:1 true ratio).
            ts += 10.0
            q5 -= 0.01
            qw -= 0.01
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=100_000,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # 5 clean $24/1% weekly ($6/1% 5h, 4:1 ratio) drops while the 1% hold stays active,
            # mixed with 6 corrupted intervals (holds + concurrent external-machine burn) so >50% are noisy.
            for idx in range(1, 6):
                ts += 10.0
                q5 -= 0.001  # 0.10% -> $0.60 = $6/1%
                qw -= 0.00025  # 0.025% -> $0.60 = $24/1%
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="c1",
                            in_tok=200_000 + idx,
                            q5h=q5,
                            q5h_reset=rt5,
                            qwk=qw,
                            qwk_reset=rtw,
                        ),
                        now_ts=ts,
                    ),
                    db_path=db,
                )

                ts += 10.0
                if idx % 2 == 1:
                    # Non-4:1 hold step (1:1 ratio).
                    q5 -= 0.005
                    qw -= 0.005
                else:
                    # 4:1 external-machine burn ($0.30 local for 0.10% weekly -> $3/1%).
                    q5 -= 0.004
                    qw -= 0.001
                quota_tracer.ingest_payload(
                    quota_tracer.parse_ingest_payload(
                        _make_payload(
                            conv_id="c1",
                            in_tok=100_000 + idx,
                            q5h=q5,
                            q5h_reset=rt5,
                            qwk=qw,
                            qwk_reset=rtw,
                        ),
                        now_ts=ts,
                    ),
                    db_path=db,
                )

            # One more 4:1 external-machine burn so corrupted count (7) strictly exceeds clean count (6).
            ts += 10.0
            q5 -= 0.004
            qw -= 0.001
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=100_099,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # Later confirmed rebound releases the early holds, jumping ABOVE the entire plateau!
            ts += 10.0
            q5 = 0.945
            qw = 0.895
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1", q5h=q5, q5h_reset=rt5, qwk=qw, qwk_reset=rtw
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            # One clean settled drop after the rebound release: Δ5h=1.0%, Δwk=0.25% for $6.00 -> $24/1%.
            ts += 10.0
            q5 -= 0.01
            qw -= 0.0025
            quota_tracer.ingest_payload(
                quota_tracer.parse_ingest_payload(
                    _make_payload(
                        conv_id="c1",
                        in_tok=2_000_000,
                        q5h=q5,
                        q5h_reset=rt5,
                        qwk=qw,
                        qwk_reset=rtw,
                    ),
                    now_ts=ts,
                ),
                db_path=db,
            )

            reports, _ = quota_tracer.build_reports(
                db_path=db, buckets=("gemini-weekly",)
            )
            self.assertEqual(len(reports), 1)
            rep = reports[0]
            self.assertEqual(rep.clean_intervals, 6)
            self.assertIsNotNone(rep.usd_per_pct_stats)
            assert rep.usd_per_pct_stats is not None
            self.assertAlmostEqual(rep.usd_per_pct_stats.median, 24.0, places=2)
            self.assertLess(rep.usd_per_pct_stats.cv_pct or 100.0, 1.0)
            self.assertEqual(len(rep.windows), 1)
            # Net window drop is 0.90 -> 0.8925 = 0.75%, never double-counting released holds.
            self.assertAlmostEqual(rep.windows[0].total_delta_pct, 0.75, places=6)


if __name__ == "__main__":
    unittest.main()
