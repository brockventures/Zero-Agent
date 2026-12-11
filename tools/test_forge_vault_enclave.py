"""Unit tests for #vault enclave isolation on FORGE job surfaces and slugged job title humanization."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

import tools.forge as forge_mod


def _insert_test_job(
    db_path: Path,
    task_id: str,
    *,
    name: str = "refresh-dns-cache-v2",
    channel: str = "zero-ops",
    status: str = "running",
    start_time: float | None = None,
    forge_message_id: int | None = None,
) -> None:
    now = time.time() if start_time is None else start_time
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_jobs (
                id, name, command, cwd, channel, timeout, status,
                log_file, forge_message_id, notify_on_success, synthesize, start_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?)
            """,
            (
                task_id,
                name,
                "echo ok",
                "/workspace",
                channel,
                300,
                status,
                f"/tmp/{task_id}.log",
                forge_message_id,
                now,
            ),
        )


def test_is_vault_origin_and_is_vault_job_formats(tmp_path: Path) -> None:
    vid = forge_mod.VAULT_CHANNEL_ID
    assert forge_mod._is_vault_origin("vault") is True
    assert forge_mod._is_vault_origin("#vault") is True
    assert forge_mod._is_vault_origin("  #VAULT  ") is True
    assert forge_mod._is_vault_origin(str(vid)) is True
    assert forge_mod._is_vault_origin(vid) is True
    assert forge_mod._is_vault_origin(f"<#{vid}>") is True

    assert forge_mod._is_vault_origin(None) is False
    assert forge_mod._is_vault_origin("") is False
    assert forge_mod._is_vault_origin(True) is False
    assert forge_mod._is_vault_origin("zero-chat") is False
    assert forge_mod._is_vault_origin("zero-ops") is False
    assert forge_mod._is_vault_origin("forge") is False
    assert forge_mod._is_vault_origin("vault-backup") is False
    assert forge_mod._is_vault_origin(forge_mod.ZERO_OPS_CHANNEL_ID) is False

    assert forge_mod._is_vault_job({"channel": "vault"}) is True
    assert forge_mod._is_vault_job({"channel": str(vid)}) is True
    assert forge_mod._is_vault_job({"channel": "zero-chat", "channel_id": vid}) is True
    assert forge_mod._is_vault_job({"channel": "zero-ops"}) is False
    assert forge_mod._is_vault_job(None) is False
    assert forge_mod._is_vault_job("vault") is False

    # sqlite3.Row from forge_jobs does not have .get() and lacks a channel_id column.
    db_path = tmp_path / "row_test.db"
    forge_mod.init_forge_db(db_path)
    _insert_test_job(db_path, "dt-vault-row", channel="#vault")
    _insert_test_job(db_path, "dt-ops-row", channel="zero-ops")
    with forge_mod.get_db_connection(db_path) as conn:
        vault_row = conn.execute("SELECT * FROM forge_jobs WHERE id = ?", ("dt-vault-row",)).fetchone()
        ops_row = conn.execute("SELECT * FROM forge_jobs WHERE id = ?", ("dt-ops-row",)).fetchone()
    assert isinstance(vault_row, sqlite3.Row)
    assert forge_mod._is_vault_job(vault_row) is True
    assert forge_mod._is_vault_job(ops_row) is False


def test_format_channel_mention_vault_without_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tools.outbox", None)
    monkeypatch.setitem(sys.modules, "outbox", None)
    assert forge_mod._format_channel_mention("vault") == f"<#{forge_mod.VAULT_CHANNEL_ID}>"
    assert forge_mod._format_channel_mention("#vault") == f"<#{forge_mod.VAULT_CHANNEL_ID}>"


@pytest.mark.parametrize(
    "vault_channel",
    ["vault", "#vault", str(forge_mod.VAULT_CHANNEL_ID), f"<#{forge_mod.VAULT_CHANNEL_ID}>"],
)
def test_post_or_update_job_widget_skips_vault_jobs_without_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    vault_channel: str,
) -> None:
    db_path = tmp_path / "widget_enclave.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")

    task_id = "dt-vault-001"
    _insert_test_job(db_path, task_id, name="deploy-api-fixes-v4", channel=vault_channel)

    http_calls: list[str] = []
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: (http_calls.append("token") or "tok"))
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: (http_calls.append("wh") or None))
    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", lambda **kw: (http_calls.append("post") or 12345))
    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", lambda *a, **kw: (http_calls.append("patch") or True, 200))

    assert forge_mod.post_or_update_job_widget(task_id, db_path=db_path) is None
    assert forge_mod.post_or_update_job_widget(task_id, db_path=db_path, forge_channel_id="invalid") is None  # type: ignore[arg-type]
    assert http_calls == []

    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT forge_message_id FROM forge_jobs WHERE id = ?", (task_id,)).fetchone()
    assert row is not None and row["forge_message_id"] is None


