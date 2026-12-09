"""Unit tests for FORGE retry guards: per-pass attempt ledger and regression/stall loop breaker."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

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



def _make_sample_plan(
    *,
    title: str = "Fix parser edge case",
    repo: str = "/workspace",
    origin_channel_id: int = 123456,
    **extra: object,
) -> dict:
    plan: dict = {
        "title": title,
        "objective": "Fix edge case in parser",
        "repo": repo,
        "origin_channel_id": origin_channel_id,
        "chunks": [
            {
                "title": "Fix parser",
                "target_files": ["tools/forge.py", "tools/test_forge_retry_guards.py"],
                "instructions": "Apply targeted fix and run unit tests.",
                "verification_cmd": "pytest tools/test_forge_retry_guards.py",
            }
        ],
    }
    plan.update(extra)
    return plan


def _seed_failed_build_row(
    db_path: Path,
    *,
    build_id: str,
    repo: str = "/workspace",
    origin_channel_id: int = 123456,
    retry_of_build_id: str = "",
    retry_root_build_id: str = "",
    retry_reason: str = "",
    requeue_depth: int = 0,
    updated_at: float | None = None,
    attempt_ledger: list[dict] | None = None,
) -> None:
    forge.init_forge_db(db_path)
    ts = time.time() if updated_at is None else updated_at
    with forge.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, origin_channel_id,
                retry_of_build_id, retry_root_build_id, retry_reason, requeue_depth,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 2, ?, ?, ?, ?, ?, 'failed', ?, ?)
            """,
            (
                build_id,
                f"Build {build_id}",
                "Test lineage",
                repo,
                origin_channel_id,
                retry_of_build_id,
                retry_root_build_id,
                retry_reason,
                requeue_depth,
                ts,
                ts,
            ),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json, instructions,
                verification_cmd, status, attempt_count, last_error, attempt_ledger_json
            ) VALUES (?, ?, 0, 'Chunk 1', ?, 'Fix it', 'pytest tools/test_forge_retry_guards.py',
                      'failed', ?, 'FAILED tests/test_x.py::test_a', ?)
            """,
            (
                f"{build_id}-c0",
                build_id,
                json.dumps(["tools/forge.py"]),
                len(attempt_ledger or []),
                json.dumps(attempt_ledger or []),
            ),
        )


def test_init_forge_db_creates_and_migrates_retry_lineage_columns(tmp_path: Path) -> None:
    expected = {"retry_of_build_id", "retry_root_build_id", "retry_reason", "requeue_depth"}
    fresh_db = tmp_path / "fresh.db"
    forge.init_forge_db(fresh_db)
    with sqlite3.connect(fresh_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(forge_builds)").fetchall()}
    assert expected.issubset(cols)

    legacy_db = tmp_path / "legacy_builds.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE forge_builds (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                repo TEXT NOT NULL DEFAULT '/workspace',
                origin_channel_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
    forge.init_forge_db(legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        legacy_cols = {row[1] for row in conn.execute("PRAGMA table_info(forge_builds)").fetchall()}
    assert expected.issubset(legacy_cols)


def test_get_max_silent_requeue_depth_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORGE_MAX_SILENT_REQUEUE_DEPTH", raising=False)
    assert forge._get_max_silent_requeue_depth() == forge.MAX_SILENT_REQUEUE_DEPTH == 2

    monkeypatch.setenv("FORGE_MAX_SILENT_REQUEUE_DEPTH", "4")
    assert forge._get_max_silent_requeue_depth() == 4

    monkeypatch.setenv("FORGE_MAX_SILENT_REQUEUE_DEPTH", "not-an-int")
    assert forge._get_max_silent_requeue_depth() == 2


def test_resolve_retry_lineage_depth_chain_implicit_and_cycle_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    ledger_b1 = [
        forge.build_attempt_ledger_entry(
            1, "gemini-4-neon-medium", "1 file changed, 4 insertions(+)", "FAILED tests/test_x.py::test_a"
        )
    ]
    _seed_failed_build_row(db_path, build_id="fg-root", requeue_depth=0)
    _seed_failed_build_row(
        db_path,
        build_id="fg-retry-1",
        retry_of_build_id="fg-root",
        retry_root_build_id="fg-root",
        requeue_depth=1,
        attempt_ledger=ledger_b1,
    )
    _seed_failed_build_row(
        db_path,
        build_id="fg-retry-2",
        retry_of_build_id="fg-retry-1",
        retry_root_build_id="fg-root",
        requeue_depth=2,
        attempt_ledger=ledger_b1,
    )

    # Non-retry plan
    non_retry = forge.resolve_retry_lineage(_make_sample_plan(), db_path=db_path)
    assert non_retry == {
        "is_retry": False,
        "parent_build_id": "",
        "root_build_id": "",
        "requeue_depth": 0,
        "prior_ledger_lines": [],
    }

    # Explicit parent chain -> depth 1, 2, 3
    lin1 = forge.resolve_retry_lineage(_make_sample_plan(is_retry=True, retry_of_build_id="fg-root"), db_path=db_path)
    assert lin1["is_retry"] is True
    assert lin1["parent_build_id"] == "fg-root"
    assert lin1["root_build_id"] == "fg-root"
    assert lin1["requeue_depth"] == 1

    lin2 = forge.resolve_retry_lineage(
        _make_sample_plan(is_retry=True, retry_of_build_id="fg-retry-1"), db_path=db_path
    )
    assert lin2["requeue_depth"] == 2
    assert lin2["root_build_id"] == "fg-root"
    assert len(lin2["prior_ledger_lines"]) == 1
    assert "Pass 1 (`gemini-4-neon-medium`)" in lin2["prior_ledger_lines"][0]

    lin3 = forge.resolve_retry_lineage(
        _make_sample_plan(is_retry=True, retry_of_build_id="fg-retry-2"), db_path=db_path
    )
    assert lin3["requeue_depth"] == 3
    assert lin3["root_build_id"] == "fg-root"

    # Implicit is_retry=True without retry_of_build_id resolves most recent failed build in same channel & repo
    lin_implicit = forge.resolve_retry_lineage(_make_sample_plan(is_retry=True), db_path=db_path)
    assert lin_implicit["parent_build_id"] == "fg-retry-2"
    assert lin_implicit["root_build_id"] == "fg-root"
    assert lin_implicit["requeue_depth"] == 3

    # Cycle guard: A -> B -> A must terminate cleanly
    with forge.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET retry_of_build_id = 'fg-cyc-b' WHERE id = 'fg-root'")
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, origin_channel_id,
                retry_of_build_id, status, created_at, updated_at
            ) VALUES ('fg-cyc-b', 'Cycle B', 'Cycle', '/workspace', 2, 123456, 'fg-root', 'failed', ?, ?)
            """,
            (time.time(), time.time()),
        )
    lin_cyc = forge.resolve_retry_lineage(
        _make_sample_plan(is_retry=True, retry_of_build_id="fg-cyc-b"), db_path=db_path
    )
    assert lin_cyc["is_retry"] is True
    assert lin_cyc["requeue_depth"] >= 2


