"""Regression tests for summary fidelity rules and scraper subagent contract."""

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SUMMARY_FIDELITY_RULE = REPO_ROOT / ".agents" / "rules" / "summary_fidelity.md"
SCRAPER_QUARANTINE_RULE = REPO_ROOT / ".agents" / "rules" / "untrusted_scraper_quarantine.md"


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
