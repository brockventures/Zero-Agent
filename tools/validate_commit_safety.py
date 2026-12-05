#!/usr/bin/env python3
"""
Zero Pre-Commit Security, PII, AST & Safety Validator
1. Scans staged git diffs and files to block accidental commits of private IPs,
   custom ports, credentials, API tokens, and personal PII.
2. Validates Python syntax and AST scoping (detects module shadowing in exception handlers).
3. Executes automated unit tests for formatting, titling, and bridge safety.
"""

import ast
import json
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Baseline generic security detection rules (no literal private tokens/PII stored in code)
BASE_SECURITY_RULES = [
    # Private IPs & Network Infrastructure
    (r"\b192\.168\.1\.\d{1,3}\b", "Private Homelab IP (192.168.1.x)"),
    (r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "Private Subnet IP (10.x.x.x)"),
    (r"\b172\.(1[6-9]|2[0-9]|3[0-1])\.\d{1,3}\.\d{1,3}\b", "Private Docker/Subnet IP (172.16-31.x.x)"),
    (r"\bBrock@" + r"192\.", "Private NAS SSH User/Host string"),
    (r"\x2fvolume1\x2f(docker|data)", "Synology NAS Volume Path"),

    # Tokens & Secrets
    (r"GOCSPX-[A-Za-z0-9_-]{28}", "Google OAuth Client Secret"),
    (r"1//0[A-Za-z0-9_-]{20,}", "Google OAuth Refresh Token"),
    (r"ya29\.[A-Za-z0-9_-]{20,}", "Google OAuth Access Token"),
    (r"\b[A-Za-z0-9_-]{24,26}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,38}\b", "Discord Bot Token"),
    (r"-----BEGIN (OPENSSH|RSA|EC|DSA) PRIVATE KEY-----", "SSH Private Key"),
]

def load_security_rules() -> list[tuple[str, str]]:
    rules = list(BASE_SECURITY_RULES)
    pii_path = Path(os.environ.get("ZERO_PII_RULES_PATH", "/secrets/pii_rules.json"))
    if pii_path.exists():
        try:
            data = json.loads(pii_path.read_text(encoding="utf-8"))
            for pat, desc in data.get("security_rules", []):
                rules.append((pat, desc))
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            print(f"Warning: failed to load PII rules from {pii_path}: {exc}", file=sys.stderr)
    return rules

SECURITY_RULES = load_security_rules()

DANGEROUS_SHADOWED_NAMES = {
    "re", "json", "os", "sys", "time", "asyncio", "discord", "uuid", "signal"
}

def _resolve_repo_path() -> str:
    if len(sys.argv) > 1 and Path(sys.argv[1]).is_dir():
        return sys.argv[1]
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "/workspace"


REPO_PATH = _resolve_repo_path()

def get_staged_diff() -> str:
    """Retrieve the unified git diff of all staged changes."""
    try:
        res = subprocess.run(
            ["git", "-C", REPO_PATH, "diff", "--cached", "--unified=0"],
            capture_output=True,
            text=True,
            check=True
        )
        return res.stdout
    except (subprocess.SubprocessError, OSError) as e:
        print(f"❌ Error getting staged git diff: {e}", file=sys.stderr)
        return ""

def get_staged_python_files() -> list[str]:
    """Retrieve all staged python files."""
    try:
        res = subprocess.run(
            ["git", "-C", REPO_PATH, "diff", "--cached", "--name-only"],
            capture_output=True,
            text=True,
            check=True
        )
        files = [f.strip() for f in res.stdout.splitlines() if f.strip().endswith(".py")]
        return files
    except (subprocess.SubprocessError, OSError):
        return []

def validate_python_file(rel_path: str) -> list[str]:
    """Compile and AST-check a python file for syntax errors and module shadowing."""
    full_path = Path(REPO_PATH) / rel_path
    if not full_path.exists():
        return []

    errors = []
    try:
        py_compile.compile(str(full_path), doraise=True)
    except py_compile.PyCompileError as pe:
        errors.append(f"Syntax/Compilation Error: {pe}")
        return errors

    try:
        with open(full_path, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=str(full_path))

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.ExceptHandler)
                        and child.name
                        and child.name in DANGEROUS_SHADOWED_NAMES
                    ):
                        errors.append(
                            f"Line {child.lineno}: ExceptHandler shadows critical module '{child.name}' inside function '{node.name}'"
                        )
    except (OSError, SyntaxError, ValueError) as e:
        errors.append(f"AST Parse Error: {e}")

    return errors

def run_automated_tests() -> list[str]:
    """Run regression unit test scripts."""
    base = Path(REPO_PATH) / "tools"
    test_scripts = [
        str(base / "test_bridge_safety.py"),
        str(base / "test_formatter.py"),
        str(base / "test_enhanced_title.py"),
        str(base / "test_latex_cleaner.py"),
        str(base / "test_title.py"),
        str(base / "test_agents_file_size.py"),
    ]
    failures = []
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(Path(REPO_PATH).resolve())
    for test_script in test_scripts:
        if os.path.exists(test_script):
            res = subprocess.run(
                [sys.executable, test_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                check=False,
            )
            if res.returncode != 0:
                failures.append(f"Unit test failed: {os.path.basename(test_script)}\n{res.stderr.strip() or res.stdout.strip()}")
    return failures

def _extract_frontmatter(content: str) -> str | None:
    """Return the YAML frontmatter block if the markdown file begins with '---'."""
    lines = content.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx])
    return None


