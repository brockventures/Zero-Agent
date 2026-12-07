#!/usr/bin/env python3
# ruff: noqa
"""Comprehensive test suite for Autonomous Arr & Prowlarr Health Triage Watchdogs."""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if sys.path[0] != REPO_ROOT:
    sys.path.insert(0, REPO_ROOT)

import pytest
import tools.arr_queue_watchdog as aqw
import tools.prowlarr_watchdog as pw


class MockResponse:
    def __init__(self, data: bytes):
        self._data = data

    def read(self):
        return self._data

    def decode(self):
        return self._data.decode()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


@pytest.fixture
def temp_env(tmp_path, monkeypatch):
    """Fixture to provide isolated state files and audit logs."""
    state_arr = tmp_path / "arr_queue_state.json"
    state_prowl = tmp_path / "prowlarr_state.json"
    audit_file = tmp_path / "arr_triage_audit.jsonl"

    monkeypatch.setattr(aqw, "STATE_FILE", state_arr)
    monkeypatch.setattr(aqw, "AUDIT_LOG_FILE", audit_file)
    monkeypatch.setattr(pw, "STATE_FILE", state_prowl)
    monkeypatch.setattr(pw, "AUDIT_LOG_FILE", audit_file)

    return tmp_path, audit_file


# --------------------------------------------------------------------------
# Arr Queue Watchdog Tests
# --------------------------------------------------------------------------

