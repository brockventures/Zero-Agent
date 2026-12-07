"""Unit tests for tools/papercuts.py."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import papercuts
from tools.forge import get_db_connection, init_forge_db, validate_forge_plan


def _make_git_repo(tmp_path: Path, name: str = "sample-repo") -> Path:
    """Create a minimal valid git repository directory for ForgePlan validation."""
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    return repo


def _insert_forge_build(db_path: Path, build_id: str, status: str, repo: str = "/workspace") -> None:
    """Insert a synthetic forge_builds row for reconciliation tests."""
    init_forge_db(db_path)
    now = time.time()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, fact_sheet_json, shared_context_json,
                propagate_branches_json, plan_json, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 2, 0, ?, '[]', '[]', '[]', '{}', ?, ?, ?)
            """,
            (build_id, f"Build {build_id}", "Test build", repo, 1544953279664889888, status, now, now),
        )


def test_init_papercuts_db_creates_table_and_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    papercuts.init_papercuts_db(db_path)
    papercuts.init_papercuts_db(db_path)  # idempotent

    with get_db_connection(db_path) as conn:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='papercuts'"
        ).fetchone()
        assert tbl is not None
        indexes = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='papercuts'"
            ).fetchall()
        }
        assert "idx_papercuts_status_repo" in indexes
        assert "idx_papercuts_fingerprint" in indexes


def test_file_papercut_and_fingerprint_dedupe(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path)

    first = papercuts.file_papercut(
        title="KeyError in state parser",
        repo=f"{repo}/",
        target_files=["tools/a.py", "./tools/b.py"],
        symptom="load_state raises KeyError when retry count is missing",
        evidence="Traceback at tools/a.py:42 KeyError: 'retry'",
        severity="high",
        filed_by="vulcan",
        db_path=db_path,
    )
    assert first["ok"] is True
    assert first["deduped"] is False
    assert first["status"] == "open"
    assert first["papercut"]["attempts"] == 0
    assert first["papercut"]["target_files"] == ["tools/a.py", "tools/b.py"]

    # Reordered files, extra whitespace/case in symptom, trailing slash difference -> deduped
    dup = papercuts.file_papercut(
        title="Duplicate report of KeyError",
        repo=str(repo),
        target_files=["tools/b.py", "tools/a.py"],
        symptom="  LOAD_STATE raises   KeyError when retry count is missing ",
        evidence="Observed again in #forge run",
        severity="medium",
        filed_by="zero",
        db_path=db_path,
    )
    assert dup["deduped"] is True
    assert dup["id"] == first["id"]
    assert dup["fingerprint"] == first["fingerprint"]

    # Also dedupes while queued or in_progress
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE papercuts SET status = 'queued' WHERE id = ?", (first["id"],))
    dup_queued = papercuts.file_papercut(
        title="Still queued",
        repo=str(repo),
        target_files=["tools/a.py", "tools/b.py"],
        symptom="load_state raises KeyError when retry count is missing",
        evidence="Still failing",
        db_path=db_path,
    )
    assert dup_queued["deduped"] is True
    assert dup_queued["id"] == first["id"]

    # Once fixed, the same fingerprint can be filed again as a new regression
    papercuts.resolve_papercut(first["id"], status="fixed", resolution_note="Merged fix", db_path=db_path)
    reopened = papercuts.file_papercut(
        title="Regression of KeyError",
        repo=str(repo),
        target_files=["tools/a.py", "tools/b.py"],
        symptom="load_state raises KeyError when retry count is missing",
        evidence="Regression observed in latest run",
        db_path=db_path,
    )
    assert reopened["deduped"] is False
    assert reopened["id"] != first["id"]


@pytest.mark.parametrize(
    "bad_path",
    [
        "/secrets/env.json",
        "tools/../secrets/keys.json",
        ".env",
        "config/.env.production",
        "docker-compose.yml",
        "infra/docker-compose.override.yaml",
        "compose.yml",
        "compose.yaml",
        "Dockerfile",
        "deploy/Dockerfile.worker",
        "/etc/systemd/system/zero.service",
        "systemd/poller.timer",
        "../../etc/passwd",
    ],
)
def test_validate_papercut_rejects_prohibited_paths(bad_path: str) -> None:
    ok, reason = papercuts.validate_papercut(
        title="Config loader crashes on empty value",
        repo="/workspace",
        target_files=[bad_path],
        symptom="Parser raises ValueError when value is empty string",
        evidence="pytest exit code 1 with ValueError traceback",
    )
    assert ok is False
    assert reason