def test_post_or_update_job_widget_posts_normal_and_explicit_vault_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "widget_normal.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")

    _insert_test_job(db_path, "dt-ops-001", name="sync_ha_db_metrics", channel="zero-ops")
    _insert_test_job(db_path, "dt-vault-002", name="refresh-dns-cache-v2", channel="vault")

    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)
    monkeypatch.setattr(forge_mod, "_resolve_agent_avatar_url", lambda *a, **kw: None)

    def fake_post(
        payload: dict,
        forge_channel_id: int,
        token: str | None,
        db_path: Path | str = "",
        preview_text: str | None = None,
    ) -> int:
        posted.append((forge_channel_id, preview_text or ""))
        return 9001 if forge_channel_id == forge_mod.FORGE_CHANNEL_ID else 9002

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    assert forge_mod.post_or_update_job_widget("dt-ops-001", db_path=db_path) == 9001
    assert forge_mod.post_or_update_job_widget(
        "dt-vault-002",
        db_path=db_path,
        forge_channel_id=forge_mod.VAULT_CHANNEL_ID,
    ) == 9002
    assert posted[0][0] == forge_mod.FORGE_CHANNEL_ID
    assert "Sync HA DB Metrics" in posted[0][1]
    assert posted[1][0] == forge_mod.VAULT_CHANNEL_ID
    assert "Refresh DNS Cache v2" in posted[1][1]


def test_format_forge_channel_header_excludes_vault_without_limit_starvation(tmp_path: Path) -> None:
    db_path = tmp_path / "header_enclave.db"
    forge_mod.init_forge_db(db_path)
    base_ts = time.time()

    # Create 12 newer active #vault jobs so a pre-filter LIMIT 10 would crowd out visible tasks.
    for idx in range(12):
        _insert_test_job(
            db_path,
            f"dt-vault-{idx:02d}",
            name=f"vault-secret-task-{idx}",
            channel="vault" if idx % 2 == 0 else str(forge_mod.VAULT_CHANNEL_ID),
            start_time=base_ts + 100 + idx,
        )

    _insert_test_job(
        db_path,
        "dt-ops-visible",
        name="deploy-api-fixes-v4",
        channel="zero-ops",
        start_time=base_ts,
    )

    header = forge_mod.format_forge_channel_header(db_path=db_path)
    assert "Deploy API Fixes v4" in header
    assert "vault-secret-task" not in header.lower()
    assert "Vault Secret Task" not in header
    assert str(forge_mod.VAULT_CHANNEL_ID) not in header
    assert "#vault" not in header.lower()


def test_merge_remote_active_embeds_skips_vault_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    vid = forge_mod.VAULT_CHANNEL_ID
    remote_messages = [
        {
            "id": "1001",
            "embeds": [
                {
                    "title": "⚙️ secret-vault-slug-v1",
                    "description": f"**RUNNING** · `Zero-Agent` · <#{vid}> · ⏱️ 12s",
                    "footer": {"text": "Job ID: dt-vault-remote-1"},
                }
            ],
        },
        {
            "id": "1002",
            "embeds": [
                {
                    "title": "⚙️ plain-vault-hash-task",
                    "description": "**STARTING** · `Zero-Agent` · #vault · ⏱️ 4s",
                    "footer": {"text": "Job ID: dt-vault-remote-2"},
                }
            ],
        },
        {
            "id": "1003",
            "embeds": [
                {
                    "title": "⚙️ refresh-dns-cache-v2",
                    "description": f"**RUNNING** · `Zero-Agent` · <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · ⏱️ 19s",
                    "footer": {"text": "Job ID: dt-ops-remote-1"},
                }
            ],
        },
    ]

    monkeypatch.setattr(forge_mod, "_is_live_discord_blocked", lambda fn: False)
    monkeypatch.setattr(
        forge_mod.requests,
        "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: remote_messages),
    )

    base_content = "### ⚒️ VULCAN · FORGE Board\n\n**Active Builds:** None\n**Active Tasks:** None"
    merged = forge_mod._merge_remote_active_embeds_into_header(
        base_content,
        forge_channel_id=forge_mod.FORGE_CHANNEL_ID,
        token="mock-token",
    )

    assert "Refresh DNS Cache v2" in merged
    assert f"<#{forge_mod.ZERO_OPS_CHANNEL_ID}>" in merged
    assert "secret-vault-slug" not in merged.lower()
    assert "Secret Vault Slug" not in merged
    assert "plain-vault-hash" not in merged.lower()
    assert "Plain Vault Hash" not in merged
    assert str(vid) not in merged
    assert "#vault" not in merged.lower()


