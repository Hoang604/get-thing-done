import sys
import unittest
from pathlib import Path

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from shell_parser import parse_shell_segments


class TestShellParser(unittest.TestCase):
    def test_splits_operators_tracks_pipelines_and_preserves_quoted_delimiters(self) -> None:
        segs = parse_shell_segments(
            'cd "/repo/.worktrees/feat" && rg "foo;bar|baz && qux" src/ | head -n 5; '
            "python3 -c 'a=1; b=2'"
        )
        self.assertIsNotNone(segs)
        assert segs is not None
        self.assertEqual(len(segs), 4)

        self.assertEqual(segs[0].tokens, ("cd", "/repo/.worktrees/feat"))
        self.assertEqual(segs[0].pipeline_index, 0)

        self.assertEqual(segs[1].tokens, ("rg", "foo;bar|baz && qux", "src/"))
        self.assertEqual(segs[1].pipeline_index, 1)

        self.assertEqual(segs[2].tokens, ("head", "-n", "5"))
        self.assertEqual(segs[2].pipeline_index, 1)

        self.assertEqual(segs[3].tokens, ("python3", "-c", "a=1; b=2"))
        self.assertEqual(segs[3].pipeline_index, 2)

    def test_extracts_leading_env_assignments_only(self) -> None:
        segs = parse_shell_segments('FOO=1 BAR="a b" pytest -k "x=y" --flag=val')
        self.assertIsNotNone(segs)
        assert segs is not None
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].env_assignments, (("FOO", "1"), ("BAR", "a b")))
        self.assertEqual(segs[0].tokens, ("pytest", "-k", "x=y", "--flag=val"))

    def test_distinguishes_stdout_file_redirects_from_stderr_and_stdin_redirects(self) -> None:
        stdout_cmds = (
            "cat a.txt > out.txt",
            "cat a.txt >> out.txt",
            "cat a.txt >| out.txt",
            "cat a.txt &> out.txt",
            "cat a.txt &>> out.txt",
            "cat a.txt 1> out.txt",
            "cat a.txt 1>> out.txt",
            "cat a.txt 1>| out.txt",
        )
        for cmd in stdout_cmds:
            with self.subTest(stdout_cmd=cmd):
                segs = parse_shell_segments(cmd)
                self.assertIsNotNone(segs)
                assert segs is not None
                self.assertEqual(len(segs), 1)
                self.assertTrue(segs[0].has_stdout_redirect)
                self.assertEqual(segs[0].tokens, ("cat", "a.txt"))

        non_stdout_cmds = (
            "cat a.txt 2>/dev/null",
            "cat a.txt 2>&1",
            "cat a.txt >&2",
            "cat a.txt < in.txt",
            "cat a.txt <<< inline",
        )
        for cmd in non_stdout_cmds:
            with self.subTest(non_stdout_cmd=cmd):
                segs = parse_shell_segments(cmd)
                self.assertIsNotNone(segs)
                assert segs is not None
                self.assertEqual(len(segs), 1)
                self.assertFalse(segs[0].has_stdout_redirect)
                self.assertEqual(segs[0].tokens, ("cat", "a.txt"))

    def test_skips_heredoc_bodies_and_resumes_lexing_following_commands(self) -> None:
        script = (
            "python3 - <<'PY'\n"
            "# don't split on apostrophes or operators\n"
            "x = a & b; sed -n '1,5p' ignored.rs\n"
            "PY\n"
            "sed -n '1,5p' real.rs"
        )
        segs = parse_shell_segments(script)
        self.assertIsNotNone(segs)
        assert segs is not None
        self.assertEqual(
            [s.tokens for s in segs],
            [("python3", "-"), ("sed", "-n", "1,5p", "real.rs")],
        )

        tab_stripped = "cat <<-EOF > out.txt\r\n\tbody with 'unclosed quote\r\n\tEOF\r\n"
        tab_segs = parse_shell_segments(tab_stripped)
        self.assertIsNotNone(tab_segs)
        assert tab_segs is not None
        self.assertEqual(len(tab_segs), 1)
        self.assertEqual(tab_segs[0].tokens, ("cat",))
        self.assertTrue(tab_segs[0].has_stdout_redirect)

        multi = "cmd <<A <<B\n'unclosed\nA\n\"also unclosed\nB"
        multi_segs = parse_shell_segments(multi)
        self.assertIsNotNone(multi_segs)
        assert multi_segs is not None
        self.assertEqual([s.tokens for s in multi_segs], [("cmd",)])

    def test_empty_comments_substitutions_and_unbalanced_syntax(self) -> None:
        self.assertEqual(parse_shell_segments("   \n  # only a comment\n"), ())

        with_comment = parse_shell_segments("echo hi # comment ; not a command\necho bye")
        self.assertIsNotNone(with_comment)
        assert with_comment is not None
        self.assertEqual([s.tokens for s in with_comment], [("echo", "hi"), ("echo", "bye")])

        for subst_cmd in (
            "echo $(cat a.py; echo done)",
            "echo `uname -a; pwd`",
            "diff <(cat a) <(cat b)",
        ):
            with self.subTest(subst_cmd=subst_cmd):
                parsed = parse_shell_segments(subst_cmd)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(len(parsed), 1)

        for broken in (
            'echo "unterminated',
            "echo 'unterminated",
            "echo trailing\\",
            "echo $(unclosed",
            "echo `unclosed",
            "cat <<EOF\nnever closed",
            "cat <<\nEOF",
        ):
            with self.subTest(broken=broken):
                self.assertIsNone(parse_shell_segments(broken))


if __name__ == "__main__":
    unittest.main()