def test_validate_papercut_allows_safe_paths_and_rejects_anti_slop(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"

    # Legitimate code paths containing 'env' or 'secrets' inside filename should be allowed
    ok, _ = papercuts.validate_papercut(
        title="Secret scanner crashes on binary blob",
        repo="/workspace",
        target_files=["tools/test_secrets_helper.py", "tools/env_loader.py"],
        symptom="Scanner raises UnicodeDecodeError on binary fixture bytes",
        evidence="Traceback in tools/env_loader.py line 18",
    )
    assert ok is True

    # Missing required fields / short symptom / missing evidence
    assert papercuts.validate_papercut("", "/workspace", ["tools/a.py"], "valid long symptom error", "ev")[0] is False
    assert papercuts.validate_papercut("Bug", "", ["tools/a.py"], "valid long symptom error", "ev")[0] is False
    assert papercuts.validate_papercut("Bug", "/workspace", [], "valid long symptom error", "ev")[0] is False
    assert papercuts.validate_papercut("Bug", "/workspace", ["tools/a.py"], "too short", "ev")[0] is False
    assert papercuts.validate_papercut("Bug", "/workspace", ["tools/a.py"], "valid long symptom error", "")[0] is False

    # Speculative / style-only slop cases
    slop_cases = [
        ("Refactor helper for cleaner style", "Function is slightly long and could be cleaner if split"),
        ("Style-only whitespace cleanup", "Inconsistent blank lines and naming style across module"),
        ("Rename local variables", "Rename variable x to item_count for readability"),
        ("Add docstrings to module", "Missing docstrings and type hints on helper functions"),
        ("Speculative optimization", "Might be nice to cache this lookup for future scale"),
    ]
    for title, symptom in slop_cases:
        ok_slop, _ = papercuts.validate_papercut(
            title=title,
            repo="/workspace",
            target_files=["tools/a.py"],
            symptom=symptom,
            evidence="Read file during unrelated work",
        )
        assert ok_slop is False, f"Expected anti-slop rejection for: {title}"
        with pytest.raises(ValueError):
            papercuts.file_papercut(
                title=title,
                repo="/workspace",
                target_files=["tools/a.py"],
                symptom=symptom,
                evidence="Read file during unrelated work",
                db_path=db_path,
            )


def test_list_and_resolve_papercuts_ordering(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    repo_a = _make_git_repo(tmp_path, "repo-a")
    repo_b = _make_git_repo(tmp_path, "repo-b")

    low = papercuts.file_papercut(
        title="Low severity timeout bug",
        repo=str(repo_a),
        target_files=["a.py"],
        symptom="Timeout value defaults to 0 seconds on cold start",
        evidence="Timed out immediately in log",
        severity="low",
        db_path=db_path,
    )
    crit = papercuts.file_papercut(
        title="Critical crash on startup",
        repo=str(repo_a),
        target_files=["b.py"],
        symptom="Worker crashes with RuntimeError when lock file exists",
        evidence="RuntimeError in supervisor.log",
        severity="critical",
        db_path=db_path,
    )
    other = papercuts.file_papercut(
        title="Broken JSON export in repo B",
        repo=str(repo_b),
        target_files=["c.py"],
        symptom="JSON export drops trailing records when buffer flushes",
        evidence="Expected 5 rows, got 4",
        severity="high",
        db_path=db_path,
    )

    all_open = papercuts.list_papercuts(status="open", db_path=db_path)
    assert [r["id"] for r in all_open] == [crit["id"], other["id"], low["id"]]

    repo_a_open = papercuts.list_papercuts(status="open", repo=str(repo_a), db_path=db_path)
    assert [r["id"] for r in repo_a_open] == [crit["id"], low["id"]]

    resolved = papercuts.resolve_papercut(
        low["id"], status="wontfix", resolution_note="Superseded", db_path=db_path
    )
    assert resolved["status"] == "wontfix"
    assert resolved["resolution_note"] == "Superseded"

    with pytest.raises(ValueError):
        papercuts.resolve_papercut("pc-does-not-exist", db_path=db_path)


def test_reconcile_papercut_builds_fixed_retry_and_needs_human(tmp_path: Path) -> None:
    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path)
    init_forge_db(db_path)

    pc_fixed = papercuts.file_papercut(
        title="Fix merged build status",
        repo=str(repo),
        target_files=["f1.py"],
        symptom="Handler fails with ValueError when payload is empty",
        evidence="ValueError observed in unit run",
        db_path=db_path,
    )
    pc_retry = papercuts.file_papercut(
        title="Flaky retry transition",
        repo=str(repo),
        target_files=["f2.py"],
        symptom="Retry loop fails with exit code 1 on network reset",
        evidence="stderr: connection reset by peer",
        db_path=db_path,
    )

    _insert_forge_build(db_path, "fg-ok", "completed", repo=str(repo))
    _insert_forge_build(db_path, "fg-fail-1", "failed", repo=str(repo))
    _insert_forge_build(db_path, "fg-fail-2", "cancelled", repo=str(repo))

    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE papercuts SET status='queued', build_id='fg-ok', attempts=1 WHERE id=?",
            (pc_fixed["id"],),
        )
        conn.execute(
            "UPDATE papercuts SET status='queued', build_id='fg-fail-1', attempts=1 WHERE id=?",
            (pc_retry["id"],),
        )

    stats = papercuts.reconcile_papercut_builds(db_path=db_path)
    assert stats["fixed"] == 1
    assert stats["reopened"] == 1
    assert stats["needs_human"] == 0

    # Idempotent when called repeatedly
    stats_again = papercuts.reconcile_papercut_builds(db_path=db_path)
    assert stats_again == {"checked": 0, "in_progress": 0, "fixed": 0, "reopened": 0, "needs_human": 0}

    fixed_row = papercuts.list_papercuts(status="fixed", db_path=db_path)[0]
    assert fixed_row["id"] == pc_fixed["id"]

    reopened_row = papercuts.list_papercuts(status="open", db_path=db_path)[0]
    assert reopened_row["id"] == pc_retry["id"]
    assert reopened_row["attempts"] == 1
    assert reopened_row["build_id"] is None

    # Simulate 2nd attempt queued and failed -> marks needs_human
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE papercuts SET status='in_progress', build_id='fg-fail-2', attempts=2 WHERE id=?",
            (pc_retry["id"],),
        )

    stats2 = papercuts.reconcile_papercut_builds(db_path=db_path)
    assert stats2["needs_human"] == 1

    nh_row = papercuts.list_papercuts(status="needs_human", db_path=db_path)[0]
    assert nh_row["id"] == pc_retry["id"]
    assert nh_row["attempts"] == 2


