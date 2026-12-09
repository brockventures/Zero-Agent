"""Unit tests for FORGE retry guards: per-pass attempt ledger and regression/stall loop breaker."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools import forge


def _seed_build_and_chunk(
    db_path: Path,
    *,
    build_id: str = "fg-test-retry-guards",
    chunk_id: str = "fg-test-retry-guards-c0",
    chunk_status: str = "running",
    last_error: str = "",
    attempt_ledger: list[dict] | None = None,
) -> None:
    forge.init_forge_db(db_path)
    now = time.time()
    with forge.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, origin_channel_id, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (build_id, "Retry Guards Test", "Test attempt ledger", "/workspace", 2, 123456, "running", now, now),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json, instructions,
                verification_cmd, status, attempt_count, last_error, attempt_ledger_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chunk_id,
                build_id,
                0,
                "Chunk 1",
                json.dumps(["tools/forge.py"]),
                "Implement retry guards.",
                "pytest tools/test_forge_retry_guards.py",
                chunk_status,
                len(attempt_ledger or []),
                last_error,
                json.dumps(attempt_ledger or []),
            ),
        )


def test_init_forge_db_creates_and_migrates_attempt_ledger_json(tmp_path: Path) -> None:
    fresh_db = tmp_path / "fresh.db"
    forge.init_forge_db(fresh_db)
    with sqlite3.connect(fresh_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(forge_chunks)").fetchall()}
    assert "attempt_ledger_json" in cols

    # Simulate a legacy DB missing attempt_ledger_json
    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE forge_chunks (
                id TEXT PRIMARY KEY,
                build_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                instructions TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            )
            """
        )
    forge.init_forge_db(legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        legacy_cols = {row[1] for row in conn.execute("PRAGMA table_info(forge_chunks)").fetchall()}
    assert "attempt_ledger_json" in legacy_cols


def test_extract_failure_signatures_pytest_dedup_and_sorted() -> None:
    output = """
    tests/test_alpha.py::test_zebra FAILED [ 50%]
    tests/test_alpha.py::test_beta FAILED [100%]
    ========================= short test summary info =========================
    FAILED tests/test_alpha.py::test_zebra - AssertionError: expected 1
    FAILED tests/test_alpha.py::test_beta - ValueError: bad input
    """
    sigs = forge.extract_failure_signatures(output)
    assert sigs == [
        "pytest:tests/test_alpha.py::test_beta",
        "pytest:tests/test_alpha.py::test_zebra",
    ]


def test_extract_failure_signatures_unittest_and_go() -> None:
    unittest_out = """
    FAIL: test_parse_header (tests.test_parser.ParserTests)
    ERROR: test_timeout (tests.test_parser.ParserTests)
    """
    assert forge.extract_failure_signatures(unittest_out) == [
        "unittest:test_parse_header (tests.test_parser.ParserTests)",
        "unittest:test_timeout (tests.test_parser.ParserTests)",
    ]

    go_out = """
    --- FAIL: TestRouterDispatch (0.02s)
        --- FAIL: TestRouterDispatch/invalid_method (0.00s)
    FAIL
    """
    assert forge.extract_failure_signatures(go_out) == [
        "go:TestRouterDispatch",
        "go:TestRouterDispatch/invalid_method",
    ]


def test_extract_failure_signatures_linters_ruff_mypy_eslint() -> None:
    ruff_out = """
    tools/forge.py:120:5: F401 `os` imported but unused
    tools/forge.py:145:89: E501 Line too long (130 > 120)
    F841 [*] Local variable `x` is assigned to but never used
      --> tools/helper.py:42:5
    """
    assert forge.extract_failure_signatures(ruff_out) == [
        "lint:tools/forge.py:E501",
        "lint:tools/forge.py:F401",
        "lint:tools/helper.py:F841",
    ]

    mypy_out = 'tools/forge.py:99: error: Incompatible return value type (got "int", expected "str")  [return-value]'
    assert forge.extract_failure_signatures(mypy_out) == [
        "mypy:tools/forge.py:return-value",
    ]

    eslint_out = """
    src/App.tsx
      14:7  error  'unused' is assigned a value but never used  @typescript-eslint/no-unused-vars
    src/util.ts:22:3: error Unexpected var, use let or const instead no-var
    """
    assert forge.extract_failure_signatures(eslint_out) == [
        "eslint:src/App.tsx:@typescript-eslint/no-unused-vars",
        "eslint:src/util.ts:no-var",
    ]


def test_extract_failure_signatures_fallback_strips_hex_and_line_numbers() -> None:
    err1 = "RuntimeError: object at 0x7f1a2b3c4d5e failed in tools/app.py:142:9 on line 88"
    err2 = "RuntimeError: object at 0xdeadbeef0001 failed in tools/app.py:299:3 on line 104"
    sigs1 = forge.extract_failure_signatures(err1)
    sigs2 = forge.extract_failure_signatures(err2)
    assert len(sigs1) == 1
    assert sigs1 == sigs2
    assert "0xADDR" in sigs1[0]
    assert "0x7f1a2b3c4d5e" not in sigs1[0]
    assert ":142" not in sigs1[0]
    assert forge.extract_failure_signatures("   \n  ") == []


def test_build_attempt_ledger_entry_and_format_lines() -> None:
    long_err = "AssertionError: " + ("x" * 260)
    entry = forge.build_attempt_ledger_entry(
        attempt=1,
        model="gemini-4-neon-medium",
        diff_stat="2 files changed, 34 insertions(+), 12 deletions(-)",
        err_out=long_err,
    )
    assert entry["attempt"] == 1
    assert entry["model"] == "gemini-4-neon-medium"
    assert entry["changed"] == "+34/-12"
    assert len(entry["failed"]) <= 200
    assert entry["failed"].endswith("...")
    assert entry["outcome"] == "failed"

    no_diff_entry = forge.build_attempt_ledger_entry(
        attempt=2,
        model="gemini-4-neon-high",
        diff_stat="",
        err_out="FAILED tests/test_x.py::test_y - AssertionError: boom",
    )
    assert no_diff_entry["changed"] == "no file diff"
    assert no_diff_entry["signatures"] == ["pytest:tests/test_x.py::test_y"]

    rendered = forge.format_attempt_ledger_lines([entry, no_diff_entry])
    assert len(rendered) == 2
    assert "Pass 1 (`gemini-4-neon-medium`)" in rendered[0]
    assert "`+34/-12`" in rendered[0]
    assert "Pass 2 (`gemini-4-neon-high`)" in rendered[1]
    assert "`no file diff`" in rendered[1]


def test_detect_attempt_regression_never_trips_on_attempt_1() -> None:
    ledger = [
        {"attempt": 1, "model": "m1", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is False
    assert reason == ""


def test_detect_attempt_regression_aba_cycle() -> None:
    ledger = [
        {"attempt": 1, "model": "m1", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
        {"attempt": 2, "model": "m2", "changed": "+7/-2", "failed": "fail B", "signatures": ["pytest:t::b"], "outcome": "failed"},
        {"attempt": 3, "model": "m3", "changed": "+9/-3", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is True
    assert "A->B->A" in reason
    assert "pytest:t::a" in reason


def test_detect_attempt_regression_strict_superset_expansion() -> None:
    ledger = [
        {"attempt": 1, "model": "m1", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
        {
            "attempt": 2,
            "model": "m2",
            "changed": "+10/-2",
            "failed": "fail A and B",
            "signatures": ["pytest:t::a", "pytest:t::b"],
            "outcome": "failed",
        },
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is True
    assert "grew from 1 to 2" in reason
    assert "pytest:t::b" in reason


def test_detect_attempt_regression_zero_progress_stall() -> None:
    ledger = [
        {"attempt": 1, "model": "m1", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
        {"attempt": 2, "model": "m2", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is True
    assert "zero-progress stall" in reason


def test_detect_attempt_regression_non_shrinking_three_pass_stall() -> None:
    ledger = [
        {"attempt": 1, "model": "m1", "changed": "+4/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
        {"attempt": 2, "model": "m2", "changed": "+8/-2", "failed": "fail B", "signatures": ["pytest:t::b"], "outcome": "failed"},
        {"attempt": 3, "model": "m3", "changed": "+12/-3", "failed": "fail C", "signatures": ["pytest:t::c"], "outcome": "failed"},
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is True
    assert "did not shrink (1 -> 1 -> 1)" in reason


def test_detect_attempt_regression_allows_normal_escalation_with_edits() -> None:
    # Attempt 2 edited code (different diff stat) while failing the same signature -> do NOT trip
    ledger = [
        {"attempt": 1, "model": "gemini-4-neon-medium", "changed": "+5/-1", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
        {"attempt": 2, "model": "gemini-4-neon-high", "changed": "+14/-4", "failed": "fail A", "signatures": ["pytest:t::a"], "outcome": "failed"},
    ]
    tripped, reason = forge.detect_attempt_regression_or_stall(ledger)
    assert tripped is False
    assert reason == ""

    # Shrinking open failure count across 3 passes (2 -> 1 -> 1 with different diffs) -> do NOT trip
    shrinking_ledger = [
        {"attempt": 1, "model": "m1", "changed": "+5/-1", "failed": "A,B", "signatures": ["pytest:t::a", "pytest:t::b"], "outcome": "failed"},
        {"attempt": 2, "model": "m2", "changed": "+9/-2", "failed": "B", "signatures": ["pytest:t::b"], "outcome": "failed"},
        {"attempt": 3, "model": "m3", "changed": "+12/-3", "failed": "C", "signatures": ["pytest:t::c"], "outcome": "failed"},
    ]
    tripped2, reason2 = forge.detect_attempt_regression_or_stall(shrinking_ledger)
    assert tripped2 is False
    assert reason2 == ""


def test_format_chunk_prompt_renders_prior_attempt_ledger_before_traceback(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    ledger = [
        forge.build_attempt_ledger_entry(
            attempt=1,
            model="gemini-4-neon-medium",
            diff_stat="1 file changed, 10 insertions(+), 2 deletions(-)",
            err_out="FAILED tests/test_demo.py::test_one - AssertionError: expected 2",
        )
    ]
    _seed_build_and_chunk(
        db_path,
        last_error="FAILED tests/test_demo.py::test_one - AssertionError: expected 2",
        attempt_ledger=ledger,
    )
    prompt = forge.format_chunk_prompt("fg-test-retry-guards", 0, db_path=db_path)
    ledger_hdr = "### Prior Attempt Ledger (What Changed -> What Failed):"
    tb_hdr = "### ⚠️ Previous Attempt Failure Traceback (Fix This Root Cause):"
    assert ledger_hdr in prompt
    assert tb_hdr in prompt
    assert prompt.index(ledger_hdr) < prompt.index(tb_hdr)
    assert "Pass 1 (`gemini-4-neon-medium`)" in prompt
    assert "`+10/-2`" in prompt

    # Empty ledger should omit the section
    db_empty = tmp_path / "forge_empty.db"
    _seed_build_and_chunk(db_empty, build_id="fg-empty", chunk_id="fg-empty-c0", last_error="boom", attempt_ledger=[])
    prompt_empty = forge.format_chunk_prompt("fg-empty", 0, db_path=db_empty)
    assert ledger_hdr not in prompt_empty


def test_format_origin_failure_envelope_renders_per_pass_attempt_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    ledger = [
        forge.build_attempt_ledger_entry(
            attempt=1,
            model="gemini-4-neon-medium",
            diff_stat="1 file changed, 6 insertions(+), 1 deletion(-)",
            err_out="FAILED tests/test_demo.py::test_a - AssertionError: nope",
        ),
        forge.build_attempt_ledger_entry(
            attempt=2,
            model="gemini-4-neon-high",
            diff_stat="1 file changed, 6 insertions(+), 1 deletion(-)",
            err_out="FAILED tests/test_demo.py::test_a - AssertionError: nope",
        ),
    ]
    _seed_build_and_chunk(
        db_path,
        chunk_status="failed",
        last_error="FAILED tests/test_demo.py::test_a - AssertionError: nope\n\n[REGRESSION_LOOP_BREAKER] zero-progress stall",
        attempt_ledger=ledger,
    )
    envelope = forge.format_origin_failure_envelope("fg-test-retry-guards", db_path=db_path)
    assert "### Per-Pass Attempt Ledger:" in envelope
    assert "Pass 1 (`gemini-4-neon-medium`)" in envelope
    assert "Pass 2 (`gemini-4-neon-high`)" in envelope
    assert '"is_retry": true' in envelope
    assert '"retry_of_build_id": "fg-test-retry-guards"' in envelope


def test_append_chunk_attempt_ledger_persists_entries(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    _seed_build_and_chunk(db_path)
    e1 = forge.build_attempt_ledger_entry(1, "m1", "1 file changed, 3 insertions(+)", "FAILED t.py::test_1")
    e2 = forge.build_attempt_ledger_entry(2, "m2", "1 file changed, 5 insertions(+)", "FAILED t.py::test_2")
    with forge.get_db_connection(db_path) as conn:
        l1 = forge._append_chunk_attempt_ledger(conn, "fg-test-retry-guards-c0", e1)
        l2 = forge._append_chunk_attempt_ledger(conn, "fg-test-retry-guards-c0", e2)
        raw = conn.execute(
            "SELECT attempt_ledger_json FROM forge_chunks WHERE id = ?",
            ("fg-test-retry-guards-c0",),
        ).fetchone()["attempt_ledger_json"]
    assert len(l1) == 1
    assert len(l2) == 2
    persisted = json.loads(raw)
    assert [item["attempt"] for item in persisted] == [1, 2]