def test_enqueue_build_rejects_missing_or_short_retry_reason_and_accepts_what_changed(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    _seed_failed_build_row(db_path, build_id="fg-root", requeue_depth=0)

    # Missing retry_reason rejected
    with pytest.raises(ValueError, match="retry_reason"):
        forge._enqueue_build_impl(
            _make_sample_plan(is_retry=True, retry_of_build_id="fg-root"),
            db_path=db_path,
            post_widget=False,
        )

    # Short (<10 chars) retry_reason rejected
    with pytest.raises(ValueError, match="retry_reason"):
        forge._enqueue_build_impl(
            _make_sample_plan(is_retry=True, retry_of_build_id="fg-root", retry_reason="too short"),
            db_path=db_path,
            post_widget=False,
        )

    # what_changed alias accepted and persisted
    res = forge._enqueue_build_impl(
        _make_sample_plan(
            is_retry=True,
            retry_of_build_id="fg-root",
            what_changed="Switched parser to handle empty header values cleanly",
        ),
        db_path=db_path,
        post_widget=False,
    )
    assert res["ok"] is True
    with forge.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (res["build_id"],)).fetchone()
    assert row["retry_of_build_id"] == "fg-root"
    assert row["retry_root_build_id"] == "fg-root"
    assert row["retry_reason"] == "Switched parser to handle empty header values cleanly"
    assert row["requeue_depth"] == 1