def test_drain_idle_deferrals_and_quota_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path)

    # 1. Empty queue -> silent no-op
    ok, report, details = papercuts.run_papercut_drain(db_path=db_path)
    assert ok is True
    assert report == ""
    assert details["drained"] == 0

    # File one open papercut
    papercuts.file_papercut(
        title="Parser bug on empty line",
        repo=str(repo),
        target_files=["parser.py"],
        symptom="parse_lines raises IndexError when trailing newline missing",
        evidence="IndexError at parser.py:19",
        db_path=db_path,
    )

    # 2. Active FORGE build -> silent deferral
    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: ["fg-busy (Active)"])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 90.0)
    ok_busy, rep_busy, det_busy = papercuts.run_papercut_drain(db_path=db_path)
    assert ok_busy is True
    assert rep_busy == ""
    assert det_busy["drained"] == 0
    assert det_busy["deferred"] == "active_builds"

    # 3. Low quota -> silent deferral
    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: [])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 12.5)
    ok_low, rep_low, det_low = papercuts.run_papercut_drain(min_quota_pct=20.0, db_path=db_path)
    assert ok_low is True
    assert rep_low == ""
    assert det_low["drained"] == 0
    assert det_low["deferred"] == "low_quota"


def test_get_quota_remaining_pct_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(papercuts, "get_latest_quota", dict)
    assert papercuts.get_quota_remaining_pct() is None

    def _boom():
        raise RuntimeError("telemetry db missing")

    monkeypatch.setattr(papercuts, "get_latest_quota", _boom)
    assert papercuts.get_quota_remaining_pct() is None

    monkeypatch.setattr(
        papercuts,
        "get_latest_quota",
        lambda: {"gemini-weekly": {"remaining_pct": 65.0}, "gemini-5h": {"remaining_pct": 14.0}},
    )
    assert papercuts.get_quota_remaining_pct() == 14.0


