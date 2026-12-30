import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src" / "skills" / "shipyard" / "scripts"))

import common  # noqa: E402


class TestCommonHelpers(unittest.TestCase):
    def test_parse_simple_yaml_nested_and_same_indent_lists_and_block_scalars(self) -> None:
        sample = """
language: vi
git:
  protected_branches:
  - main
  - release
notes: |
  first line
  second line
summary: >
  folded
  text
"""
        parsed = common.parse_simple_yaml(sample)
        self.assertEqual(parsed["language"], "vi")
        self.assertEqual(parsed["git"]["protected_branches"], ["main", "release"])
        self.assertEqual(parsed["notes"], "first line\nsecond line")
        self.assertEqual(parsed["summary"], "folded text")

    def test_deep_merge(self) -> None:
        base = {"a": 1, "nested": {"x": 10, "y": 20}}
        override = {"nested": {"y": 99, "z": 30}}
        merged = common.deep_merge(base, override)
        self.assertEqual(merged, {"a": 1, "nested": {"x": 10, "y": 99, "z": 30}})
        self.assertEqual(base["nested"]["y"], 20)

    def test_compact_json_and_template_section(self) -> None:
        s = common.compact_json({"a": 1, "b": [2, 3]})
        self.assertEqual(s, '{"a":1,"b":[2,3]}')
        prd_section = common.read_template_section("1.")
        self.assertIn("PRD / Feature Spec", prd_section)
        self.assertNotIn("UX Specification:", prd_section)

    def test_language_instruction(self) -> None:
        self.assertEqual(common.language_instruction({"language": "en"}), "")
        self.assertIn("vi", common.language_instruction({"language": "vi"}))

    def test_resolve_budget_rejects_non_positive_multiplier(self) -> None:
        cfg = {"budgets": {"build": {"max_tokens": 1000, "max_agents": 4, "max_seconds": 60}}}
        with self.assertRaises(ValueError):
            common.resolve_budget(cfg, "build", {"budget_multiplier": 0})
        scaled = common.resolve_budget(cfg, "build", {"budget_multiplier": 1.5})
        self.assertEqual(scaled["max_tokens"], 1500)

    def test_validate_task_dag_handles_out_of_order_waves(self) -> None:
        dag = {
            "waves": [
                {
                    "wave": 2,
                    "tasks": [{"id": "T2", "depends_on": ["T1"]}],
                },
                {
                    "wave": 1,
                    "tasks": [{"id": "T1", "depends_on": []}],
                },
            ]
        }
        self.assertEqual(common.validate_task_dag(dag), [])

        bad_dag = {
            "waves": [
                {"wave": 1, "tasks": [{"id": "T1", "depends_on": ["T2"]}]},
                {"wave": 2, "tasks": [{"id": "T2", "depends_on": []}]},
            ]
        }
        self.assertTrue(common.validate_task_dag(bad_dag))

    def test_summarize_rejection_history_trims_payload(self) -> None:
        long_text = "x" * 1000
        history = [
            {
                "cycle": 1,
                "summary": long_text,
                "blocking_issues": [
                    {
                        "severity": "HIGH",
                        "file": "a.py",
                        "line": "10",
                        "issue": long_text,
                        "required_fix": long_text,
                    }
                ],
            }
        ]
        trimmed = common.summarize_rejection_history(history)
        self.assertLessEqual(len(trimmed[0]["summary"]), 300)
        self.assertLessEqual(len(trimmed[0]["blocking_issues"][0]["issue"]), 240)

    def test_run_commands_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ok = common.run_commands_check(tmp, [f"{sys.executable} -c 'print(123)'"])
            self.assertTrue(ok["passed"])
            bad = common.run_commands_check(tmp, [f"{sys.executable} -c 'import sys; sys.exit(2)'"])
            self.assertFalse(bad["passed"])
            self.assertEqual(bad["results"][0]["exit_code"], 2)

    def test_cmd_init_guards_existing_active_run_and_gate_finish_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            common.git_run(repo, ["init", "-b", "main"])
            common.git_run(repo, ["config", "user.email", "test@example.com"])
            common.git_run(repo, ["config", "user.name", "Test"])
            init_args = argparse.Namespace(
                repo=str(repo),
                track="feature",
                goal="Add health endpoint",
                ui="false",
                greenfield="true",
                clarifications_json="{}",
                force=False,
            )
            res = common.cmd_init(init_args)
            run_id = res["run_id"]
            self.assertTrue(res["safety_hook_armed"])

            # Second init without --force must fail cleanly
            with self.assertRaises(RuntimeError):
                common.cmd_init(init_args)

            # Pause disarms .active
            pause_res = common.cmd_gate(
                argparse.Namespace(
                    repo=str(repo),
                    run_id=run_id,
                    gate="gate_1_spec_and_plan",
                    decision="pause",
                    feedback="",
                )
            )
            self.assertEqual(pause_res["status"], "paused")
            self.assertFalse(common.active_marker_path(repo).is_file())

            # Arm and finish
            common.cmd_arm(argparse.Namespace(repo=str(repo), run_id=run_id))
            fin = common.cmd_finish(argparse.Namespace(repo=str(repo), run_id=run_id, outcome="approved"))
            self.assertEqual(fin["status"], "approved")
            self.assertFalse(common.active_marker_path(repo).is_file())

            state = json.loads((Path(res["run_dir"]) / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "approved")


if __name__ == "__main__":
    unittest.main()
