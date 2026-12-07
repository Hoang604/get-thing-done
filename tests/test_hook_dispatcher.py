import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import compact_threshold_tracker
import context_budget_guard
import decision_harvester_hook
import hook_dispatcher
import loop_hook
import read_file_guard
import skill_usage_tracker
import worktree_isolation_guard

DISPATCHER_PATH: Path = SCRIPT_DIR / "hook_dispatcher.py"


class TestHookDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        self.transcript = self.root / "transcript.jsonl"
        self.transcript.write_text("", encoding="utf-8")
        self.compact_dir = self.root / "compact_state"
        self.thresholds_file = self.root / "thresholds.json"
        self.read_dir = self.root / "read_state"
        self.wt_dir = self.root / "wt_state"
        self.harvester_dir = self.root / "harvester_state"
        self.loop_dir = self.root / "loop_state"
        self.skill_dir = self.root / "skill_state"
        self.skill_usage_md = self.root / "skill_usage.md"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _patch_state_dirs(self) -> list[mock._patch]:
        return [
            mock.patch.object(hook_dispatcher, "COMPACT_STATE_DIR", self.compact_dir),
            mock.patch.object(hook_dispatcher, "DEFAULT_THRESHOLDS_FILE", self.thresholds_file),
            mock.patch.object(compact_threshold_tracker, "DEFAULT_STATE_DIR", self.compact_dir),
            mock.patch.object(compact_threshold_tracker, "DEFAULT_THRESHOLDS_FILE", self.thresholds_file),
            mock.patch.object(context_budget_guard, "DEFAULT_STATE_DIR", self.compact_dir),
            mock.patch.object(context_budget_guard, "DEFAULT_THRESHOLDS_FILE", self.thresholds_file),
            mock.patch.object(read_file_guard, "DEFAULT_STATE_DIR", self.read_dir),
            mock.patch.object(read_file_guard, "COMPACT_STATE_DIR", self.compact_dir),
            mock.patch.object(worktree_isolation_guard, "DEFAULT_STATE_DIR", self.wt_dir),
            mock.patch.object(decision_harvester_hook, "DEFAULT_STATE_DIR", self.harvester_dir),
            mock.patch.object(decision_harvester_hook, "DEFAULT_COMPACT_STATE_DIR", self.compact_dir),
            mock.patch.object(loop_hook, "DEFAULT_STATE_DIR", self.loop_dir),
            mock.patch.object(skill_usage_tracker, "DEFAULT_STATE_DIR", self.skill_dir),
            mock.patch.object(skill_usage_tracker, "DEFAULT_USAGE_FILE", self.skill_usage_md),
        ]

    def test_pre_invocation_reads_transcript_once_and_merges_inject_steps(self) -> None:
        (self.workspace / ".gtd").mkdir()
        (self.workspace / ".gtd" / "config.yml").write_text(
            "enabled: true\nevery_n_messages: 1\n", encoding="utf-8"
        )
        self.thresholds_file.write_text(
            json.dumps(
                {
                    "models": {
                        "Gemini 4 Neon (High)": {
                            "compact_threshold": 480_000,
                            "max_safe_tokens": 480_000,
                            "last_auto_compact_tokens": 480_000,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self.transcript.write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "hello"})
            + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 465_000, "output_tokens": 50})
            + "\n",
            encoding="utf-8",
        )

        import builtins

        orig_open = builtins.open
        transcript_opens: int = 0
        t_resolved: Path = self.transcript.resolve()

        def counting_open(file, *args, **kwargs):
            nonlocal transcript_opens
            try:
                if isinstance(file, (str, Path)) and Path(file).resolve() == t_resolved:
                    transcript_opens += 1
            except OSError:
                pass
            return orig_open(file, *args, **kwargs)

        patches = self._patch_state_dirs() + [
            mock.patch.object(builtins, "open", side_effect=counting_open),
        ]
        for p in patches:
            p.start()
        try:
            # Exercises BOTH budget warning (resolve_guard_spec) AND harvester (resolve_workspace_root)
            res = hook_dispatcher.dispatch_pre_invocation(
                {
                    "conversationId": "conv-one-read",
                    "modelName": "Gemini 4 Neon (High)",
                    "transcriptPath": str(self.transcript),
                    "workspacePaths": [str(self.workspace)],
                    "lastUserInput": "hello",
                }
            )
            self.assertEqual(transcript_opens, 1)
            self.assertEqual(len(res["injectSteps"]), 2)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_transcript_full_ahead_of_compact_transcript_does_not_prune_tracked_files(
        self,
    ) -> None:
        compact_t = self.root / "transcript.jsonl"
        full_t = self.root / "transcript_full.jsonl"
        compact_t.write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "hi"}) + "\n",
            encoding="utf-8",
        )
        full_t.write_text(
            json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "hi"}) + "\n"
            + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50}) + "\n"
            + json.dumps({"step_index": 3, "type": "GENERIC", "content": "tool"}) + "\n",
            encoding="utf-8",
        )
        target = self.workspace / "tracked.py"
        target.write_text("".join(f"line_{i} = {i}\n" for i in range(1, 31)), encoding="utf-8")

        patches = self._patch_state_dirs()
        for p in patches:
            p.start()
        try:
            # PreToolUse + PostToolUse on read_file with transcript_full ahead of compact transcript
            hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-full-ahead",
                    "transcriptPath": str(compact_t),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {"name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 30}},
                }
            )
            hook_dispatcher.dispatch_post_tool_use(
                {
                    "conversationId": "conv-full-ahead",
                    "transcriptPath": str(compact_t),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {"name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 30}},
                }
            )
            # Duplicate read_file must still be denied (tracked entry was NOT falsely pruned!)
            dup = hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-full-ahead",
                    "transcriptPath": str(compact_t),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {"name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 30}},
                }
            )
            self.assertEqual(dup.get("decision"), "deny")

            # External modification must still be caught by edit_file
            target.write_text("externally modified\n", encoding="utf-8")
            stale = hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-full-ahead",
                    "transcriptPath": str(compact_t),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {"name": "edit_file", "args": {"Path": str(target)}},
                }
            )
            self.assertEqual(stale.get("decision"), "deny")
        finally:
            for p in reversed(patches):
                p.stop()

    def test_pre_tool_use_precedence_trimmed_budget_and_overwrite_merging(self) -> None:
        big_file = self.workspace / "big.py"
        # 100 lines, ~100 bytes each (~25 tokens/line); lines 1-90 already read
        big_file.write_text(
            "".join(f"x_{i:03d} = '{'a' * 85}'\n" for i in range(1, 101)),
            encoding="utf-8",
        )
        # Set threshold to 10000 and prior planner tokens to 9500 -> block at 9750 (250 tok room).
        # Untrimmed 100 lines ~2500 tok would block; trimmed lines 91-100 ~250 tok -> let's give 400 tok room.
        self.thresholds_file.write_text(
            json.dumps(
                {
                    "test-model": {
                        "compact_threshold": 10_000,
                        "max_safe_tokens": 9_300,
                        "last_auto_compact_tokens": 0,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.transcript.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 9_200,
                    "output_tokens": 0,
                }
            )
            + "\n",
            encoding="utf-8",
        )

        patches = self._patch_state_dirs()
        for p in patches:
            p.start()
        try:
            # Record lines 1-90 as already read
            hook_dispatcher.dispatch_post_tool_use(
                {
                    "conversationId": "conv-trim",
                    "transcriptPath": str(self.transcript),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 90},
                    },
                }
            )

            # Requesting lines 1-100: read_file_guard trims to StartLine=91; budget guard sees only 10 lines -> ALLOW!
            trim_res = hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-trim",
                    "modelName": "test-model",
                    "transcriptPath": str(self.transcript),
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 100},
                    },
                }
            )
            self.assertEqual(trim_res, {"decision": "allow", "overwrite": {"StartLine": 91}})

            # Compound shell sed read denied by shell_command_guard before wait normalization
            sed_res = hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-trim",
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": f"sed -n '1,10p' {big_file}; echo done",
                            "WaitMsBeforeAsync": 500,
                        },
                    },
                }
            )
            self.assertEqual(sed_res.get("decision"), "deny")
            self.assertNotIn("overwrite", sed_res)

            # Allowed run_command gets WaitMsBeforeAsync + NotificationTimeoutSeconds overwritten
            ok_cmd = hook_dispatcher.dispatch_pre_tool_use(
                {
                    "conversationId": "conv-trim",
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "python3 -m unittest", "WaitMsBeforeAsync": 500},
                    },
                }
            )
            self.assertEqual(
                ok_cmd,
                {
                    "decision": "allow",
                    "overwrite": {
                        "WaitMsBeforeAsync": 10000,
                        "NotificationTimeoutSeconds": 60,
                    },
                },
            )
        finally:
            for p in reversed(patches):
                p.stop()

    def test_session_start_syncs_decisions_while_post_and_stop_do_not_mutate_rules(
        self,
    ) -> None:
        (self.workspace / ".gtd" / "decisions").mkdir(parents=True)
        (self.workspace / ".gtd" / "config.yml").write_text(
            "enabled: true\nevery_n_messages: 5\n", encoding="utf-8"
        )
        dfile = self.workspace / ".gtd" / "decisions" / "api.md"
        dfile.write_text(
            '---\nwhen: "editing API routes"\n---\n\n## Confirmed\n- Keep v1.\n',
            encoding="utf-8",
        )
        gemini_md = self.workspace / "GEMINI.md"

        patches = self._patch_state_dirs()
        for p in patches:
            p.start()
        try:
            # PostToolUse + Stop must NOT create GEMINI.md mid-session
            hook_dispatcher.dispatch_post_tool_use(
                {
                    "conversationId": "conv-sess",
                    "workspacePaths": [str(self.workspace)],
                    "toolCall": {"name": "write_file", "args": {"Path": str(dfile)}},
                }
            )
            hook_dispatcher.dispatch_stop(
                {
                    "conversationId": "conv-sess",
                    "workspacePaths": [str(self.workspace)],
                    "transcriptPath": str(self.transcript),
                    "fullyIdle": True,
                }
            )
            self.assertFalse(gemini_md.is_file())

            # SessionStart syncs GEMINI.md cleanly on cold prefix
            res = hook_dispatcher.dispatch_session_start(
                {
                    "conversationId": "conv-new",
                    "workspacePaths": [str(self.workspace)],
                }
            )
            self.assertEqual(res, {"injectSteps": []})
            self.assertTrue(gemini_md.is_file())
            self.assertIn("editing API routes", gemini_md.read_text(encoding="utf-8"))
        finally:
            for p in reversed(patches):
                p.stop()

    def test_cli_stdin_stdout_fail_open_across_all_events(self) -> None:
        expected_by_event: dict[str, dict[str, object]] = {
            "session_start": {"injectSteps": []},
            "pre_invocation": {"injectSteps": []},
            "post_invocation": {"injectSteps": []},
            "pre_tool_use": {"decision": "allow"},
            "post_tool_use": {},
            "stop": {"decision": "allow"},
        }
        for event, expected in expected_by_event.items():
            with self.subTest(event=event):
                proc = subprocess.run(
                    [sys.executable, str(DISPATCHER_PATH), event],
                    input="{bad-json",
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(json.loads(proc.stdout), expected)


if __name__ == "__main__":
    unittest.main()