def test_drain_dry_run_enqueue_force_and_atomic_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge.db"
    repo_a = _make_git_repo(tmp_path, "repo-a")
    repo_b = _make_git_repo(tmp_path, "repo-b")

    pc1 = papercuts.file_papercut(
        title="High bug in repo A",
        repo=str(repo_a),
        target_files=["mod1.py"],
        symptom="mod1 raises RuntimeError when cache file is missing",
        evidence="RuntimeError in mod1.py:33",
        severity="high",
        db_path=db_path,
    )
    pc2 = papercuts.file_papercut(
        title="Low bug in repo A",
        repo=str(repo_a),
        target_files=["mod2.py"],
        symptom="mod2 returns wrong default count when empty list passed",
        evidence="assert count([]) == 0 failed (got -1)",
        severity="low",
        db_path=db_path,
    )
    pc_other_repo = papercuts.file_papercut(
        title="Medium bug in repo B",
        repo=str(repo_b),
        target_files=["other.py"],
        symptom="other.py crashes with TypeError on None timestamp",
        evidence="TypeError at other.py:12",
        severity="medium",
        db_path=db_path,
    )

    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: [])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 75.0)

    # Dry-run produces valid ForgePlan without mutating DB
    ok_dry, rep_dry, det_dry = papercuts.run_papercut_drain(
        max_items=2, dry_run=True, db_path=db_path
    )
    assert ok_dry is True
    assert "[DRY-RUN]" in rep_dry
    assert det_dry["would_drain"] == 2
    assert det_dry["repo"] == str(repo_a)
    assert det_dry["papercut_ids"] == [pc1["id"], pc2["id"]]
    valid_plan, plan_reason = validate_forge_plan(det_dry["plan"])
    assert valid_plan is True, plan_reason
    assert det_dry["plan"]["serialize_repo"] is True
    assert det_dry["plan"]["created_by"] == "zero"
    assert len(papercuts.list_papercuts(status="open", db_path=db_path)) == 3

    # Atomic failure handling: enqueue_build raises ValueError -> rows stay 'open' with attempts=0
    def _boom(*args, **kwargs):
        raise ValueError("Target file overlap detected")

    monkeypatch.setattr(papercuts, "enqueue_build", _boom)
    ok_err, rep_err, det_err = papercuts.run_papercut_drain(max_items=2, db_path=db_path)
    assert ok_err is False
    assert "failed to enqueue" in rep_err
    assert det_err["drained"] == 0
    for row in papercuts.list_papercuts(status="open", db_path=db_path):
        assert row["attempts"] == 0
        assert row["build_id"] is None

    # Restore real enqueue_build and test force=True bypass under low quota
    from tools.forge import enqueue_build as real_enqueue_build

    monkeypatch.setattr(papercuts, "enqueue_build", real_enqueue_build)
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 5.0)
    ok_force, rep_force, det_force = papercuts.run_papercut_drain(
        max_items=2, min_quota_pct=20.0, force=True, db_path=db_path
    )
    assert ok_force is True
    assert det_force["drained"] == 2
    build_id = det_force["build_id"]
    assert build_id in rep_force

    # Verify queued state in papercuts and forge_builds
    queued = papercuts.list_papercuts(status="queued", db_path=db_path)
    assert {r["id"] for r in queued} == {pc1["id"], pc2["id"]}
    assert all(r["attempts"] == 1 and r["build_id"] == build_id for r in queued)

    remaining_open = papercuts.list_papercuts(status="open", db_path=db_path)
    assert [r["id"] for r in remaining_open] == [pc_other_repo["id"]]

    with get_db_connection(db_path) as conn:
        b_row = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        assert b_row is not None
        stored_plan = json.loads(b_row["plan_json"])
        assert stored_plan["serialize_repo"] is True
        assert stored_plan["created_by"] == "zero"
        assert len(stored_plan["chunks"]) == 2


