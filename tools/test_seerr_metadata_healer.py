"""Unit tests for tools/seerr_metadata_healer.py and 5-layer sidecar wiring."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Self

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tools import nas_config, scheduler_tool, seerr_metadata_healer, sidecar_audit


def _create_seerr_fixture(
    tmp_path: Path,
    *,
    media_rows: list[tuple[Any, ...]],
    request_rows: list[tuple[int, int]] | None = None,
    log_lines: list[str] | None = None,
    api_key: str = "test-seerr-api-key",
) -> Path:
    """Create a realistic temporary Seerr appdata directory (settings.json, db.sqlite3, logs)."""
    seerr_dir = tmp_path / "seerr"
    (seerr_dir / "db").mkdir(parents=True, exist_ok=True)
    (seerr_dir / "logs").mkdir(parents=True, exist_ok=True)

    (seerr_dir / "settings.json").write_text(
        json.dumps({"main": {"apiKey": api_key}}),
        encoding="utf-8",
    )

    db_path = seerr_dir / "db" / "db.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE media (
                id INTEGER PRIMARY KEY,
                mediaType TEXT NOT NULL,
                tmdbId INTEGER,
                tvdbId INTEGER,
                ratingKey TEXT,
                status INTEGER DEFAULT 1
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE media_request (
                id INTEGER PRIMARY KEY,
                mediaId INTEGER NOT NULL,
                status INTEGER DEFAULT 2
            )
            """
        )
        conn.executemany(
            "INSERT INTO media (id, mediaType, tmdbId, tvdbId, ratingKey, status) VALUES (?, ?, ?, ?, ?, ?)",
            media_rows,
        )
        if request_rows:
            conn.executemany(
                "INSERT INTO media_request (id, mediaId) VALUES (?, ?)",
                request_rows,
            )
        conn.commit()
    finally:
        conn.close()

    if log_lines is not None:
        (seerr_dir / "logs" / "seerr.log").write_text(
            "\n".join(log_lines) + ("\n" if log_lines else ""),
            encoding="utf-8",
        )

    return seerr_dir


