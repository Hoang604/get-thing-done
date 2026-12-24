import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from read_file_guard import evaluate_post_tool_use, evaluate_pre_tool_use

SCRIPT_PATH: Path = SCRIPT_DIR / "read_file_guard.py"


class TestReadFileGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root: Path = Path(self._tmp.name)
        self.state_dir: Path = self.root / "guard_state"
        self.compact_dir: Path = self.root / "compact_state"
        self.conv_id: str = "conv-test-read-guard"
        self.transcript: Path = self.root / "transcript.jsonl"
        self.transcript.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_lines_file(self, rel_path: str, count: int, pad: int = 0) -> Path:
        file_path: Path = self.root / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        suffix: str = "x" * pad
        content: str = "".join(f"line-{i:04d}{suffix}\n" for i in range(1, count + 1))
        file_path.write_text(content, encoding="utf-8")
        return file_path

    def _append_transcript(self, step: dict[str, object]) -> None:
        with open(self.transcript, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(step) + "\n")

    def _pre(
        self,
        args: dict[str, object],
        tool_name: str = "read_file",
        conv_id: str | None = None,
        transcript: Path | None = None,
        step_idx: int | None = None,
        workspace_paths: list[str] | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "conversationId": self.conv_id if conv_id is None else conv_id,
            "transcriptPath": str(self.transcript if transcript is None else transcript),
            "toolCall": {"name": tool_name, "args": args},
        }
        if step_idx is not None:
            payload["stepIdx"] = step_idx
        if workspace_paths is not None:
            payload["workspacePaths"] = workspace_paths
        return evaluate_pre_tool_use(
            payload, state_dir=self.state_dir, compact_state_dir=self.compact_dir
        )

    def _post(
        self,
        args: dict[str, object],
        tool_name: str = "read_file",
        error: str = "",
        conv_id: str | None = None,
        transcript: Path | None = None,
        step_idx: int | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "conversationId": self.conv_id if conv_id is None else conv_id,
            "transcriptPath": str(self.transcript if transcript is None else transcript),
            "toolCall": {"name": tool_name, "args": args},
        }
        if error:
            payload["error"] = error
        if step_idx is not None:
            payload["stepIdx"] = step_idx
        return evaluate_post_tool_use(
            payload, state_dir=self.state_dir, compact_state_dir=self.compact_dir
        )

    def test_json_spill_blocks_large_single_line_wide_and_byte_offset_reads(self) -> None:
        single_line: Path = self.root / ".system_generated" / "steps" / "42" / "output.txt"
        single_line.parent.mkdir(parents=True, exist_ok=True)
        single_line.write_text(
            json.dumps({"items": [{"msg": "v" * 200} for _ in range(80)]}),
            encoding="utf-8",
        )
        self.assertGreater(single_line.stat().st_size, 10_240)

        pretty: Path = self.root / ".system_generated" / "steps" / "43" / "output.txt"
        pretty.parent.mkdir(parents=True, exist_ok=True)
        pretty.write_text(
            json.dumps({f"k{i}": "v" * 120 for i in range(120)}, indent=2),
            encoding="utf-8",
        )
        self.assertGreater(pretty.stat().st_size, 10_240)

        for args in (
            {"Path": str(single_line)},
            {"Path": str(single_line), "StartLine": 1, "EndLine": 1},
            {"Path": str(pretty)},
            {"Path": str(pretty), "StartLine": 1, "EndLine": 81},
            {"Path": str(pretty), "StartLine": 1, "EndLine": 20, "ByteOffset": 100},
        ):
            with self.subTest(args=args):
                res = self._pre(args)
                self.assertEqual(res.get("decision"), "deny")

    def test_json_spill_allows_non_json_small_narrow_pretty_and_repo_json(self) -> None:
        bracket_log: Path = self.root / ".system_generated" / "steps" / "1" / "output.txt"
        bracket_log.parent.mkdir(parents=True, exist_ok=True)
        bracket_log.write_text(
            "".join(f"[2026-11-26] INFO event={i} {'a' * 120}\n" for i in range(120)),
            encoding="utf-8",
        )
        self.assertGreater(bracket_log.stat().st_size, 10_240)

        small_json: Path = self.root / ".system_generated" / "steps" / "2" / "output.txt"
        small_json.parent.mkdir(parents=True, exist_ok=True)
        payload_prefix: str = '{"pad":"'
        payload_suffix: str = '"}'
        exact_10k: str = payload_prefix + ("a" * (10_240 - len(payload_prefix) - len(payload_suffix))) + payload_suffix
        small_json.write_text(exact_10k, encoding="utf-8")
        self.assertEqual(small_json.stat().st_size, 10_240)

        pretty: Path = self.root / ".system_generated" / "steps" / "3" / "output.txt"
        pretty.parent.mkdir(parents=True, exist_ok=True)
        pretty.write_text(
            json.dumps({f"k{i}": "v" * 120 for i in range(120)}, indent=2),
            encoding="utf-8",
        )

        repo_json: Path = self.root / "data.json"
        repo_json.write_text(
            json.dumps({"items": [{"msg": "v" * 200} for _ in range(80)]}),
            encoding="utf-8",
        )

        for args in (
            {"Path": str(bracket_log)},
            {"Path": str(small_json)},
            {"Path": str(pretty), "StartLine": 1, "EndLine": 80},
            {"Path": str(repo_json)},
        ):
            with self.subTest(args=args):
                self.assertEqual(self._pre(args), {"decision": "allow"})

    def test_full_duplicate_and_merged_adjacent_reads_are_denied(self) -> None:
        f: Path = self._make_lines_file("src/a.py", 150)
        self._post({"Path": str(f), "StartLine": 1, "EndLine": 50})
        self._post({"Path": str(f), "StartLine": 51, "EndLine": 100})

        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 1, "EndLine": 100}).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 25, "EndLine": 75}).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 101, "EndLine": 120}),
            {"decision": "allow"},
        )

    def test_partial_edge_overlap_trims_when_at_least_5_lines_and_allows_under_5(self) -> None:
        f: Path = self._make_lines_file("src/b.py", 300)
        self._post({"Path": str(f), "StartLine": 100, "EndLine": 200})

        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 197, "EndLine": 250}),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 196, "EndLine": 250}),
            {"decision": "allow", "overwrite": {"StartLine": 201}},
        )
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 50, "EndLine": 103}),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 50, "EndLine": 104}),
            {"decision": "allow", "overwrite": {"EndLine": 99}},
        )

        f2: Path = self._make_lines_file("src/both.py", 100)
        self._post({"Path": str(f2), "StartLine": 1, "EndLine": 20})
        self._post({"Path": str(f2), "StartLine": 80, "EndLine": 100})
        self.assertEqual(
            self._pre({"Path": str(f2)}),
            {"decision": "allow", "overwrite": {"StartLine": 21, "EndLine": 79}},
        )

    def test_middle_donut_overlap_preserves_both_unread_sides_and_only_trims_outer_edges(self) -> None:
        f: Path = self._make_lines_file("src/donut.py", 120)
        self._post({"Path": str(f), "StartLine": 40, "EndLine": 60})

        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 1, "EndLine": 100}),
            {"decision": "allow"},
        )

        self._post({"Path": str(f), "StartLine": 1, "EndLine": 10})
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 1, "EndLine": 100}),
            {"decision": "allow", "overwrite": {"StartLine": 11}},
        )

    def test_disk_modification_invalidates_recorded_ranges(self) -> None:
        f: Path = self._make_lines_file("src/changed.py", 30)
        self._post({"Path": str(f), "StartLine": 1, "EndLine": 20})
        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 1, "EndLine": 20}).get("decision"),
            "deny",
        )

        st_before: os.stat_result = f.stat()
        old_text: str = f.read_text(encoding="utf-8")
        new_text: str = old_text.replace("line-0001", "edit-0001", 1)
        self.assertEqual(len(new_text.encode("utf-8")), len(old_text.encode("utf-8")))
        f.write_text(new_text, encoding="utf-8")
        os.utime(f, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

        self.assertEqual(
            self._pre({"Path": str(f), "StartLine": 1, "EndLine": 20}),
            {"decision": "allow"},
        )

    def test_compaction_resets_recorded_ranges_and_unblocked_files(self) -> None:
        fa: Path = self._make_lines_file("src/a.py", 40)
        fb: Path = self._make_lines_file("src/b.py", 40)
        self._post({"Path": str(fa), "StartLine": 1, "EndLine": 30})
        self._post({"Path": str(fb)}, tool_name="edit_file", error="target not found")
        self._post({"Path": str(fb), "StartLine": 1, "EndLine": 20})

        self.assertEqual(
            self._pre({"Path": str(fa), "StartLine": 1, "EndLine": 30}).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(fb), "StartLine": 1, "EndLine": 20}),
            {"decision": "allow"},
        )

        with open(self.transcript, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "CHECKPOINT", "content": "<CONTEXT_SUMMARY>"}) + "\n")

        self.assertEqual(
            self._pre({"Path": str(fa), "StartLine": 1, "EndLine": 30}),
            {"decision": "allow"},
        )
        self._post({"Path": str(fb), "StartLine": 1, "EndLine": 20})
        self.assertEqual(
            self._pre({"Path": str(fb), "StartLine": 1, "EndLine": 20}).get("decision"),
            "deny",
        )

    def test_edit_failure_unblocks_only_that_file_while_edit_success_clears_ranges_only(self) -> None:
        fa: Path = self._make_lines_file("src/a.py", 50)
        fb: Path = self._make_lines_file("src/b.py", 50)
        self._post({"Path": str(fa), "StartLine": 1, "EndLine": 40})
        self._post({"Path": str(fb), "StartLine": 1, "EndLine": 40})

        self._post({"Path": str(fa)}, tool_name="edit_file", error="target mismatch")
        self.assertEqual(
            self._pre({"Path": str(fa), "StartLine": 1, "EndLine": 40}),
            {"decision": "allow"},
        )
        self._post({"Path": str(fa), "StartLine": 1, "EndLine": 40})
        self.assertEqual(
            self._pre({"Path": str(fa), "StartLine": 1, "EndLine": 40}),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(fb), "StartLine": 1, "EndLine": 40}).get("decision"),
            "deny",
        )

        self._post({"Path": str(fb)}, tool_name="edit_file")
        self.assertEqual(
            self._pre({"Path": str(fb), "StartLine": 1, "EndLine": 40}),
            {"decision": "allow"},
        )
        self._post({"Path": str(fb), "StartLine": 1, "EndLine": 40})
        self.assertEqual(
            self._pre({"Path": str(fb), "StartLine": 1, "EndLine": 40}).get("decision"),
            "deny",
        )

    def test_write_requires_prior_read_and_both_write_and_edit_reject_stale_disk_changes(
        self,
    ) -> None:
        existing: Path = self._make_lines_file("src/existing.py", 15)
        new_file: Path = self.root / "src" / "brand_new.py"

        # New file and Append=True are always allowed without prior read
        self.assertEqual(
            self._pre({"Path": str(new_file), "Content": "x = 1\n"}, tool_name="write_file"),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre(
                {"Path": str(existing), "Content": "# tail\n", "Append": True},
                tool_name="write_file",
            ),
            {"decision": "allow"},
        )

        # Overwriting an unread existing file is denied; edit_file on unread file is allowed (rg -A N flow)
        self.assertEqual(
            self._pre(
                {"Path": str(existing), "Content": "new\n", "Overwrite": True},
                tool_name="write_file",
            ).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(existing)}, tool_name="edit_file"),
            {"decision": "allow"},
        )

        # After reading, both write_file(Overwrite=True) and edit_file are allowed
        self._post({"Path": str(existing), "StartLine": 1, "EndLine": 15})
        self.assertEqual(
            self._pre(
                {"Path": str(existing), "Content": "new\n", "Overwrite": True},
                tool_name="write_file",
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(existing)}, tool_name="edit_file"),
            {"decision": "allow"},
        )

        # After successful edit_file, follow-up edit/write and re-read are all allowed
        existing.write_text("edited by agent\n", encoding="utf-8")
        self._post({"Path": str(existing)}, tool_name="edit_file")
        self.assertEqual(
            self._pre({"Path": str(existing)}, tool_name="edit_file"),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre(
                {"Path": str(existing), "Content": "v2\n", "Overwrite": True},
                tool_name="write_file",
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(existing), "StartLine": 1, "EndLine": 1}),
            {"decision": "allow"},
        )

        # External modification invalidates fingerprint -> both edit_file and write_file denied,
        # and retrying without re-reading MUST stay denied (no bypass on retry).
        existing.write_text("changed externally by user\n", encoding="utf-8")
        first_edit_deny = self._pre({"Path": str(existing)}, tool_name="edit_file")
        second_edit_deny = self._pre({"Path": str(existing)}, tool_name="edit_file")
        self.assertEqual(first_edit_deny.get("decision"), "deny")
        self.assertEqual(second_edit_deny.get("decision"), "deny")
        self.assertIn("changed on disk", str(second_edit_deny.get("reason")))

        first_write_deny = self._pre(
            {"Path": str(existing), "Content": "v3\n", "Overwrite": True},
            tool_name="write_file",
        )
        second_write_deny = self._pre(
            {"Path": str(existing), "Content": "v3\n", "Overwrite": True},
            tool_name="write_file",
        )
        self.assertEqual(first_write_deny.get("decision"), "deny")
        self.assertEqual(second_write_deny.get("decision"), "deny")
        self.assertIn("changed on disk", str(second_write_deny.get("reason")))

        # Re-reading refreshes fingerprint and unlocks edit_file/write_file again
        self.assertEqual(
            self._pre({"Path": str(existing), "StartLine": 1, "EndLine": 1}),
            {"decision": "allow"},
        )
        self._post({"Path": str(existing), "StartLine": 1, "EndLine": 1})
        self.assertEqual(
            self._pre({"Path": str(existing)}, tool_name="edit_file"),
            {"decision": "allow"},
        )

        # Failed edit unblocks reads; re-read refreshes fingerprint so retry overwrite/edit works
        self._post({"Path": str(existing)}, tool_name="edit_file", error="target mismatch")
        self._post({"Path": str(existing), "StartLine": 1, "EndLine": 1})
        self.assertEqual(
            self._pre(
                {"Path": str(existing), "Content": "v4\n", "Overwrite": True},
                tool_name="write_file",
            ),
            {"decision": "allow"},
        )
        existing.write_text("external after unblock\n", encoding="utf-8")
        self.assertEqual(
            self._pre({"Path": str(existing)}, tool_name="edit_file").get("decision"),
            "deny",
        )

    def test_post_tool_use_respects_800_line_and_46kb_truncation_and_skips_errors(self) -> None:
        short_f: Path = self._make_lines_file("src/short.py", 30)
        self._post({"Path": str(short_f), "StartLine": 1, "EndLine": 20}, error="denied")
        self.assertEqual(
            self._pre({"Path": str(short_f), "StartLine": 1, "EndLine": 20}),
            {"decision": "allow"},
        )
        self._post({"Path": str(short_f), "StartLine": 1, "EndLine": 20, "ByteOffset": 100})
        self.assertEqual(
            self._pre({"Path": str(short_f), "StartLine": 1, "EndLine": 20}),
            {"decision": "allow"},
        )

        long_f: Path = self._make_lines_file("src/long.py", 1000)
        self._post({"Path": str(long_f)})
        self.assertEqual(
            self._pre({"Path": str(long_f), "StartLine": 1, "EndLine": 800}).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(long_f), "StartLine": 801, "EndLine": 1000}),
            {"decision": "allow"},
        )

        wide_f: Path = self._make_lines_file("src/wide.py", 300, pad=290)
        self._post({"Path": str(wide_f)})
        self.assertEqual(
            self._pre({"Path": str(wide_f), "StartLine": 1, "EndLine": 100}).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(wide_f), "StartLine": 200, "EndLine": 300}),
            {"decision": "allow"},
        )

    def test_non_text_non_read_and_edge_inputs_fail_open(self) -> None:
        text_f: Path = self._make_lines_file("src/edge.py", 20)
        self._post({"Path": str(text_f), "StartLine": 1, "EndLine": 20})

        empty_f: Path = self.root / "src" / "empty.py"
        empty_f.write_text("", encoding="utf-8")

        bin_f: Path = self.root / "src" / "blob.txt"
        bin_f.write_bytes(b"hello\x00world\n")

        img_f: Path = self.root / "src" / "pic.png"
        img_f.write_bytes(b"not-real-png-bytes\n")

        self._post({"Path": str(bin_f)})
        self._post({"Path": str(img_f)})
        self._post({"Path": str(empty_f)})
        self._post({"Path": str(self.root / "missing.py")})

        for tool_name, args, cid in (
            ("run_command", {"CommandLine": "ls"}, self.conv_id),
            ("read_file", {"Path": str(text_f), "StartLine": 1, "EndLine": 20}, ""),
            ("read_file", {"Path": str(text_f), "ByteOffset": 50}, self.conv_id),
            ("read_file", {"Path": str(text_f), "StartLine": 25, "EndLine": 30}, self.conv_id),
            ("read_file", {"Path": str(bin_f)}, self.conv_id),
            ("read_file", {"Path": str(img_f)}, self.conv_id),
            ("read_file", {"Path": str(empty_f)}, self.conv_id),
            ("read_file", {"Path": str(self.root / "missing.py")}, self.conv_id),
        ):
            with self.subTest(tool_name=tool_name, args=args, cid=cid):
                self.assertEqual(
                    self._pre(args, tool_name=tool_name, conv_id=cid),
                    {"decision": "allow"},
                )

        # bool StartLine/EndLine must not be treated as int 1
        bool_f: Path = self._make_lines_file("src/bool.py", 20)
        self._post({"Path": str(bool_f), "StartLine": 1, "EndLine": 5})
        self.assertEqual(
            self._pre({"Path": str(bool_f), "StartLine": True, "EndLine": 20}),
            {"decision": "allow", "overwrite": {"StartLine": 6}},
        )

    def test_cli_stdin_stdout_contract(self) -> None:
        f: Path = self._make_lines_file("src/cli.py", 60)
        env: dict[str, str] = {
            **os.environ,
            "AGY_READ_FILE_GUARD_STATE_DIR": str(self.state_dir),
            "AGY_COMPACT_STATE_DIR": str(self.compact_dir),
        }

        read_payload = {
            "conversationId": self.conv_id,
            "transcriptPath": str(self.transcript),
            "toolCall": {
                "name": "read_file",
                "args": {"Path": str(f), "StartLine": 1, "EndLine": 50},
            },
        }
        post_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "post"],
            input=json.dumps(read_payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(post_proc.stdout), {})

        deny_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "pre"],
            input=json.dumps(read_payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(deny_proc.stdout).get("decision"), "deny")

        edit_fail_payload = {
            "conversationId": self.conv_id,
            "transcriptPath": str(self.transcript),
            "toolCall": {"name": "edit_file", "args": {"Path": str(f)}},
            "error": "target not found",
        }
        subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "post"],
            input=json.dumps(edit_fail_payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        allow_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "pre"],
            input=json.dumps(read_payload),
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(allow_proc.stdout), {"decision": "allow"})

        for mode, expected in (("pre", {"decision": "allow"}), ("post", {})):
            for raw in ("{bad", "[1]"):
                with self.subTest(mode=mode, raw=raw):
                    proc = subprocess.run(
                        [sys.executable, str(SCRIPT_PATH), mode],
                        input=raw,
                        capture_output=True,
                        text=True,
                        env=env,
                        check=True,
                    )
                    self.assertEqual(json.loads(proc.stdout), expected)

    def test_rewind_prunes_post_rewind_reads_and_preserves_pre_rewind_reads_even_after_step_idx_catches_up(
        self,
    ) -> None:
        f_before: Path = self._make_lines_file("src/before.py", 40)
        f_exact: Path = self._make_lines_file("src/exact.py", 40)
        f_after: Path = self._make_lines_file("src/skill.md", 58)
        f_split: Path = self._make_lines_file("src/split.py", 120)

        self._append_transcript({"step_index": 10, "type": "GENERIC"})
        self._post({"Path": str(f_before), "StartLine": 1, "EndLine": 40}, step_idx=10)
        self._append_transcript({"step_index": 11, "type": "GENERIC"})
        self._post({"Path": str(f_split), "StartLine": 1, "EndLine": 50}, step_idx=11)

        self._append_transcript({"step_index": 218, "type": "USER_INPUT"})
        self._post({"Path": str(f_exact), "StartLine": 1, "EndLine": 40}, step_idx=218)
        self._append_transcript({"step_index": 219, "type": "PLANNER_RESPONSE"})
        self._append_transcript({"step_index": 220, "type": "GENERIC"})
        self._post({"Path": str(f_after), "StartLine": 1, "EndLine": 58}, step_idx=220)
        self._append_transcript({"step_index": 224, "type": "GENERIC"})
        self._post({"Path": str(f_split), "StartLine": 51, "EndLine": 100}, step_idx=224)
        self._append_transcript({"step_index": 226, "type": "SYSTEM_MESSAGE"})

        self.assertEqual(
            self._pre({"Path": str(f_after), "StartLine": 1, "EndLine": 58}, step_idx=227).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(f_split), "StartLine": 1, "EndLine": 100}, step_idx=227).get("decision"),
            "deny",
        )

        # Rewind to step_index=218 and advance past 220 before reading f_after again.
        self._append_transcript({"step_index": 218, "type": "USER_INPUT"})
        self._append_transcript({"step_index": 263, "type": "PLANNER_RESPONSE"})

        self.assertEqual(
            self._pre({"Path": str(f_after), "StartLine": 1, "EndLine": 58}, step_idx=264),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(f_exact), "StartLine": 1, "EndLine": 40}, step_idx=264),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(f_before), "StartLine": 1, "EndLine": 40}, step_idx=265).get("decision"),
            "deny",
        )
        self.assertEqual(
            self._pre({"Path": str(f_split), "StartLine": 1, "EndLine": 100}, step_idx=266),
            {"decision": "allow", "overwrite": {"StartLine": 51}},
        )

        # New-branch read recorded after rewind must survive subsequent non-rewind steps.
        self._post({"Path": str(f_after), "StartLine": 1, "EndLine": 58}, step_idx=264)
        self._append_transcript({"step_index": 265, "type": "GENERIC"})
        self.assertEqual(
            self._pre({"Path": str(f_after), "StartLine": 1, "EndLine": 58}, step_idx=266).get("decision"),
            "deny",
        )

    def test_rewind_prunes_post_rewind_unblocks_handles_multiple_rewinds_missing_step_idx_and_truncation(
        self,
    ) -> None:
        f_unblock_pre: Path = self._make_lines_file("src/unblock_pre.py", 40)
        f_unblock_post: Path = self._make_lines_file("src/unblock_post.py", 40)
        f_multi: Path = self._make_lines_file("src/multi.py", 40)
        f_no_step: Path = self._make_lines_file("src/no_step.py", 40)

        self._append_transcript({"step_index": 5, "type": "GENERIC"})
        self._post({"Path": str(f_unblock_pre)}, tool_name="edit_file", error="mismatch", step_idx=5)
        self._append_transcript({"step_index": 15, "type": "GENERIC"})
        self._post({"Path": str(f_multi), "StartLine": 1, "EndLine": 40}, step_idx=15)
        self._append_transcript({"step_index": 19, "type": "PLANNER_RESPONSE"})
        # Omit stepIdx so guard infers step_index from transcript (19 -> 20).
        self._post({"Path": str(f_no_step), "StartLine": 1, "EndLine": 40})
        self._append_transcript({"step_index": 20, "type": "GENERIC"})
        self._post({"Path": str(f_unblock_post)}, tool_name="edit_file", error="mismatch", step_idx=20)
        self._append_transcript({"step_index": 21, "type": "PLANNER_RESPONSE"})

        # Multiple rewinds before next hook call: minimum target is 12.
        self._append_transcript({"step_index": 18, "type": "USER_INPUT"})
        self._append_transcript({"step_index": 22, "type": "PLANNER_RESPONSE"})
        self._append_transcript({"step_index": 12, "type": "USER_INPUT"})
        self._append_transcript({"step_index": 13, "type": "PLANNER_RESPONSE"})

        self.assertEqual(
            self._pre({"Path": str(f_multi), "StartLine": 1, "EndLine": 40}, step_idx=14),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(f_no_step), "StartLine": 1, "EndLine": 40}, step_idx=14),
            {"decision": "allow"},
        )

        # Post-rewind unblock at step 20 was revoked, so a new read is now guarded again.
        self._post({"Path": str(f_unblock_post), "StartLine": 1, "EndLine": 40}, step_idx=14)
        self.assertEqual(
            self._pre({"Path": str(f_unblock_post), "StartLine": 1, "EndLine": 40}, step_idx=15).get("decision"),
            "deny",
        )

        # Pre-rewind unblock at step 5 remains active.
        self._post({"Path": str(f_unblock_pre), "StartLine": 1, "EndLine": 40}, step_idx=15)
        self.assertEqual(
            self._pre({"Path": str(f_unblock_pre), "StartLine": 1, "EndLine": 40}, step_idx=16),
            {"decision": "allow"},
        )

        # Transcript truncation on disk prunes entries beyond the new tail step_index.
        self.transcript.write_text(
            json.dumps({"step_index": 5, "type": "GENERIC"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self._pre({"Path": str(f_unblock_post), "StartLine": 1, "EndLine": 40}, step_idx=6),
            {"decision": "allow"},
        )

        # Legacy state schema on disk (2-tuple ranges and list unblocked_files) fails open cleanly.
        state_file: Path = self.state_dir / f"{self.conv_id}.json"
        state_file.write_text(
            json.dumps(
                {
                    "compaction_count": 0,
                    "transcript_mtime_ns": 0,
                    "transcript_size": 0,
                    "transcript_compactions": 0,
                    "files": {
                        str(f_multi): {
                            "mtime_ns": f_multi.stat().st_mtime_ns,
                            "size": f_multi.stat().st_size,
                            "sha256": "legacy",
                            "ranges": [[1, 40]],
                        }
                    },
                    "unblocked_files": [str(f_unblock_pre)],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(
            self._pre({"Path": str(f_multi), "StartLine": 1, "EndLine": 40}, step_idx=7),
            {"decision": "allow"},
        )

    def test_artifact_directory_bypasses_write_edit_and_read_guards_across_home_and_transcript_roots(
        self,
    ) -> None:
        fake_home: Path = self.root / "fake_home"
        cli_plan: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity-cli/brain/conv-a/note-sync-implementation-plan.md", 20
        )
        ide_scratch: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity/brain/conv-a/scratch/note.md", 20
        )
        alt_ide_audit: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity-ide/brain/subagent-b/audit.md", 20
        )

        custom_transcript: Path = (
            self.root
            / "custom_appdata"
            / "brain"
            / "conv-custom"
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        custom_transcript.parent.mkdir(parents=True, exist_ok=True)
        custom_transcript.write_text("", encoding="utf-8")
        custom_plan: Path = self._make_lines_file(
            "custom_appdata/brain/conv-custom/note-sync-implementation-plan.md", 20
        )
        custom_subagent: Path = self._make_lines_file(
            "custom_appdata/brain/subagent-c/report.md", 20
        )

        cases: tuple[tuple[Path, Path | None], ...] = (
            (cli_plan, None),
            (ide_scratch, None),
            (alt_ide_audit, None),
            (custom_plan, custom_transcript),
            (custom_subagent, custom_transcript),
        )
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            for artifact_file, transcript in cases:
                with self.subTest(artifact=str(artifact_file)):
                    self.assertEqual(
                        self._pre(
                            {"Path": str(artifact_file), "Content": "v1\n", "Overwrite": True},
                            tool_name="write_file",
                            transcript=transcript,
                        ),
                        {"decision": "allow"},
                    )
                    self._post(
                        {"Path": str(artifact_file), "StartLine": 1, "EndLine": 20},
                        transcript=transcript,
                    )
                    self.assertEqual(
                        self._pre(
                            {"Path": str(artifact_file), "StartLine": 1, "EndLine": 20},
                            transcript=transcript,
                        ),
                        {"decision": "allow"},
                    )
                    artifact_file.write_text("externally updated\n", encoding="utf-8")
                    self.assertEqual(
                        self._pre(
                            {"Path": str(artifact_file)},
                            tool_name="edit_file",
                            transcript=transcript,
                        ),
                        {"decision": "allow"},
                    )
                    self.assertEqual(
                        self._pre(
                            {"Path": str(artifact_file), "Content": "v2\n", "Overwrite": True},
                            tool_name="write_file",
                            transcript=transcript,
                        ),
                        {"decision": "allow"},
                    )

        state_file: Path = self.state_dir / f"{self.conv_id}.json"
        self.assertFalse(state_file.exists())

    def test_artifact_bypass_still_guards_system_generated_traversals_symlinks_and_non_artifact_paths(
        self,
    ) -> None:
        fake_home: Path = self.root / "fake_home"
        brain_conv: Path = fake_home / ".gemini" / "antigravity-cli" / "brain" / "conv-1"

        spill_json: Path = brain_conv / ".system_generated" / "steps" / "9" / "output.txt"
        spill_json.parent.mkdir(parents=True, exist_ok=True)
        spill_json.write_text(
            json.dumps({"items": [{"msg": "v" * 200} for _ in range(80)]}),
            encoding="utf-8",
        )
        sys_log_note: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity-cli/brain/conv-1/.system_generated/logs/notes.txt",
            15,
        )
        workspace_target: Path = self._make_lines_file("workspace/target.py", 15)
        escape_symlink: Path = brain_conv / "escape.md"
        escape_symlink.parent.mkdir(parents=True, exist_ok=True)
        escape_symlink.symlink_to(workspace_target)

        traversal_path: str = os.path.join(
            str(brain_conv), "..", "..", "..", "..", "..", "workspace", "target.py"
        )
        prefix_collision: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity-cli/brain_backup/conv-1/plan.md", 15
        )
        direct_under_brain: Path = self._make_lines_file(
            "fake_home/.gemini/antigravity-cli/brain/root_file.md", 15
        )
        fake_workspace_brain: Path = self._make_lines_file(
            "workspace/.gemini/antigravity-cli/brain/conv-1/plan.md", 15
        )
        bad_shape_transcript: Path = (
            self.root / "workspace" / "brain" / "conv-x" / "not_sys" / "logs" / "transcript.jsonl"
        )
        bad_shape_transcript.parent.mkdir(parents=True, exist_ok=True)
        bad_shape_transcript.write_text("", encoding="utf-8")
        bad_shape_target: Path = self._make_lines_file(
            "workspace/brain/conv-x/plan.md", 15
        )

        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            self.assertEqual(
                self._pre({"Path": str(spill_json)}).get("decision"),
                "deny",
            )
            self.assertEqual(
                self._pre(
                    {"Path": str(sys_log_note), "Content": "x\n", "Overwrite": True},
                    tool_name="write_file",
                ).get("decision"),
                "deny",
            )
            self._post({"Path": str(sys_log_note), "StartLine": 1, "EndLine": 15})
            self.assertEqual(
                self._pre({"Path": str(sys_log_note), "StartLine": 1, "EndLine": 15}).get(
                    "decision"
                ),
                "deny",
            )

            for raw_target, transcript in (
                (traversal_path, None),
                (str(escape_symlink), None),
                (str(prefix_collision), None),
                (str(direct_under_brain), None),
                (str(fake_workspace_brain), None),
                (str(bad_shape_target), bad_shape_transcript),
            ):
                with self.subTest(target=raw_target):
                    self.assertEqual(
                        self._pre(
                            {"Path": raw_target, "Content": "x\n", "Overwrite": True},
                            tool_name="write_file",
                            transcript=transcript,
                        ).get("decision"),
                        "deny",
                    )

    def test_gtd_directory_allows_unread_and_stale_write_file_while_preserving_read_dedup_and_edit_staleness(
        self,
    ) -> None:
        direct_gtd: Path = self._make_lines_file(".gtd/config.yml", 10)
        nested_gtd: Path = self._make_lines_file(".gtd/review/run-1/report.md", 10)
        worktree_gtd: Path = self._make_lines_file(".worktrees/feat/.gtd/proposal.md", 10)
        self._make_lines_file(".gtd/relative_note.md", 10)

        for raw_path, ws_paths in (
            (str(direct_gtd), None),
            (str(nested_gtd), None),
            (str(worktree_gtd), None),
            (".gtd/relative_note.md", [str(self.root)]),
        ):
            with self.subTest(path=raw_path):
                self.assertEqual(
                    self._pre(
                        {"Path": raw_path, "Content": "fresh\n", "Overwrite": True},
                        tool_name="write_file",
                        workspace_paths=ws_paths,
                    ),
                    {"decision": "allow"},
                )

        self._post({"Path": str(nested_gtd), "StartLine": 1, "EndLine": 10})
        self.assertEqual(
            self._pre({"Path": str(nested_gtd), "StartLine": 1, "EndLine": 10}).get("decision"),
            "deny",
        )

        nested_gtd.write_text("externally modified\n", encoding="utf-8")
        self.assertEqual(
            self._pre(
                {"Path": str(nested_gtd), "Content": "overwritten\n", "Overwrite": True},
                tool_name="write_file",
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(nested_gtd)}, tool_name="edit_file").get("decision"),
            "deny",
        )

        nested_gtd.write_text("written by agent\n", encoding="utf-8")
        self._post({"Path": str(nested_gtd)}, tool_name="write_file")
        self.assertEqual(
            self._pre({"Path": str(nested_gtd), "StartLine": 1, "EndLine": 1}),
            {"decision": "allow"},
        )
        self.assertEqual(
            self._pre({"Path": str(nested_gtd)}, tool_name="edit_file"),
            {"decision": "allow"},
        )

    def test_gtd_write_bypass_still_guards_traversals_symlinks_collisions_and_dot_gtd_file(
        self,
    ) -> None:
        gtd_dir: Path = self.root / ".gtd"
        gtd_dir.mkdir(parents=True, exist_ok=True)
        outside_target: Path = self._make_lines_file("src/target.py", 10)
        traversal_path: str = os.path.join(str(gtd_dir), "..", "src", "target.py")
        escape_symlink: Path = gtd_dir / "escape.py"
        escape_symlink.symlink_to(outside_target)
        prefix_collision: Path = self._make_lines_file(".gtd_backup/note.md", 10)
        suffix_collision: Path = self._make_lines_file("my.gtd/note.md", 10)
        literal_dot_gtd_file: Path = self._make_lines_file("src/.gtd", 10)

        for raw_target in (
            traversal_path,
            str(escape_symlink),
            str(prefix_collision),
            str(suffix_collision),
            str(literal_dot_gtd_file),
        ):
            with self.subTest(target=raw_target):
                self.assertEqual(
                    self._pre(
                        {"Path": raw_target, "Content": "x\n", "Overwrite": True},
                        tool_name="write_file",
                    ).get("decision"),
                    "deny",
                )


if __name__ == "__main__":
    unittest.main()