def _is_conditional_rule(content: str) -> bool:
    """Return True if frontmatter marks the rule as conditional/non-always-on."""
    frontmatter = _extract_frontmatter(content)
    if frontmatter is None:
        return False
    if re.search(
        r"^\s*trigger\s*:\s*['\"]?model_decision['\"]?\s*(?:#.*)?$",
        frontmatter,
        re.MULTILINE,
    ):
        return True
    return bool(
        re.search(
            r"^\s*alwaysApply\s*:\s*['\"]?false['\"]?\s*(?:#.*)?$",
            frontmatter,
            re.MULTILINE | re.IGNORECASE,
        )
    )


def validate_rules_budget(
    repo_root: Path = Path("/workspace"),
    max_chars: int = 60000,
) -> tuple[bool, int, list[tuple[str, int]]]:
    """Sum chars of GEMINI.md and always-on .agents/rules/*.md files against max_chars."""
    file_sizes: list[tuple[str, int]] = []

    gemini_path = repo_root / "GEMINI.md"
    if gemini_path.is_file():
        content = gemini_path.read_text(encoding="utf-8")
        file_sizes.append(("GEMINI.md", len(content)))

    rules_dir = repo_root / ".agents" / "rules"
    if rules_dir.is_dir():
        for rule_path in sorted(rules_dir.glob("*.md")):
            if not rule_path.is_file():
                continue
            content = rule_path.read_text(encoding="utf-8")
            if _is_conditional_rule(content):
                continue
            rel_path = rule_path.relative_to(repo_root).as_posix()
            file_sizes.append((rel_path, len(content)))

    file_sizes.sort(key=lambda item: (-item[1], item[0]))
    total_chars = sum(size for _, size in file_sizes)
    return (total_chars <= max_chars, total_chars, file_sizes)


def main():
    diff_text = get_staged_diff()
    staged_py_files = get_staged_python_files()

    violations = []
    current_file = "Unknown"

    if diff_text:
        for line in diff_text.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:]
                continue

            if line.startswith("+") and not line.startswith("+++"):
                content = line[1:]
                for pattern, desc in SECURITY_RULES:
                    if re.search(pattern, content, re.IGNORECASE):
                        violations.append((current_file, desc, content.strip()))

    if violations:
        print("\n" + "="*80, file=sys.stderr)
        print("🚨 COMMIT REJECTED BY ZERO PRE-COMMIT SECURITY VALIDATOR", file=sys.stderr)
        print("="*80, file=sys.stderr)
        print(f"Found {len(violations)} security / PII violation(s) in staged changes:\n", file=sys.stderr)
        for file_path, desc, snippet in violations:
            print(f"  • File: {file_path}", file=sys.stderr)
            print(f"    Issue:   {desc}", file=sys.stderr)
            print(f"    Snippet: {snippet[:120]}...", file=sys.stderr)
            print("-" * 80, file=sys.stderr)
        print("\nAction Required: Remove secrets/PII, use environment variables, and re-stage.", file=sys.stderr)
        print("="*80 + "\n", file=sys.stderr)
        sys.exit(1)

    ast_errors = []
    for py_file in staged_py_files:
        errs = validate_python_file(py_file)
        if errs:
            ast_errors.extend([(py_file, e) for e in errs])

    if ast_errors:
        print("\n" + "="*80, file=sys.stderr)
        print("🚨 COMMIT REJECTED: PYTHON SYNTAX / AST SCOPING ERRORS DETECTED", file=sys.stderr)
        print("="*80, file=sys.stderr)
        for py_file, err in ast_errors:
            print(f"  • {py_file}: {err}", file=sys.stderr)
        print("="*80 + "\n", file=sys.stderr)
        sys.exit(1)

    budget_ok, total_chars, file_breakdown = validate_rules_budget(Path(REPO_PATH))
    if not budget_ok:
        print("\n" + "=" * 80, file=sys.stderr)
        print("🚨 COMMIT REJECTED: ALWAYS-ON RULES CHARACTER BUDGET EXCEEDED", file=sys.stderr)
        print("=" * 80, file=sys.stderr)
        print(
            f"Always-on GEMINI.md + .agents/rules/*.md total {total_chars:,} chars "
            "(ceiling: 60,000 chars).\nLargest always-on files:",
            file=sys.stderr,
        )
        for rel_path, char_count in file_breakdown:
            print(f"  • {rel_path}: {char_count:,} chars", file=sys.stderr)
        print(
            "\nAction Required: Trim always-on rules or convert niche rules to "
            "`trigger: model_decision`.",
            file=sys.stderr,
        )
        print("=" * 80 + "\n", file=sys.stderr)
        sys.exit(1)

    test_failures = run_automated_tests()
    if test_failures:
        print("\n" + "="*80, file=sys.stderr)
        print("🚨 COMMIT REJECTED: UNIT TESTS FAILED", file=sys.stderr)
        print("="*80, file=sys.stderr)
        for fail in test_failures:
            print(f"  • {fail}", file=sys.stderr)
        print("="*80 + "\n", file=sys.stderr)
        sys.exit(1)

    print("✅ Pre-commit validation passed: No secrets, clean AST scope, rules within budget, all unit tests green.")
    sys.exit(0)

if __name__ == "__main__":
    main()
