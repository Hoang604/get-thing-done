import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import sys

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from compact_threshold_tracker import (
    DEFAULT_COMPACT_THRESHOLD,
    MAX_COMPACT_THRESHOLD,
    estimate_read_file_tokens,
    estimate_tool_call_tokens,
    load_active_transcript_view,
    load_conversation_state,
    load_thresholds_db,
    sync_conversation_and_thresholds,
)
from context_budget_guard import (
    BOUNDARY_PLAN_GUARD_SPEC,
    DEFAULT_GUARD_SPEC,
    GuardStep2Spec,
    _MAX_REFERENCE_FILE_BYTES,
    build_premature_summary_continue_message,
    build_subsequent_block_message,
    build_warning_message,
    evaluate_budget_guard,
    evaluate_post_invocation_guard,
    evaluate_stop_guard,
    evaluate_tool_budget_guard,
    resolve_guard_spec,
)


class TestContextBudgetHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir: Path = Path(tempfile.mkdtemp())
        self.state_dir: Path = self.temp_dir / "state"
        self.thresholds_file: Path = self.temp_dir / "compact_thresholds.json"
        self.transcript_file: Path = self.temp_dir / "transcript.jsonl"
        self.conv_id: str = "conv-test-123"

    def tearDown(self) -> None:
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _append_step(self, step: dict[str, object]) -> None:
        with open(self.transcript_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(step) + "\n")

    def _append_planner_step(
        self,
        input_tokens: int,
        cache_read_tokens: int = 0,
        output_tokens: int = 200,
    ) -> None:
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": input_tokens,
                "cache_read_tokens": cache_read_tokens,
                "output_tokens": output_tokens,
            }
        )

    def test_learns_auto_compact_threshold_and_ignores_manual_compact(self) -> None:
        # 1. Manual compact at 465k tokens (>= MIN_AUTO_COMPACT_TOKENS) -> should NOT lower threshold from 480k
        self._append_planner_step(65_000)
        self._append_planner_step(65_000, 400_000)
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/compact"})
        self._append_planner_step(29_000)

        state, entry = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(entry.compact_threshold, DEFAULT_COMPACT_THRESHOLD)
        self.assertEqual(entry.last_auto_compact_tokens, 0)
        self.assertEqual(state.last_tokens, 29_000)

        # 2. Normal growth to 470k (>= MIN_AUTO_COMPACT_TOKENS=460k) followed by auto-compact drop to 31k (without /compact)
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "continue reviewing files"})
        self._append_planner_step(50_000, 400_000)
        self._append_planner_step(70_000, 400_000)
        self._append_planner_step(31_000, 0)

        state2, entry2 = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(entry2.last_auto_compact_tokens, 470_000)
        self.assertEqual(entry2.compact_threshold, 470_000)
        self.assertEqual(entry2.max_safe_tokens, 450_000)
        self.assertFalse(state2.warned_in_cycle)

        db = load_thresholds_db(self.thresholds_file)
        self.assertIn("Gemini 4 Argon (High)", db)
        self.assertEqual(db["Gemini 4 Argon (High)"].compact_threshold, 470_000)

        # 3. Overshoot before auto-compact (e.g. 485k -> 585k spike -> 35k compact) caps at MAX_COMPACT_THRESHOLD (500k)
        self._append_planner_step(85_000, 400_000)
        self._append_planner_step(185_000, 400_000)
        self._append_planner_step(35_000, 0)

        _, entry3 = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(entry3.compact_threshold, MAX_COMPACT_THRESHOLD)
        self.assertEqual(entry3.last_auto_compact_tokens, MAX_COMPACT_THRESHOLD)
        self.assertEqual(entry3.max_safe_tokens, 485_000)

    def test_budget_guard_fires_once_at_warn_threshold_and_resets_after_compact(self) -> None:
        # Default threshold is 480,000 -> 95% is 456,000
        self._append_planner_step(50_000, 400_000)
        res_below = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_below, {"injectSteps": []})

        # Reach 458,000 (>= 95% of 480,000) -> fires warning once
        self._append_planner_step(58_000, 400_000)
        res_warn = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        steps = res_warn.get("injectSteps")
        self.assertIsInstance(steps, list)
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 1)

        # Next turn at 465,000 (cache miss: input_tokens=465,000, cache_read_tokens=0) -> does NOT fire again
        self._append_planner_step(465_000, 0)
        res_second = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_second, {"injectSteps": []})

        # Compaction occurs at 470,000 -> drops to 30,000; threshold becomes 470,000 (95% = 446,500)
        self._append_planner_step(70_000, 400_000)
        self._append_planner_step(30_000, 0)
        res_post_compact = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_post_compact, {"injectSteps": []})

        # In the new cycle, reaching 448,000 (>= 95% of learned 470,000) with slug modelName fires warning again
        self._append_planner_step(48_000, 400_000)
        res_new_cycle = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="gemini-4-argon-high",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        steps_new = res_new_cycle.get("injectSteps")
        assert isinstance(steps_new, list)
        self.assertEqual(len(steps_new), 1)

    def test_pre_tool_use_blocks_at_block_threshold_and_allows_next_turn(self) -> None:
        # Default threshold = 480,000 -> 97.5% block threshold = 468,000
        # Start turn at 460,000 input tokens + 200 output tokens
        self._append_planner_step(60_000, 400_000, output_tokens=200)

        target_file: Path = self.temp_dir / "chunk.ts"
        # 200 lines * ~60 chars/line = ~12,000 chars -> ~4,000 tokens at 3.0 chars/token
        target_file.write_text("\n".join("x" * 54 for _ in range(200)) + "\n", encoding="utf-8")

        # 1st read_file: ~460,200 + ~4,000 = ~464,200 (< 468,000) -> allowed
        res1 = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res1, {"decision": "allow"})

        # 2nd read_file in same turn: ~464,200 + ~4,000 = ~468,200 (>= 468,000) -> DENIED
        res2 = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res2.get("decision"), "deny")

        # 3rd tool (read_file) and 4th tool (run_command rg/grep/cat) in same turn -> DENIED
        res3 = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res3.get("decision"), "deny")

        res4 = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "run_command", "args": {"CommandLine": "rg 'pattern' src/"}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res4.get("decision"), "deny")

        # Non-guarded run_command (e.g. pytest / unittest) is still allowed
        res_other_cmd = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "run_command", "args": {"CommandLine": "python3 -m unittest"}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_other_cmd, {"decision": "allow"})

        # Subsequent PreInvocation does NOT re-inject warning since PreToolUse already warned once in this cycle
        res_pre_inv = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_pre_inv, {"injectSteps": []})

        # Next turn (after agent wrote file, still at 472,000 >= 97.5% and NOT compacted yet):
        # calling read_file and rg must be ALLOWED instead of deadlocking
        self._append_planner_step(72_000, 400_000, output_tokens=200)
        res_next_turn_read = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_next_turn_read, {"decision": "allow"})

        res_next_turn_rg = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "run_command", "args": {"CommandLine": "rg 'pattern' src/"}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(res_next_turn_rg, {"decision": "allow"})

    def test_premature_summary_after_warning_forces_continuation_and_resets_after_compact(self) -> None:
        # 1. Before warning window (< 95%): even if summary heading is discussed in chat, hooks do not fire
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 20_000,
                "cache_read_tokens": 100_000,
                "output_tokens": 200,
                "content": "### 1. Context for governing `# User Requests`\n### 2. Read-next working set",
            }
        )
        self.assertEqual(
            evaluate_post_invocation_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"injectSteps": []},
        )
        self.assertEqual(
            evaluate_stop_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                termination_reason="NO_TOOL_CALL",
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"decision": "allow"},
        )

        # 2. Cross 95% threshold (460,000 / 480,000) -> PreInvocation sends warning message
        self._append_planner_step(60_000, 400_000, output_tokens=150)
        warn_res = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        warn_steps = warn_res.get("injectSteps")
        self.assertIsInstance(warn_steps, list)
        assert isinstance(warn_steps, list)
        self.assertEqual(len(warn_steps), 1)

        # 3. Normal non-summary response in warning window is NOT flagged as premature summary
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 65_000,
                "cache_read_tokens": 400_000,
                "output_tokens": 120,
                "content": "Context is at 96.9%, saving `report.md` before continuing.",
            }
        )
        self.assertEqual(
            evaluate_post_invocation_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"injectSteps": []},
        )
        self.assertEqual(
            evaluate_stop_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                termination_reason="NO_TOOL_CALL",
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"decision": "allow"},
        )

        # 4. Agent outputs premature <summary> / standard headings before compaction and stops -> hooks force continue
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 65_000,
                "cache_read_tokens": 400_000,
                "output_tokens": 600,
                "content": (
                    "<summary>\n"
                    "### 1. Context for governing `# User Requests`\n"
                    "- Sync TS to Rust.\n\n"
                    "### 2. Read-next working set\n"
                    "- `rust/src/main.rs:1-120`\n\n"
                    "### 3. Settled state and open work\n"
                    "- Milestone 1 done.\n"
                    "</summary>"
                ),
            }
        )

        post_res = evaluate_post_invocation_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(post_res.get("terminationBehavior"), "force_continue")
        post_steps = post_res.get("injectSteps")
        self.assertIsInstance(post_steps, list)
        assert isinstance(post_steps, list)
        self.assertEqual(len(post_steps), 1)

        # Repeated PostInvocation on the exact same planner step does not double-inject
        self.assertEqual(
            evaluate_post_invocation_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"injectSteps": []},
        )

        # Stop hook also blocks stopping on NO_TOOL_CALL for that turn (and only once per planner step)
        stop_res = evaluate_stop_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            termination_reason="NO_TOOL_CALL",
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(stop_res.get("decision"), "continue")
        self.assertTrue(isinstance(stop_res.get("reason"), str) and len(str(stop_res.get("reason"))) > 0)
        self.assertEqual(
            evaluate_stop_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                termination_reason="NO_TOOL_CALL",
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"decision": "allow"},
        )

        # 5. Heading-only summary without <summary> tags on a subsequent pre-compact turn is also caught
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 68_000,
                "cache_read_tokens": 400_000,
                "output_tokens": 400,
                "content": (
                    "1. **Context for governing `# User Requests`**:\n"
                    "   - Finish audit.\n"
                    "2. **Read-next working set**:\n"
                    "   - `server/index.ts:1-80`\n"
                    "3. **Settled state and open work**:\n"
                    "   - Half complete."
                ),
            }
        )
        stop_heading_res = evaluate_stop_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            termination_reason="NO_TOOL_CALL",
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(stop_heading_res.get("decision"), "continue")

        # 6. Once CHECKPOINT / compaction occurs, hooks allow normal stop and do not fire
        self._append_step(
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "# Resuming from a compaction\n\n<summary>\n### 1. Context for governing `# User Requests`\n</summary>",
            }
        )
        self.assertEqual(
            evaluate_stop_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                termination_reason="NO_TOOL_CALL",
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"decision": "allow"},
        )

    def test_unified_state_persists_effective_tokens_and_compaction_count(self) -> None:
        # 1. Planner step with 120,000 input + 60,000 cache + 600 output + 3,000 chars tool output (1,000 tokens)
        self._append_planner_step(120_000, 60_000, output_tokens=600)
        self._append_step(
            {
                "type": "TOOL_RESPONSE",
                "source": "SYSTEM",
                "content": "a" * 3_000,
            }
        )
        state, entry = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state.post_planner_tokens, 1_600)
        self.assertEqual(state.effective_tokens, 181_600)
        self.assertEqual(entry.compact_threshold, DEFAULT_COMPACT_THRESHOLD)
        self.assertEqual(state.compaction_count, 0)

        # Persisted JSON matches ConversationTokenState fields
        persisted = load_conversation_state(self.state_dir, self.conv_id)
        self.assertEqual(persisted.effective_tokens, 181_600)

        # 2. Compaction step followed by dropped planner step increments compaction_count once (not twice)
        self._append_step(
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "<CONTEXT_SUMMARY>compacted</CONTEXT_SUMMARY>",
            }
        )
        state_after_ckpt, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_after_ckpt.compaction_count, 1)
        self.assertEqual(state_after_ckpt.post_planner_tokens, 0)

        self._append_planner_step(30_000, 0, output_tokens=300)
        state_after_drop, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_after_drop.compaction_count, 1)
        self.assertEqual(state_after_drop.effective_tokens, 30_300)

        # 3. End-to-end check: critical_instructions.sh consumes the unified tracker output
        repo_root: Path = Path(__file__).resolve().parent.parent
        ci_script: Path = repo_root / ".gemini" / "config" / "scripts" / "critical_instructions.sh"
        ci_counter_file: Path = self.temp_dir / "ci_counter"
        env: dict[str, str] = {
            **os.environ,
            "AGY_COMPACT_STATE_DIR": str(self.state_dir),
            "AGY_THRESHOLDS_FILE": str(self.thresholds_file),
            "AGY_CI_COUNTER_FILE": str(ci_counter_file),
        }

        ci_res_1 = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(len(ci_res_1.get("injectSteps", [])), 1)

        # Turn 2 with +39,999 real last_tokens growth (30,000 -> 69,999) plus large tool output
        # inflating effective_tokens past +40k must NOT re-inject prematurely
        self._append_planner_step(69_999, 0, output_tokens=500)
        self._append_step(
            {
                "type": "GENERIC",
                "source": "MODEL",
                "content": "x" * 30_000,
            }
        )
        state_inflated, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertGreater(state_inflated.effective_tokens - 30_000, 40_000)
        ci_res_2 = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(ci_res_2.get("injectSteps"), [])

        # Turn 3 reaching exactly +40,000 real last_tokens growth (30,000 -> 70,000) re-injects
        self._append_planner_step(70_000, 0, output_tokens=300)
        sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        ci_res_growth = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(len(ci_res_growth.get("injectSteps", [])), 1)

        # When tracker records a new compaction (compaction_count=2), critical_instructions.sh immediately re-injects
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/compact"})
        sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        ci_res_3 = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(len(ci_res_3.get("injectSteps", [])), 1)

    def test_compaction_detection_ignores_non_compaction_steps_and_accepts_system_summary(self) -> None:
        repo_root: Path = Path(__file__).resolve().parent.parent
        ci_script: Path = repo_root / ".gemini" / "config" / "scripts" / "critical_instructions.sh"
        ci_counter_file: Path = self.temp_dir / "ci_counter_fp"
        env: dict[str, str] = {
            **os.environ,
            "AGY_COMPACT_STATE_DIR": str(self.state_dir),
            "AGY_THRESHOLDS_FILE": str(self.thresholds_file),
            "AGY_CI_COUNTER_FILE": str(ci_counter_file),
        }

        self._append_planner_step(25_000, 0, output_tokens=200)
        sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        first_ci = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(len(first_ci.get("injectSteps", [])), 1)

        # Tool outputs, model replies, system messages, and user prose mentioning
        # <CONTEXT_SUMMARY> or /compact must NOT increment compaction_count or trigger re-injection
        non_compaction_steps: list[dict[str, object]] = [
            {"type": "GENERIC", "source": "MODEL", "content": 'if "<CONTEXT_SUMMARY>" in text:\n    pass'},
            {"type": "GENERIC", "source": "MODEL", "content": "/compact"},
            {"type": "TOOL_RESPONSE", "source": "SYSTEM", "content": "<CONTEXT_SUMMARY>in file</CONTEXT_SUMMARY>"},
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 30_000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
                "content": "The bug matches <CONTEXT_SUMMARY> in tool output.",
            },
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "<CONTEXT_SUMMARY>in subagent brief"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Check why <CONTEXT_SUMMARY> triggers hooks"},
            {"type": "USER_INPUT", "source": "SYSTEM", "content": "note about <CONTEXT_SUMMARY> in middle"},
        ]
        for step in non_compaction_steps:
            self._append_step(step)

        state_no_compact, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_no_compact.compaction_count, 0)

        ci_no_reinject = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(ci_no_reinject.get("injectSteps"), [])

        # System USER_INPUT starting with <CONTEXT_SUMMARY> IS recognized as compaction
        self._append_step(
            {
                "type": "USER_INPUT",
                "source": "SYSTEM",
                "content": "<CONTEXT_SUMMARY>\ncompacted state\n</CONTEXT_SUMMARY>",
            }
        )
        state_compacted, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_compacted.compaction_count, 1)

        ci_after_compact = json.loads(
            subprocess.run(
                ["bash", str(ci_script)],
                input=json.dumps({"conversationId": self.conv_id}),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        self.assertEqual(len(ci_after_compact.get("injectSteps", [])), 1)

    def _write_fixture_reference(
        self,
        rel_path: str,
        heading: str,
        body: str,
    ) -> Path:
        ref_file: Path = self.temp_dir / rel_path
        ref_file.parent.mkdir(parents=True, exist_ok=True)
        ref_file.write_text(
            f"# Fixture Subagent\n\n## Compaction Checkpointing & Monotonic Resume\n\n"
            f"- **Pre-Compaction Checkpoint ({heading}):** {body}\n",
            encoding="utf-8",
        )
        return ref_file

    def _run_in_temp_cwd(self, fn):
        prev_cwd: Path = Path.cwd()
        os.chdir(self.temp_dir)
        try:
            return fn()
        finally:
            os.chdir(prev_cwd)

    def test_resolve_guard_spec_tracks_plan_dynamic_subagent_and_default_transitions(self) -> None:
        worker_heading: str = "Persist Fixture Audit First"
        worker_body: str = "Save fixture audit rows to fixture_audit.md before reading more."
        worker_ref: Path = self._write_fixture_reference(
            ".gemini/skills/audit/references/worker-a.md",
            worker_heading,
            worker_body,
        )

        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "default")
        self.assertEqual(
            resolve_guard_spec("", last_user_input="/boundary-plan refactor").mode,
            "boundary-plan",
        )
        self.assertEqual(
            resolve_guard_spec("", last_user_input="<CONTEXT_SUMMARY>boundary-plan</CONTEXT_SUMMARY>").mode,
            "default",
        )

        # Noise in planner/tool/system/checkpoint steps and word-interior matches do not switch phase
        self._append_step({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Run boundary-plan and execute"})
        self._append_step({"type": "TOOL_RESPONSE", "source": "SYSTEM", "content": "boundary-plan execute"})
        self._append_step({"type": "USER_INPUT", "source": "SYSTEM", "content": "boundary-plan"})
        self._append_step({"type": "CHECKPOINT", "source": "SYSTEM", "content": "<CONTEXT_SUMMARY>boundary-plan</CONTEXT_SUMMARY>"})
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "default")

        # Real explicit user prompt with /boundary-plan activates plan phase
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Use /boundary-plan on module X"})
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "boundary-plan")

        # Word-interior 'executed' and planner text mentioning 'execute' keep plan phase active
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Baseline executed fine, continue"})
        self._append_step({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Waiting to execute later"})
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "boundary-plan")

        # Explicit user 'execute' ends plan phase; subsequent SYSTEM_MESSAGE after USER_INPUT cannot switch to subagent spec
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Approved, execute now"})
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "default")
        self._append_step(
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "content": (
                    "<SYSTEM_MESSAGE>\n"
                    "[Message] timestamp=2026-11-17T03:59:15Z sender=sub-1 priority=MESSAGE_PRIORITY_HIGH "
                    f"content=Read and follow {worker_ref}. Execute inspection.\n"
                    "</SYSTEM_MESSAGE>"
                ),
            }
        )
        self.assertEqual(
            self._run_in_temp_cwd(
                lambda: resolve_guard_spec(
                    str(self.transcript_file),
                    last_user_input=f"Read and follow {worker_ref}.",
                )
            ).mode,
            "default",
        )

        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Draft next task via @[boundary-plan]"})
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "boundary-plan")

        # Prefers transcript_full.jsonl over truncated transcript.jsonl when present
        full_file: Path = self.transcript_file.with_name("transcript_full.jsonl")
        full_file.write_text(
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "proceed with /execute"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(resolve_guard_spec(str(self.transcript_file)).mode, "default")

        # Subagent transcript: SYSTEM_SDK hook step followed by opening SYSTEM [Message] loads dynamic reference spec
        subagent_transcript: Path = self.temp_dir / "auditor_conv" / "transcript.jsonl"
        subagent_transcript.parent.mkdir(parents=True, exist_ok=True)
        subagent_directive: str = (
            f"Read and follow {worker_ref}. Execute passive inspection and deliver fixture_audit.md."
        )
        with open(subagent_transcript, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM_SDK",
                        "content": "<SYSTEM_MESSAGE><critical_instructions>hook</critical_instructions></SYSTEM_MESSAGE>",
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                            "<SYSTEM_MESSAGE>\n"
                            "[Message] timestamp=2026-11-17T03:59:15Z sender=parent-1 priority=MESSAGE_PRIORITY_HIGH "
                            f"content={subagent_directive}\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "<CONTEXT_SUMMARY>x</CONTEXT_SUMMARY>"}) + "\n")
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-17T04:05:00Z sender=parent-1 priority=MESSAGE_PRIORITY_HIGH content=Proceed.\n</SYSTEM_MESSAGE>",
                    }
                )
                + "\n"
            )
        # Even if last_user_input echoes the directive containing 'Execute', dynamic subagent spec stays locked
        loaded_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec(str(subagent_transcript), last_user_input=subagent_directive)
        )
        self.assertEqual(loaded_spec.mode, "subagent:worker-a")
        self.assertEqual(loaded_spec.heading, worker_heading)
        self.assertIn(worker_body, loaded_spec.body)

        # Non-checkpoint subagent opening SYSTEM_MESSAGE stays default
        other_subagent_transcript: Path = self.temp_dir / "other_subagent_conv" / "transcript.jsonl"
        other_subagent_transcript.parent.mkdir(parents=True, exist_ok=True)
        other_subagent_transcript.write_text(
            json.dumps(
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-17T03:59:15Z sender=parent-1 priority=MESSAGE_PRIORITY_HIGH content=Research files in src/\n</SYSTEM_MESSAGE>",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(resolve_guard_spec(str(other_subagent_transcript)).mode, "default")

    def test_detect_guard_mode_tracks_internal_plan_remediation_transitions(self) -> None:
        flow_transcript: Path = self.temp_dir / "remediation_flow" / "transcript.jsonl"
        flow_transcript.parent.mkdir(parents=True, exist_ok=True)
        plan_file: Path = self.temp_dir / "brain" / "remediation-flow-implementation-plan.md"
        round_plan: Path = self.temp_dir / "brain" / "remediation-flow-implementation-plan-round-1.md"
        round_plan.parent.mkdir(parents=True, exist_ok=True)
        ledger_file: Path = self.temp_dir / "brain" / "remediation-flow-implementation-ledger.md"
        code_file: Path = self.temp_dir / "src" / "app.py"

        with open(flow_transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/execute"}) + "\n")
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": str(self.temp_dir / "brain" / "remediation-flow-implementation-plan.md")}},
                            {"name": "read_file", "args": {"Path": "/opt/skills/bug-classification/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "default")

        # Reading boundary-plan SKILL.md during execute switches into boundary-plan even without content
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/config/skills/boundary-plan/SKILL.md"}},
                            {"name": "edit_file", "args": {"Path": str(ledger_file), "Target": "a", "Replacement": "b"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "boundary-plan")

        base_draft_text: str = "## Milestone 1\n- [OPEN: inspect base plan]\n\n## Open Investigations\n- base\n"
        plan_file.write_text(base_draft_text, encoding="utf-8")
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "write_file",
                                "args": {
                                    "Path": str(plan_file),
                                    "Content": base_draft_text,
                                    "ArtifactMetadata": {"UserFacing": True, "RequestFeedback": False},
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "boundary-plan")

        # Draft checkpoint with RequestFeedback=False and open markers keeps boundary-plan
        draft_text: str = "## Milestone 1\n- [OPEN: check caller]\n\n## Open Investigations\n- x\n"
        round_plan.write_text(draft_text, encoding="utf-8")
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "write_file",
                                "args": {
                                    "Path": str(round_plan),
                                    "Content": draft_text,
                                    "ArtifactMetadata": {"UserFacing": True, "RequestFeedback": False},
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "boundary-plan")

        # Finalizing remediation-flow-implementation-plan-round-1.md with RequestFeedback=False and zero open markers exits to default
        final_text: str = "## Milestone 1\n- Done\n"
        round_plan.write_text(final_text, encoding="utf-8")
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "edit_file",
                                "args": {
                                    "Path": str(round_plan),
                                    "Target": draft_text,
                                    "Replacement": final_text,
                                    "ArtifactMetadata": {"UserFacing": True, "RequestFeedback": False},
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "default")

        # Entering boundary-plan again then editing a workspace code file returns to default
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "boundary-plan")
        with open(flow_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "edit_file", "args": {"Path": str(code_file), "Target": "x", "Replacement": "y"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(flow_transcript)).mode, "default")

        # Dynamic subagent spec remains sticky across planner tool calls (e.g., reading boundary-plan SKILL.md)
        sticky_ref: Path = self._write_fixture_reference(
            ".gemini/skills/audit/references/sticky-worker.md",
            "Persist Sticky Checkpoint First",
            "Save sticky progress to sticky.md before continuing.",
        )
        sticky_flow: Path = self.temp_dir / "auditor_sticky" / "transcript.jsonl"
        sticky_flow.parent.mkdir(parents=True, exist_ok=True)
        with open(sticky_flow, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-17T03:59:15Z sender=p priority=HIGH "
                            f"content=Read and follow {sticky_ref}.\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/config/skills/boundary-plan/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        sticky_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec(str(sticky_flow))
        )
        self.assertEqual(sticky_spec.mode, "subagent:sticky-worker")

    def test_dynamic_subagent_reference_loader_security_bounds_and_parent_exit(
        self,
    ) -> None:
        parent_flow: Path = self.temp_dir / "self_auditor_exit" / "transcript.jsonl"
        parent_flow.parent.mkdir(parents=True, exist_ok=True)
        auditor_prompt: str = (
            "Read and follow /tmp/skills/boundary-plan/references/boundary-auditor.md "
            "and check /tmp/plan.md."
        )
        with open(parent_flow, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "read_file",
                                "args": {
                                    "Path": "/home/u/.gemini/config/skills/boundary-plan/SKILL.md"
                                },
                            },
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": '"self"',
                                    "Role": '"Helper"',
                                    "Prompt": '"Read /tmp/skills/other/references/helper.md and inspect src/"',
                                },
                            },
                        ],
                    }
                )
                + "\n"
            )
        # Non-auditor self subagent (even with another references/*.md path) keeps parent in boundary-plan mode
        self.assertEqual(resolve_guard_spec(str(parent_flow)).mode, "boundary-plan")

        with open(parent_flow, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": '"self"',
                                    "Role": '"Boundary Auditor"',
                                    "Prompt": json.dumps(auditor_prompt),
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        # Auditor self subagent exits parent boundary-plan back to default
        self.assertEqual(resolve_guard_spec(str(parent_flow)).mode, "default")

        # Multi-reference prompt skips markerless helper reference and loads first reference with marker (including file:// URI)
        helper_ref: Path = self.temp_dir / ".gemini" / "skills" / "triage" / "references" / "standard-only.md"
        helper_ref.parent.mkdir(parents=True, exist_ok=True)
        helper_ref.write_text("# Standard Only\nNo checkpoint directive here.\n", encoding="utf-8")

        target_heading: str = "Persist Multi-Ref Worker First"
        target_body: str = "Save settled rows to multi_worker.md before any read."
        target_ref: Path = self._write_fixture_reference(
            ".gemini/skills/triage/references/worker-b.md",
            target_heading,
            target_body,
        )
        multi_prompt: str = (
            f"Standard: {helper_ref}. Instructions: [worker-b.md](file://{target_ref}). Run triage."
        )
        multi_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec("", last_user_input=multi_prompt)
        )
        self.assertEqual(multi_spec.mode, "subagent:worker-b")
        self.assertEqual(multi_spec.heading, target_heading)
        self.assertIn(target_body, multi_spec.body)

        # Untrusted path outside allowed roots is rejected (fails closed to default)
        evil_ref: Path = self._write_fixture_reference(
            "outside/references/evil.md",
            "Untrusted Heading",
            "Should never be loaded.",
        )
        self.assertEqual(
            self._run_in_temp_cwd(
                lambda: resolve_guard_spec("", last_user_input=f"Read {evil_ref}.")
            ),
            DEFAULT_GUARD_SPEC,
        )

        # Symlink inside .gemini pointing outside allowed roots is rejected via canonical containment
        symlink_ref: Path = self.temp_dir / ".gemini" / "skills" / "triage" / "references" / "escape.md"
        symlink_ref.symlink_to(evil_ref)
        self.assertEqual(
            self._run_in_temp_cwd(
                lambda: resolve_guard_spec("", last_user_input=f"Read {symlink_ref}.")
            ),
            DEFAULT_GUARD_SPEC,
        )

        # Oversized reference file exceeding _MAX_REFERENCE_FILE_BYTES is rejected
        huge_ref: Path = self.temp_dir / ".gemini" / "skills" / "triage" / "references" / "huge.md"
        huge_ref.write_text(
            "- **Pre-Compaction Checkpoint (Huge Heading):** Body\n"
            + ("x" * (_MAX_REFERENCE_FILE_BYTES + 64)),
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_in_temp_cwd(
                lambda: resolve_guard_spec("", last_user_input=f"Read {huge_ref}.")
            ),
            DEFAULT_GUARD_SPEC,
        )

    def test_guard_mode_routes_warning_block_and_premature_summary_branches(self) -> None:
        sub_heading: str = "Persist Custom Subagent Checkpoint First"
        sub_body: str = "Write settled custom items to custom_report.md before reading more."
        sub_ref: Path = self._write_fixture_reference(
            ".gemini/skills/custom/references/custom-worker.md",
            sub_heading,
            sub_body,
        )
        custom_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec("", last_user_input=f"Read and follow {sub_ref}.")
        )
        all_specs: tuple[GuardStep2Spec, ...] = (
            DEFAULT_GUARD_SPEC,
            BOUNDARY_PLAN_GUARD_SPEC,
            custom_spec,
        )
        warnings = {
            spec.mode: build_warning_message(460_000, 480_000, guard_spec=spec)
            for spec in all_specs
        }
        self.assertEqual(len(set(warnings.values())), len(all_specs))
        sub_blocks = {
            spec.mode: build_subsequent_block_message(470_000, 480_000, guard_spec=spec)
            for spec in all_specs
        }
        self.assertEqual(len(set(sub_blocks.values())), len(all_specs))
        premature = {
            spec.mode: build_premature_summary_continue_message(465_000, 480_000, guard_spec=spec)
            for spec in all_specs
        }
        self.assertEqual(len(set(premature.values())), len(all_specs))
        self.assertIn(sub_heading, warnings[custom_spec.mode])
        self.assertIn(sub_body, warnings[custom_spec.mode])
        self.assertIn(sub_heading, sub_blocks[custom_spec.mode])
        self.assertIn(sub_heading, premature[custom_spec.mode])

        # 1. PreInvocation CLI at >=95% with lastUserInput carrying boundary-plan emits plan warning branch
        self._append_planner_step(460_000, 0, output_tokens=200)
        guard_script: Path = (
            Path(__file__).resolve().parent.parent
            / ".gemini"
            / "config"
            / "scripts"
            / "context_budget_guard.py"
        )
        env: dict[str, str] = {
            **os.environ,
            "AGY_COMPACT_STATE_DIR": str(self.state_dir),
            "AGY_THRESHOLDS_FILE": str(self.thresholds_file),
        }
        cli_plan = json.loads(
            subprocess.run(
                ["python3", str(guard_script)],
                input=json.dumps(
                    {
                        "conversationId": "conv-cli-plan",
                        "modelName": "Gemini 4 Argon (High)",
                        "transcriptPath": str(self.transcript_file),
                        "lastUserInput": "/boundary-plan this module",
                    }
                ),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            ).stdout
        )
        plan_msg: str = cli_plan["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertEqual(
            plan_msg,
            build_warning_message(460_200, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )

        # 2. PreToolUse block at >=97.5% (1st and subsequent in same turn) emits plan branches while in plan phase
        transcript_plan: Path = self.temp_dir / "plan_transcript.jsonl"
        with open(transcript_plan, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/boundary-plan"}) + "\n")
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "input_tokens": 466_000, "cache_read_tokens": 0, "output_tokens": 200}) + "\n")

        target_file: Path = self.temp_dir / "big.ts"
        target_file.write_text("\n".join("x" * 54 for _ in range(200)) + "\n", encoding="utf-8")
        read_tokens: int = estimate_read_file_tokens({"Path": str(target_file)})
        tool_display_tokens: int = 466_200 + read_tokens

        deny_first = evaluate_tool_budget_guard(
            conv_id="conv-tool-plan",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(transcript_plan),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(
            deny_first.get("reason"),
            build_warning_message(tool_display_tokens, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )

        deny_second = evaluate_tool_budget_guard(
            conv_id="conv-tool-plan",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(transcript_plan),
            tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(
            deny_second.get("reason"),
            build_subsequent_block_message(tool_display_tokens, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )

        # 3. Premature summary during boundary-plan phase emits plan continue variant
        with open(transcript_plan, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 466_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 300,
                        "content": "<summary>\npartial\n</summary>",
                    }
                )
                + "\n"
            )
        post_plan = evaluate_post_invocation_guard(
            conv_id="conv-tool-plan",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(transcript_plan),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(
            post_plan["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_premature_summary_continue_message(466_300, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )
        stop_plan = evaluate_stop_guard(
            conv_id="conv-tool-plan",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(transcript_plan),
            termination_reason="NO_TOOL_CALL",
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(
            stop_plan.get("reason"),
            build_premature_summary_continue_message(466_300, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )

        # 4. After user sends execute, PreInvocation reverts to default branch
        with open(transcript_plan, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/execute"}) + "\n")
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "input_tokens": 466_000, "cache_read_tokens": 0, "output_tokens": 200}) + "\n")
        res_after_execute = evaluate_budget_guard(
            conv_id="conv-exec-after-plan",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(transcript_plan),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(
            res_after_execute["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_warning_message(466_200, 480_000, guard_spec=DEFAULT_GUARD_SPEC),
        )

        # 5. Subagent opening SYSTEM_MESSAGE routes PreInvocation CLI, PreToolUse (1st & 2nd), PostInvocation, and Stop to dynamic reference spec
        transcript_subagent: Path = self.temp_dir / "custom_subagent_transcript.jsonl"
        subagent_prompt: str = (
            f"Read and follow {sub_ref}. Execute work and deliver custom_report.md."
        )
        with open(transcript_subagent, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM_SDK",
                        "content": "<SYSTEM_MESSAGE>hook</SYSTEM_MESSAGE>",
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "<SYSTEM_MESSAGE>\n"
                            "[Message] timestamp=2026-11-17T03:59:15Z sender=parent-1 priority=MESSAGE_PRIORITY_HIGH "
                            f"content={subagent_prompt}\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "input_tokens": 460_000, "cache_read_tokens": 0, "output_tokens": 200}) + "\n")

        cli_subagent = json.loads(
            subprocess.run(
                ["python3", str(guard_script)],
                input=json.dumps(
                    {
                        "conversationId": "conv-cli-subagent",
                        "modelName": "Gemini 4 Argon (High)",
                        "transcriptPath": str(transcript_subagent),
                        "lastUserInput": subagent_prompt,
                    }
                ),
                text=True,
                capture_output=True,
                env=env,
                cwd=str(self.temp_dir),
                check=True,
            ).stdout
        )
        self.assertEqual(
            cli_subagent["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_warning_message(460_200, 480_000, guard_spec=custom_spec),
        )

        with open(transcript_subagent, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "input_tokens": 466_000, "cache_read_tokens": 0, "output_tokens": 200}) + "\n")

        subagent_deny_first = self._run_in_temp_cwd(
            lambda: evaluate_tool_budget_guard(
                conv_id="conv-tool-subagent",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(transcript_subagent),
                tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        )
        self.assertEqual(
            subagent_deny_first.get("reason"),
            build_warning_message(tool_display_tokens, 480_000, guard_spec=custom_spec),
        )

        subagent_deny_second = self._run_in_temp_cwd(
            lambda: evaluate_tool_budget_guard(
                conv_id="conv-tool-subagent",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(transcript_subagent),
                tool_call={"name": "read_file", "args": {"Path": str(target_file)}},
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        )
        self.assertEqual(
            subagent_deny_second.get("reason"),
            build_subsequent_block_message(tool_display_tokens, 480_000, guard_spec=custom_spec),
        )

        with open(transcript_subagent, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 466_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 300,
                        "content": "<summary>\npartial\n</summary>",
                    }
                )
                + "\n"
            )

        subagent_post = self._run_in_temp_cwd(
            lambda: evaluate_post_invocation_guard(
                conv_id="conv-tool-subagent",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(transcript_subagent),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        )
        self.assertEqual(
            subagent_post["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_premature_summary_continue_message(466_300, 480_000, guard_spec=custom_spec),
        )

        subagent_stop = self._run_in_temp_cwd(
            lambda: evaluate_stop_guard(
                conv_id="conv-tool-subagent",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(transcript_subagent),
                termination_reason="NO_TOOL_CALL",
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        )
        self.assertEqual(
            subagent_stop.get("reason"),
            build_premature_summary_continue_message(466_300, 480_000, guard_spec=custom_spec),
        )

    def test_detect_guard_mode_subagent_preload_quoted_paths_and_stale_inputs(self) -> None:
        # 1. Subagent reading boundary-plan + execute SKILL.md (same batch and next step) keeps boundary-plan until finalized
        subagent_dir: Path = self.temp_dir / "subagent_plan_exec"
        subagent_dir.mkdir(parents=True, exist_ok=True)
        subagent_full: Path = subagent_dir / "transcript_full.jsonl"
        combined_prompt: str = (
            "1. Plan (boundary-plan): Read boundary-plan/SKILL.md.\n"
            "2. Execute (execute): Read execute/SKILL.md and implement."
        )
        plan_file: Path = self.temp_dir / "subagent_brain" / "plan-demo-implementation-plan.md"
        plan_file.parent.mkdir(parents=True, exist_ok=True)

        with open(subagent_full, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "<SYSTEM_MESSAGE>\n"
                            "[Message] timestamp=2026-11-18T07:24:45Z sender=parent-1 priority=HIGH "
                            f"content={combined_prompt}\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 460_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md"}},
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/execute/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )

        self.assertEqual(resolve_guard_spec(str(subagent_full)).mode, "boundary-plan")
        # Echoed subagent opening directive containing 'execute' cannot overwrite planner's boundary-plan state
        self.assertEqual(
            resolve_guard_spec(str(subagent_full), last_user_input=combined_prompt).mode,
            "boundary-plan",
        )
        # Deferred execute SKILL.md read in the next planner step without USER_INPUT still keeps boundary-plan
        with open(subagent_full, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 462_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/execute/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(subagent_full)).mode, "boundary-plan")

        subagent_warn = evaluate_budget_guard(
            conv_id="conv-subagent-preload",
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(subagent_full),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
            last_user_input=combined_prompt,
        )
        self.assertEqual(
            subagent_warn["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_warning_message(462_100, 480_000, guard_spec=BOUNDARY_PLAN_GUARD_SPEC),
        )

        # Finalizing plan-demo-implementation-plan.md resets subagent guard mode back to default
        final_plan: str = "# Plan\n\n## Milestone 1\n- Done\n"
        plan_file.write_text(final_plan, encoding="utf-8")
        with open(subagent_full, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "write_file",
                                "args": {
                                    "Path": str(plan_file),
                                    "Content": final_plan,
                                    "ArtifactMetadata": {"UserFacing": True, "RequestFeedback": False},
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(subagent_full)).mode, "default")

        # 2. Non-planning subagent mentioning boundary-plan stays default even if directive is echoed in last_user_input
        research_transcript: Path = self.temp_dir / "research_subagent" / "transcript.jsonl"
        research_transcript.parent.mkdir(parents=True, exist_ok=True)
        research_prompt: str = (
            "Inspect callers in src/ for the boundary-plan scope. "
            + ("x" * 100)
            + "\n<truncated 50 bytes>\nDeliver findings."
        )
        research_transcript.write_text(
            json.dumps(
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": (
                        "<SYSTEM_MESSAGE>\n"
                        "[Message] timestamp=2026-11-18T07:24:45Z sender=parent-1 priority=HIGH "
                        f"content={research_prompt}\n"
                        "</SYSTEM_MESSAGE>"
                    ),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        full_echoed_research_prompt: str = research_prompt.replace("\n<truncated 50 bytes>\n", "\nfull middle details\n")
        self.assertEqual(
            resolve_guard_spec(str(research_transcript), last_user_input=full_echoed_research_prompt).mode,
            "default",
        )

        # 3. Compact transcript fallback with JSON-quoted args.Path enters boundary-plan and exits on finalized write
        compact_only: Path = self.temp_dir / "compact_only" / "transcript.jsonl"
        compact_only.parent.mkdir(parents=True, exist_ok=True)
        compact_plan: Path = self.temp_dir / "compact_brain" / "compact-plan-implementation-plan.md"
        with open(compact_only, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": json.dumps("/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md")}},
                            {"name": "read_file", "args": {"Path": json.dumps("/home/u/.gemini/antigravity-cli/skills/execute/SKILL.md")}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(compact_only)).mode, "boundary-plan")
        with open(compact_only, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {
                                "name": "write_file",
                                "args": {
                                    "Path": json.dumps(str(compact_plan)),
                                    "Content": json.dumps("# Plan\n- Complete\n"),
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(compact_only)).mode, "default")

        # 4. Stale last_user_input already in transcript does not override remediation boundary-plan; new differing input does
        remediation_transcript: Path = self.temp_dir / "remediation_stale" / "transcript_full.jsonl"
        remediation_transcript.parent.mkdir(parents=True, exist_ok=True)
        with open(remediation_transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/execute"}) + "\n")
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(remediation_transcript), last_user_input="/execute").mode, "boundary-plan")
        self.assertEqual(resolve_guard_spec(str(remediation_transcript), last_user_input="Proceed with /execute now").mode, "default")

        # 5. Intervening neutral USER_INPUT after entering boundary-plan allows subsequent execute SKILL.md read to exit
        neutral_turn_transcript: Path = self.temp_dir / "neutral_turn" / "transcript_full.jsonl"
        neutral_turn_transcript.parent.mkdir(parents=True, exist_ok=True)
        with open(neutral_turn_transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/boundary-plan task"}) + "\n")
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "start coding now"}) + "\n")
        self.assertEqual(resolve_guard_spec(str(neutral_turn_transcript)).mode, "boundary-plan")
        with open(neutral_turn_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/execute/SKILL.md"}},
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(resolve_guard_spec(str(neutral_turn_transcript)).mode, "default")

    def test_multiple_subagent_references_lock_and_route_budget_guards_independently(self) -> None:
        sec_heading: str = "Persist Lens One Checkpoint"
        sec_body: str = "Write lens-1 findings to lens1.md before reading next batch."
        sec_ref: Path = self._write_fixture_reference(
            ".agents/plugins/audit/skills/review/references/lens-one.md",
            sec_heading,
            sec_body,
        )
        arch_heading: str = "Persist Lens Two Checkpoint"
        arch_body: str = "Write lens-2 regime and findings to lens2.md before reading next batch."
        arch_ref: Path = self._write_fixture_reference(
            ".agents/plugins/audit/skills/review/references/lens-two.md",
            arch_heading,
            arch_body,
        )

        sec_directive: str = f"Review lens 1 scope: src/auth/. Instructions: {sec_ref}. Deliver lens1.md."
        arch_directive: str = f"Review lens 2 scope: src/engine/. Instructions: {arch_ref}. Deliver lens2.md."

        # Direct detection from last_user_input before transcript flush works independently for each reference
        sec_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec("", last_user_input=sec_directive)
        )
        arch_spec: GuardStep2Spec = self._run_in_temp_cwd(
            lambda: resolve_guard_spec("", last_user_input=arch_directive)
        )
        self.assertEqual(sec_spec.mode, "subagent:lens-one")
        self.assertEqual(arch_spec.mode, "subagent:lens-two")
        self.assertNotEqual(sec_spec.body, arch_spec.body)

        # Subagent transcript stays locked in its dynamic spec across planner reads/writes and /boundary-plan override
        reviewer_transcript: Path = self.temp_dir / "lens_two_conv" / "transcript.jsonl"
        reviewer_transcript.parent.mkdir(parents=True, exist_ok=True)
        with open(reviewer_transcript, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "<SYSTEM_MESSAGE>\n"
                            "[Message] timestamp=2026-11-25T09:00:00Z sender=parent-1 priority=HIGH "
                            f"content={arch_directive}\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 460_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/home/u/.gemini/antigravity-cli/skills/boundary-plan/SKILL.md"}},
                            {"name": "write_file", "args": {"Path": "/tmp/brain/lens2.md", "Content": "# Draft"}},
                        ],
                    }
                )
                + "\n"
            )

        self.assertEqual(
            self._run_in_temp_cwd(lambda: resolve_guard_spec(str(reviewer_transcript))),
            arch_spec,
        )
        self.assertEqual(
            self._run_in_temp_cwd(
                lambda: resolve_guard_spec(str(reviewer_transcript), last_user_input="/boundary-plan override")
            ),
            arch_spec,
        )

        # PreInvocation guard (>=95%) routes to lens-two warning message
        warn_res = self._run_in_temp_cwd(
            lambda: evaluate_budget_guard(
                conv_id="conv-lens-two-warn",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(reviewer_transcript),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
                last_user_input=arch_directive,
            )
        )
        self.assertEqual(
            warn_res["injectSteps"][0]["systemMessage"]["systemMessage"],
            build_warning_message(460_200, 480_000, guard_spec=arch_spec),
        )

        # PreToolUse guard (>=97.5%) denies first read call with lens-one warning message
        sec_transcript: Path = self.temp_dir / "lens_one_block" / "transcript.jsonl"
        sec_transcript.parent.mkdir(parents=True, exist_ok=True)
        with open(sec_transcript, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "SYSTEM_MESSAGE",
                        "source": "SYSTEM",
                        "content": (
                            "<SYSTEM_MESSAGE>\n"
                            "[Message] timestamp=2026-11-25T09:00:00Z sender=parent-1 priority=HIGH "
                            f"content={sec_directive}\n"
                            "</SYSTEM_MESSAGE>"
                        ),
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 466_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                        "tool_calls": [],
                    }
                )
                + "\n"
            )

        big_file: Path = self.temp_dir / "large_target.py"
        big_file.write_text("\n".join("x" * 54 for _ in range(200)) + "\n", encoding="utf-8")
        tool_call: dict[str, object] = {"name": "read_file", "args": {"Path": str(big_file)}}
        incoming_tokens = estimate_tool_call_tokens(tool_call)
        assert incoming_tokens is not None
        block_res = self._run_in_temp_cwd(
            lambda: evaluate_tool_budget_guard(
                conv_id="conv-lens-one-block",
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(sec_transcript),
                tool_call=tool_call,
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        )
        self.assertEqual(block_res["decision"], "deny")
        self.assertEqual(
            block_res["reason"],
            build_warning_message(
                max(466_100 + incoming_tokens, int(480_000 * 0.975)),
                480_000,
                guard_spec=sec_spec,
            ),
        )

    def test_post_compaction_before_planner_response_does_not_fire_budget_guard_or_corrupt_manual_threshold(
        self,
    ) -> None:
        self._append_planner_step(107_504, 400_000, output_tokens=500)
        initial_warn = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        initial_steps = initial_warn.get("injectSteps")
        assert isinstance(initial_steps, list)
        self.assertEqual(len(initial_steps), 1)

        self._append_step(
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/compact"}
        )
        self._append_step(
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "<CONTEXT_SUMMARY>compacted</CONTEXT_SUMMARY>",
            }
        )
        self._append_step(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "/plan-increment",
            }
        )

        post_compact_pre = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
            last_user_input="/plan-increment",
        )
        self.assertEqual(post_compact_pre, {"injectSteps": []})

        state_mid = load_conversation_state(self.state_dir, self.conv_id)
        self.assertEqual(state_mid.last_tokens, 0)
        self.assertEqual(state_mid.effective_tokens, 0)
        self.assertFalse(state_mid.warned_in_cycle)
        self.assertEqual(state_mid.pre_compaction_tokens, 507_504)
        self.assertTrue(state_mid.pending_manual_compact)
        self.assertEqual(state_mid.compaction_count, 1)

        sample_file: Path = self.temp_dir / "sample.py"
        sample_file.write_text("\n".join("x" * 54 for _ in range(200)) + "\n", encoding="utf-8")
        tool_res = evaluate_tool_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            tool_call={"name": "read_file", "args": {"Path": str(sample_file)}},
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(tool_res, {"decision": "allow"})

        self._append_planner_step(31_300, 0, output_tokens=200)
        state_after, entry_after = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(entry_after.last_auto_compact_tokens, 0)
        self.assertEqual(entry_after.compact_threshold, DEFAULT_COMPACT_THRESHOLD)
        self.assertEqual(state_after.last_tokens, 31_300)
        self.assertEqual(state_after.pre_compaction_tokens, 0)
        self.assertFalse(state_after.pending_manual_compact)
        self.assertEqual(state_after.compaction_count, 1)

    def test_auto_compaction_checkpoint_split_sync_skips_warning_and_still_learns_threshold(
        self,
    ) -> None:
        self._append_planner_step(70_000, 400_000, output_tokens=200)
        warn_res = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        warn_steps = warn_res.get("injectSteps")
        assert isinstance(warn_steps, list)
        self.assertEqual(len(warn_steps), 1)

        self._append_step(
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "<CONTEXT_SUMMARY>auto compacted</CONTEXT_SUMMARY>",
            }
        )
        self.assertEqual(
            evaluate_budget_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"injectSteps": []},
        )
        mid_state = load_conversation_state(self.state_dir, self.conv_id)
        self.assertEqual(mid_state.effective_tokens, 0)
        self.assertEqual(mid_state.pre_compaction_tokens, 470_000)
        self.assertFalse(mid_state.pending_manual_compact)

        self._append_planner_step(31_000, 0, output_tokens=150)
        state_after, entry_after = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(entry_after.last_auto_compact_tokens, 470_000)
        self.assertEqual(entry_after.compact_threshold, 470_000)
        self.assertEqual(state_after.last_tokens, 31_000)
        self.assertEqual(state_after.pre_compaction_tokens, 0)
        self.assertEqual(state_after.compaction_count, 1)

    def test_legacy_post_compaction_state_file_excludes_stale_last_tokens_from_effective_tokens(
        self,
    ) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        legacy_payload: dict[str, object] = {
            "conversation_id": self.conv_id,
            "model_id": "Gemini 4 Argon (High)",
            "last_turn": 10,
            "last_tokens": 507_504,
            "warned_in_cycle": False,
            "warned_at_tokens": 0,
            "blocked_at_planner_turn": 0,
            "pending_turn_tokens": 0,
            "post_resumed_at_planner_turn": 0,
            "stop_resumed_at_planner_turn": 0,
            "post_planner_tokens": 0,
            "effective_tokens": 507_504,
            "has_premature_summary": False,
            "compaction_count": 1,
            "last_compaction_turn": 12,
            "last_scanned_line": 12,
        }
        (self.state_dir / f"{self.conv_id}.json").write_text(
            json.dumps(legacy_payload), encoding="utf-8"
        )
        loaded = load_conversation_state(self.state_dir, self.conv_id)
        self.assertEqual(loaded.effective_tokens, 0)
        self.assertEqual(
            evaluate_budget_guard(
                conv_id=self.conv_id,
                fallback_model_name="Gemini 4 Argon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            ),
            {"injectSteps": []},
        )

    def test_auto_compact_override_formats_percentage_window_and_invalid_fallback(
        self,
    ) -> None:
        self._append_planner_step(50_000, 0, output_tokens=100)
        statusline_dir: Path = self.temp_dir / "statusline"

        cases: list[tuple[str, int]] = [
            ("350000", 350_000),
            ("350K", 350_000),
            ("0.8m", 800_000),
            ("50%", 524_288),
        ]
        for raw_val, expected in cases:
            with mock.patch.dict(
                os.environ,
                {
                    "AGY_CLI_AUTO_COMPACT_OVERRIDE": raw_val,
                    "AGY_STATUSLINE_DIR": str(statusline_dir),
                },
                clear=False,
            ):
                _, entry = sync_conversation_and_thresholds(
                    conv_id=self.conv_id,
                    fallback_model_name="Gemini 4 Neon (High)",
                    transcript_path=str(self.transcript_file),
                    state_dir=self.state_dir,
                    thresholds_file=self.thresholds_file,
                )
                self.assertEqual(entry.compact_threshold, expected, msg=raw_val)

        conv_status_dir: Path = statusline_dir / self.conv_id
        conv_status_dir.mkdir(parents=True, exist_ok=True)
        (conv_status_dir / "latest.json").write_text(
            json.dumps({"context_window": {"context_window_size": 200_000}}),
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ,
            {
                "AGY_CLI_AUTO_COMPACT_OVERRIDE": "50%",
                "AGY_STATUSLINE_DIR": str(statusline_dir),
            },
            clear=False,
        ):
            _, entry_pct = sync_conversation_and_thresholds(
                conv_id=self.conv_id,
                fallback_model_name="Claude Sonnet 4.6",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
            self.assertEqual(entry_pct.compact_threshold, 100_000)

        for invalid_val in ("", "0", "-50K", "101%", "400.5", "garbage"):
            with mock.patch.dict(
                os.environ,
                {
                    "AGY_CLI_AUTO_COMPACT_OVERRIDE": invalid_val,
                    "AGY_STATUSLINE_DIR": str(statusline_dir),
                },
                clear=False,
            ):
                _, entry_fb = sync_conversation_and_thresholds(
                    conv_id=self.conv_id,
                    fallback_model_name="Gemini 4 Neon (High)",
                    transcript_path=str(self.transcript_file),
                    state_dir=self.state_dir,
                    thresholds_file=self.thresholds_file,
                )
                self.assertEqual(
                    entry_fb.compact_threshold,
                    DEFAULT_COMPACT_THRESHOLD,
                    msg=invalid_val,
                )

    def test_auto_compact_override_drives_budget_guards_without_polluting_thresholds_db(
        self,
    ) -> None:
        # 1. Lower override (350K): 95% = 332,500 -> warns at 335,200; 97.5% = 341,250 -> denies read_file
        self._append_planner_step(335_000, 0, output_tokens=200)
        with mock.patch.dict(
            os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "350K"}, clear=False
        ):
            warn_res = evaluate_budget_guard(
                conv_id="conv-override-350k-warn",
                fallback_model_name="Gemini 4 Neon (High)",
                transcript_path=str(self.transcript_file),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        warn_steps = warn_res.get("injectSteps")
        assert isinstance(warn_steps, list)
        self.assertEqual(len(warn_steps), 1)
        self.assertEqual(
            warn_steps[0]["systemMessage"]["systemMessage"],
            build_warning_message(335_200, 350_000, guard_spec=DEFAULT_GUARD_SPEC),
        )

        block_transcript: Path = self.temp_dir / "override_block.jsonl"
        block_transcript.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "input_tokens": 340_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        big_file: Path = self.temp_dir / "override_chunk.py"
        big_file.write_text(
            "\n".join("x" * 54 for _ in range(200)) + "\n", encoding="utf-8"
        )
        with mock.patch.dict(
            os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "350K"}, clear=False
        ):
            deny_res = evaluate_tool_budget_guard(
                conv_id="conv-override-350k-block",
                fallback_model_name="Gemini 4 Neon (High)",
                transcript_path=str(block_transcript),
                tool_call={"name": "read_file", "args": {"Path": str(big_file)}},
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        self.assertEqual(deny_res.get("decision"), "deny")

        # 2. Higher override (800K): 500k does not warn, and auto-compact drop does not pollute thresholds DB
        high_transcript: Path = self.temp_dir / "override_high.jsonl"
        with open(high_transcript, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "input_tokens": 500_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                    }
                )
                + "\n"
            )
        with mock.patch.dict(
            os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "800K"}, clear=False
        ):
            self.assertEqual(
                evaluate_budget_guard(
                    conv_id="conv-override-800k",
                    fallback_model_name="Gemini 4 Neon (High)",
                    transcript_path=str(high_transcript),
                    state_dir=self.state_dir,
                    thresholds_file=self.thresholds_file,
                ),
                {"injectSteps": []},
            )
            with open(high_transcript, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "source": "MODEL",
                            "input_tokens": 600_000,
                            "cache_read_tokens": 0,
                            "output_tokens": 200,
                        }
                    )
                    + "\n"
                )
                f.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "source": "MODEL",
                            "input_tokens": 35_000,
                            "cache_read_tokens": 0,
                            "output_tokens": 200,
                        }
                    )
                    + "\n"
                )
            state_after, entry_after = sync_conversation_and_thresholds(
                conv_id="conv-override-800k",
                fallback_model_name="Gemini 4 Neon (High)",
                transcript_path=str(high_transcript),
                state_dir=self.state_dir,
                thresholds_file=self.thresholds_file,
            )
        self.assertEqual(entry_after.compact_threshold, 800_000)
        self.assertEqual(state_after.compaction_count, 1)
        self.assertEqual(load_thresholds_db(self.thresholds_file), {})

    def test_rewind_folds_abandoned_branch_without_false_auto_compact_or_stale_tokens(
        self,
    ) -> None:
        self._append_step(
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 70_000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
            }
        )
        self._append_step(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "go deep",
            }
        )
        self._append_step(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 70_000,
                "cache_read_tokens": 400_000,
                "output_tokens": 200,
            }
        )
        warn_res = evaluate_budget_guard(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertTrue(bool(warn_res.get("injectSteps")))
        pre_rewind_state = load_conversation_state(self.state_dir, self.conv_id)
        self.assertEqual(pre_rewind_state.last_tokens, 470_000)
        self.assertTrue(pre_rewind_state.warned_in_cycle)

        # Rewind back to step_index=1 before a new planner response arrives.
        self._append_step(
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "different branch",
            }
        )
        state_rewound, entry_rewound = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_rewound.last_tokens, 70_000)
        self.assertEqual(state_rewound.compaction_count, 0)
        self.assertFalse(state_rewound.warned_in_cycle)
        self.assertEqual(entry_rewound.last_auto_compact_tokens, 0)

        # New branch planner response at 80k must NOT be misclassified as an auto-compact drop from 470k.
        self._append_step(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 80_000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
            }
        )
        state_branch, entry_branch = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_branch.last_tokens, 80_000)
        self.assertEqual(state_branch.compaction_count, 0)
        self.assertEqual(entry_branch.last_auto_compact_tokens, 0)
        self.assertEqual(entry_branch.compact_threshold, DEFAULT_COMPACT_THRESHOLD)

        # Rewinding past a CHECKPOINT on an abandoned branch restores compaction_count.
        self._append_step(
            {
                "step_index": 3,
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "<CONTEXT_SUMMARY>",
            }
        )
        state_comp, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_comp.compaction_count, 1)

        self._append_step(
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "rewind before checkpoint",
            }
        )
        state_uncomp, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_uncomp.compaction_count, 0)
        self.assertEqual(state_uncomp.last_tokens, 70_000)

        # Truncating the transcript on disk shrinks last_scanned_line so newly appended lines are processed.
        self.transcript_file.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "input_tokens": 70_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        state_trunc, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_trunc.last_tokens, 70_000)
        self.assertEqual(state_trunc.last_scanned_line, 1)

        self._append_step(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": 95_000,
                "cache_read_tokens": 0,
                "output_tokens": 200,
            }
        )
        state_post_trunc, _ = sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir,
            thresholds_file=self.thresholds_file,
        )
        self.assertEqual(state_post_trunc.last_tokens, 95_000)

    def test_load_active_transcript_view_handles_malformed_lines_bool_step_index_and_since_line(
        self,
    ) -> None:
        raw_lines: list[str] = [
            json.dumps({"type": "SYSTEM_MESSAGE", "content": "leading-no-index"}),
            "{malformed-json",
            "[1, 2, 3]",
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "u0"}),
            json.dumps({"step_index": True, "type": "GENERIC", "content": "bool-si"}),
            json.dumps({"step_index": -3, "type": "GENERIC", "content": "neg-si"}),
            json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "p1"}),
            json.dumps({"type": "GENERIC", "content": "interleaved-none"}),
            json.dumps({"step_index": 2, "type": "GENERIC", "content": "g2"}),
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "rewind-to-1"}),
            json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "p2"}),
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "rewind-to-0"}),
        ]
        self.transcript_file.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

        view_all = load_active_transcript_view(self.transcript_file, since_line=0)
        self.assertEqual(view_all.total_lines, len(raw_lines))
        self.assertEqual(view_all.min_rewind_target, 0)
        self.assertEqual(view_all.last_active_step_index, 0)
        self.assertEqual(
            [(s.step_index, s.step.get("content")) for s in view_all.steps],
            [(None, "leading-no-index"), (0, "rewind-to-0")],
        )

        view_after_first = load_active_transcript_view(
            self.transcript_file, since_line=10
        )
        self.assertEqual(view_after_first.min_rewind_target, 0)

        view_caught_up = load_active_transcript_view(
            self.transcript_file, since_line=view_all.total_lines
        )
        self.assertIsNone(view_caught_up.min_rewind_target)

        view_missing = load_active_transcript_view(self.temp_dir / "missing.jsonl")
        self.assertEqual(view_missing.steps, ())
        self.assertEqual(view_missing.total_lines, 0)
        self.assertIsNone(view_missing.min_rewind_target)
        self.assertIsNone(view_missing.last_active_step_index)

    def test_resolve_guard_spec_ignores_mode_transitions_on_rewound_branches(
        self,
    ) -> None:
        # Case A: Rewinding past an abandoned execute branch keeps boundary-plan mode active.
        plan_transcript: Path = self.temp_dir / "rewind_plan_transcript.jsonl"
        plan_steps: list[dict[str, object]] = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "/plan design auth flow",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": '"/home/user/.agents/skills/boundary-plan/SKILL.md"'},
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "execute",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": '"/home/user/.agents/skills/execute/SKILL.md"'},
                    }
                ],
            },
        ]
        plan_transcript.write_text(
            "\n".join(json.dumps(s) for s in plan_steps) + "\n", encoding="utf-8"
        )
        self.assertEqual(resolve_guard_spec(str(plan_transcript)), DEFAULT_GUARD_SPEC)

        with open(plan_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "content": "refine milestone 1 details",
                    }
                )
                + "\n"
            )
        self.assertEqual(
            resolve_guard_spec(
                str(plan_transcript), last_user_input="refine milestone 1 details"
            ),
            BOUNDARY_PLAN_GUARD_SPEC,
        )

        # Case B: Rewinding past an abandoned /plan branch returns to default mode.
        default_transcript: Path = self.temp_dir / "rewind_default_transcript.jsonl"
        default_steps: list[dict[str, object]] = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "fix typo in readme",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [],
            },
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "/plan refactor api",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": '"/home/user/.agents/skills/boundary-plan/SKILL.md"'},
                    }
                ],
            },
        ]
        default_transcript.write_text(
            "\n".join(json.dumps(s) for s in default_steps) + "\n", encoding="utf-8"
        )
        self.assertEqual(
            resolve_guard_spec(str(default_transcript)), BOUNDARY_PLAN_GUARD_SPEC
        )

        with open(default_transcript, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "content": "just run the test suite",
                    }
                )
                + "\n"
            )
        self.assertEqual(
            resolve_guard_spec(
                str(default_transcript), last_user_input="just run the test suite"
            ),
            DEFAULT_GUARD_SPEC,
        )


if __name__ == "__main__":
    unittest.main()