def test_drain_reconcile_two_attempt_lifecycle_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path, "lifecycle-repo")
    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: [])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 80.0)

    pc = papercuts.file_papercut(
        title="Two-attempt bug",
        repo=str(repo),
        target_files=["app.py"],
        symptom="app.py raises RuntimeError when config flag is unset",
        evidence="RuntimeError at app.py:10",
        db_path=db_path,
    )

    # Attempt 1: drain -> build fails -> reconcile re-opens (attempts=1)
    ok1, _, det1 = papercuts.run_papercut_drain(db_path=db_path)
    assert ok1 is True and det1["drained"] == 1
    b1 = det1["build_id"]
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'failed' WHERE id = ?", (b1,))

    rec1 = papercuts.reconcile_papercut_builds(db_path=db_path)
    assert rec1["reopened"] == 1
    row1 = papercuts.list_papercuts(status="open", db_path=db_path)[0]
    assert row1["id"] == pc["id"] and row1["attempts"] == 1 and row1["build_id"] is None

    # Attempt 2: drain -> build fails -> reconcile marks needs_human (attempts=2)
    ok2, _, det2 = papercuts.run_papercut_drain(db_path=db_path)
    assert ok2 is True and det2["drained"] == 1
    b2 = det2["build_id"]
    assert b2 != b1
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'cancelled' WHERE id = ?", (b2,))

    rec2 = papercuts.reconcile_papercut_builds(db_path=db_path)
    assert rec2["needs_human"] == 1
    row2 = papercuts.list_papercuts(status="needs_human", db_path=db_path)[0]
    assert row2["id"] == pc["id"] and row2["attempts"] == 2

    # Subsequent drain stays silent (nothing open)
    ok3, rep3, det3 = papercuts.run_papercut_drain(db_path=db_path)
    assert ok3 is True and rep3 == "" and det3["drained"] == 0


def test_cli_subcommands_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path)

    rc_file = papercuts.main(
        [
            "--db-path",
            str(db_path),
            "--json",
            "file",
            "--title",
            "CLI bug test",
            "--repo",
            str(repo),
            "--files",
            "tools/cli.py",
            "--symptom",
            "CLI command crashes with KeyError on unknown flag",
            "--evidence",
            "KeyError observed in stderr",
            "--severity",
            "medium",
        ]
    )
    assert rc_file == 0
    filed = json.loads(capsys.readouterr().out)
    pc_id = filed["id"]

    rc_list = papercuts.main(["list", "--db-path", str(db_path), "--status", "open", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["id"] == pc_id

    rc_drain = papercuts.main(
        ["drain", "--db-path", str(db_path), "--dry-run", "--force", "--json"]
    )
    assert rc_drain == 0
    drained = json.loads(capsys.readouterr().out)
    assert drained["ok"] is True
    assert drained["details"]["would_drain"] == 1

    rc_res = papercuts.main(
        ["resolve", pc_id, "--db-path", str(db_path), "--status", "fixed", "--note", "Done", "--json"]
    )
    assert rc_res == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["status"] == "fixed"
    assert resolved["resolution_note"] == "Done"


def test_sidecars_run_papercut_drain_and_schedule_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import sidecars

    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path)
    papercuts.file_papercut(
        title="Sidecar wrapper test bug",
        repo=str(repo),
        target_files=["tools/sample.py"],
        symptom="sample.py raises ValueError on empty input string",
        evidence="ValueError at tools/sample.py:12",
        db_path=db_path,
    )
    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: [])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 80.0)

    ok, report, details = sidecars.run_papercut_drain(
        max_items=2, dry_run=True, force=False, db_path=db_path
    )
    assert ok is True
    assert "[DRY-RUN]" in report
    assert details["would_drain"] == 1

    # Schedule registration is atomic and idempotent
    sched_file = tmp_path / "schedule.json"
    entry1 = sidecars.register_papercut_drain_job(schedule_file=sched_file, interval_seconds=1800)
    assert entry1["id"] == "papercut_drain"
    assert entry1["channel_id"] == sidecars.ZERO_OPS_CHANNEL_ID
    assert "sidecars.py papercut_drain" in entry1["prompt"]

    # Simulate persisted last_run_ts and re-register -> single entry, timestamps preserved
    entries = json.loads(sched_file.read_text(encoding="utf-8"))
    entries[0]["last_run_ts"] = 123456.0
    entries[0]["next_run_ts"] = 125256.0
    sched_file.write_text(json.dumps(entries, indent=2), encoding="utf-8")

    entry2 = sidecars.register_papercut_drain_job(schedule_file=sched_file, interval_seconds=1800)
    final_entries = json.loads(sched_file.read_text(encoding="utf-8"))
    assert len(final_entries) == 1
    assert entry2["last_run_ts"] == 123456.0
    assert entry2["next_run_ts"] == 125256.0


