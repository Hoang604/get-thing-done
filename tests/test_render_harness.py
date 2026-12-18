import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT: Path = Path(__file__).resolve().parent.parent
SCRIPTS_DIR: Path = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import render_harness as rh


def _write_json(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _minimal_schema_dict() -> dict[str, object]:
    return {
        "version": 1,
        "capabilities": {
            "subagents": {"description": "Spawn subagents", "requires": []},
            "subagent_messaging": {
                "description": "Message subagents",
                "requires": ["subagents"],
            },
            "timers": {
                "description": "Async timers",
                "requires": ["subagents", "subagent_messaging"],
            },
            "artifacts_ui": {"description": "Artifact metadata", "requires": []},
        },
        "keys": {
            "tool.read_file": {
                "kind": "token",
                "required_capability": None,
                "description": "Read tool",
                "usage_example": "Read with {{tool.read_file}}.",
                "reference": "`read_file`",
            },
            "tool.edit_file": {
                "kind": "token",
                "required_capability": None,
                "description": "Edit tool",
                "usage_example": "Edit with {{tool.edit_file}}.",
                "reference": "`edit_file`",
            },
            "subagent.invoke_tool": {
                "kind": "token",
                "required_capability": "subagents",
                "description": "Spawn tool",
                "usage_example": "Spawn via {{subagent.invoke_tool}}.",
                "reference": "`invoke_subagent`",
            },
            "timer.schedule_tool": {
                "kind": "token",
                "required_capability": "timers",
                "description": "Timer tool",
                "usage_example": "Schedule via {{timer.schedule_tool}}.",
                "reference": "`schedule`",
            },
            "artifact.flag_review": {
                "kind": "token",
                "required_capability": "artifacts_ui",
                "description": "Review flag",
                "usage_example": "Finalize ({{artifact.flag_review}}).",
                "reference": "`RequestFeedback: true`",
            },
        },
    }


def _minimal_harness_dict(
    harness_id: str = "demo",
    *,
    skills_dir: str = "~/.demo/skills",
    plugins_mode: str = "none",
    plugins_dir: str | None = None,
    rules_file: str | None = "~/.demo/RULES.md",
    capabilities: dict[str, bool] | None = None,
    translations: dict[str, str] | None = None,
    strip_keys: list[str] | None = None,
    rename_keys: dict[str, str] | None = None,
) -> dict[str, object]:
    caps = capabilities or {
        "subagents": False,
        "subagent_messaging": False,
        "timers": False,
        "artifacts_ui": False,
    }
    trans = translations if translations is not None else {
        "tool.read_file": "`Read`",
        "tool.edit_file": "`Edit`",
    }
    return {
        "id": harness_id,
        "display_name": "Demo Harness",
        "install": {
            "skills_dir": skills_dir,
            "plugins_mode": plugins_mode,
            "plugins_dir": plugins_dir,
            "rules_file": rules_file,
        },
        "frontmatter": {
            "strip_keys": strip_keys or [],
            "rename_keys": rename_keys or {},
        },
        "capabilities": caps,
        "translations": trans,
    }


class TestRenderHarness(unittest.TestCase):
    def test_load_schema_parses_valid_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = _write_json(Path(tmp) / "schema.json", _minimal_schema_dict())
            schema = rh.load_schema(schema_path)

            self.assertEqual(schema.version, 1)
            self.assertEqual(
                schema.expand_capabilities(["timers"]),
                frozenset({"timers", "subagent_messaging", "subagents"}),
            )
            self.assertIsNone(schema.keys["tool.read_file"].required_capability)
            self.assertEqual(schema.keys["timer.schedule_tool"].required_capability, "timers")

    def test_load_schema_rejects_unknown_or_cyclic_capability_requires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unknown = _minimal_schema_dict()
            unknown["capabilities"] = {
                "a": {"description": "A", "requires": ["missing_cap"]},
            }
            unknown["keys"] = {}
            with self.assertRaises(rh.ValidationError):
                rh.load_schema(_write_json(Path(tmp) / "unknown.json", unknown))

            cyclic = _minimal_schema_dict()
            cyclic["capabilities"] = {
                "a": {"description": "A", "requires": ["b"]},
                "b": {"description": "B", "requires": ["a"]},
            }
            cyclic["keys"] = {}
            with self.assertRaises(rh.ValidationError):
                rh.load_schema(_write_json(Path(tmp) / "cyclic.json", cyclic))

    def test_load_schema_rejects_invalid_key_kind_or_unknown_capability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_kind = _minimal_schema_dict()
            bad_kind["keys"] = {
                "tool.read_file": {
                    "kind": "invalid_kind",
                    "required_capability": None,
                    "description": "Read",
                    "usage_example": "{{tool.read_file}}",
                    "reference": "`read`",
                }
            }
            with self.assertRaises(rh.ValidationError):
                rh.load_schema(_write_json(Path(tmp) / "bad_kind.json", bad_kind))

            bad_cap = _minimal_schema_dict()
            bad_cap["keys"] = {
                "tool.read_file": {
                    "kind": "token",
                    "required_capability": "nonexistent",
                    "description": "Read",
                    "usage_example": "{{tool.read_file}}",
                    "reference": "`read`",
                }
            }
            with self.assertRaises(rh.ValidationError):
                rh.load_schema(_write_json(Path(tmp) / "bad_cap.json", bad_cap))

    def test_load_harness_rejects_id_filename_mismatch_and_traversal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            mismatch = _write_json(tmp_path / "wrong.json", _minimal_harness_dict("demo"))
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(mismatch, schema)

            for unsafe_path in ("~/../etc/skills", "/etc/skills", "~", "relative/skills"):
                manifest = _write_json(
                    tmp_path / "demo.json",
                    _minimal_harness_dict("demo", skills_dir=unsafe_path),
                )
                with self.assertRaises(rh.ValidationError):
                    rh.load_harness(manifest, schema)

    def test_load_harness_enforces_plugins_mode_dir_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            native_no_dir = _write_json(
                tmp_path / "demo.json",
                _minimal_harness_dict("demo", plugins_mode="native", plugins_dir=None),
            )
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(native_no_dir, schema)

            flatten_with_dir = _write_json(
                tmp_path / "demo.json",
                _minimal_harness_dict(
                    "demo", plugins_mode="flatten_enabled", plugins_dir="~/.demo/plugins"
                ),
            )
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(flatten_with_dir, schema)

    def test_load_harness_enforces_capability_dependencies_and_key_exactness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            broken_dep = _write_json(
                tmp_path / "demo.json",
                _minimal_harness_dict(
                    "demo",
                    capabilities={
                        "subagents": False,
                        "subagent_messaging": False,
                        "timers": True,
                        "artifacts_ui": False,
                    },
                    translations={
                        "tool.read_file": "`Read`",
                        "tool.edit_file": "`Edit`",
                        "timer.schedule_tool": "`timer`",
                    },
                ),
            )
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(broken_dep, schema)

            missing_key = _write_json(
                tmp_path / "demo.json",
                _minimal_harness_dict(
                    "demo",
                    capabilities={
                        "subagents": True,
                        "subagent_messaging": False,
                        "timers": False,
                        "artifacts_ui": False,
                    },
                    translations={
                        "tool.read_file": "`Read`",
                        "tool.edit_file": "`Edit`",
                    },
                ),
            )
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(missing_key, schema)

            extra_disabled_key = _write_json(
                tmp_path / "demo.json",
                _minimal_harness_dict(
                    "demo",
                    translations={
                        "tool.read_file": "`Read`",
                        "tool.edit_file": "`Edit`",
                        "timer.schedule_tool": "`timer`",
                    },
                ),
            )
            with self.assertRaises(rh.ValidationError):
                rh.load_harness(extra_disabled_key, schema)

    def test_validate_sources_accepts_repo_and_rejects_ungated_keys(self) -> None:
        repo_schema = rh.load_schema(REPO_ROOT / "harnesses" / "schema.json")
        rh.validate_sources(REPO_ROOT / "src", repo_schema)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            # Ungated capability key in body fails.
            src_bad_body = tmp_path / "src_bad_body"
            skill_md = src_bad_body / "skills" / "alpha" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.write_text(
                "---\nname: alpha\ndescription: d\n---\nUse {{timer.schedule_tool}}.\n",
                encoding="utf-8",
            )
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(src_bad_body, schema)

            # Capability key inside {{else}} branch fails.
            src_bad_else = tmp_path / "src_bad_else"
            skill_else = src_bad_else / "skills" / "beta" / "SKILL.md"
            skill_else.parent.mkdir(parents=True)
            skill_else.write_text(
                "---\nname: beta\ndescription: d\n---\n"
                "{{#if cap.timers}}\nA\n{{else}}\n{{timer.schedule_tool}}\n{{/if}}\n",
                encoding="utf-8",
            )
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(src_bad_else, schema)

            # Reference file inherits requires-capabilities from parent SKILL.md.
            src_good_ref = tmp_path / "src_good_ref"
            parent_md = src_good_ref / "skills" / "gamma" / "SKILL.md"
            ref_md = src_good_ref / "skills" / "gamma" / "references" / "worker.md"
            ref_md.parent.mkdir(parents=True)
            parent_md.write_text(
                "---\nname: gamma\ndescription: d\nrequires-capabilities: [timers]\n---\nBody\n",
                encoding="utf-8",
            )
            ref_md.write_text(
                "Use {{subagent.invoke_tool}} and {{timer.schedule_tool}}.\n",
                encoding="utf-8",
            )
            rh.validate_sources(src_good_ref, schema)

    def test_render_template_evaluates_all_three_tiers_single_pass_and_preserves_latex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))
            harness = rh.load_harness(
                _write_json(
                    tmp_path / "demo.json",
                    _minimal_harness_dict(
                        "demo",
                        strip_keys=["disable-model-invocation"],
                        rename_keys={"custom-key": "renamed-key"},
                        translations={
                            "tool.read_file": "`Literal({{tool.edit_file}})`",
                            "tool.edit_file": "`EditTool`",
                        },
                    ),
                ),
                schema,
            )

            template = (
                "---\n"
                "name: sample\n"
                "disable-model-invocation: true\n"
                "custom-key: keep-me\n"
                "---\n"
                "Read via {{tool.read_file}} and math $d_{\\text{internal}} < p$.\n"
                "Inline{{#if cap.artifacts_ui}} ({{artifact.flag_review}}){{/if}}.\n"
                "{{#if cap.timers}}\n"
                "Timed branch {{timer.schedule_tool}}.\n"
                "{{else}}\n"
                "Fallback branch with {{tool.edit_file}}.\n"
                "{{/if}}\n"
            )
            rendered = rh.render_template(template, harness, schema, "sample.md")

            self.assertNotIn("disable-model-invocation", rendered)
            self.assertIn("renamed-key: keep-me", rendered)
            self.assertIn("Read via `Literal({{tool.edit_file}})`", rendered)
            self.assertIn("$d_{\\text{internal}} < p$", rendered)
            self.assertIn("Inline.", rendered)
            self.assertIn("Fallback branch with `EditTool`.", rendered)
            self.assertNotIn("Timed branch", rendered)

            with self.assertRaises(rh.ValidationError):
                rh.render_template("{{#if cap.timers}}\nunclosed", harness, schema, "bad.md")

    def test_render_harness_native_and_minimal_capabilities_end_to_end(self) -> None:
        repo_schema = rh.load_schema(REPO_ROOT / "harnesses" / "schema.json")
        agy_harness = rh.load_harness(
            REPO_ROOT / "harnesses" / "antigravity-cli.json", repo_schema
        )

        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy_home"
            report = rh.render_harness(
                REPO_ROOT / "src", agy_harness, repo_schema, home_dir=agy_home
            )
            self.assertEqual(report.skipped_skills, ())
            self.assertTrue((agy_home / ".gemini/config/skills/boundary-plan/SKILL.md").is_file())
            self.assertTrue((agy_home / ".gemini/config/plugins/gtd-audit/plugin.json").is_file())
            self.assertTrue((agy_home / ".gemini/GEMINI.md").is_file())

            # Minimal harness with subagents disabled + flatten_enabled plugins.
            min_translations = {
                k: spec.reference
                for k, spec in repo_schema.keys.items()
                if spec.required_capability is None
            }
            min_caps = {cap: False for cap in repo_schema.capabilities}
            min_manifest = _write_json(
                Path(tmp) / "minimal.json",
                {
                    "id": "minimal",
                    "display_name": "Minimal Harness",
                    "install": {
                        "skills_dir": "~/.min/skills",
                        "plugins_mode": "flatten_enabled",
                        "plugins_dir": None,
                        "rules_file": "~/.min/RULES.md",
                    },
                    "frontmatter": {
                        "strip_keys": ["disable-model-invocation"],
                        "rename_keys": {},
                    },
                    "capabilities": min_caps,
                    "translations": min_translations,
                },
            )
            min_harness = rh.load_harness(min_manifest, repo_schema)
            min_home = Path(tmp) / "min_home"

            # Pre-seed a stale directory for a skill that minimal harness must skip.
            stale_dir = min_home / ".min/skills/spawn-subagent"
            stale_dir.mkdir(parents=True)
            (stale_dir / "SKILL.md").write_text("stale", encoding="utf-8")

            min_report = rh.render_harness(
                REPO_ROOT / "src", min_harness, repo_schema, home_dir=min_home
            )
            skipped_names = {name for name, _ in min_report.skipped_skills}
            self.assertIn("spawn-subagent", skipped_names)
            self.assertFalse(stale_dir.exists())
            # Enabled plugin skill without subagent requirement is flattened into skills_dir.
            self.assertTrue((min_home / ".min/skills/using-git-worktrees/SKILL.md").is_file())
            # Disabled plugin skill is NOT flattened.
            self.assertFalse((min_home / ".min/skills/learn-any-thing/SKILL.md").exists())
            # Stripped frontmatter key does not appear in rendered skill.
            propose_commit = (min_home / ".min/skills/propose-commit/SKILL.md").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("disable-model-invocation", propose_commit)

    def test_render_harness_rejects_flattened_plugin_skill_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))
            harness = rh.load_harness(
                _write_json(
                    tmp_path / "demo.json",
                    _minimal_harness_dict(
                        "demo", plugins_mode="flatten_enabled", plugins_dir=None
                    ),
                ),
                schema,
            )

            src_dir = tmp_path / "src"
            core_skill = src_dir / "skills" / "dup" / "SKILL.md"
            core_skill.parent.mkdir(parents=True)
            core_skill.write_text("---\nname: dup\ndescription: c\n---\nCore\n", encoding="utf-8")

            plugin_dir = src_dir / "plugins" / "pack"
            _write_json(plugin_dir / "plugin.json", {"name": "pack"})
            plug_skill = plugin_dir / "skills" / "dup" / "SKILL.md"
            plug_skill.parent.mkdir(parents=True)
            plug_skill.write_text("---\nname: dup\ndescription: p\n---\nPlug\n", encoding="utf-8")

            with self.assertRaises(rh.ValidationError):
                rh.render_harness(src_dir, harness, schema, home_dir=tmp_path / "home")

    def test_clean_install_and_install_antigravity_in_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            legacy_skill = fake_home / ".gemini/antigravity-cli/skills/stale/SKILL.md"
            legacy_skill.parent.mkdir(parents=True)
            legacy_skill.write_text("legacy", encoding="utf-8")
            stale_current_skill = fake_home / ".gemini/config/skills/stale/SKILL.md"
            stale_current_skill.parent.mkdir(parents=True)
            stale_current_skill.write_text("stale", encoding="utf-8")

            proc = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "clean_install.sh"),
                    "--harness",
                    "antigravity-cli",
                    "--home",
                    str(fake_home),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertFalse((fake_home / ".gemini/antigravity-cli/skills").exists())
            self.assertFalse((fake_home / ".gemini/config/skills/stale/SKILL.md").exists())
            self.assertTrue((fake_home / ".gemini/config/skills/boundary-plan/SKILL.md").is_file())
            self.assertTrue(
                (fake_home / ".gemini/config/plugins/gtd-audit/skills/code-review/SKILL.md").is_file()
            )
            self.assertTrue((fake_home / ".gemini/GEMINI.md").is_file())
            self.assertTrue((fake_home / ".gemini/config/hooks.json").is_file())
            self.assertTrue((fake_home / ".gemini/antigravity-cli/statusline.sh").is_file())
            self.assertTrue((fake_home / ".gemini/antigravity-cli/settings.json").is_file())
            # Repo-local .agents/skills/add-harness must NEVER be copied to $HOME/.agents.
            self.assertFalse((fake_home / ".agents").exists())

    def test_clean_install_and_install_pi_in_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            legacy_skill = fake_home / ".agents/skills/stale/SKILL.md"
            legacy_skill.parent.mkdir(parents=True)
            legacy_skill.write_text("legacy", encoding="utf-8")

            proc = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "clean_install.sh"),
                    "--harness",
                    "pi",
                    "--home",
                    str(fake_home),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertFalse((fake_home / ".agents/skills").exists())
            self.assertTrue((fake_home / ".pi/agent/AGENTS.md").is_file())
            self.assertTrue((fake_home / ".pi/agent/skills/spawn-subagent/SKILL.md").is_file())
            self.assertTrue((fake_home / ".pi/agent/skills/propose-architecture/SKILL.md").is_file())
            self.assertTrue((fake_home / ".pi/agent/extensions/subagent/index.ts").is_file())
            self.assertTrue((fake_home / ".pi/agent/extensions/subagent/agents.ts").is_file())
            self.assertTrue((fake_home / ".pi/agent/extensions/ask-question/index.ts").is_file())
            self.assertTrue((fake_home / ".pi/agent/agents/self.md").is_file())

    def test_render_template_expands_partials_with_indentation_nesting_and_capability_gating(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))
            harness = rh.load_harness(
                _write_json(tmp_path / "demo.json", _minimal_harness_dict("demo")),
                schema,
            )
            partials = {
                "inner": "inner-val via {{tool.read_file}}",
                "outer": "- first-line\n- second-line: {{> inner}}",
                "gated": "needs {{timer.schedule_tool}}",
            }
            template = (
                "---\nname: sample\ndescription: d\n---\n"
                "1. Header\n"
                "   {{> outer}}\n"
                "Inline: {{> inner}}.\n"
                "{{#if cap.timers}}\n"
                "{{> gated}}\n"
                "{{/if}}\n"
            )
            rendered = rh.render_template(
                template, harness, schema, "sample.md", partials=partials
            )
            self.assertIn("   - first-line\n   - second-line: inner-val via `Read`", rendered)
            self.assertIn("Inline: inner-val via `Read`.", rendered)
            self.assertNotIn("needs ", rendered)
            self.assertNotIn("{{>", rendered)

            ungated = "---\nname: sample\ndescription: d\n---\n{{> gated}}\n"
            with self.assertRaises(rh.ValidationError):
                rh.render_template(ungated, harness, schema, "ungated.md", partials=partials)

    def test_render_template_rejects_unknown_cyclic_malformed_and_frontmatter_partials(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))
            harness = rh.load_harness(
                _write_json(tmp_path / "demo.json", _minimal_harness_dict("demo")),
                schema,
            )

            with self.assertRaises(rh.ValidationError):
                rh.render_template("{{> missing}}\n", harness, schema, "missing.md", partials={})

            with self.assertRaises(rh.ValidationError):
                rh.render_template(
                    "{{> a}}\n",
                    harness,
                    schema,
                    "cycle.md",
                    partials={"a": "{{> b}}", "b": "{{> a}}"},
                )

            with self.assertRaises(rh.ValidationError):
                rh.render_template(
                    "{{> self}}\n",
                    harness,
                    schema,
                    "self.md",
                    partials={"self": "{{> self}}"},
                )

            with self.assertRaises(rh.ValidationError):
                rh.render_template(
                    "{{> Bad Name}}\n", harness, schema, "malformed.md", partials={"ok": "body"}
                )

            with self.assertRaises(rh.ValidationError):
                rh.render_template(
                    "---\nname: fm\ndescription: {{> ok}}\n---\nBody\n",
                    harness,
                    schema,
                    "fm.md",
                    partials={"ok": "body"},
                )

    def test_validate_sources_enforces_partial_directory_and_standalone_partial_invariants(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            def _make_base(label: str, body: str = "Body\n") -> Path:
                src_dir = tmp_path / label
                skill_md = src_dir / "skills" / "alpha" / "SKILL.md"
                skill_md.parent.mkdir(parents=True)
                skill_md.write_text(f"---\nname: alpha\ndescription: d\n---\n{body}", encoding="utf-8")
                (src_dir / "partials").mkdir(parents=True)
                return src_dir

            bad_fm = _make_base("bad_fm")
            (bad_fm / "partials" / "p.md").write_text("---\na: b\n---\nBody\n", encoding="utf-8")
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(bad_fm, schema)

            bad_empty = _make_base("bad_empty")
            (bad_empty / "partials" / "p.md").write_text("   \n\n", encoding="utf-8")
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(bad_empty, schema)

            bad_name = _make_base("bad_name")
            (bad_name / "partials" / "BadName.md").write_text("ok\n", encoding="utf-8")
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(bad_name, schema)

            bad_ext = _make_base("bad_ext")
            (bad_ext / "partials" / "note.txt").write_text("ok\n", encoding="utf-8")
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(bad_ext, schema)

            bad_unused = _make_base("bad_unused")
            (bad_unused / "partials" / "unused.md").write_text("{{tool.unknown}}\n", encoding="utf-8")
            with self.assertRaises(rh.ValidationError):
                rh.validate_sources(bad_unused, schema)

            good = _make_base("good", body="{{> valid}}\n")
            (good / "partials" / "valid.md").write_text("Use {{tool.read_file}}.\n", encoding="utf-8")
            rh.validate_sources(good, schema)

    def test_render_harness_and_cli_validate_expand_partials_across_skills_plugins_and_rules(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harnesses_dir = tmp_path / "harnesses"
            schema_path = _write_json(harnesses_dir / "schema.json", _minimal_schema_dict())
            manifest_path = _write_json(
                harnesses_dir / "demo.json",
                _minimal_harness_dict(
                    "demo",
                    plugins_mode="native",
                    plugins_dir="~/.demo/plugins",
                    rules_file="~/.demo/RULES.md",
                ),
            )
            schema = rh.load_schema(schema_path)
            harness = rh.load_harness(manifest_path, schema)

            src_dir = tmp_path / "src"
            (src_dir / "partials").mkdir(parents=True)
            (src_dir / "partials" / "shared.md").write_text(
                "- shared-line-1\n- shared-line-2 via {{tool.read_file}}\n",
                encoding="utf-8",
            )
            core_skill = src_dir / "skills" / "core" / "SKILL.md"
            core_skill.parent.mkdir(parents=True)
            core_skill.write_text(
                "---\nname: core\ndescription: c\n---\n{{> shared}}\n", encoding="utf-8"
            )
            plugin_dir = src_dir / "plugins" / "pack"
            _write_json(plugin_dir / "plugin.json", {"name": "pack"})
            plug_skill = plugin_dir / "skills" / "plug" / "SKILL.md"
            plug_skill.parent.mkdir(parents=True)
            plug_skill.write_text(
                "---\nname: plug\ndescription: p\n---\n{{> shared}}\n", encoding="utf-8"
            )
            rules_md = src_dir / "rules" / "global.md"
            rules_md.parent.mkdir(parents=True)
            rules_md.write_text("1. Rule\n   {{> shared}}\n", encoding="utf-8")

            rc = rh.main(
                [
                    "--src-dir",
                    str(src_dir),
                    "--harnesses-dir",
                    str(harnesses_dir),
                    "--validate",
                ]
            )
            self.assertEqual(rc, 0)

            fake_home = tmp_path / "home"
            rh.render_harness(src_dir, harness, schema, home_dir=fake_home)

            expected = "- shared-line-1\n- shared-line-2 via `Read`"
            core_out = (fake_home / ".demo/skills/core/SKILL.md").read_text(encoding="utf-8")
            plug_out = (fake_home / ".demo/plugins/pack/skills/plug/SKILL.md").read_text(
                encoding="utf-8"
            )
            rules_out = (fake_home / ".demo/RULES.md").read_text(encoding="utf-8")

            self.assertIn(expected, core_out)
            self.assertIn(expected, plug_out)
            self.assertIn(
                "   - shared-line-1\n   - shared-line-2 via `Read`",
                rules_out,
            )
            for out in (core_out, plug_out, rules_out):
                self.assertNotIn("{{>", out)

    def test_render_harness_resolves_reference_paths_to_absolute_installed_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))
            harness = rh.load_harness(
                _write_json(
                    tmp_path / "demo.json",
                    _minimal_harness_dict(
                        "demo",
                        plugins_mode="native",
                        plugins_dir="~/.demo/plugins",
                        rules_file=None,
                    ),
                ),
                schema,
            )

            src_dir = tmp_path / "src"
            alpha_ref = src_dir / "skills" / "alpha" / "references" / "guide.md"
            alpha_ref.parent.mkdir(parents=True)
            alpha_ref.write_text("Guide body.\n", encoding="utf-8")
            (src_dir / "skills" / "alpha" / "SKILL.md").write_text(
                "---\n"
                "name: alpha\n"
                "description: uses references/guide.md\n"
                "---\n"
                "Read `references/guide.md`.\n"
                "Pass `<skill-dir>/references/guide.md`.\n"
                "Glob `references/*.md`.\n"
                "Already `/already/abs/references/guide.md`.\n"
                "Companion `references/companion-only.md`.\n",
                encoding="utf-8",
            )

            plugin_dir = src_dir / "plugins" / "pack"
            _write_json(plugin_dir / "plugin.json", {"name": "pack"})
            beta_local = plugin_dir / "skills" / "beta" / "references" / "local.md"
            beta_local.parent.mkdir(parents=True)
            beta_local.write_text("Local ref.\n", encoding="utf-8")
            (plugin_dir / "skills" / "beta" / "SKILL.md").write_text(
                "---\nname: beta\ndescription: b\n---\nBody.\n", encoding="utf-8"
            )
            (plugin_dir / "skills" / "beta" / "references" / "worker.md").write_text(
                "Cross `../../alpha/references/guide.md` and `references/local.md`.\n",
                encoding="utf-8",
            )

            fake_home = tmp_path / "home"
            rh.render_harness(src_dir, harness, schema, home_dir=fake_home)

            abs_alpha_guide = (fake_home.resolve() / ".demo/skills/alpha/references/guide.md").as_posix()
            abs_beta_local = (
                fake_home.resolve() / ".demo/plugins/pack/skills/beta/references/local.md"
            ).as_posix()

            alpha_out = (fake_home / ".demo/skills/alpha/SKILL.md").read_text(encoding="utf-8")
            beta_worker_out = (
                fake_home / ".demo/plugins/pack/skills/beta/references/worker.md"
            ).read_text(encoding="utf-8")

            self.assertIn("description: uses references/guide.md", alpha_out)
            self.assertIn(f"Read `{abs_alpha_guide}`.", alpha_out)
            self.assertIn(f"Pass `{abs_alpha_guide}`.", alpha_out)
            self.assertNotIn("<skill-dir>/references/", alpha_out)
            self.assertIn("Glob `references/*.md`.", alpha_out)
            self.assertIn("Already `/already/abs/references/guide.md`.", alpha_out)
            self.assertIn("Companion `references/companion-only.md`.", alpha_out)
            self.assertIn(
                f"Cross `{abs_alpha_guide}` and `{abs_beta_local}`.", beta_worker_out
            )
            self.assertNotIn("../../alpha/", beta_worker_out)

    def test_validate_sources_rejects_broken_explicit_reference_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            schema = rh.load_schema(_write_json(tmp_path / "schema.json", _minimal_schema_dict()))

            for label, body in (
                ("missing_local", "Read `<skill-dir>/references/missing.md`.\n"),
                ("missing_skill", "Read `../../unknown-skill/references/a.md`.\n"),
                ("missing_cross_file", "Read `../../alpha/references/missing.md`.\n"),
            ):
                src_dir = tmp_path / label
                skill_md = src_dir / "skills" / "alpha" / "SKILL.md"
                skill_md.parent.mkdir(parents=True)
                skill_md.write_text(
                    f"---\nname: alpha\ndescription: d\n---\n{body}", encoding="utf-8"
                )
                with self.assertRaises(rh.ValidationError, msg=label):
                    rh.validate_sources(src_dir, schema)


if __name__ == "__main__":
    unittest.main()