class _MockSeerrServer:
    """Lightweight local HTTP server emulating Seerr's local REST API."""

    def __init__(
        self,
        tv_responses: dict[int, tuple[int, dict[str, Any] | None]],
        *,
        expected_api_key: str = "test-seerr-api-key",
        delete_status: int = 204,
        scan_status: int = 200,
    ) -> None:
        self.tv_responses = tv_responses
        self.expected_api_key = expected_api_key
        self.delete_status = delete_status
        self.scan_status = scan_status
        self.requests_seen: list[tuple[str, str, str | None]] = []
        self._server = HTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _make_handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _record(self, method: str) -> str | None:
                key = self.headers.get("X-Api-Key")
                parent.requests_seen.append((method, self.path, key))
                return key

            def _write_json(self, code: int, payload: Any = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if payload is not None and code != 204:
                    self.wfile.write(json.dumps(payload).encode("utf-8"))

            def do_GET(self) -> None:
                key = self._record("GET")
                if key != parent.expected_api_key:
                    self._write_json(401, {"error": "unauthorized"})
                    return
                if self.path.startswith("/api/v1/tv/"):
                    tmdb_id = int(self.path.rsplit("/", 1)[-1])
                    code, body = parent.tv_responses.get(tmdb_id, (404, {"message": "Not Found"}))
                    self._write_json(code, body)
                    return
                self._write_json(404, {"message": "Unknown path"})

            def do_DELETE(self) -> None:
                key = self._record("DELETE")
                if key != parent.expected_api_key:
                    self._write_json(401, {"error": "unauthorized"})
                    return
                if self.path.startswith("/api/v1/media/"):
                    self._write_json(parent.delete_status, {} if parent.delete_status == 200 else None)
                    return
                self._write_json(404, {"message": "Unknown path"})

            def do_POST(self) -> None:
                key = self._record("POST")
                if key != parent.expected_api_key:
                    self._write_json(401, {"error": "unauthorized"})
                    return
                if self.path == "/api/v1/settings/jobs/plex-full-scan/run":
                    self._write_json(parent.scan_status, {"id": "plex-full-scan", "running": True})
                    return
                self._write_json(404, {"message": "Unknown path"})

        return Handler

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _local_ssh_executor(host: str, remote_cmd: str, timeout: int = 90) -> tuple[int, str, str]:
    """Execute the generated base64 SSH remote_cmd locally after validating via nas_config."""
    allowed, reason = nas_config.validate_remote_ssh_command(remote_cmd)
    assert allowed, f"Generated remote SSH command was blocked by nas_config guard: {reason}"
    proc = subprocess.run(
        remote_cmd,
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_nominal_run_zero_issues(tmp_path: Path) -> None:
    seerr_dir = _create_seerr_fixture(
        tmp_path,
        media_rows=[
            (101, "tv", 34549, 184871, None, 1),
            (102, "tv", 1396, 81189, "plex-rk-102", 5),
            (103, "movie", 603, None, None, 1),
        ],
        log_lines=["2026-12-11T04:00:00Z [info][Plex Scan]: Scan complete."],
    )
    state_file = tmp_path / "state.json"

    with _MockSeerrServer(
        {34549: (200, {"name": "The Great British Bake Off", "externalIds": {"tvdbId": 184871}})}
    ) as server:
        ok, report, meta = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )

    assert ok is True
    assert report == seerr_metadata_healer.NOMINAL_MESSAGE
    assert meta["has_activity"] is False
    assert meta["candidates_checked"] == 1
    assert meta["healed_count"] == 0
    assert meta["plex_scan_triggered"] is False
    methods = [m for m, _, _ in server.requests_seen]
    assert methods == ["GET"]


def test_auto_heal_stale_zero_request_tvdb_mismatch(tmp_path: Path) -> None:
    seerr_dir = _create_seerr_fixture(
        tmp_path,
        media_rows=[
            # Reproduces 2026-12-11 Bake Off TMDB migration collision
            (989, "tv", 87012, 184871, None, 1),
            # Healthy unrelated unlinked row
            (990, "tv", 1399, 121361, None, 1),
        ],
        log_lines=[
            '2026-12-11T04:12:00Z [error][Plex Scan]: Failed to process item "title":"The Great British Bake Off" tvdb://184871 SQLITE_CONSTRAINT: UNIQUE constraint failed: media.tvdbId'
        ],
    )
    state_file = tmp_path / "state.json"

    with _MockSeerrServer(
        {
            87012: (200, {"name": "The Great British Bake Off", "externalIds": {"tvdbId": None}}),
            1399: (200, {"name": "Game of Thrones", "externalIds": {"tvdbId": 121361}}),
        }
    ) as server:
        ok, report, meta = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )

    assert ok is True
    assert meta["has_activity"] is True
    assert meta["healed_count"] == 1
    assert meta["healed"][0]["id"] == 989
    assert meta["healed"][0]["tmdb_id"] == 87012
    assert meta["healed"][0]["stored_tvdb_id"] == 184871
    assert meta["healed"][0]["live_tvdb_id"] is None
    assert meta["plex_scan_triggered"] is True
    assert "media.id=989" in report
    assert "plex-full-scan" in report

    # Verify exact REST API mutations and header
    deletes = [(p, k) for m, p, k in server.requests_seen if m == "DELETE"]
    posts = [(p, k) for m, p, k in server.requests_seen if m == "POST"]
    assert deletes == [("/api/v1/media/989", "test-seerr-api-key")]
    assert posts == [("/api/v1/settings/jobs/plex-full-scan/run", "test-seerr-api-key")]

    # Verify SQLite was never mutated directly (row 989 still exists on disk)
    conn = sqlite3.connect(str(seerr_dir / "db" / "db.sqlite3"))
    try:
        remaining = conn.execute("SELECT id FROM media WHERE id = 989").fetchall()
    finally:
        conn.close()
    assert remaining == [(989,)]


