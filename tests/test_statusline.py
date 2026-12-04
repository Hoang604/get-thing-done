from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

REPO_ROOT: Path = Path(__file__).resolve().parent.parent
STATUSLINE_SCRIPT: Path = REPO_ROOT / ".gemini" / "antigravity-cli" / "statusline.sh"
ANSI_RE: re.Pattern[str] = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


class TestStatusline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conv_id = f"test-sl-{uuid.uuid4().hex[:12]}"
        self.noop_tracer = self.root / "noop_tracer.py"
        self.noop_tracer.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        self.noop_tracer.chmod(0o755)

    def tearDown(self) -> None:
        for state_file in Path("/tmp").glob(f"agy_sl_{self.conv_id}*"):
            state_file.unlink(missing_ok=True)
        self.tmp.cleanup()

    def _base_payload(
        self,
        *,
        reset_in_seconds: int = 14400,
        reset_time: str = "2026-12-04T16:00:00Z",
    ) -> dict[str, object]:
        return {
            "agent_state": "idle",
            "context_window": {
                "used_percentage": 20,
                "current_usage": {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cache_read_input_tokens": 5000,
                    "cache_creation_input_tokens": 0,
                },
            },
            "model": {"display_name": "Gemini 4 Neon (High)", "effort": "high"},
            "terminal_width": 120,
            "conversation_id": self.conv_id,
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0.9,
                    "reset_in_seconds": reset_in_seconds,
                    "reset_time": reset_time,
                },
                "gemini-weekly": {
                    "remaining_fraction": 0.8,
                    "reset_in_seconds": 400000,
                    "reset_time": "2026-12-10T00:00:00Z",
                },
            },
        }

    def _run_statusline(
        self,
        payload: dict[str, object],
        *,
        ttl_file: Path,
        tracer_path: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["AGY_CACHE_TTL_FILE"] = str(ttl_file)
        env["AGY_QUOTA_TRACER"] = str(tracer_path or self.noop_tracer)
        return subprocess.run(
            ["bash", str(STATUSLINE_SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

    def test_converged_and_bounded_ttl_badges_render_without_column_shift(self) -> None:
        payload = self._base_payload()
        absent_ttl = self.root / "absent.json"
        base_res = self._run_statusline(payload, ttl_file=absent_ttl)
        self.assertEqual(base_res.returncode, 0, base_res.stderr)
        base_lines = _strip_ansi(base_res.stdout).splitlines()
        self.assertEqual(len(base_lines), 2)

        # Valid converged entry renders estimated minutes from est_sec
        converged_ttl = self.root / "converged.json"
        converged_ttl.write_text(
            json.dumps(
                {
                    "Gemini 4 Neon": {
                        "status": "converged",
                        "est_sec": 300,
                        "low_sec": 240,
                        "high_sec": 420,
                    }
                }
            ),
            encoding="utf-8",
        )
        conv_res = self._run_statusline(payload, ttl_file=converged_ttl)
        self.assertEqual(conv_res.returncode, 0, conv_res.stderr)
        conv_lines = _strip_ansi(conv_res.stdout).splitlines()
        self.assertEqual(len(conv_lines), 2)
        self.assertNotEqual(conv_lines[1], base_lines[1])
        self.assertIn("5m", conv_lines[1])

        # Valid bounded entry with empty-string est_sec must NOT shift low_sec/high_sec left
        bounded_ttl = self.root / "bounded.json"
        bounded_ttl.write_text(
            json.dumps(
                {
                    "Gemini 4 Neon": {
                        "status": "bounded",
                        "est_sec": "",
                        "low_sec": 240,
                        "high_sec": 420,
                    }
                }
            ),
            encoding="utf-8",
        )
        bound_res = self._run_statusline(payload, ttl_file=bounded_ttl)
        self.assertEqual(bound_res.returncode, 0, bound_res.stderr)
        bound_lines = _strip_ansi(bound_res.stdout).splitlines()
        self.assertEqual(len(bound_lines), 2)
        self.assertNotEqual(bound_lines[1], base_lines[1])
        self.assertIn("4-7m", bound_lines[1])

    def test_empty_missing_corrupt_and_empty_est_sec_snapshots_never_shift_or_abort(
        self,
    ) -> None:
        payload = self._base_payload()
        absent_ttl = self.root / "absent.json"
        base_res = self._run_statusline(payload, ttl_file=absent_ttl)
        self.assertEqual(base_res.returncode, 0, base_res.stderr)
        base_line2 = _strip_ansi(base_res.stdout).splitlines()[1]

        cases: list[tuple[str, str]] = [
            ("empty_bytes", ""),
            ("invalid_json", "{not-json"),
            (
                "missing_model_key",
                json.dumps(
                    {
                        "Other Model": {
                            "status": "converged",
                            "est_sec": 300,
                            "low_sec": 240,
                            "high_sec": 420,
                        }
                    }
                ),
            ),
            (
                "converged_empty_est_sec",
                json.dumps(
                    {
                        "Gemini 4 Neon": {
                            "status": "converged",
                            "est_sec": "",
                            "low_sec": 300,
                            "high_sec": 420,
                        }
                    }
                ),
            ),
            (
                "newline_in_status",
                json.dumps(
                    {
                        "Gemini 4 Neon": {
                            "status": "converged\n300\n240\n420",
                            "est_sec": 0,
                            "low_sec": 240,
                            "high_sec": 420,
                        }
                    }
                ),
            ),
        ]

        for name, content in cases:
            with self.subTest(case=name):
                snap = self.root / f"{name}.json"
                snap.write_text(content, encoding="utf-8")
                res = self._run_statusline(payload, ttl_file=snap)
                self.assertEqual(res.returncode, 0, f"{name}: {res.stderr}")
                lines = _strip_ansi(res.stdout).splitlines()
                self.assertEqual(len(lines), 2, f"{name}: {lines!r}")
                self.assertEqual(lines[1], base_line2, f"{name}: unexpected TTL badge")

    def test_ingest_sig_skips_second_fork_on_countdown_drift_and_forks_on_window_change(
        self,
    ) -> None:
        calls_log = self.root / "ingest_calls.jsonl"
        tracer = self.root / "record_tracer.py"
        tracer.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "data = json.loads(sys.stdin.read())\n"
            "q = data['quota']['gemini-5h']\n"
            f"with open({str(calls_log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps([q['reset_time'], q['reset_in_seconds']]) + '\\n')\n",
            encoding="utf-8",
        )
        tracer.chmod(0o755)
        absent_ttl = self.root / "absent.json"

        # Tick 1: initial window T1 -> must fork
        r1 = self._run_statusline(
            self._base_payload(reset_in_seconds=14400, reset_time="2026-12-04T16:00:00Z"),
            ttl_file=absent_ttl,
            tracer_path=tracer,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Tick 2: same reset_time T1 with decremented reset_in_seconds -> must skip fork
        r2 = self._run_statusline(
            self._base_payload(reset_in_seconds=14398, reset_time="2026-12-04T16:00:00Z"),
            ttl_file=absent_ttl,
            tracer_path=tracer,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Tick 3: new reset_time T2 -> must fork
        r3 = self._run_statusline(
            self._base_payload(reset_in_seconds=14400, reset_time="2026-12-04T21:00:00Z"),
            ttl_file=absent_ttl,
            tracer_path=tracer,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)

        # Synchronize deterministically on Tick 3's recorded marker
        deadline = time.monotonic() + 5.0
        recorded: list[list[object]] = []
        while time.monotonic() < deadline:
            if calls_log.is_file():
                lines = [
                    ln for ln in calls_log.read_text(encoding="utf-8").splitlines() if ln.strip()
                ]
                recorded = [json.loads(ln) for ln in lines]
                if any(entry[0] == "2026-12-04T21:00:00Z" for entry in recorded):
                    break
            time.sleep(0.02)

        self.assertEqual(
            sorted(recorded),
            [
                ["2026-12-04T16:00:00Z", 14400],
                ["2026-12-04T21:00:00Z", 14400],
            ],
        )


if __name__ == "__main__":
    unittest.main()
