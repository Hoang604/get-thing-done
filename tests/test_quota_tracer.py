import csv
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

    def test_cache_ttl_estimation_filters_confounders_migrates_db_and_writes_snapshot(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "trace.sqlite3"
            ttl_json = root / "cache_ttl.json"
            base_ts = 1_700_000_000.0

            # Pre-create legacy usage_steps table without req_start_ts to verify in-place migration
            conn = sqlite3.connect(str(db))
            conn.execute(
                """
                CREATE TABLE usage_steps (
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
                )
                """
            )
            conn.commit()
            conn.close()

            def emit_step(
                conv: str,
                t: float,
                in_tok: int,
                cr_tok: int,
                out_tok: int,
                *,
                req_start: float | None = None,
                model: str = "Gemini 4 Neon (High)",
            ) -> None:
                raw: dict[str, object] = {
                    "email": "u@example.com",
                    "conversation_id": conv,
                    "model": {"display_name": model, "effort": "high"},
                    "context_window": {
                        "current_usage": {
                            "input_tokens": in_tok,
                            "cache_read_input_tokens": cr_tok,
                            "output_tokens": out_tok,
                        }
                    },
                }
                if req_start is not None:
                    raw["req_start_ts"] = req_start
                payload = quota_tracer.parse_ingest_payload(raw, now_ts=t)
                quota_tracer.ingest_payload(
                    payload, db_path=db, ttl_snapshot_path=ttl_json
                )

            # Seed conversation with 5 hits (60s..280s using req_start_ts excluding 40s latency),
            # 1 non-TTL prefix break (<30s), 1 compaction drop (<70% total), and 3 misses (340s..420s).
            t = base_ts
            emit_step("c-ttl", t, 20_000, 0, 500)
            # 5 hits at dt = 60, 120, 180, 240, 280 (each response took 40s after req_start)
            for i, gap in enumerate((60.0, 120.0, 180.0, 240.0, 280.0), start=1):
                req_t = t + gap
                t = req_t + 40.0
                emit_step("c-ttl", t, 2_000 + i, 18_000, 300, req_start=req_t)
            # Non-TTL prefix break at dt = 10s (must be counted in non_ttl_breaks, excluded from misses)
            req_t = t + 10.0
            t = req_t + 5.0
            emit_step("c-ttl", t, 22_000, 0, 200, req_start=req_t)
            # Compaction drop (total drops from 22k to 8k < 70%) -> must be ignored
            req_t = t + 150.0
            t = req_t + 5.0
            emit_step("c-ttl", t, 8_000, 0, 200, req_start=req_t)
            # Rebuild context >= 10k then 3 genuine misses at dt = 340, 380, 420
            t += 20.0
            emit_step("c-ttl", t, 20_000, 0, 201)
            for i, gap in enumerate((340.0, 380.0, 420.0), start=1):
                req_t = t + gap
                t = req_t + 25.0
                emit_step("c-ttl", t, 20_500 + i, 500, 200, req_start=req_t)

            # Separate model family with only 1 hit & 1 wide miss -> status == "bounded"
            emit_step("c-arg", base_ts, 15_000, 0, 100, model="Gemini 4 Argon (Medium)")
            emit_step("c-arg", base_ts + 90.0, 1_000, 14_000, 100, model="Gemini 4 Argon (Medium)")
            emit_step("c-arg", base_ts + 1290.0, 16_000, 0, 100, model="Gemini 4 Argon (Medium)")

            estimates = quota_tracer.estimate_cache_ttl_by_family(
                db_path=db, now_ts=t + 10.0
            )
            neon = estimates["Gemini 4 Neon"]
            self.assertEqual(neon.status, "converged")
            self.assertEqual(neon.hit_count, 5)
            self.assertEqual(neon.miss_count, 3)
            self.assertEqual(neon.non_ttl_breaks, 1)
            self.assertIsNotNone(neon.est_sec)
            assert neon.est_sec is not None
            self.assertGreaterEqual(neon.est_sec, 280)
            self.assertLessEqual(neon.est_sec, 340)

            argon = estimates["Gemini 4 Argon"]
            self.assertEqual(argon.status, "bounded")
            self.assertIsNone(argon.est_sec)
            self.assertEqual(argon.low_sec, 90)
            self.assertEqual(argon.high_sec, 1200)

            # Snapshot file written atomically by ingest_payload contains both families
            snap = json.loads(ttl_json.read_text(encoding="utf-8"))
            self.assertEqual(snap["Gemini 4 Neon"]["status"], "converged")
            self.assertEqual(snap["Gemini 4 Argon"]["status"], "bounded")

            # CLI `ttl` subcommand renders both families cleanly
            report_text = quota_tracer.render_ttl_report(estimates)
            self.assertIn("Gemini 4 Neon", report_text)
            self.assertIn("converged", report_text)

            # Claude cache-creation steps (small input_tokens, large cache_create_tokens)
            # must count cache_create_tokens in prev_total and cur_total (not dropped as compaction).
            ct = base_ts
            def emit_claude(
                t_val: float, in_tok: int, cc_tok: int, cr_tok: int, out_tok: int
            ) -> None:
                raw: dict[str, object] = {
                    "email": "u@example.com",
                    "conversation_id": "c-claude",
                    "model": {"display_name": "Claude Sonnet 4.6", "effort": "high"},
                    "context_window": {
                        "current_usage": {
                            "input_tokens": in_tok,
                            "cache_creation_input_tokens": cc_tok,
                            "cache_read_input_tokens": cr_tok,
                            "output_tokens": out_tok,
                        }
                    },
                }
                payload = quota_tracer.parse_ingest_payload(raw, now_ts=t_val)
                quota_tracer.ingest_payload(
                    payload, db_path=db, ttl_snapshot_path=ttl_json
                )

            emit_claude(ct, 100, 20_000, 0, 200)
            for idx, gap in enumerate((60.0, 120.0, 180.0, 220.0, 260.0), start=1):
                ct += gap
                emit_claude(ct, 100 + idx, 500, 19_500, 200)
            for idx, gap in enumerate((340.0, 380.0, 420.0), start=1):
                ct += gap
                emit_claude(ct, 100 + idx, 21_000, 0, 200)

            claude_est = quota_tracer.estimate_cache_ttl_by_family(
                db_path=db, now_ts=ct + 10.0
            )["Claude Sonnet 4.6"]
            self.assertEqual(claude_est.status, "converged")
            self.assertEqual(claude_est.hit_count, 5)
            self.assertEqual(claude_est.miss_count, 3)
            self.assertIsNotNone(claude_est.est_sec)
            assert claude_est.est_sec is not None
            self.assertGreaterEqual(claude_est.est_sec, 260)
            self.assertLessEqual(claude_est.est_sec, 340)

            # Concurrent snapshot writers must not race on a fixed temp filename
            import concurrent.futures

            all_est = quota_tracer.estimate_cache_ttl_by_family(
                db_path=db, now_ts=ct + 10.0
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [
                    pool.submit(quota_tracer.write_cache_ttl_snapshot, all_est, ttl_json)
                    for _ in range(18)
                ]
                for f in futs:
                    f.result()
            parsed_after_race = json.loads(ttl_json.read_text(encoding="utf-8"))
            self.assertEqual(parsed_after_race["Claude Sonnet 4.6"]["status"], "converged")


if __name__ == "__main__":
    unittest.main()