def test_safety_guard_skips_rows_with_media_requests(tmp_path: Path) -> None:
    seerr_dir = _create_seerr_fixture(
        tmp_path,
        media_rows=[
            # Stale colliding row WITH an active media_request -> MUST NOT BE DELETED
            (777, "tv", 99999, 55555, None, 2),
            # Another unlinked row WITH a media_request (not in logs) -> MUST NOT BE TOUCHED
            (778, "tv", 88888, 44444, None, 2),
        ],
        request_rows=[
            (1, 777),
            (2, 778),
        ],
        log_lines=[
            "2026-12-11T04:15:00Z [error][Plex Scan]: tvdb://55555 SQLITE_CONSTRAINT: UNIQUE constraint failed: media.tvdbId"
        ],
    )
    state_file = tmp_path / "state.json"

    with _MockSeerrServer(
        {
            99999: (200, {"name": "Requested Show", "externalIds": {"tvdbId": 999001}}),
            88888: (200, {"name": "Other Requested Show", "externalIds": {"tvdbId": None}}),
        }
    ) as server:
        ok, report, meta = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )

    assert ok is True
    assert meta["healed_count"] == 0
    assert meta["plex_scan_triggered"] is False
    assert len(meta["skipped_with_requests"]) == 1
    assert meta["skipped_with_requests"][0]["id"] == 777
    assert meta["skipped_with_requests"][0]["request_count"] == 1
    assert "media.id=777" in report
    assert "media_request" in report

    # Guarantee zero DELETE or POST requests were issued
    mutating = [req for req in server.requests_seen if req[0] in ("DELETE", "POST")]
    assert mutating == []


def test_dry_run_makes_no_mutations(tmp_path: Path) -> None:
    seerr_dir = _create_seerr_fixture(
        tmp_path,
        media_rows=[(989, "tv", 87012, 184871, None, 1)],
        log_lines=[
            "2026-12-11T04:10:00Z [error][Plex Scan]: No show returned from API for ID 396098",
        ],
    )
    state_file = tmp_path / "state.json"

    with _MockSeerrServer(
        {87012: (200, {"name": "The Great British Bake Off", "externalIds": {"tvdbId": None}})}
    ) as server:
        ok, report, meta = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=True,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )

    assert ok is True
    assert meta["dry_run"] is True
    assert meta["healed_count"] == 0
    assert len(meta["would_delete"]) == 1
    assert meta["would_delete"][0]["id"] == 989
    assert meta["new_unmapped_tvdb_ids"] == [396098]
    assert meta["plex_scan_triggered"] is False
    assert "Dry Run" in report
    assert "Would delete `media.id=989`" in report
    assert not state_file.exists()

    mutating = [req for req in server.requests_seen if req[0] in ("DELETE", "POST")]
    assert mutating == []