def test_bridge_scheduler_papercut_drain_silent_and_alert_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from tools import bridge_scheduler, sidecars

    monkeypatch.setattr(bridge_scheduler, "_is_ivy_mode", lambda: False)
    bridge_scheduler.LAST_SCHEDULED_DISPATCH.clear()

    sent_messages: list[tuple[int, str]] = []

    def _make_bot():
        channels: dict[int, MagicMock] = {}

        def _get_channel(cid: int):
            if cid not in channels:
                ch = MagicMock()
                ch.id = cid
                ch.name = "zero-ops" if cid == bridge_scheduler.ZERO_OPS_CHANNEL_ID else "other"

                async def _send(content, **kwargs):
                    sent_messages.append((cid, content))
                    msg = MagicMock()
                    msg.edit = AsyncMock(return_value=msg)
                    return msg

                ch.send = _send
                channels[cid] = ch
            return channels[cid]

        bot = MagicMock()
        bot.get_channel = _get_channel
        bot.fetch_channel = AsyncMock(side_effect=_get_channel)
        return bot

    # 1. Silent path: empty report posts nothing and touches no turn_queue
    monkeypatch.setattr(
        sidecars,
        "run_papercut_drain",
        lambda **kwargs: (True, "", {"drained": 0}),
    )
    bot = _make_bot()
    turn_queue = asyncio.Queue()
    asyncio.run(
        bridge_scheduler.dispatch_scheduled_prompt(
            prompt="Run /workspace/tools/sidecars.py papercut_drain",
            job_name="Papercut Bug Queue Auto-Drain",
            bot=bot,
            turn_queue=turn_queue,
            job_id="papercut_drain",
        )
    )
    assert sent_messages == []
    assert turn_queue.empty()

    # 2. Non-silent path: reset anti-storm guard and emit report to ZERO_OPS_CHANNEL_ID
    bridge_scheduler.LAST_SCHEDULED_DISPATCH.clear()
    monkeypatch.setattr(
        sidecars,
        "run_papercut_drain",
        lambda **kwargs: (True, "🩹 Drained 1 papercut(s) into FORGE build `fg-test`", {"drained": 1}),
    )
    asyncio.run(
        bridge_scheduler.dispatch_scheduled_prompt(
            prompt="Run /workspace/tools/sidecars.py papercut_drain",
            job_name="Papercut Bug Queue Auto-Drain",
            bot=bot,
            turn_queue=turn_queue,
            job_id="papercut_drain",
        )
    )
    assert len(sent_messages) == 1
    assert sent_messages[0][0] == bridge_scheduler.ZERO_OPS_CHANNEL_ID
    assert "Drained 1 papercut" in sent_messages[0][1]

    # 3. Outbox completion envelope mentioning papercut_drain must bypass interceptor
    bridge_scheduler.LAST_SCHEDULED_DISPATCH.clear()
    called_drain = False

    def _fail_if_called(**kwargs):
        nonlocal called_drain
        called_drain = True
        return (True, "should not run", {})

    monkeypatch.setattr(sidecars, "run_papercut_drain", _fail_if_called)
    asyncio.run(
        bridge_scheduler.dispatch_scheduled_prompt(
            prompt="[FORGE BUILD COMPLETE] fixed sidecars.py papercut_drain",
            job_name="FORGE Complete",
            bot=bot,
            turn_queue=turn_queue,
            channel_id=bridge_scheduler.ZERO_OPS_CHANNEL_ID,
            job_id="outbox_turn_forge_123",
        )
    )
    assert called_drain is False
    assert turn_queue.qsize() == 1


