import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR: Path = (
    Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
)
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from compact_threshold_tracker import sync_conversation_and_thresholds
from decision_harvester_hook import (
    MANAGED_BLOCK_END,
    MANAGED_BLOCK_START,
    build_full_prompt,
    build_reminder_prompt,
    collect_decision_entries,
    evaluate_post_tool_use,
    evaluate_pre_invocation,
    load_harvester_config,
    load_harvester_state,
    render_existing_decisions_summary,
    render_managed_decisions_block,
    resolve_workspace_root,
    sync_decisions_index,
)


class TestDecisionHarvesterHook(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir: Path = Path(tempfile.mkdtemp())
        self.workspace: Path = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.state_dir: Path = self.temp_dir / "state"
        self.transcript_file: Path = self.temp_dir / "transcript.jsonl"
        self.conv_id: str = "conv-harvester-test"

    def tearDown(self) -> None:
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_config(self, content: str) -> Path:
        cfg_file: Path = self.workspace / ".gtd" / "config.yml"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(content, encoding="utf-8")
        return cfg_file

    def _append_step(self, step: dict[str, object]) -> None:
        with open(self.transcript_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(step) + "\n")

    def _append_planner_step(
        self, input_tokens: int, cache_read_tokens: int = 0
    ) -> None:
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "input_tokens": input_tokens,
                "cache_read_tokens": cache_read_tokens,
                "output_tokens": 150,
            }
        )

    def _append_user_step(
        self, content: str = "user decision message", source: str = "USER_EXPLICIT"
    ) -> None:
        self._append_step(
            {
                "type": "USER_INPUT",
                "source": source,
                "content": content,
            }
        )

    def _extract_injected_msg(self, res: dict[str, object]) -> str:
        steps: object = res.get("injectSteps")
        self.assertIsInstance(steps, list)
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 1)
        first: object = steps[0]
        assert isinstance(first, dict)
        sys_msg: object = first.get("systemMessage")
        assert isinstance(sys_msg, dict)
        msg: object = sys_msg.get("systemMessage")
        assert isinstance(msg, str)
        return msg

    def test_disabled_when_no_config_or_enabled_false(self) -> None:
        res_no_cfg = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_no_cfg, {"injectSteps": []})

        self._write_config("enabled: false\nevery_n_messages: 1\n")
        res_disabled = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_disabled, {"injectSteps": []})

    def test_full_prompt_at_first_n_then_reminder_then_resets_after_compact(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 3\n")

        # Messages 1 and 2: no injection
        for idx in range(2):
            self._append_user_step(f"user message {idx + 1}")
            self._append_planner_step(50_000)
            res = evaluate_pre_invocation(
                conv_id=self.conv_id,
                transcript_path=str(self.transcript_file),
                workspace_root=self.workspace,
                state_dir=self.state_dir,
            )
            self.assertEqual(res, {"injectSteps": []})

        # Reactive wakeup from background task / subagent (source == SYSTEM) before message 3:
        # Must NOT count as message 3 and must NOT trigger injection!
        self._append_user_step(
            "[Message] Subagent completed background work", source="SYSTEM"
        )
        self._append_planner_step(65_000)
        res_sys_wakeup = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_sys_wakeup, {"injectSteps": []})

        cfg = load_harvester_config(self.workspace)
        expected_full: str = build_full_prompt(cfg)
        expected_reminder: str = build_reminder_prompt(cfg)
        self.assertNotEqual(expected_full, expected_reminder)

        # Message 3 (first N explicit user message): injects FULL prompt
        self._append_user_step("user message 3")
        self._append_planner_step(80_000)
        res_3 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(
            res_3,
            {"injectSteps": [{"systemMessage": {"systemMessage": expected_full}}]},
        )

        # Reactive wakeup right after message 3 (when counter is still 3):
        # Must NOT re-inject on system wakeup!
        self._append_user_step(
            "[Message] Background task finished", source="SYSTEM"
        )
        self._append_planner_step(95_000)
        res_sys_after_3 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_sys_after_3, {"injectSteps": []})

        # Messages 4 and 5: no injection
        for idx in range(2):
            self._append_user_step(f"user message {idx + 4}")
            self._append_planner_step(110_000)
            res = evaluate_pre_invocation(
                conv_id=self.conv_id,
                transcript_path=str(self.transcript_file),
                workspace_root=self.workspace,
                state_dir=self.state_dir,
            )
            self.assertEqual(res, {"injectSteps": []})

        # Message 6 (2N in same cycle): injects SHORT REMINDER prompt
        self._append_user_step("user message 6")
        self._append_planner_step(140_000)
        res_6 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(
            res_6,
            {"injectSteps": [{"systemMessage": {"systemMessage": expected_reminder}}]},
        )

        # Adding a new decision file resets the N-message counter while keeping injected_in_cycle=True,
        # so the next N (message 9) injects REMINDER prompt carrying the updated decision file list.
        decisions_dir: Path = self.workspace / ".gtd" / "decisions"
        decisions_dir.mkdir(parents=True, exist_ok=True)
        arch_file: Path = decisions_dir / "architecture.md"
        arch_when: str = "changing hook architecture"
        arch_file.write_text(
            f'---\nwhen: "{arch_when}"\n---\n\n## Confirmed\n- Single tracker.\n',
            encoding="utf-8",
        )
        evaluate_post_tool_use(
            payload={
                "conversationId": self.conv_id,
                "toolCall": {"name": "write_file", "args": {"Path": str(arch_file)}},
            },
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )

        for idx in range(2):
            self._append_user_step(f"user message {idx + 7}")
            self._append_planner_step(145_000)
            self.assertEqual(
                evaluate_pre_invocation(
                    conv_id=self.conv_id,
                    transcript_path=str(self.transcript_file),
                    workspace_root=self.workspace,
                    state_dir=self.state_dir,
                ),
                {"injectSteps": []},
            )

        self._append_user_step("user message 9")
        self._append_planner_step(150_000)
        res_9 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        entries = collect_decision_entries(self.workspace)
        injected_9: str = self._extract_injected_msg(res_9)
        self.assertEqual(injected_9, build_reminder_prompt(cfg, entries))
        self.assertIn(".gtd/decisions/architecture.md", injected_9)
        self.assertIn(arch_when, injected_9)

        # Next milestone (message 12) with NO new file added -> continues with REMINDER prompt
        for idx in range(2):
            self._append_user_step(f"user message {idx + 10}")
            self._append_planner_step(155_000)
            evaluate_pre_invocation(
                conv_id=self.conv_id,
                transcript_path=str(self.transcript_file),
                workspace_root=self.workspace,
                state_dir=self.state_dir,
            )
        self._append_user_step("user message 12")
        self._append_planner_step(160_000)
        res_12 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        injected_12: str = self._extract_injected_msg(res_12)
        self.assertEqual(injected_12, build_reminder_prompt(cfg, entries))
        self.assertIn(".gtd/decisions/architecture.md", injected_12)
        self.assertIn(arch_when, injected_12)

        # Mid-cycle edit of an existing decision file (after 2 messages: 13 and 14)
        # must reset the N-message counter so message 15 does NOT inject, and
        # injection happens 3 messages after the edit (at message 17).
        for idx in range(2):
            self._append_user_step(f"user message {idx + 13}")
            self._append_planner_step(162_000)
            self.assertEqual(
                evaluate_pre_invocation(
                    conv_id=self.conv_id,
                    transcript_path=str(self.transcript_file),
                    workspace_root=self.workspace,
                    state_dir=self.state_dir,
                ),
                {"injectSteps": []},
            )

        # Agent edits existing decision file when user confirms a decision mid-cycle -> resets counter
        arch_file.write_text(
            f'---\nwhen: "{arch_when}"\n---\n\n## Confirmed\n- Single tracker.\n- Reset counter on decision edit.\n',
            encoding="utf-8",
        )
        evaluate_post_tool_use(
            payload={
                "conversationId": self.conv_id,
                "toolCall": {"name": "edit_file", "args": {"Path": str(arch_file)}},
            },
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )

        # Next 2 messages (15 and 16) do not trigger injection because counter was reset on edit
        for idx in range(2):
            self._append_user_step(f"user message {idx + 15}")
            self._append_planner_step(164_000)
            self.assertEqual(
                evaluate_pre_invocation(
                    conv_id=self.conv_id,
                    transcript_path=str(self.transcript_file),
                    workspace_root=self.workspace,
                    state_dir=self.state_dir,
                ),
                {"injectSteps": []},
            )

        # Read-only tool call on decision file after 2 messages must NOT reset the counter,
        # so the 3rd message after the edit (message 17) still triggers reminder injection on schedule
        evaluate_post_tool_use(
            payload={
                "conversationId": self.conv_id,
                "toolCall": {"name": "read_file", "args": {"Path": str(arch_file)}},
            },
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )

        self._append_user_step("user message 17")
        self._append_planner_step(166_000)
        res_17 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(self._extract_injected_msg(res_17), injected_12)

        # Compaction occurs (tokens drop from 160,000 -> 25,000): cycle resets!
        # Simulate compact-threshold-tracker running FIRST in PostInvocation / PreInvocation
        # before decision-harvester runs:
        self._append_planner_step(25_000)
        self._append_user_step("post-compact user message 1")
        sync_conversation_and_thresholds(
            conv_id=self.conv_id,
            fallback_model_name="Gemini 4 Argon (High)",
            transcript_path=str(self.transcript_file),
            state_dir=self.state_dir / "compact_state",
            thresholds_file=self.state_dir / "compact_thresholds.json",
        )
        res_post_1 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_post_1, {"injectSteps": []})

        # Message 2 after compact:
        self._append_user_step("post-compact user message 2")
        self._append_planner_step(35_000)
        res_post_2 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_post_2, {"injectSteps": []})

        # Message 3 after compact (first N in new cycle): injects FULL prompt again!
        self._append_user_step("post-compact user message 3")
        self._append_planner_step(45_000)
        res_post_3 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(
            self._extract_injected_msg(res_post_3),
            build_full_prompt(cfg, entries),
        )

    def test_prompt_section_replace_and_slot_inject(self) -> None:
        self._write_config(
            """enabled: true
every_n_messages: 1
prompt:
  replace:
    full:
      header: "CUSTOM HEADER: {{project_name}}"
      what_to_capture: "CAPTURE: {{extra_capture_rules}}"
      partitioning: ""
      file_contract: "CUSTOM CONTRACT"
  inject:
    project_name: "OrderEngine"
    extra_capture_rules: "Always record rounding invariants."
"""
        )

        self._append_user_step("trigger custom prompt")
        res = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(
            res,
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": (
                                "<critical_instructions>\n"
                                "CUSTOM HEADER: OrderEngine\n\n"
                                "CAPTURE: Always record rounding invariants.\n\n"
                                "CUSTOM CONTRACT\n"
                                "</critical_instructions>"
                            )
                        }
                    }
                ]
            },
        )

    def test_sync_decisions_index_target_priority_and_cold_prefix_only_updates(self) -> None:
        from decision_harvester_hook import (
            evaluate_session_start,
            render_existing_decisions_summary,
        )

        self._write_config("enabled: true\nevery_n_messages: 5\n")
        decisions_dir: Path = self.workspace / ".gtd" / "decisions"
        decisions_dir.mkdir(parents=True, exist_ok=True)

        auth_file: Path = decisions_dir / "auth-session.md"
        auth_when: str = "modifying authentication or session tokens"
        auth_file.write_text(
            f'---\nwhen: "{auth_when}"\n---\n\n## Confirmed\n- Use HttpOnly cookies.\n\n## Unconfirmed\n',
            encoding="utf-8",
        )

        # Case 1: PostToolUse mid-session does NOT create or mutate GEMINI.md
        payload: dict[str, object] = {
            "conversationId": self.conv_id,
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(auth_file)},
            },
        }
        evaluate_post_tool_use(
            payload=payload,
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        gemini_md: Path = self.workspace / "GEMINI.md"
        self.assertFalse(gemini_md.is_file())

        # Case 2: SessionStart syncs GEMINI.md on cold new-session prefix
        evaluate_session_start(
            conv_id="conv-fresh-session",
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertTrue(gemini_md.is_file())
        content_1: str = gemini_md.read_text(encoding="utf-8")
        entries_1 = collect_decision_entries(self.workspace)
        self.assertIn(MANAGED_BLOCK_START, content_1)
        self.assertIn(render_managed_decisions_block(entries_1), content_1)
        auth_link: str = "[`.gtd/decisions/auth-session.md`](.gtd/decisions/auth-session.md)"
        auth_line: str = next(line for line in content_1.splitlines() if auth_link in line)
        self.assertIn(auth_when, auth_line)
        self.assertLess(auth_line.index(auth_when), auth_line.index(auth_link))
        self.assertIn(MANAGED_BLOCK_END, content_1)

        # Case 3: If GEMINI.md does not exist but AGENTS.md exists -> updates AGENTS.md
        gemini_md.unlink()
        agents_md: Path = self.workspace / "AGENTS.md"
        agents_md.write_text("# Existing Agents Rules\n", encoding="utf-8")

        billing_file: Path = decisions_dir / "billing.md"
        billing_when: str = "touching invoice calculation"
        billing_file.write_text(
            f'---\nwhen: "{billing_when}"\n---\n\n## Confirmed\n- Store amounts in integer cents.\n',
            encoding="utf-8",
        )
        sync_decisions_index(self.workspace)
        self.assertFalse(gemini_md.is_file())
        agents_content: str = agents_md.read_text(encoding="utf-8")
        self.assertIn("# Existing Agents Rules", agents_content)
        self.assertIn(
            render_managed_decisions_block(collect_decision_entries(self.workspace)),
            agents_content,
        )

        # Case 4: Mid-session PreInvocation does NOT mutate AGENTS.md (preserves prompt cache);
        # post-compaction PreInvocation DOES sync the updated `when`
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "msg 1"})
        evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        billing_when_updated: str = "touching invoice or tax calculation"
        billing_file.write_text(
            f'---\nwhen: "{billing_when_updated}"\n---\n\n## Confirmed\n- Store amounts in integer cents.\n',
            encoding="utf-8",
        )
        self._append_step({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "msg 2"})
        evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        mid_session_agents: str = agents_md.read_text(encoding="utf-8")
        self.assertIn(billing_when, mid_session_agents)
        self.assertNotIn(billing_when_updated, mid_session_agents)

        # Compaction occurs -> next PreInvocation is cold prefix -> syncs AGENTS.md
        self._append_step({"type": "CHECKPOINT", "content": "compacted"})
        evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        updated_agents_content: str = agents_md.read_text(encoding="utf-8")
        self.assertIn(billing_when_updated, updated_agents_content)
        self.assertNotIn(f"{billing_when},", updated_agents_content)

        # Case 5: Relative age appears in prompt summary for files >= 1d old, never in managed block
        stale_now: float = billing_file.stat().st_mtime + (34 * 86400 + 3600)
        aged_entries = collect_decision_entries(self.workspace, now_ts=stale_now)
        summary_text: str = render_existing_decisions_summary(aged_entries)
        managed_text: str = render_managed_decisions_block(aged_entries)
        self.assertIn("(updated 34d ago)", summary_text)
        self.assertNotIn("34d ago", managed_text)

        fresh_now: float = billing_file.stat().st_mtime + 3600
        fresh_entries = collect_decision_entries(self.workspace, now_ts=fresh_now)
        self.assertNotIn("updated", render_existing_decisions_summary(fresh_entries))

        # Case 6: Removing all valid decision files removes the managed block cleanly
        auth_file.unlink()
        billing_file.unlink()
        sync_decisions_index(self.workspace)
        final_agents_content: str = agents_md.read_text(encoding="utf-8")
        self.assertEqual(final_agents_content, "# Existing Agents Rules\n")
        self.assertNotIn(MANAGED_BLOCK_START, final_agents_content)

    def test_pre_invocation_resolves_workspace_when_spawned_outside_project(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 2\n")
        unrelated_cwd: Path = self.temp_dir / "outside_cwd"
        unrelated_cwd.mkdir(parents=True, exist_ok=True)
        statusline_dir: Path = self.temp_dir / "statusline"

        # Case 1: Statusline turn directory provides workspace for PreInvocation payload
        turn_dir: Path = statusline_dir / self.conv_id / "turn-1"
        turn_dir.mkdir(parents=True, exist_ok=True)
        (turn_dir / "statusline_input.json").write_text(
            json.dumps(
                {
                    "conversation_id": self.conv_id,
                    "workspace": {
                        "project_dir": str(self.workspace),
                        "current_dir": str(self.workspace),
                    },
                }
            ),
            encoding="utf-8",
        )

        self._append_user_step("first message")
        self._append_planner_step(20_000)
        pre_payload: dict[str, object] = {
            "conversationId": self.conv_id,
            "transcriptPath": str(self.transcript_file),
        }
        resolved_1: Path = resolve_workspace_root(
            payload=pre_payload,
            fallback_root=unrelated_cwd,
            state_dir=self.state_dir,
            statusline_dir=statusline_dir,
        )
        self.assertEqual(resolved_1, self.workspace.resolve())

        res_1 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=resolved_1,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_1, {"injectSteps": []})
        saved_state = load_harvester_state(self.state_dir, self.conv_id)
        self.assertEqual(saved_state.messages_since_cycle_start, 1)
        self.assertEqual(saved_state.workspace_root, str(self.workspace.resolve()))

        # Case 2: Even if statusline directory is removed, persisted state resolves workspace
        shutil.rmtree(statusline_dir)
        self._append_user_step("second message")
        self._append_planner_step(30_000)
        resolved_2: Path = resolve_workspace_root(
            payload=pre_payload,
            fallback_root=unrelated_cwd,
            state_dir=self.state_dir,
            statusline_dir=statusline_dir,
        )
        self.assertEqual(resolved_2, self.workspace.resolve())

        res_2 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=resolved_2,
            state_dir=self.state_dir,
        )
        expected_full: str = build_full_prompt(load_harvester_config(self.workspace))
        self.assertEqual(
            res_2,
            {"injectSteps": [{"systemMessage": {"systemMessage": expected_full}}]},
        )

        # Case 3: Brand-new conversation without statusline or state resolves from transcript tool_calls
        conv_from_transcript: str = "conv-transcript-only"
        nested_file: Path = self.workspace / "src" / "app.py"
        nested_file.parent.mkdir(parents=True, exist_ok=True)
        self._append_step(
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "tool_calls": [
                    {
                        "name": "read_file",
                        "args": {"Path": str(nested_file)},
                    }
                ],
            }
        )
        resolved_3: Path = resolve_workspace_root(
            payload={
                "conversationId": conv_from_transcript,
                "transcriptPath": str(self.transcript_file),
            },
            fallback_root=unrelated_cwd,
            state_dir=self.state_dir,
            statusline_dir=statusline_dir,
        )
        self.assertEqual(resolved_3, self.workspace.resolve())

    def test_no_user_input_or_missing_transcript_never_increments_or_injects(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 2\n")

        # Even if transcript does not exist yet, repeated PreInvocation must not fabricate +1
        for _ in range(3):
            res_missing = evaluate_pre_invocation(
                conv_id=self.conv_id,
                transcript_path=str(self.transcript_file),
                workspace_root=self.workspace,
                state_dir=self.state_dir,
            )
            self.assertEqual(res_missing, {"injectSteps": []})
            self.assertEqual(
                load_harvester_state(self.state_dir, self.conv_id).messages_since_cycle_start,
                0,
            )

        # Subagent transcript with SYSTEM_MESSAGE / PLANNER_RESPONSE / CHECKPOINT and zero USER_INPUT
        self._append_step(
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM_SDK",
                "content": "subagent startup prompt",
            }
        )
        for idx in range(4):
            self._append_planner_step(20_000 + idx * 5_000)
            res_sub = evaluate_pre_invocation(
                conv_id=self.conv_id,
                transcript_path=str(self.transcript_file),
                workspace_root=self.workspace,
                state_dir=self.state_dir,
            )
            self.assertEqual(res_sub, {"injectSteps": []})
            self.assertEqual(
                load_harvester_state(self.state_dir, self.conv_id).messages_since_cycle_start,
                0,
            )

        self._append_step(
            {"type": "CHECKPOINT", "source": "SYSTEM", "content": "checkpoint step"}
        )
        self._append_planner_step(5_000)
        res_post_ckpt = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_post_ckpt, {"injectSteps": []})
        self.assertEqual(
            load_harvester_state(self.state_dir, self.conv_id).messages_since_cycle_start,
            0,
        )

    def test_ignores_non_explicit_and_prefixed_system_message_user_inputs(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 2\n")
        cfg = load_harvester_config(self.workspace)

        # 1st genuine user message -> count = 1, no injection yet
        self._append_user_step("first explicit message")
        self._append_planner_step(20_000)
        res_1 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_1, {"injectSteps": []})
        self.assertEqual(
            load_harvester_state(self.state_dir, self.conv_id).messages_since_cycle_start,
            1,
        )

        # Non-explicit USER_INPUTs (SYSTEM_SDK hook/wakeup, missing source, prefixed <SYSTEM_MESSAGE>)
        # must all be ignored and never push count from 1 -> 2
        self._append_user_step("hook continuation message", source="SYSTEM_SDK")
        self._append_step({"type": "USER_INPUT", "content": "untagged user input"})
        self._append_user_step(
            "prefixed wrapper: <SYSTEM_MESSAGE> internal body",
            source="USER_EXPLICIT",
        )
        self._append_planner_step(35_000)
        res_ignored = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_ignored, {"injectSteps": []})
        self.assertEqual(
            load_harvester_state(self.state_dir, self.conv_id).messages_since_cycle_start,
            1,
        )

        # 2nd genuine explicit user message -> count reaches 2 -> injects full prompt
        self._append_user_step("second explicit message")
        self._append_planner_step(45_000)
        res_2 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(self._extract_injected_msg(res_2), build_full_prompt(cfg))

    def test_last_planner_turn_does_not_skip_unflushed_transcript_lines(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 2\n")
        cfg = load_harvester_config(self.workspace)
        full_file: Path = self.temp_dir / "transcript_full.jsonl"

        user_1 = {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": "first message",
        }
        planner_1 = {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "input_tokens": 25_000,
            "cache_read_tokens": 0,
            "output_tokens": 100,
        }
        # transcript.jsonl only has line 1 while transcript_full.jsonl already has 2 lines
        self.transcript_file.write_text(json.dumps(user_1) + "\n", encoding="utf-8")
        full_file.write_text(
            json.dumps(user_1) + "\n" + json.dumps(planner_1) + "\n",
            encoding="utf-8",
        )

        res_1 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(res_1, {"injectSteps": []})
        state_1 = load_harvester_state(self.state_dir, self.conv_id)
        self.assertEqual(state_1.messages_since_cycle_start, 1)
        self.assertEqual(state_1.last_planner_turn, 1)

        # Now line 2 (2nd user message) flushes to transcript.jsonl -> must NOT be skipped
        self._append_user_step("second message")
        res_2 = evaluate_pre_invocation(
            conv_id=self.conv_id,
            transcript_path=str(self.transcript_file),
            workspace_root=self.workspace,
            state_dir=self.state_dir,
        )
        self.assertEqual(self._extract_injected_msg(res_2), build_full_prompt(cfg))

    def test_collect_decision_entries_extracts_when_and_surfaces_invalid_files_in_prompts_only(
        self,
    ) -> None:
        self._write_config("enabled: true\nevery_n_messages: 1\n")
        cfg = load_harvester_config(self.workspace)
        decisions_dir: Path = self.workspace / ".gtd" / "decisions"
        decisions_dir.mkdir(parents=True, exist_ok=True)

        (decisions_dir / "a-normalized.md").write_text(
            '---\nwhen: "When modifying auth cookies."\n---\n\n## Confirmed\n- Cookie rule.\n',
            encoding="utf-8",
        )
        (decisions_dir / "b-colon.md").write_text(
            "---\nwhen: modifying route: /api/v1/orders\n---\n\n## Confirmed\n- Route rule.\n",
            encoding="utf-8",
        )
        (decisions_dir / "c-multiline.md").write_text(
            "---\nwhen: |\n  touching export jobs\n  or background queues\n---\n\n## Confirmed\n- Queue rule.\n",
            encoding="utf-8",
        )
        (decisions_dir / "d-legacy-desc.md").write_text(
            '---\ndescription: "When touching legacy files, follow this file."\n---\n\n## Confirmed\n- Ignored.\n',
            encoding="utf-8",
        )
        (decisions_dir / "e-empty-scalar.md").write_text(
            "---\nwhen: |\nextra: foo: bar\n---\n\n## Confirmed\n- Empty block.\n",
            encoding="utf-8",
        )

        entries = collect_decision_entries(self.workspace)
        self.assertEqual(
            [(entry.rel_path, entry.when) for entry in entries],
            [
                (".gtd/decisions/a-normalized.md", "modifying auth cookies"),
                (".gtd/decisions/b-colon.md", "modifying route: /api/v1/orders"),
                (
                    ".gtd/decisions/c-multiline.md",
                    "touching export jobs or background queues",
                ),
                (".gtd/decisions/d-legacy-desc.md", None),
                (".gtd/decisions/e-empty-scalar.md", None),
            ],
        )

        # Managed index block only includes files with valid `when`
        managed_block: str = render_managed_decisions_block(entries)
        for valid_path in (
            ".gtd/decisions/a-normalized.md",
            ".gtd/decisions/b-colon.md",
            ".gtd/decisions/c-multiline.md",
        ):
            self.assertIn(valid_path, managed_block)
        self.assertNotIn(".gtd/decisions/d-legacy-desc.md", managed_block)
        self.assertNotIn(".gtd/decisions/e-empty-scalar.md", managed_block)

        sync_decisions_index(self.workspace)
        gemini_content: str = (self.workspace / "GEMINI.md").read_text(encoding="utf-8")
        self.assertIn(managed_block, gemini_content)
        self.assertNotIn(".gtd/decisions/d-legacy-desc.md", gemini_content)
        self.assertNotIn(".gtd/decisions/e-empty-scalar.md", gemini_content)

        # Prompt summary surfaces every existing .md file (valid and invalid) with clean Markdown separation
        summary: str = render_existing_decisions_summary(entries, cfg.decisions_dir)
        for entry in entries:
            self.assertIn(entry.rel_path, summary)
        invalid_line: str = next(
            line
            for line in summary.splitlines()
            if ".gtd/decisions/d-legacy-desc.md" in line
        )
        self.assertNotIn("None", invalid_line)
        self.assertNotIn("null", invalid_line)

        full_prompt: str = build_full_prompt(cfg, entries)
        reminder_prompt: str = build_reminder_prompt(cfg, entries)
        self.assertIn(f"\n\n{summary}\n\n", full_prompt)
        self.assertIn(f"\n\n{summary}\n", reminder_prompt)

        # Workspace with only invalid-`when` decision files does not create GEMINI.md index
        invalid_only_ws: Path = self.temp_dir / "invalid_only_ws"
        (invalid_only_ws / ".gtd" / "decisions").mkdir(parents=True, exist_ok=True)
        (invalid_only_ws / ".gtd" / "config.yml").write_text(
            "enabled: true\nevery_n_messages: 1\n", encoding="utf-8"
        )
        (invalid_only_ws / ".gtd" / "decisions" / "broken.md").write_text(
            "## Confirmed\n- Missing frontmatter.\n", encoding="utf-8"
        )
        self._append_user_step("trigger invalid only")
        res_invalid = evaluate_pre_invocation(
            conv_id="conv-invalid-only",
            transcript_path=str(self.transcript_file),
            workspace_root=invalid_only_ws,
            state_dir=self.state_dir,
        )
        self.assertIn(".gtd/decisions/broken.md", self._extract_injected_msg(res_invalid))
        self.assertFalse((invalid_only_ws / "GEMINI.md").exists())


if __name__ == "__main__":
    unittest.main()