def test_deduplication_of_unhealable_tvdb_gaps(tmp_path: Path) -> None:
    seerr_dir = _create_seerr_fixture(
        tmp_path,
        media_rows=[(101, "tv", 34549, 184871, None, 1)],
        log_lines=[
            "2026-12-11T04:10:00Z [error][Plex Scan]: No show returned from API for ID 396098",
        ],
    )
    state_file = tmp_path / "state.json"

    with _MockSeerrServer(
        {34549: (200, {"name": "The Great British Bake Off", "externalIds": {"tvdbId": 184871}})}
    ) as server:
        # Run 1: newly discovered TVDB gap -> reported and persisted
        ok1, report1, meta1 = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )
        assert ok1 is True
        assert meta1["has_activity"] is True
        assert meta1["new_unmapped_tvdb_ids"] == [396098]
        assert "tvdbId=396098" in report1
        assert state_file.exists()

        # Run 2: same un-healable ID -> suppressed, returns nominal
        ok2, report2, meta2 = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )
        assert ok2 is True
        assert meta2["has_activity"] is False
        assert meta2["new_unmapped_tvdb_ids"] == []
        assert meta2["known_unmapped_tvdb_ids"] == [396098]
        assert report2 == seerr_metadata_healer.NOMINAL_MESSAGE

        # Run 3: a second distinct un-healable ID appears -> only the new ID is reported
        (seerr_dir / "logs" / "seerr.log").write_text(
            "2026-12-11T04:10:00Z [error][Plex Scan]: No show returned from API for ID 396098\n"
            "2026-12-12T04:10:00Z [error][Plex Scan]: No show returned from API for ID 401234\n",
            encoding="utf-8",
        )
        ok3, report3, meta3 = seerr_metadata_healer.run_seerr_metadata_healer(
            dry_run=False,
            state_file=state_file,
            host="198.51.100.82",
            seerr_dir=str(seerr_dir),
            seerr_base_url=server.base_url,
            ssh_runner=_local_ssh_executor,
        )
        assert ok3 is True
        assert meta3["has_activity"] is True
        assert meta3["new_unmapped_tvdb_ids"] == [401234]
        assert meta3["known_unmapped_tvdb_ids"] == [396098]
        assert "tvdbId=401234" in report3
        assert "tvdbId=396098" not in report3


def test_ssh_failure_returns_error(tmp_path: Path) -> None:
    def _failing_ssh(host: str, cmd: str, timeout: int = 90) -> tuple[int, str, str]:
        return 255, "", "ssh: connect to host 198.51.100.82: Connection refused"

    ok, report, meta = seerr_metadata_healer.run_seerr_metadata_healer(
        dry_run=False,
        state_file=tmp_path / "state.json",
        host="198.51.100.82",
        seerr_dir="/tmp/seerr",
        ssh_runner=_failing_ssh,
    )
    assert ok is False
    assert meta["has_activity"] is True
    assert "rc=255" in report


def test_cli_quiet_and_nominal_output(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        seerr_metadata_healer,
        "run_seerr_metadata_healer",
        lambda dry_run=False: (True, seerr_metadata_healer.NOMINAL_MESSAGE, {"has_activity": False}),
    )

    rc_normal = seerr_metadata_healer.main([])
    assert rc_normal == 0
    assert capsys.readouterr().out.strip() == seerr_metadata_healer.NOMINAL_MESSAGE

    rc_quiet = seerr_metadata_healer.main(["--quiet"])
    assert rc_quiet == 0
    assert capsys.readouterr().out == ""


def test_five_layer_sidecar_registration_and_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Layer 2: tools/sidecars.py CLI actions & run_sidecar_job registration
    monkeypatch.setattr(sidecar_audit, "SIDECARS_FILE", _PROJECT_ROOT / "tools" / "sidecars.py")
    monkeypatch.setattr(sidecar_audit, "HANDLERS_FILE", _PROJECT_ROOT / "tools" / "bridge_handlers.py")
    monkeypatch.setattr(sidecar_audit, "COMMANDS_FILE", _PROJECT_ROOT / "tools" / "bridge_commands.py")

    actions = sidecar_audit.get_sidecars_py_actions()
    job_ids = sidecar_audit.get_registered_sidecar_job_ids()
    triggers = sidecar_audit.get_bridge_triggers()

    assert "seerr_metadata_healer" in actions
    assert "seerr_metadata_healer" in job_ids
    assert "seerr_metadata_healer" in triggers

    # Layer 3: tools/scheduler_tool.py DEFAULT_JOBS registration
    matches = [j for j in scheduler_tool.DEFAULT_JOBS if j.get("id") == "seerr_metadata_healer"]
    assert len(matches) == 1
    job = matches[0]
    assert job["enabled"] is True
    assert job["schedule_type"] == "daily"
    assert job["hour_pt"] == 5
    assert job["minute_pt"] == 15
    assert str(job["channel_id"]) == "1544955535722545253"
    assert "[NO_REPLY]" in job["prompt"]
    assert sidecar_audit.extract_sidecar_action(job["prompt"]) == "seerr_metadata_healer"
