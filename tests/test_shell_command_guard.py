import json
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from shell_command_guard import evaluate_shell_command_guard

SCRIPT_PATH: Path = SCRIPT_DIR / "shell_command_guard.py"


class TestShellCommandGuard(unittest.TestCase):
    def _eval(self, command_line: str) -> dict[str, object]:
        return evaluate_shell_command_guard(
            {"name": "run_command", "args": {"CommandLine": command_line}}
        )

    def test_denies_cat_file_reads_including_compound_and_stderr_redirected_commands(
        self,
    ) -> None:
        cases = (
            ("cat alpha.py", ("alpha.py",)),
            ("cat -n alpha.py beta.py", ("alpha.py", "beta.py")),
            ("cat -- -weird.py", ("-weird.py",)),
            ('cd "/repo/.worktrees/wt" && cat alpha.py', ("alpha.py",)),
            ('echo header; cat alpha.py 2>/dev/null || echo missing', ("alpha.py",)),
        )
        for cmd, expected_paths in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd)
                self.assertEqual(res.get("decision"), "deny")
                reason = res.get("reason")
                self.assertIsInstance(reason, str)
                assert isinstance(reason, str)
                for path in expected_paths:
                    self.assertIn(path, reason)

    def test_denies_sed_file_reads_edits_and_transforms(self) -> None:
        compound_cmd = (
            "sed -n '1,35p' rust/src/main.rs; "
            'echo "===WORKER==="; '
            "sed -n '270,315p' rust/crates/kernel/src/security.rs; "
            'echo "===RG==="; '
            "rg -n 'RUST_LOG' rust/src/ 2>/dev/null || echo \"(none)\""
        )
        res = self._eval(compound_cmd)
        self.assertEqual(res.get("decision"), "deny")
        reason = res.get("reason")
        self.assertIsInstance(reason, str)
        assert isinstance(reason, str)
        self.assertIn("rust/src/main.rs", reason)
        self.assertIn("rust/crates/kernel/src/security.rs", reason)

        variants = (
            "sed -n '42p' target.rs",
            "sed --quiet '1,10p' target.rs",
            "sed -ne '1,10p' target.rs",
            "sed -n -e '1,10p' target.rs",
            "sed -n '1,10p;11q' target.rs",
            "sed '35q' target.rs",
            "sed '1,35!d' target.rs",
            "sed -n '1,10p' target.rs 2>/dev/null",
            "sed -i 's/old/new/g' target.rs",
            "sed -i '' 's/old/new/g' target.rs",
            "sed -i.bak 's/old/new/' target.rs",
            "sed --in-place 's/old/new/' target.rs",
            "sed -f transform.sed target.rs",
            "sed 's/old/new/g' target.rs",
            "sed '' target.rs",
            "sed -n '1,10p' target.rs > slice.rs",
            "sed 's/old/new/' target.rs | head -n 5",
        )
        for cmd in variants:
            with self.subTest(cmd=cmd):
                v_res = self._eval(cmd)
                self.assertEqual(v_res.get("decision"), "deny")
                v_reason = v_res.get("reason")
                self.assertIsInstance(v_reason, str)
                assert isinstance(v_reason, str)
                self.assertIn("target.rs", v_reason)

    def test_denies_cat_piped_into_sed(self) -> None:
        for cmd in (
            "cat src/app.rs | sed -n '1,20p'",
            "cat src/app.rs | sed '20q'",
            "cat src/app.rs | sed 's/old/new/g'",
            "cat src/app.rs | sed 's/old/new/g' > out.rs",
        ):
            with self.subTest(cmd=cmd):
                res = self._eval(cmd)
                self.assertEqual(res.get("decision"), "deny")
                reason = res.get("reason")
                self.assertIsInstance(reason, str)
                assert isinstance(reason, str)
                self.assertIn("src/app.rs", reason)

    def test_allows_stream_sed_non_read_cat_and_all_other_commands(self) -> None:
        allowed_commands = (
            "cat a.txt b.txt > out.txt",
            "cat a.txt >> out.txt",
            "cat a.txt 1> out.txt",
            "cat <<'EOF' > out.txt\ncat secret.txt\nEOF",
            "cat <<'EOF'\nhello\nEOF",
            "cat -A binary.dat",
            "cat -nv binary.dat",
            "cat -",
            "cat data.json | jq .",
            "rg -n 'foo' src/ | sed -n '1,10p'",
            "git diff | sed 's/^/  /'",
            "git diff | sed -f format.sed",
            "sed -n '1,10p' -",
            "sed --version",
            "npm run dev &",
            "head -n 20 a.rs",
            "tail -n 20 a.rs",
            "grep foo a.rs",
            "find . -name '*.rs'",
            "python3 - <<'PY'\nx = a & b\ns = \"cat a.rs; sed -n '1,5p' b.rs\"\nPY",
        )
        for cmd in allowed_commands:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._eval(cmd), {"decision": "allow"})

    def test_fails_open_on_non_run_command_malformed_args_and_cli_stdin(self) -> None:
        self.assertEqual(
            evaluate_shell_command_guard({"name": "read_file", "args": {"Path": "a.py"}}),
            {"decision": "allow"},
        )
        self.assertEqual(
            evaluate_shell_command_guard({"name": "run_command", "args": "invalid"}),
            {"decision": "allow"},
        )
        self.assertEqual(self._eval("   "), {"decision": "allow"})
        self.assertEqual(self._eval('cat "unclosed'), {"decision": "allow"})

        for raw in ("{not json", "[]"):
            proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH)],
                input=raw,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})

        deny_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat target.py"}}}
            ),
            text=True,
            capture_output=True,
            check=True,
        )
        deny_out = json.loads(deny_proc.stdout)
        self.assertEqual(deny_out.get("decision"), "deny")
        self.assertIn("target.py", str(deny_out.get("reason")))


if __name__ == "__main__":
    unittest.main()
