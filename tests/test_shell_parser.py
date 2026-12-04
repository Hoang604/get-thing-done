import sys
import unittest
from pathlib import Path

SCRIPT_DIR: Path = Path(__file__).resolve().parent.parent / ".gemini" / "config" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from shell_parser import ShellSegment, parse_shell_segments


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
        self.assertEqual(segs[0].connector_before, "")
        self.assertEqual(segs[0].pipeline_index, 0)

        self.assertEqual(segs[1].tokens, ("rg", "foo;bar|baz && qux", "src/"))
        self.assertEqual(segs[1].connector_before, "&&")
        self.assertEqual(segs[1].pipeline_index, 1)

        self.assertEqual(segs[2].tokens, ("head", "-n", "5"))
        self.assertEqual(segs[2].connector_before, "|")
        self.assertEqual(segs[2].pipeline_index, 1)

        self.assertEqual(segs[3].tokens, ("python3", "-c", "a=1; b=2"))
        self.assertEqual(segs[3].connector_before, ";")
        self.assertEqual(segs[3].pipeline_index, 2)

    def test_extracts_leading_env_assignments_only(self) -> None:
        segs = parse_shell_segments('FOO=1 BAR="a b" pytest -k "x=y" --flag=val')
        self.assertIsNotNone(segs)
        assert segs is not None
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].env_assignments, (("FOO", "1"), ("BAR", "a b")))
        self.assertEqual(segs[0].tokens, ("pytest", "-k", "x=y", "--flag=val"))

    def test_distinguishes_standalone_background_ampersand_from_and_and_fd_redirects(
        self,
    ) -> None:
        bg_segs = parse_shell_segments("npm run dev &")
        self.assertIsNotNone(bg_segs)
        assert bg_segs is not None
        self.assertEqual(len(bg_segs), 1)
        self.assertTrue(bg_segs[0].has_background_op)
        self.assertFalse(bg_segs[0].has_redirect)

        safe_segs = parse_shell_segments("cmd1 2>&1 && cmd2 &>/tmp/out.log && cmd3 >/dev/null")
        self.assertIsNotNone(safe_segs)
        assert safe_segs is not None
        self.assertEqual(len(safe_segs), 3)
        for seg in safe_segs:
            self.assertFalse(seg.has_background_op)
            self.assertTrue(seg.has_redirect)
        self.assertEqual(safe_segs[0].tokens, ("cmd1",))
        self.assertEqual(safe_segs[1].tokens, ("cmd2",))
        self.assertEqual(safe_segs[2].tokens, ("cmd3",))

    def test_tracks_expansions_respecting_single_quotes_and_escapes(self) -> None:
        single_q = parse_shell_segments("echo '$HOME $(date) `id`'")
        self.assertIsNotNone(single_q)
        assert single_q is not None
        self.assertFalse(single_q[0].has_expansion)

        escaped_dq = parse_shell_segments(r'echo "\$HOME \`id\`"')
        self.assertIsNotNone(escaped_dq)
        assert escaped_dq is not None
        self.assertFalse(escaped_dq[0].has_expansion)

        for expanded in (
            "cat $FILE",
            'cat "$FILE"',
            "echo $(cat a.py; echo done)",
            "echo `uname -a`",
            "diff <(cat a) <(cat b)",
        ):
            with self.subTest(expanded=expanded):
                parsed = parse_shell_segments(expanded)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(len(parsed), 1)
                self.assertTrue(parsed[0].has_expansion)

    def test_empty_comments_and_unbalanced_syntax(self) -> None:
        self.assertEqual(parse_shell_segments("   \n  # only a comment\n"), ())

        with_comment = parse_shell_segments("echo hi # comment ; not a command\necho bye")
        self.assertIsNotNone(with_comment)
        assert with_comment is not None
        self.assertEqual([s.tokens for s in with_comment], [("echo", "hi"), ("echo", "bye")])

        for broken in (
            'echo "unterminated',
            "echo 'unterminated",
            "echo trailing\\",
            "echo $(unclosed",
            "echo `unclosed",
        ):
            with self.subTest(broken=broken):
                self.assertIsNone(parse_shell_segments(broken))


if __name__ == "__main__":
    unittest.main()