def test_format_queue_digest_vault_scoping_and_starvation(tmp_path: Path) -> None:
    db_path = tmp_path / "queue_enclave.db"
    forge_mod.init_forge_db(db_path)
    base_ts = time.time()

    for idx in range(11):
        _insert_test_job(
            db_path,
            f"dt-vault-q-{idx:02d}",
            name=f"vault_job_slug_{idx}",
            channel="vault" if idx % 2 == 0 else str(forge_mod.VAULT_CHANNEL_ID),
            start_time=base_ts + 50 + idx,
        )
    _insert_test_job(
        db_path,
        "dt-ops-q-1",
        name="sync_ha_db_metrics",
        channel="zero-ops",
        start_time=base_ts,
    )

    for ch in (
        None,
        forge_mod.ZERO_CHAT_CHANNEL_ID,
        forge_mod.ZERO_OPS_CHANNEL_ID,
        forge_mod.FORGE_CHANNEL_ID,
    ):
        digest = forge_mod.format_queue_digest(request_channel_id=ch, db_path=db_path)
        assert "Sync HA DB Metrics" in digest
        assert "vault_job_slug" not in digest.lower()
        assert "Vault Job Slug" not in digest

    vault_digest = forge_mod.format_queue_digest(
        request_channel_id=forge_mod.VAULT_CHANNEL_ID,
        db_path=db_path,
    )
    assert "Vault Job Slug 10" in vault_digest


def test_humanize_job_name_and_renderers(tmp_path: Path) -> None:
    assert forge_mod._humanize_job_name("deploy-api-fixes-v4") == "Deploy API Fixes v4"
    assert forge_mod._humanize_job_name("sync_ha_db_metrics") == "Sync HA DB Metrics"
    assert forge_mod._humanize_job_name("refresh-dns-cache-v2") == "Refresh DNS Cache v2"
    assert forge_mod._humanize_job_name("api-V2.1") == "API v2.1"
    assert forge_mod._humanize_job_name("Check HA Error Log for Preheat") == "Check HA Error Log for Preheat"
    assert forge_mod._humanize_job_name("Host 1 crash forensics") == "Host 1 crash forensics"
    assert forge_mod._humanize_job_name("Backup") == "Backup"
    assert forge_mod._humanize_job_name("---") == ""
    assert forge_mod._humanize_job_name("___") == ""
    assert forge_mod._humanize_job_name("   ") == ""
    assert forge_mod._humanize_job_name(None) == ""

    db_path = tmp_path / "render_titles.db"
    forge_mod.init_forge_db(db_path)
    _insert_test_job(db_path, "dt-slug-1", name="deploy-api-fixes-v4", channel="zero-ops")
    _insert_test_job(db_path, "dt-human-1", name="Host 1 crash forensics", channel="zero-ops")

    v2_slug = forge_mod.render_job_widget_v2_payload("dt-slug-1", db_path=db_path)
    assert v2_slug["components"][0]["components"][0]["content"].startswith("### Deploy API Fixes v4\n")

    v2_human = forge_mod.render_job_widget_v2_payload("dt-human-1", db_path=db_path)
    assert v2_human["components"][0]["components"][0]["content"].startswith("### Host 1 crash forensics\n")

    emb_slug = forge_mod.render_job_widget_embed("dt-slug-1", db_path=db_path)
    assert "Deploy API Fixes v4" in emb_slug["title"]

    emb_human = forge_mod.render_job_widget_embed("dt-human-1", db_path=db_path)
    assert "Host 1 crash forensics" in emb_human["title"]


def test_start_job_humanizes_slug_and_skips_forge_for_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "start_job.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(forge_mod, "_is_prod_forge_env", lambda p=None: True)
    monkeypatch.setattr(forge_mod, "JOB_WIDGET_MIN_DURATION_SECONDS", 0.0)
    monkeypatch.setattr(forge_mod.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(pid=42424))

    widget_calls: list[str] = []
    header_calls: list[bool] = []
    monkeypatch.setattr(forge_mod, "post_or_update_job_widget", lambda tid, **kw: widget_calls.append(tid) or 1)
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: header_calls.append(True) or True)

    batch_state = tmp_path / "batch_guard_state.json"

    vault_meta = forge_mod.start_job(
        command="echo vault",
        channel="vault",
        name="deploy-api-fixes-v4",
        db_path=db_path,
        batch_state_path=batch_state,
        skip_preflight=True,
    )
    assert vault_meta["name"] == "Deploy API Fixes v4"
    assert vault_meta["task_id"].endswith("-deploy-api-fixes-v4")
    assert widget_calls == []
    assert header_calls == []

    ops_meta = forge_mod.start_job(
        command="echo ops",
        channel="zero-ops",
        name="Host 1 crash forensics",
        db_path=db_path,
        batch_state_path=batch_state,
        skip_preflight=True,
    )
    assert ops_meta["name"] == "Host 1 crash forensics"
    assert widget_calls == [ops_meta["task_id"]]
    assert header_calls == [True]