def test_forge_prompt_hint_and_build_reconcile_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import forge

    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path, "forge-hook-repo")
    monkeypatch.setattr(papercuts, "has_active_forge_builds", lambda db_path=None: [])
    monkeypatch.setattr(papercuts, "get_quota_remaining_pct", lambda: 90.0)
    monkeypatch.setattr(forge, "post_pending_decision_cards", lambda *a, **kw: [])
    monkeypatch.setattr(forge, "_maybe_trigger_post_merge_autodeploy", lambda *a, **kw: {"status": "none"})
    monkeypatch.setattr("tools.outbox.queue_outbox_message", lambda *a, **kw: None)

    pc_ok = papercuts.file_papercut(
        title="Completion hook bug",
        repo=str(repo),
        target_files=["mod_ok.py"],
        symptom="mod_ok raises KeyError when config key is omitted",
        evidence="KeyError in mod_ok.py:5",
        db_path=db_path,
    )
    _, _, det_ok = papercuts.run_papercut_drain(db_path=db_path)
    build_ok = det_ok["build_id"]

    prompt = forge.format_chunk_prompt(build_ok, 0, db_path=db_path, worktree_dir=str(repo))
    assert "papercuts.py file" in prompt
    assert "--filed-by forge-worker" in prompt

    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'completed' WHERE id = ?", (build_ok,))
    forge.dispatch_build_completion_to_origin(build_ok, db_path=db_path)
    fixed = papercuts.list_papercuts(status="fixed", db_path=db_path)
    assert [r["id"] for r in fixed] == [pc_ok["id"]]

    pc_fail = papercuts.file_papercut(
        title="Failure hook bug",
        repo=str(repo),
        target_files=["mod_fail.py"],
        symptom="mod_fail raises RuntimeError on empty buffer",
        evidence="RuntimeError in mod_fail.py:8",
        db_path=db_path,
    )
    _, _, det_fail = papercuts.run_papercut_drain(db_path=db_path)
    build_fail = det_fail["build_id"]

    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'failed' WHERE id = ?", (build_fail,))
    forge.dispatch_build_failure_to_origin(build_fail, db_path=db_path)
    reopened = papercuts.list_papercuts(status="open", db_path=db_path)
    assert [r["id"] for r in reopened] == [pc_fail["id"]]
    assert reopened[0]["attempts"] == 1


def test_completion_envelope_papercuts_section_and_missing_table(tmp_path: Path) -> None:
    from tools import forge

    # 1. Minimal DB without papercuts table -> omits papercut section cleanly
    no_pc_db = tmp_path / "no_papercuts.db"
    _insert_forge_build(no_pc_db, "fg-plain-1", "completed", repo=str(tmp_path))
    env_no_table = forge.format_origin_completion_envelope("fg-plain-1", db_path=no_pc_db)
    assert "### Resolved Papercut Bugs:" not in env_no_table
    assert "plain-English explanation in #zero-ops" not in env_no_table

    # 2. DB with papercuts table, non-papercut build -> omits papercut section cleanly
    db_path = tmp_path / "with_papercuts.db"
    papercuts.init_papercuts_db(db_path)
    _insert_forge_build(db_path, "fg-plain-2", "completed", repo=str(tmp_path))
    env_plain = forge.format_origin_completion_envelope("fg-plain-2", db_path=db_path)
    assert "### Resolved Papercut Bugs:" not in env_plain
    assert "plain-English explanation in #zero-ops" not in env_plain

    # 3. Papercut Drain title with zero linked rows -> no dangling header, still includes #zero-ops guidance
    _insert_forge_build(db_path, "fg-drain-empty", "completed", repo=str(tmp_path))
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE forge_builds SET title = 'Papercut Drain (1 fix)' WHERE id = 'fg-drain-empty'"
        )
    env_drain_empty = forge.format_origin_completion_envelope("fg-drain-empty", db_path=db_path)
    assert "### Resolved Papercut Bugs:" not in env_drain_empty
    assert "plain-English explanation in #zero-ops" in env_drain_empty

    # 4. Build with linked papercut -> includes section, sanitized/capped symptom & evidence, and guidance
    repo = _make_git_repo(tmp_path, "env-repo")
    long_trace = "Traceback (most recent call last):\n  line 1\n" + ("x" * 500)
    pc = papercuts.file_papercut(
        title="Broken calendar sync",
        repo=str(repo),
        target_files=["tools/cal.py"],
        symptom="Calendar sync silently\ndrops recurring events on DST switch",
        evidence=long_trace,
        severity="high",
        db_path=db_path,
    )
    _insert_forge_build(db_path, "fg-pc-linked", "completed", repo=str(repo))
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE papercuts SET status = 'fixed', build_id = 'fg-pc-linked' WHERE id = ?",
            (pc["id"],),
        )

    env_linked = forge.format_origin_completion_envelope("fg-pc-linked", db_path=db_path)
    assert "### Resolved Papercut Bugs:" in env_linked
    assert "Broken calendar sync" in env_linked
    assert "severity: `high`" in env_linked
    assert "status: `fixed`" in env_linked
    assert "Symptom: Calendar sync silently drops recurring events on DST switch" in env_linked
    assert "Evidence: Traceback (most recent call last): line 1 " in env_linked
    assert "..." in env_linked
    assert "plain-English explanation in #zero-ops" in env_linked
    assert "zero papercut IDs, build IDs, file paths, function names, or code jargon" in env_linked