def test_enqueue_build_and_approval_gate_enforce_requeue_cap_and_override(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    ledger = [
        forge.build_attempt_ledger_entry(
            1, "gemini-4-neon-high", "1 file changed, 8 insertions(+)", "FAILED tests/test_x.py::test_cap"
        )
    ]
    _seed_failed_build_row(db_path, build_id="fg-root", requeue_depth=0)
    _seed_failed_build_row(
        db_path, build_id="fg-r1", retry_of_build_id="fg-root", retry_root_build_id="fg-root", requeue_depth=1
    )
    _seed_failed_build_row(
        db_path,
        build_id="fg-r2",
        retry_of_build_id="fg-r1",
        retry_root_build_id="fg-root",
        requeue_depth=2,
        attempt_ledger=ledger,
    )

    plan_depth_3 = _make_sample_plan(
        is_retry=True,
        retry_of_build_id="fg-r2",
        retry_reason="Attempting third retry with adjusted timeout and fixtures",
    )

    # Approval gate must NOT grant silent retry bypass when depth > 2
    needs_approval, reasons = forge.evaluate_plan_approval_gate(plan_depth_3, db_path=db_path)
    assert needs_approval is True
    assert any("retry cap" in r.lower() for r in reasons)

    # _enqueue_build_impl must reject depth 3 with human escalation guidance + attempt ledger
    with pytest.raises(ValueError, match="Silent auto-requeue cap reached") as exc_info:
        forge._enqueue_build_impl(plan_depth_3, db_path=db_path, post_widget=False)
    assert "Human escalation required" in str(exc_info.value)
    assert "Pass 1 (`gemini-4-neon-high`)" in str(exc_info.value)

    # Escape hatch override_retry_cap=True allows both approval bypass and enqueue
    plan_override = _make_sample_plan(
        is_retry=True,
        retry_of_build_id="fg-r2",
        retry_reason="Human approved third retry after root-cause fix",
        override_retry_cap=True,
    )
    needs_approval_override, _ = forge.evaluate_plan_approval_gate(plan_override, db_path=db_path)
    assert needs_approval_override is False
    res = forge._enqueue_build_impl(plan_override, db_path=db_path, post_widget=False)
    assert res["ok"] is True
    with forge.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT requeue_depth, retry_root_build_id FROM forge_builds WHERE id = ?", (res["build_id"],)).fetchone()
    assert row["requeue_depth"] == 3
    assert row["retry_root_build_id"] == "fg-root"


def test_format_chunk_prompt_includes_retry_rationale_and_inherited_parent_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    parent_ledger = [
        forge.build_attempt_ledger_entry(
            1, "gemini-4-neon-medium", "1 file changed, 7 insertions(+), 2 deletions(-)", "FAILED tests/test_x.py::test_parent"
        )
    ]
    _seed_failed_build_row(db_path, build_id="fg-parent", requeue_depth=0, attempt_ledger=parent_ledger)

    res = forge._enqueue_build_impl(
        _make_sample_plan(
            is_retry=True,
            retry_of_build_id="fg-parent",
            retry_reason="Pinned fixture timezone to UTC to avoid DST flake",
        ),
        db_path=db_path,
        post_widget=False,
    )
    prompt = forge.format_chunk_prompt(res["build_id"], 0, db_path=db_path)
    assert "**Retry Rationale (What Changed):** Pinned fixture timezone to UTC to avoid DST flake" in prompt
    assert "### Prior Build Attempt Ledger (Inherited From Parent Retry):" in prompt
    assert "Pass 1 (`gemini-4-neon-medium`)" in prompt
    assert "`+7/-2`" in prompt


def test_format_origin_failure_envelope_shows_lineage_and_human_escalation_at_cap(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    ledger = [
        forge.build_attempt_ledger_entry(
            1, "gemini-4-neon-medium", "1 file changed, 5 insertions(+)", "FAILED tests/test_x.py::test_env"
        )
    ]

    # Below cap (depth 1/2): keep silent retry instructions + require retry_reason
    _seed_failed_build_row(db_path, build_id="fg-depth-1", requeue_depth=1, attempt_ledger=ledger)
    env_below = forge.format_origin_failure_envelope("fg-depth-1", db_path=db_path)
    assert "**Retry Lineage:** Requeue 1/2" in env_below
    assert '"is_retry": true' in env_below
    assert '"retry_of_build_id": "fg-depth-1"' in env_below
    assert '"retry_reason": "<what changed>"' in env_below
    assert "HUMAN ESCALATION REQUIRED" not in env_below

    # At cap (depth 2/2): require human escalation and prohibit silent auto-requeue
    _seed_failed_build_row(db_path, build_id="fg-depth-2", requeue_depth=2, attempt_ledger=ledger)
    env_at_cap = forge.format_origin_failure_envelope("fg-depth-2", db_path=db_path)
    assert "**Retry Lineage:** Requeue 2/2" in env_at_cap
    assert "HUMAN ESCALATION REQUIRED" in env_at_cap
    assert "DO NOT silently auto-requeue" in env_at_cap
    assert "Ryan" in env_at_cap
    assert "Pass 1 (`gemini-4-neon-medium`)" in env_at_cap
    assert '"is_retry": true' not in env_at_cap
