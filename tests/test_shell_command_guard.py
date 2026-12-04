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

    def test_denies_pure_shell_reads_and_searches_with_concrete_replacements(self) -> None:
        cases: tuple[tuple[str, str], ...] = (
            ("cat src/app.py", 'read_file(Path="src/app.py")'),
            ("cat -n src/app.py | head -n 50", 'read_file(Path="src/app.py", StartLine=1, EndLine=50)'),
            ("head -20 src/app.py", 'read_file(Path="src/app.py", StartLine=1, EndLine=20)'),
            ("tail -n 30 src/app.py", 'read_file(Path="src/app.py"'),
            ("sed -n '10,40p' src/app.py", 'read_file(Path="src/app.py", StartLine=10, EndLine=40)'),
            ("grep -rn foo src/", "rg -n"),
            ("find src -name '*.py'", "fd "),
            ('cd "/repo/.worktrees/feat" && cat src/app.py', 'read_file(Path="src/app.py")'),
        )
        for cmd, expected_hint in cases:
            with self.subTest(cmd=cmd):
                res = self._eval(cmd)
                self.assertEqual(res.get("decision"), "deny")
                self.assertIn(expected_hint, str(res.get("reason")))

    def test_denies_standalone_background_ampersand_but_allows_and_and_fd_redirects(
        self,
    ) -> None:
        for bg_cmd in ("npm run dev &", "nohup python3 server.py &", "sleep 5 & echo hi"):
            with self.subTest(bg_cmd=bg_cmd):
                res = self._eval(bg_cmd)
                self.assertEqual(res.get("decision"), "deny")
                self.assertIn("IsDaemon", str(res.get("reason")))

        for ok_cmd in (
            "pytest -q 2>&1",
            "pytest -q && ruff check .",
            "python3 app.py &>/tmp/app.log",
        ):
            with self.subTest(ok_cmd=ok_cmd):
                self.assertEqual(self._eval(ok_cmd), {"decision": "allow"})

    def test_allows_real_shell_work_redirects_expansions_pipes_ls_and_invalid_syntax(
        self,
    ) -> None:
        for allowed in (
            "cat data.json | jq '.items[0]'",
            "grep foo src/a.py | wc -l",
            "cat a.py > b.py",
            "cat $TARGET_FILE",
            "cat a.py || echo missing",
            "cat -A a.py",
            "tail -f /var/log/app.log",
            "sed -i 's/a/b/g' a.py",
            "ls -la src/",
            "rg -n foo src/",
            "fd -t f . src/",
            "cat a.py && python3 -m unittest",
            'cat "unterminated',
        ):
            with self.subTest(allowed=allowed):
                self.assertEqual(self._eval(allowed), {"decision": "allow"})

    def test_non_run_command_and_cli_stdin_stdout_contract(self) -> None:
        self.assertEqual(
            evaluate_shell_command_guard({"name": "read_file", "args": {"Path": "a.py"}}),
            {"decision": "allow"},
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "cat a.py"}}}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(proc.stdout).get("decision"), "deny")

        bad_proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH)],
            input="{not-json",
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(bad_proc.stdout), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