def test_arr_allowed_hosts_auto_remediation(temp_env, monkeypatch):
    """Tier 1: AllowedHostsCheck is silently auto-remediated and not alerted to user."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: [])

    # Health returns AllowedHostsCheck
    health_mock = [
        {
            "source": "AllowedHostsCheck",
            "type": "warning",
            "message": "Allowed Hosts is not configured"
        }
    ]
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: health_mock)

    # Mock auto-remediation call
    auto_remed_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "_auto_remediate_allowed_hosts", auto_remed_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert auto_remed_mock.call_count == 2  # Once for Radarr, once for Sonarr
    assert not has_activity
    assert summary == ""
    assert any(it.get("title") == "AllowedHostsCheck" for it in items)


def test_arr_ignored_sources_suppression(temp_env, monkeypatch):
    """Tier 2: Benign and cosmetic health checks are completely suppressed."""
    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: [])

    health_mock = [
        {"source": "UpdateCheck", "type": "warning", "message": "New update is available"},
        {"source": "BranchCheck", "type": "warning", "message": "Branch is outdated"},
        {"source": "PackageMaintainerMessage", "type": "warning", "message": "Docker maintainer note"},
        {"source": "TaskCanceledException", "type": "warning", "message": "System.Threading.Tasks.TaskCanceledException"}
    ]
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: health_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert not has_activity
    assert summary == ""


def test_arr_critical_vs_non_critical_debounce(temp_env, monkeypatch):
    """Tier 3: Critical health checks alert after 15m debounce, non-critical wait 120m."""
    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: [])

    # First run at T=0: Download client down (critical) + Unclassified warning (non-critical)
    health_mock = [
        {"source": "DownloadClientCheck", "type": "error", "message": "Unable to communicate with SABnzbd"},
        {"source": "CustomPluginCheck", "type": "warning", "message": "Minor plugin notice"}
    ]
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: health_mock)

    t0 = 1000000.0
    monkeypatch.setattr(aqw.time, "time", lambda: t0)
    has_act1, sum1, _ = aqw.run_watchdog(auto_fix=True, force_dispatch=False)
    assert not has_act1  # Debouncing, 0 elapsed

    # Run at T=0 + 20 minutes (1200s): Critical check (15m limit) should alert, non-critical (120m limit) should NOT
    monkeypatch.setattr(aqw.time, "time", lambda: t0 + 1200)
    has_act2, sum2, _ = aqw.run_watchdog(auto_fix=True, force_dispatch=False)
    assert has_act2
    assert "DownloadClientCheck" in sum2
    assert "CRITICAL" in sum2
    assert "CustomPluginCheck" not in sum2

    # Run at T=0 + 130 minutes (7800s): Non-critical check should now alert
    monkeypatch.setattr(aqw.time, "time", lambda: t0 + 7800)
    has_act3, sum3, _ = aqw.run_watchdog(auto_fix=True, force_dispatch=False)
    assert has_act3
    assert "CustomPluginCheck" in sum3


# --------------------------------------------------------------------------
# Prowlarr Watchdog Tests
# --------------------------------------------------------------------------

def test_prowlarr_single_indexer_backoff_suppression(temp_env, monkeypatch):
    """Tier 2: Single indexer throttle with 4 healthy active indexers is suppressed as nominal jitter."""
    _, audit_file = temp_env

    monkeypatch.setattr(pw, "_get_api_key", lambda: "mock_prowlarr_key")

    # 4 enabled indexers
    indexers_mock = [
        {"id": 1, "name": "NZBGeek", "enable": True},
        {"id": 2, "name": "NinjaCentral", "enable": True},
        {"id": 3, "name": "DrunkenSlug", "enable": True},
        {"id": 4, "name": "AltHUB", "enable": True},
    ]

    # Only 1 indexer is in temporary backoff
    status_mock = [
        {"indexerId": 1, "disabledTill": "2026-09-18T02:30:00Z", "failureCount": 6}
    ]

    def mock_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        if "/indexerstatus" in url:
            return MockResponse(json.dumps(status_mock).encode())
        elif "/indexer/test" in url:
            import urllib.error
            raise urllib.error.URLError("Probe failed")
        elif "/indexer" in url:
            return MockResponse(json.dumps(indexers_mock).encode())
        elif "/health" in url:
            return MockResponse(json.dumps([]).encode())
        return MockResponse(b"[]")

    monkeypatch.setattr(pw.urllib.request, "urlopen", mock_urlopen)

    has_act, summary, issues = pw.check_prowlarr(force=True)

    # Should be nominal because 3 out of 4 indexers are healthy
    assert not has_act
    assert "nominal" in summary
    assert len(issues) == 0

    # Verify audit receipt was written
    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "suppressed_transient_single_backoff" in log_content
        assert "NZBGeek" in log_content


def test_prowlarr_systemic_indexer_outage_escalates(temp_env, monkeypatch):
    """Tier 3: Multiple indexers throttled or permanently disabled escalates immediately."""
    monkeypatch.setattr(pw, "_get_api_key", lambda: "mock_prowlarr_key")

    indexers_mock = [
        {"id": 1, "name": "NZBGeek", "enable": True},
        {"id": 2, "name": "NinjaCentral", "enable": True},
        {"id": 3, "name": "DrunkenSlug", "enable": False},  # Permanently disabled!
    ]

    status_mock = [
        {"indexerId": 1, "disabledTill": "2026-09-18T02:30:00Z", "failureCount": 8},
        {"indexerId": 2, "disabledTill": "2026-09-18T02:30:00Z", "failureCount": 10},
    ]

    def mock_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        if "/indexerstatus" in url:
            return MockResponse(json.dumps(status_mock).encode())
        elif "/indexer/test" in url:
            import urllib.error
            raise urllib.error.URLError("Probe failed")
        elif "/indexer" in url:
            return MockResponse(json.dumps(indexers_mock).encode())
        elif "/health" in url:
            return MockResponse(json.dumps([]).encode())
        return MockResponse(b"[]")

    monkeypatch.setattr(pw.urllib.request, "urlopen", mock_urlopen)

    has_act, summary, issues = pw.check_prowlarr(force=True)

    assert has_act
    assert "🚨 **Prowlarr Critical Indexer Outage Alert**" in summary
    assert "DrunkenSlug" in summary
    assert "NZBGeek" in summary
    assert "NinjaCentral" in summary


def test_prowlarr_allowed_hosts_auto_remediation(temp_env, monkeypatch):
    """Tier 1: Prowlarr AllowedHostsCheck triggers silent auto-remediation."""
    monkeypatch.setattr(pw, "_get_api_key", lambda: "mock_prowlarr_key")

    indexers_mock = [{"id": 1, "name": "NZBGeek", "enable": True}]
    status_mock = []
    health_mock = [{"source": "AllowedHostsCheck", "type": "warning", "message": "Allowed Hosts not configured"}]

    def mock_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        if "/indexerstatus" in url:
            return MockResponse(json.dumps(status_mock).encode())
        elif "/indexer/test" in url:
            import urllib.error
            raise urllib.error.URLError("Probe failed")
        elif "/indexer" in url:
            return MockResponse(json.dumps(indexers_mock).encode())
        elif "/health" in url:
            return MockResponse(json.dumps(health_mock).encode())
        return MockResponse(b"[]")

    monkeypatch.setattr(pw.urllib.request, "urlopen", mock_urlopen)
    auto_remed_mock = MagicMock(return_value=True)
    monkeypatch.setattr(pw, "_auto_remediate_allowed_hosts", auto_remed_mock)

    has_act, summary, issues = pw.check_prowlarr(force=True)

    assert auto_remed_mock.called
    assert not has_act
    assert "nominal" in summary


def test_arr_non_upgrade_auto_purged_and_blocklisted(temp_env, monkeypatch):
    """Tier 1: Non-upgrade releases rejected by Custom Formats are auto-purged from download client and blocklisted."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))

    queue_mock = [
        {
            "id": 1495902780,
            "downloadId": "mock-download-123",
            "title": "Ted.Lasso.S04E08.PROPER.1080p.WEB.h264-ETHEL",
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [
                {
                    "title": "Ted.Lasso.S04E08.PROPER.1080p.WEB.h264-ETHEL",
                    "messages": [
                        "Not a Custom Format upgrade for existing episode file(s). New: [Language ENG, Repack/Proper] (5) do not improve on Existing: [ATVP, Language ENG, WEB Tier 01] (1800)"
                    ]
                }
            ],
            "series": {"path": "/data/media/tv/Ted Lasso"}
        }
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert remove_mock.called
    assert remove_mock.call_args[0][2] == 1495902780
    assert remove_mock.call_args[1]["remove_from_client"] is True
    assert remove_mock.call_args[1]["blocklist"] is True
    assert not has_activity
    assert summary == ""
    assert any("inferior non-upgrade" in it.get("reason", "") for it in items)

    # Verify audit receipt was written
    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "queue_non_upgrade" in log_content
        assert "auto_purged_and_blocklisted" in log_content


def test_arr_proper_repack_config_auto_remediated(temp_env, monkeypatch):
    """Tier 1: Media management downloadPropersAndRepacks is auto-remediated to doNotPrefer."""
    _, audit_file = temp_env

    mock_cfg = {"id": 1, "downloadPropersAndRepacks": "preferAndUpgrade"}

    def mock_urlopen(req, timeout=8):
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        if method == "GET":
            return MockResponse(json.dumps(mock_cfg).encode())
        elif method == "PUT":
            data = json.loads(req.data.decode("utf-8"))
            mock_cfg.update(data)
            return MockResponse(json.dumps(mock_cfg).encode())
        return MockResponse(b"{}")

    monkeypatch.setattr(aqw.urllib.request, "urlopen", mock_urlopen)

    changed, old_val = aqw._auto_remediate_media_management("Sonarr", 8989, "mock_key")
    assert changed is True
    assert old_val == "preferAndUpgrade"
    assert mock_cfg["downloadPropersAndRepacks"] == "doNotPrefer"

    # Running a second time should detect it is already doNotPrefer
    changed_again, _ = aqw._auto_remediate_media_management("Sonarr", 8989, "mock_key")
    assert changed_again is False



def test_prowlarr_active_self_healing_probe_recovers_indexer(temp_env, monkeypatch):
    """Tier 1: Active self-healing probe re-tests indexer in backoff, resets state, and clears alarm."""
    _, audit_file = temp_env

    monkeypatch.setattr(pw, "_get_api_key", lambda: "mock_prowlarr_key")

    indexers_mock = [
        {"id": 2, "name": "NZBgeek", "enable": True},
        {"id": 4, "name": "DrunkenSlug", "enable": True},
    ]

    status_mock = [
        {"indexerId": 2, "disabledTill": "2026-09-30T03:30:00Z", "failureCount": 1}
    ]

    health_mock = [
        {"source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable due to failures: NZBgeek"}
    ]

    put_called = []
    cmd_called = []

    def mock_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        if method == "PUT" and "/indexer/2" in url:
            put_called.append(url)
            return MockResponse(b"{}")
        elif method == "POST" and "/command" in url:
            cmd_called.append(url)
            return MockResponse(b"{}")
        elif method == "POST" and "/indexer/test" in url:
            return MockResponse(b"{}")  # Probe succeeds!
        elif "/indexerstatus" in url:
            return MockResponse(json.dumps(status_mock).encode())
        elif "/indexer" in url:
            return MockResponse(json.dumps(indexers_mock).encode())
        elif "/health" in url:
            return MockResponse(json.dumps(health_mock).encode())
        return MockResponse(b"[]")

    monkeypatch.setattr(pw.urllib.request, "urlopen", mock_urlopen)

    has_act, summary, issues = pw.check_prowlarr(force=True)

    assert not has_act
    assert "nominal" in summary
    assert len(issues) == 0
    assert len(put_called) == 1
    assert len(cmd_called) == 1

    # Verify audit receipt was written
    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "auto_probed_and_recovered" in log_content
        assert "NZBgeek" in log_content


def test_prowlarr_two_indexer_pool_single_throttle_suppressed(temp_env, monkeypatch):
    """Tier 2: Single throttle in 2-indexer pool (NZBgeek + DrunkenSlug) is suppressed if DrunkenSlug is healthy."""
    _, audit_file = temp_env

    monkeypatch.setattr(pw, "_get_api_key", lambda: "mock_prowlarr_key")

    indexers_mock = [
        {"id": 2, "name": "NZBgeek", "enable": True},
        {"id": 4, "name": "DrunkenSlug", "enable": True},
    ]

    status_mock = [
        {"indexerId": 2, "disabledTill": "2026-09-30T03:30:00Z", "failureCount": 6}
    ]

    def mock_urlopen(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        if "/indexerstatus" in url:
            return MockResponse(json.dumps(status_mock).encode())
        elif "/indexer/test" in url:
            import urllib.error
            raise urllib.error.URLError("Probe failed")
        elif "/indexer" in url:
            return MockResponse(json.dumps(indexers_mock).encode())
        elif "/health" in url:
            return MockResponse(json.dumps([]).encode())
        return MockResponse(b"[]")

    monkeypatch.setattr(pw.urllib.request, "urlopen", mock_urlopen)

    has_act, summary, issues = pw.check_prowlarr(force=True)

    assert not has_act
    assert "nominal" in summary
    assert len(issues) == 0

    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "suppressed_transient_single_backoff" in log_content
        assert "NZBgeek" in log_content
        assert "1 healthy indexers active" in log_content


def test_arr_notification_status_auto_remediation(temp_env, monkeypatch):
    """Tier 1: Stale NotificationStatusCheck is auto-probed via CheckHealth and cleared silently."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: [])

    health_mock = [
        {
            "source": "NotificationStatusCheck",
            "type": "warning",
            "message": "Notifications unavailable due to failures: Discord"
        }
    ]
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: health_mock)

    auto_remed_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "_auto_remediate_notification_health", auto_remed_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert auto_remed_mock.call_count == 2
    assert not has_activity
    assert summary == ""
    assert any(it.get("title") == "NotificationStatusCheck" for it in items)


def test_arr_notification_status_unresolved_advisory_not_critical(temp_env, monkeypatch):
    """Tier 2: Unresolved NotificationStatusCheck alerts as advisory, never critical pipeline blocker."""
    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: [])

    health_mock = [
        {
            "source": "NotificationStatusCheck",
            "type": "warning",
            "message": "Notifications unavailable due to failures: Discord"
        }
    ]
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: health_mock)
    monkeypatch.setattr(aqw, "_auto_remediate_notification_health", lambda app, port, key: False)

    t0 = 1000000.0
    monkeypatch.setattr(aqw.time, "time", lambda: t0)
    has_act1, sum1, _ = aqw.run_watchdog(auto_fix=True, force_dispatch=False)
    assert not has_act1  # Debouncing, 0 elapsed

    # Run at T0 + 130 minutes: Should alert as advisory, NOT critical
    monkeypatch.setattr(aqw.time, "time", lambda: t0 + 7800)
    has_act2, sum2, items = aqw.run_watchdog(auto_fix=True, force_dispatch=False)
    assert has_act2
    assert "⚠️ **Arr Health Advisory (Non-Critical Warning)**" in sum2
    assert "🚨 **Arr Health Outage Alert (Critical Pipeline Blocker)**" not in sum2
    assert "NotificationStatusCheck" in sum2

    # Verify is_critical is False for all items
    for it in items:
        if isinstance(it, dict) and it.get("source") == "NotificationStatusCheck":
            assert it.get("is_critical") is False


def test_arr_id_mismatch_poison_grab_auto_remediated(temp_env, monkeypatch):
    """Tier 1: Indexer ID-mismatch poison grabs are auto-purged (+ siblings), blocklisted, and re-searched."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))

    queue_mock = [
        {
            "id": 751862477,
            "downloadId": "mock-jpod-e07",
            "seriesId": 345,
            "episodeId": 32874,
            "title": "JPod.2008.S01E07.1080p.AMZN.WEB-DL.H.264.SDR.DDP2.0.English-HONE",
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [
                {
                    "title": "JPod.2008.S01E07.1080p.AMZN.WEB-DL.H.264.SDR.DDP2.0.English-HONE",
                    "messages": [
                        "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible. See the FAQ for details."
                    ],
                }
            ],
            "series": {"path": "/data/media/tv/Six Feet Under (2001)"},
        },
        {
            "id": 751862478,
            "downloadId": "mock-jpod-e08",
            "seriesId": 345,
            "episodeId": 32875,
            "title": "JPod.2008.S01E08.1080p.AMZN.WEB-DL.H.264.SDR.DDP2.0.English-HONE",
            "status": "downloading",
            "trackedDownloadStatus": "ok",
            "statusMessages": [],
            "series": {"path": "/data/media/tv/Six Feet Under (2001)"},
        },
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    search_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)
    monkeypatch.setattr(aqw, "trigger_replacement_search", search_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert remove_mock.call_count == 2
    assert search_mock.call_count == 1
    assert search_mock.call_args[1]["episode_ids"] == [32874, 32875]
    assert not has_activity
    assert summary == ""
    assert any(
        "Indexer ID-mismatch poison grab" in it.get("reason", "")
        and "+1 poisoned sibling grab(s)" in it.get("reason", "")
        for it in items
    )

    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "queue_id_mismatch" in log_content
        assert "auto_purged_blocklisted_and_researched" in log_content


def test_extract_release_show_prefix():
    """Verify show prefix extraction for SxxExx episodic releases and Sxx season packs."""
    # Episodic SxxExx
    assert (
        aqw._extract_release_show_prefix("JPod.2008.S01E07.1080p.AMZN.WEB-DL.H.264.SDR.DDP2.0.English-HONE")
        == "jpod2008"
    )
    assert aqw._extract_release_show_prefix("Breaking.Bad.s05e16.720p.HDTV") == "breakingbad"
    assert aqw._extract_release_show_prefix("Show_Name-S02E01-Title") == "showname"

    # Season-pack Sxx
    assert (
        aqw._extract_release_show_prefix("The.Body.S01.1080p.NF.WEB-DL.DDP5.1.Atmos.H.264.DUAL-BiOMA")
        == "thebody"
    )
    assert aqw._extract_release_show_prefix("Severance.S01.2160p.ATVP.WEB-DL") == "severance"
    assert aqw._extract_release_show_prefix("Some.Show.s2.720p") == "someshow"

    # Non-matching releases (movies or releases without Sxx)
    assert aqw._extract_release_show_prefix("Inception.2010.1080p.BluRay") == ""
    assert aqw._extract_release_show_prefix("") == ""


def test_arr_id_mismatch_season_pack_deduplicates_download_id(temp_env, monkeypatch):
    """Season pack with ID mismatch: deduplicates downloadId, removes item once, and re-searches all episodes."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))

    title = "The.Body.S01.1080p.NF.WEB-DL.DDP5.1.Atmos.H.264.DUAL-BiOMA"
    mismatch_msg = [
        "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible. See the FAQ for details."
    ]
    queue_mock = [
        {
            "id": 801,
            "downloadId": "mock-the-body-s01",
            "seriesId": 500,
            "episodeId": 9001,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": mismatch_msg}],
            "series": {"path": "/data/media/tv/The Body (2020)"},
        },
        {
            "id": 802,
            "downloadId": "mock-the-body-s01",
            "seriesId": 500,
            "episodeId": 9002,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": mismatch_msg}],
            "series": {"path": "/data/media/tv/The Body (2020)"},
        },
        {
            "id": 803,
            "downloadId": "mock-the-body-s01",
            "seriesId": 500,
            "episodeId": 9003,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": mismatch_msg}],
            "series": {"path": "/data/media/tv/The Body (2020)"},
        },
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    search_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)
    monkeypatch.setattr(aqw, "trigger_replacement_search", search_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert remove_mock.call_count == 1
    remove_mock.assert_called_once_with(
        aqw.SONARR_PORT, "sonarr_mock_key", 801, remove_from_client=True, blocklist=True
    )
    assert search_mock.call_count == 1
    assert search_mock.call_args[1]["episode_ids"] == [9001, 9002, 9003]
    assert not has_activity
    assert summary == ""

    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "queue_id_mismatch" in log_content
        assert "auto_purged_blocklisted_and_researched" in log_content


def test_arr_non_upgrade_season_pack_deduplicates_download_id(temp_env, monkeypatch):
    """Season pack with non-upgrade rejection: deduplicates downloadId and purges once without spurious alerts."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))

    title = "Severance.S01.1080p.WEB-DL.DDP5.1.H.264"
    non_upg_msg = ["Not an upgrade for existing file"]
    queue_mock = [
        {
            "id": 901,
            "downloadId": "mock-severance-s01",
            "seriesId": 600,
            "episodeId": 9101,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": non_upg_msg}],
            "series": {"path": "/data/media/tv/Severance (2022)"},
        },
        {
            "id": 902,
            "downloadId": "mock-severance-s01",
            "seriesId": 600,
            "episodeId": 9102,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": non_upg_msg}],
            "series": {"path": "/data/media/tv/Severance (2022)"},
        },
        {
            "id": 903,
            "downloadId": "mock-severance-s01",
            "seriesId": 600,
            "episodeId": 9103,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": title, "messages": non_upg_msg}],
            "series": {"path": "/data/media/tv/Severance (2022)"},
        },
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert remove_mock.call_count == 1
    remove_mock.assert_called_once_with(
        aqw.SONARR_PORT, "sonarr_mock_key", 901, remove_from_client=True, blocklist=True
    )
    assert not has_activity
    assert summary == ""

    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "queue_non_upgrade" in log_content
        assert "auto_purged_and_blocklisted" in log_content


def test_is_legitimate_title_match():
    """Verify title-variant matching handles dropped prefixes, NFKD folding, and rejects unrelated titles."""
    assert aqw._is_legitimate_title_match(
        "The.Colour.of.Magic.S01.1080p.BluRay.x264-GROUP",
        "Terry Pratchett's The Colour of Magic",
    )
    assert aqw._is_legitimate_title_match(
        "Terry.Pratchetts.The.Colour.of.Magic.S01.1080p.BluRay",
        "The Colour of Magic",
    )
    assert aqw._is_legitimate_title_match(
        "The.Colour.of.Magic.2008.1080p.BluRay.x264-GROUP",
        "Terry Pratchett's The Colour of Magic",
    )
    assert aqw._is_legitimate_title_match("Élite.S01E01.1080p.NF.WEB-DL", "Elite")

    # Unrelated / too-short / partial-word titles must return False
    assert not aqw._is_legitimate_title_match(
        "JPod.2008.S01E07.1080p.AMZN.WEB-DL",
        "Six Feet Under",
    )
    assert not aqw._is_legitimate_title_match("The.Body.S01.1080p.NF.WEB-DL", "The Bodyguard")
    assert not aqw._is_legitimate_title_match("You.S01E01.1080p.WEB-DL", "You're the Worst")
    assert not aqw._is_legitimate_title_match("The.Colour.of.Magic.S01.1080p", "")


def test_arr_id_mismatch_legitimate_title_variant_auto_manual_import(temp_env, monkeypatch):
    """Tier 1: Legitimate prefix-dropped title match triggers ManualImport via downloadId-only preview without purging."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))
    monkeypatch.setattr(aqw, "_ssh_cmd", lambda cmd, timeout=15: (1, "", ""))

    title = "The.Colour.of.Magic.S01.1080p.BluRay.x264-GROUP"
    mismatch_msg = [
        "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible. See the FAQ for details."
    ]
    queue_mock = [
        {
            "id": 9101,
            "downloadId": "SABnzbd_nzo_magic_s01",
            "seriesId": 412,
            "episodeId": 8801,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "trackedDownloadState": "importBlocked",
            "statusMessages": [{"title": title, "messages": mismatch_msg}],
            "series": {
                "id": 412,
                "title": "Terry Pratchett's The Colour of Magic",
                "path": "/data/media/tv/Terry Pratchett's The Colour of Magic",
            },
        },
        {
            "id": 9102,
            "downloadId": "SABnzbd_nzo_magic_s01",
            "seriesId": 412,
            "episodeId": 8802,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "trackedDownloadState": "importBlocked",
            "statusMessages": [{"title": title, "messages": mismatch_msg}],
            "series": {
                "id": 412,
                "title": "Terry Pratchett's The Colour of Magic",
                "path": "/data/media/tv/Terry Pratchett's The Colour of Magic",
            },
        },
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    search_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)
    monkeypatch.setattr(aqw, "trigger_replacement_search", search_mock)

    preview_calls = []
    command_calls = []
    manualimport_preview = [
        {
            "path": "/data/usenet/complete/The.Colour.of.Magic.S01/part1.mkv",
            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
            "languages": [{"id": 1, "name": "English"}],
            "releaseGroup": "GROUP",
            "downloadId": "SABnzbd_nzo_magic_s01",
            "series": {"id": 412, "title": "Terry Pratchett's The Colour of Magic"},
            "episodes": [{"id": 8801}],
            "rejections": [
                {
                    "reason": "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible.",
                    "type": "permanent",
                }
            ],
        },
        {
            "path": "/data/usenet/complete/The.Colour.of.Magic.S01/part2.mkv",
            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
            "languages": [{"id": 1, "name": "English"}],
            "releaseGroup": "GROUP",
            "downloadId": "SABnzbd_nzo_magic_s01",
            "series": None,
            "episodes": [{"id": 8802}],
            "rejections": [{"reason": "Unknown Series", "type": "permanent"}],
        },
    ]

    def mock_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        if method == "GET" and "/api/v3/manualimport" in url:
            preview_calls.append(url)
            return MockResponse(json.dumps(manualimport_preview).encode())
        if method == "POST" and "/api/v3/command" in url:
            payload = json.loads(req.data.decode("utf-8"))
            command_calls.append(payload)
            return MockResponse(json.dumps({"id": 555, "name": "ManualImport"}).encode())
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(aqw.urllib.request, "urlopen", mock_urlopen)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert not remove_mock.called
    assert not search_mock.called
    assert len(preview_calls) == 1
    assert "downloadId=SABnzbd_nzo_magic_s01" in preview_calls[0]
    assert "filterExistingFiles=false" in preview_calls[0]
    assert "seriesId=" not in preview_calls[0]
    assert "movieId=" not in preview_calls[0]

    assert len(command_calls) == 1
    cmd = command_calls[0]
    assert cmd["name"] == "ManualImport"
    assert cmd["importMode"] == "auto"
    assert len(cmd["files"]) == 2
    assert cmd["files"][0]["seriesId"] == 412
    assert cmd["files"][0]["episodeIds"] == [8801]
    assert cmd["files"][1]["seriesId"] == 412
    assert cmd["files"][1]["episodeIds"] == [8802]

    assert not has_activity
    assert summary == ""
    assert any("Triggered ManualImport for 2 file(s)" in it.get("reason", "") for it in items)

    assert audit_file.exists()
    with open(audit_file) as f:
        log_content = f.read()
        assert "queue_id_mismatch_import" in log_content
        assert "auto_manual_import" in log_content


def test_arr_id_mismatch_radarr_legitimate_title_variant_auto_manual_import(temp_env, monkeypatch):
    """Tier 1: Radarr legitimate title-variant grab triggers ManualImport via downloadId-only preview."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))
    monkeypatch.setattr(aqw, "_ssh_cmd", lambda cmd, timeout=15: (1, "", ""))

    title = "The.Colour.of.Magic.2008.1080p.BluRay.x264-GROUP"
    queue_mock = [
        {
            "id": 9201,
            "downloadId": "SABnzbd_nzo_magic_movie",
            "movieId": 77,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [
                {
                    "title": title,
                    "messages": [
                        "Found matching movie via grab history, but release was matched to movie by ID. Automatic import is not possible."
                    ],
                }
            ],
            "movie": {"id": 77, "title": "Terry Pratchett's The Colour of Magic", "path": "/data/media/movies/Magic"},
        }
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Radarr" else [])
    remove_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)

    preview_calls = []
    command_calls = []

    def mock_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        if method == "GET" and "/api/v3/manualimport" in url:
            preview_calls.append(url)
            return MockResponse(
                json.dumps(
                    [
                        {
                            "path": "/data/usenet/complete/Magic/magic.mkv",
                            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
                            "languages": [{"id": 1, "name": "English"}],
                            "releaseGroup": "GROUP",
                            "downloadId": "SABnzbd_nzo_magic_movie",
                            "movie": {"id": 77},
                            "rejections": [],
                        }
                    ]
                ).encode()
            )
        if method == "POST" and "/api/v3/command" in url:
            command_calls.append(json.loads(req.data.decode("utf-8")))
            return MockResponse(json.dumps({"id": 556}).encode())
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(aqw.urllib.request, "urlopen", mock_urlopen)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert not remove_mock.called
    assert len(preview_calls) == 1
    assert "movieId=" not in preview_calls[0]
    assert len(command_calls) == 1
    assert command_calls[0]["files"][0]["movieId"] == 77
    assert not has_activity
    assert summary == ""


def test_arr_id_mismatch_unrelated_poison_grab_with_title_still_purges(temp_env, monkeypatch):
    """Tier 1: Unrelated poison grab still purges/blocklists and triggers replacement search even when target title is present."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))
    monkeypatch.setattr(aqw, "_ssh_cmd", lambda cmd, timeout=15: (1, "", ""))

    queue_mock = [
        {
            "id": 9301,
            "downloadId": "mock-poison-jpod",
            "seriesId": 345,
            "episodeId": 32874,
            "title": "JPod.2008.S01E07.1080p.AMZN.WEB-DL",
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [
                {
                    "title": "JPod.2008.S01E07.1080p.AMZN.WEB-DL",
                    "messages": [
                        "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible."
                    ],
                }
            ],
            "series": {"id": 345, "title": "Six Feet Under", "path": "/data/media/tv/Six Feet Under (2001)"},
        }
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    search_mock = MagicMock(return_value=True)
    manual_import_mock = MagicMock()
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)
    monkeypatch.setattr(aqw, "trigger_replacement_search", search_mock)
    monkeypatch.setattr(aqw, "_auto_manual_import_download", manual_import_mock)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert not manual_import_mock.called
    assert remove_mock.call_count == 1
    assert search_mock.call_count == 1
    assert search_mock.call_args[1]["episode_ids"] == [32874]
    assert not has_activity
    assert summary == ""


def test_arr_id_mismatch_legitimate_title_hard_rejection_escalates_without_purge(temp_env, monkeypatch):
    """Tier 3: Legitimate title match with hard rejections escalates to findings without purging or forcing ManualImport."""
    _, audit_file = temp_env

    monkeypatch.setattr(aqw, "_get_api_keys", lambda: ("sonarr_mock_key", "radarr_mock_key"))
    monkeypatch.setattr(aqw, "fetch_health", lambda app, port, key: [])
    monkeypatch.setattr(aqw, "_auto_remediate_media_management", lambda app, port, key: (False, ""))
    monkeypatch.setattr(aqw, "_ssh_cmd", lambda cmd, timeout=15: (1, "", ""))

    title = "The.Colour.of.Magic.S01.1080p.BluRay.x264-GROUP"
    queue_mock = [
        {
            "id": 9401,
            "downloadId": "SABnzbd_nzo_magic_rejected",
            "seriesId": 412,
            "episodeId": 8801,
            "title": title,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "statusMessages": [
                {
                    "title": title,
                    "messages": [
                        "Found matching series via grab history, but release was matched to series by ID. Automatic import is not possible."
                    ],
                }
            ],
            "series": {
                "id": 412,
                "title": "Terry Pratchett's The Colour of Magic",
                "path": "/data/media/tv/Terry Pratchett's The Colour of Magic",
            },
        }
    ]
    monkeypatch.setattr(aqw, "fetch_queue", lambda app, port, key: queue_mock if app == "Sonarr" else [])

    remove_mock = MagicMock(return_value=True)
    search_mock = MagicMock(return_value=True)
    monkeypatch.setattr(aqw, "remove_queue_item", remove_mock)
    monkeypatch.setattr(aqw, "trigger_replacement_search", search_mock)

    command_calls = []

    def mock_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        if method == "GET" and "/api/v3/manualimport" in url:
            return MockResponse(
                json.dumps(
                    [
                        {
                            "path": "/data/usenet/complete/The.Colour.of.Magic.S01/part1.mkv",
                            "quality": {"quality": {"id": 7, "name": "Bluray-1080p"}},
                            "series": {"id": 412},
                            "episodes": [{"id": 8801}],
                            "rejections": [
                                {"reason": "Episode wasn't requested", "type": "permanent"}
                            ],
                        }
                    ]
                ).encode()
            )
        if method == "POST" and "/api/v3/command" in url:
            command_calls.append(url)
            return MockResponse(b"{}")
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(aqw.urllib.request, "urlopen", mock_urlopen)

    has_activity, summary, items = aqw.run_watchdog(auto_fix=True, force_dispatch=True)

    assert not remove_mock.called
    assert not search_mock.called
    assert not command_calls
    assert has_activity
    assert "Arr Queue Warnings Detected" in summary
    assert title in summary



