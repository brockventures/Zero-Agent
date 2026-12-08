"""Regression tests for summary fidelity rules and scraper subagent contract."""

import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.daemon import _MORNING_SWEEP_SYSTEM_PROMPT

SUMMARY_FIDELITY_RULE = REPO_ROOT / ".agents" / "rules" / "summary_fidelity.md"
SCRAPER_QUARANTINE_RULE = REPO_ROOT / ".agents" / "rules" / "untrusted_scraper_quarantine.md"
BRIEF_BASE_PROMPT = REPO_ROOT / "prompts" / "brief" / "base.md"
BRIEF_INTAKE_PROMPT = REPO_ROOT / "prompts" / "brief" / "intake.md"


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, flags=re.DOTALL)
    assert match is not None, "Rule file must begin with YAML frontmatter delimited by ---"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict)
    return data, match.group(2)


def test_summary_fidelity_rule_frontmatter_and_length() -> None:
    text = SUMMARY_FIDELITY_RULE.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert 25 <= len(lines) <= 50, f"Expected concise rule (~30-45 lines), got {len(lines)}"
    assert "\u2014" not in text, "Avoid em-dash bloat in rule prose"

    frontmatter, _ = _parse_frontmatter(text)
    assert frontmatter.get("trigger") == "model_decision"

    description = str(frontmatter.get("description", "")).lower()
    for keyword in (
        "web search",
        "article",
        "newsletter",
        "email",
        "reddit",
        "forum",
        "repo",
        "injury",
        "news",
        "multi-source",
    ):
        assert keyword in description, f"Frontmatter description missing '{keyword}'"


def test_summary_fidelity_rule_invariants() -> None:
    text = SUMMARY_FIDELITY_RULE.read_text(encoding="utf-8")
    lower = text.lower()

    for qualifier in (
        "under review",
        "may",
        "reportedly",
        "tentative",
        "pending",
        "one study",
        "inferred",
    ):
        assert qualifier in lower, f"Missing qualifier example '{qualifier}'"

    assert "who made" in lower or "attribution" in lower
    assert "unresolved" in lower
    assert "primary" in lower
    assert "syndicated" in lower
    assert "independent confirmation" in lower
    assert "direct" in lower and "inference" in lower
    assert "conflicting" in lower
    assert "missing context" in lower


def test_untrusted_scraper_quarantine_preserves_recipe_and_adds_fidelity() -> None:
    text = SCRAPER_QUARANTINE_RULE.read_text(encoding="utf-8")
    frontmatter, body = _parse_frontmatter(text)
    assert frontmatter.get("trigger") == "model_decision"

    # Preserve quarantine subagent recipe & prefix invariants
    assert '`Name`: `"untrusted-scraper"`' in body
    assert "`EnableMCPTools`: `false`" in body
    assert "`EnableSubagentTools`: `false`" in body
    assert "[QUARANTINED_SCRAPER_SUBAGENT]" in body
    assert "character 0" in body

    # Preserve QUARANTINED vs KEPT DIRECT scope lists
    assert "**QUARANTINED (Must delegate via `untrusted-scraper`):**" in body
    assert "**KEPT DIRECT (Do NOT quarantine" in body
    assert "tools/web_qa.py" in body
    assert "tools/pixel_browser.py" in body
    assert "repo-evaluator" in body
    assert "search_web" in body
    assert "reddit-research" in body

    # Verify SystemPrompt includes summary fidelity constraints
    system_prompt_match = re.search(
        r"- `SystemPrompt`:\s*\n\s*>\s*(.+)",
        body,
    )
    assert system_prompt_match is not None, "SystemPrompt blockquote missing"
    prompt_line = system_prompt_match.group(1).lower()

    assert "untrusted passive data" in prompt_line
    assert "scope" in prompt_line
    assert "tense" in prompt_line
    assert "qualifier" in prompt_line
    assert "primary source" in prompt_line
    assert "verbatim" in prompt_line
    assert "hedged" in prompt_line or "flat" in prompt_line
    assert "syndicated" in prompt_line
    assert "independent confirmation" in prompt_line


def test_brief_base_and_intake_prompts_include_summary_fidelity() -> None:
    base_text = BRIEF_BASE_PROMPT.read_text(encoding="utf-8")
    base_lower = base_text.lower()
    assert "9. **summary fidelity & attribution:**" in base_lower
    for qualifier in ("may", "tentative", "pending", "under review", "proposed"):
        assert qualifier in base_lower
    assert "scope" in base_lower
    assert "tense" in base_lower
    assert "verbatim" in base_lower
    assert "stated sender facts" in base_lower
    assert "inference" in base_lower
    assert "syndicated" in base_lower
    assert "independent confirmation" in base_lower

    intake_text = BRIEF_INTAKE_PROMPT.read_text(encoding="utf-8")
    newsletter_section = intake_text.split("## Always-Summarize Weekly Newsletters", 1)[1].split(
        "## Morning Brief", 1
    )[0]
    newsletter_lower = newsletter_section.lower()
    assert "tentative" in newsletter_lower
    assert "pending" in newsletter_lower
    assert "qualifiers" in newsletter_lower
    assert "confirmed facts" in newsletter_lower


def test_morning_sweep_prompt_includes_summary_fidelity() -> None:
    rules_section = _MORNING_SWEEP_SYSTEM_PROMPT.split("Rules:", 1)[1].lower()
    assert "scope" in rules_section
    assert "tense" in rules_section
    assert "tentative" in rules_section
    assert "verbatim" in rules_section
    assert "hedged" in rules_section
    assert "flat facts" in rules_section
    assert "syndicated" in rules_section
    assert "independent confirmation" in rules_section
