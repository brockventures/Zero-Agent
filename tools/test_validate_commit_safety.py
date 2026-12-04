"""Unit tests for tools/validate_commit_safety.py rules budget enforcement."""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

from tools import validate_commit_safety


class TestValidateRulesBudget(unittest.TestCase):
    """Verify always-on rules budget counting, conditional exclusion, and main() failure."""

    def _write(self, base: Path, rel_path: str, content: str) -> None:
        target = base / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def test_under_cap_passes_and_sorts_breakdown(self) -> None:
        """Always-on files under max_chars pass and return descending size breakdown."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gemini = "g" * 100
            always_rule = "---\ntrigger: always_on\n---\n" + ("a" * 200)
            plain_rule = "p" * 150

            self._write(root, "GEMINI.md", gemini)
            self._write(root, ".agents/rules/always.md", always_rule)
            self._write(root, ".agents/rules/plain.md", plain_rule)

            expected_total = len(gemini) + len(always_rule) + len(plain_rule)
            ok, total, breakdown = validate_commit_safety.validate_rules_budget(
                root, max_chars=expected_total + 10
            )

            self.assertTrue(ok)
            self.assertEqual(total, expected_total)
            self.assertEqual(
                breakdown,
                [
                    (".agents/rules/always.md", len(always_rule)),
                    (".agents/rules/plain.md", len(plain_rule)),
                    ("GEMINI.md", len(gemini)),
                ],
            )

    def test_exact_cap_passes(self) -> None:
        """Exact character match against max_chars passes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gemini = "x" * 250
            self._write(root, "GEMINI.md", gemini)

            ok, total, breakdown = validate_commit_safety.validate_rules_budget(
                root, max_chars=250
            )

            self.assertTrue(ok)
            self.assertEqual(total, 250)
            self.assertEqual(breakdown, [("GEMINI.md", 250)])

    def test_over_cap_fails_with_breakdown(self) -> None:
        """Exceeding max_chars returns False with largest always-on files first."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gemini = "g" * 300
            big_rule = "---\ntrigger: always_on\n---\n" + ("b" * 400)
            small_rule = "s" * 100

            self._write(root, "GEMINI.md", gemini)
            self._write(root, ".agents/rules/big.md", big_rule)
            self._write(root, ".agents/rules/small.md", small_rule)

            ok, total, breakdown = validate_commit_safety.validate_rules_budget(
                root, max_chars=500
            )

            self.assertFalse(ok)
            self.assertEqual(total, len(gemini) + len(big_rule) + len(small_rule))
            self.assertEqual(breakdown[0][0], ".agents/rules/big.md")
            self.assertEqual(breakdown[1][0], "GEMINI.md")
            self.assertEqual(breakdown[2][0], ".agents/rules/small.md")

    def test_conditional_rules_excluded(self) -> None:
        """Files with trigger: model_decision or alwaysApply: false are excluded."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gemini = "g" * 100
            always_rule = "---\ntrigger: always_on\n---\n" + ("a" * 120)
            model_decision_rule = (
                "---\ntrigger: model_decision\ndescription: >-\n  Only when needed.\n---\n"
                + ("m" * 5000)
            )
            always_apply_false_rule = "---\nalwaysApply: false\n---\n" + ("f" * 5000)
            body_mention_rule = (
                "---\ntrigger: always_on\n---\n"
                "Example frontmatter: trigger: model_decision and alwaysApply: false\n"
            )

            self._write(root, "GEMINI.md", gemini)
            self._write(root, ".agents/rules/always.md", always_rule)
            self._write(root, ".agents/rules/conditional_trigger.md", model_decision_rule)
            self._write(root, ".agents/rules/conditional_apply.md", always_apply_false_rule)
            self._write(root, ".agents/rules/body_mention.md", body_mention_rule)

            expected_total = len(gemini) + len(always_rule) + len(body_mention_rule)
            ok, total, breakdown = validate_commit_safety.validate_rules_budget(
                root, max_chars=1000
            )

            self.assertTrue(ok)
            self.assertEqual(total, expected_total)
            included_paths = {path for path, _ in breakdown}
            self.assertEqual(
                included_paths,
                {"GEMINI.md", ".agents/rules/always.md", ".agents/rules/body_mention.md"},
            )

    def test_main_rejects_commit_when_budget_exceeded(self) -> None:
        """main() exits 1 and prints largest always-on files when 45k budget is exceeded."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "GEMINI.md", "g" * 5000)
            self._write(root, ".agents/rules/huge.md", "h" * 41000)

            stderr_buf = io.StringIO()
            with (
                mock.patch.object(validate_commit_safety, "REPO_PATH", str(root)),
                mock.patch.object(validate_commit_safety, "get_staged_diff", return_value=""),
                mock.patch.object(
                    validate_commit_safety, "get_staged_python_files", return_value=[]
                ),
                redirect_stderr(stderr_buf),
                self.assertRaises(SystemExit) as ctx,
            ):
                validate_commit_safety.main()

            self.assertEqual(ctx.exception.code, 1)
            output = stderr_buf.getvalue()
            self.assertIn("BUDGET EXCEEDED", output)
            self.assertIn(".agents/rules/huge.md", output)
            self.assertIn("GEMINI.md", output)

    def test_current_repo_within_budget(self) -> None:
        """The active worktree always-on rules remain under the 45,000-character cap."""
        repo_root = Path(__file__).resolve().parent.parent
        ok, total, breakdown = validate_commit_safety.validate_rules_budget(repo_root)
        self.assertTrue(ok, f"Rules budget exceeded: {total} chars ({breakdown})")


if __name__ == "__main__":
    unittest.main()