def test_dispatch_build_completion_routes_papercut_build_to_zero_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import forge

    db_path = tmp_path / "forge.db"
    repo = _make_git_repo(tmp_path, "route-repo")
    other_channel_id = 1542081375287640084
    dispatched: list[dict] = []
    staged_cards: list[dict] = []

    monkeypatch.setattr(forge, "_maybe_trigger_post_merge_autodeploy", lambda *a, **kw: {"status": "none"})
    monkeypatch.setattr(forge, "post_pending_decision_cards", lambda *a, **kw: [])
    monkeypatch.setattr(
        "tools.bridge_state.get_runtime_rules",
        lambda: {"auto_reload_on_bridge_merge": False},
    )
    monkeypatch.setattr(
        "tools.outbox.queue_outbox_message",
        lambda **kwargs: dispatched.append(kwargs),
    )

    def _capture_stage_decision(**kwargs):
        staged_cards.append(kwargs)
        return "dec-test"

    monkeypatch.setattr(forge, "stage_decision", _capture_stage_decision)

    pc = papercuts.file_papercut(
        title="Bridge restart drops pending queue",
        repo=str(repo),
        target_files=["tools/bridge_handlers.py"],
        symptom="Pending replies vanish when the Discord bridge restarts",
        evidence="Queue empty after restart in bridge.log",
        severity="high",
        db_path=db_path,
    )
    _insert_forge_build(db_path, "fg-route-pc", "completed", repo=str(repo))
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE forge_builds
            SET origin_channel_id = ?, origin_thread_id = NULL, touches_core_bridge = 1
            WHERE id = 'fg-route-pc'
            """,
            (other_channel_id,),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES ('fg-route-pc-c0', 'fg-route-pc', 0, 'Fix bridge queue', '["tools/bridge_handlers.py"]', 'fix', 'merged')
            """,
        )
        conn.execute(
            "UPDATE papercuts SET status = 'queued', build_id = 'fg-route-pc', attempts = 1 WHERE id = ?",
            (pc["id"],),
        )

    ok = forge.dispatch_build_completion_to_origin("fg-route-pc", db_path=db_path)
    assert ok is True
    assert len(dispatched) == 1
    assert dispatched[0]["channel"] == forge.ZERO_OPS_CHANNEL_ID
    assert "### Resolved Papercut Bugs:" in dispatched[0]["content"]
    assert "Pending replies vanish when the Discord bridge restarts" in dispatched[0]["content"]
    assert "plain-English explanation in #zero-ops" in dispatched[0]["content"]
    assert staged_cards
    assert all(card["channel_id"] == forge.ZERO_OPS_CHANNEL_ID for card in staged_cards)

    # Non-papercut build keeps its original origin_channel_id
    dispatched.clear()
    _insert_forge_build(db_path, "fg-route-normal", "completed", repo=str(repo))
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE forge_builds SET origin_channel_id = ? WHERE id = 'fg-route-normal'",
            (other_channel_id,),
        )
    ok_normal = forge.dispatch_build_completion_to_origin("fg-route-normal", db_path=db_path)
    assert ok_normal is True
    assert len(dispatched) == 1
    assert dispatched[0]["channel"] == other_channel_id
