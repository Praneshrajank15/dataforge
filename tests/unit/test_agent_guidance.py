"""Regression coverage for project instruction discovery and recovery routing."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".agents" / "skills" / "dataforge-verify" / "SKILL.md"

RECOVERY_ROWS = {
    "Exact approved CSV batch": ("Batch digest", "dataforge undo-batch <digest>"),
    "Ordinary repair transaction": ("Transaction ID", "dataforge revert <txn-id>"),
}


def recovery_rows(markdown: str) -> dict[str, tuple[str, str]]:
    """Read the receipt and recovery columns from the skill's routing table."""
    rows = re.findall(
        r"^\| ([^|]+?) \| [^|]+ \| ([^|]+?) \| `([^`]+)` \|$",
        markdown,
        re.MULTILINE,
    )
    return {workflow: (receipt, command) for workflow, receipt, command in rows}


class TestAgentGuidance(unittest.TestCase):
    def test_checkout_entry_points_reach_one_guide(self) -> None:
        root = REPO / "AGENTS.md"
        claude = (REPO / "CLAUDE.md").read_text(encoding="utf-8")
        cursor = (REPO / ".cursor" / "rules" / "project-startup.mdc").read_text(
            encoding="utf-8",
        )

        self.assertIn("@AGENTS.md", claude.splitlines())
        gemini = (REPO / "GEMINI.md").read_text(encoding="utf-8")
        self.assertIn("@./AGENTS.md", gemini.splitlines())
        copilot = (REPO / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
        self.assertIn("(../AGENTS.md)", copilot)
        _, frontmatter, body = cursor.split("---", maxsplit=2)
        self.assertIn("alwaysApply: true", frontmatter.strip().splitlines())
        self.assertIn("(../../AGENTS.md)", body)

        guidance = root.read_text(encoding="utf-8")
        for target in ("docs/agent-guidance.md", SKILL.relative_to(REPO).as_posix()):
            self.assertIn(f"({target})", guidance)
            self.assertTrue((REPO / target).is_file(), target)

    def test_local_supplement_remains_optional_and_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            empty_excludes = Path(temp) / "excludes"
            empty_excludes.touch()
            status = subprocess.run(
                [
                    "git", "-c", f"core.excludesFile={empty_excludes}",
                    "check-ignore", "--verbose", "DATAFORGE.local.md",
                ],
                capture_output=True,
                text=True,
                cwd=REPO,
                check=True,
            )
        self.assertTrue(status.stdout.startswith(".gitignore:"), status.stdout)
        guidance = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("git rev-parse --path-format=absolute --git-common-dir", guidance)

    def test_skill_routes_both_undo_receipts(self) -> None:
        self.assertEqual(recovery_rows(SKILL.read_text(encoding="utf-8")), RECOVERY_ROWS)

    def test_recovery_route_rejects_using_revert_for_a_batch(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")
        stale = skill.replace("dataforge undo-batch <digest>", "dataforge revert <txn-id>")
        self.assertNotEqual(recovery_rows(stale), RECOVERY_ROWS)


if __name__ == "__main__":
    unittest.main()
