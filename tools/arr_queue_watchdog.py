#!/usr/bin/env python3
# ruff: noqa
"""Autonomous Queue & Health Triage Watchdog for Radarr and Sonarr.

Monitors download, import queues, and system health across Host 1 (:7878 / :8989):
1. Tier 1 (Silent Auto-Remediation):
   - Repairs root-owned download permissions (chown 1026:100) and triggers download refresh.
   - Automatically configures LAN/Docker host whitelist for AllowedHostsCheck and re-verifies.
   - Logs receipts to /workspace/data/arr_triage_audit.jsonl with 0 chat noise.
2. Tier 2 (Noise & Advisory Filter):
   - Suppresses cosmetic/advisory checks (UpdateCheck, BranchCheck, PackageMaintainerMessage, etc.).
   - Extends non-critical warning debounce to 2 hours to eliminate transient jitter.
3. Tier 3 (True Blocker Escalation):
   - Escalates genuine pipeline blockers (DownloadClientUnavailable, MissingRootFolder, DiskSpaceCheck, DB corruption).
   - Dispatches actionable alerts or resolution notices to #homelab (1544955535722545253).
4. Persists state in /workspace/data/arr_queue_state.json to prevent duplicate spam.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
STATE_FILE = Path("/workspace/data/arr_queue_state.json")
AUDIT_LOG_FILE = Path("/workspace/data/arr_triage_audit.jsonl")

HEALTH_DEBOUNCE_CRITICAL = 900       # 15 minutes for critical outages (download client down, disk full)
HEALTH_DEBOUNCE_NON_CRITICAL = 7200  # 120 minutes (2h) grace period for unclassified warnings

for _p in ["/workspace", "/workspace/tools"]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tools.nas_config import resolve_nas_config
except ImportError:
    from nas_config import resolve_nas_config

HOST_1_IP, HOST_2_IP, SSH_PORT, SSH_USER, SSH_KEY = resolve_nas_config()

_EXTRA_ALLOWED_HOSTS = os.environ.get("HOMELAB_EXTRA_HOSTS", "")
HOMELAB_ALLOWED_HOSTS = (
    f"localhost,127.0.0.1,{HOST_1_IP},{HOST_2_IP},"
    + (f"{_EXTRA_ALLOWED_HOSTS.strip(',')}," if _EXTRA_ALLOWED_HOSTS.strip(",") else "")
    + "*.local,*.home,*.lan,*.localdomain,*.brock.ventures,*.ts.net,"
    + os.environ.get("ARR_LOCAL_HOSTS", "host,sonarr,radarr,prowlarr,overseerr,seerr,maintainerr,sabnzbd,tautulli,plex")
)

SONARR_PORT = 8989
RADARR_PORT = 7878
HOMELAB_CHANNEL_ID = 1544955535722545253
DOCKER_APPDATA_DIR = os.environ.get("DOCKER_APPDATA_DIR", os.path.join("/volume1", "docker", "appdata"))

# Benign / cosmetic health check sources that do not represent functional outages or broken services
IGNORED_HEALTH_SOURCES = {
    "UpdateCheck",
    "BranchCheck",
    "PackageMaintainerMessage",
    "MetadataConsumerDeprecated",
    "ProxyFailedTest",
    "SystemTimeCheck",
    "SystemTimeOffset"
}

# Critical health checks that indicate genuine pipeline blockage or service failure
CRITICAL_HEALTH_SOURCES = {
    "DownloadClientCheck",
    "DownloadClientUnavailable",
    "MissingRootFolder",
    "DiskSpaceCheck",
    "DatabaseLocked",
    "PostgresConnectionError",
    "CorruptDatabaseCheck",
    "MountCheck"
}


def _log_triage_action(app: str, category: str, action: str, details: str, auto_remediated: bool = True):
    """Record silent triage receipts in structured audit log."""
    try:
        AUDIT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp_pt": datetime.now(PT).strftime("%Y-%m-%d %I:%M:%S %p PT"),
            "app": app,
            "category": category,
            "action": action,
            "details": details,
            "auto_remediated": auto_remediated
        }
        with open(AUDIT_LOG_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"[ArrWatchdog] Warning writing triage audit log: {e}", file=sys.stderr)


def _get_api_keys() -> tuple[str, str]:
    sonarr_key = os.environ.get("SONARR_API_KEY", "")
    radarr_key = os.environ.get("RADARR_API_KEY", "")
    if sonarr_key and radarr_key:
        return sonarr_key, radarr_key

    c = [
        "ssh", "-i", SSH_KEY, "-p", str(SSH_PORT),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8",
        f"{SSH_USER}@{HOST_1_IP}",
        f"cat {DOCKER_APPDATA_DIR}/sonarr/config.xml {DOCKER_APPDATA_DIR}/radarr/config.xml 2>/dev/null"
    ]
    try:
        res = subprocess.run(c, capture_output=True, text=True, timeout=12)
        keys = re.findall(r"<ApiKey>(.*?)</ApiKey>", res.stdout)
        if len(keys) >= 2:
            return keys[0], keys[1]
        elif len(keys) == 1:
            return keys[0], keys[0]
    except Exception as e:
        print(f"[ArrWatchdog] Warning: failed to fetch API keys over SSH: {e}", file=sys.stderr)

    return "", ""


def _ssh_cmd(cmd: str, timeout: int = 15) -> tuple[int, str, str]:
    c = [
        "ssh", "-i", SSH_KEY, "-p", str(SSH_PORT),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8",
        f"{SSH_USER}@{HOST_1_IP}", cmd
    ]
    try:
        res = subprocess.run(c, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except Exception as e:
        return 1, "", str(e)


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {"seen_warnings": {}, "seen_health": {}, "last_check_at": None}


def _save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    tmp.replace(STATE_FILE)


def fetch_queue(app: str, port: int, api_key: str) -> list[dict]:
    url = f"http://{HOST_1_IP}:{port}/api/v3/queue/details"
    req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[ArrWatchdog] Error querying {app} queue: {e}", file=sys.stderr)
        return []


def fetch_health(app: str, port: int, api_key: str) -> list[dict]:
    url = f"http://{HOST_1_IP}:{port}/api/v3/health"
    req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"[ArrWatchdog] Error querying {app} health: {e}", file=sys.stderr)
        return []


def trigger_arr_refresh(port: int, api_key: str):
    url = f"http://{HOST_1_IP}:{port}/api/v3/command"
    req = urllib.request.Request(
        url,
        data=json.dumps({"name": "RefreshMonitoredDownloads"}).encode("utf-8"),
        headers={"X-Api-Key": api_key, "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=8):
            return True
    except Exception:
        return False


def _auto_remediate_allowed_hosts(app_name: str, port: int, api_key: str) -> bool:
    """Tier 1: Silently apply homelab allowedHosts whitelist via API and trigger CheckHealth."""
    url = f"http://{HOST_1_IP}:{port}/api/v3/config/host"
    try:
        req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
        with urllib.request.urlopen(req, timeout=8) as resp:
            cfg = json.loads(resp.read().decode())

        current_hosts = cfg.get("allowedHosts", "")
        if current_hosts and HOST_1_IP in current_hosts and "brock.ventures" in current_hosts and cfg.get("trustCgnatIpAddresses") is True:
            return True

        cfg["allowedHosts"] = HOMELAB_ALLOWED_HOSTS
        cfg["trustCgnatIpAddresses"] = True
        req_put = urllib.request.Request(
            url,
            data=json.dumps(cfg).encode("utf-8"),
            headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=8):
            pass

        cmd_url = f"http://{HOST_1_IP}:{port}/api/v3/command"
        req_cmd = urllib.request.Request(
            cmd_url,
            data=json.dumps({"name": "CheckHealth"}).encode("utf-8"),
            headers={"X-Api-Key": api_key, "Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req_cmd, timeout=8):
            pass

        _log_triage_action(
            app=app_name,
            category="health",
            action="auto_configured_allowed_hosts",
            details="Configured homelab allowedHosts whitelist and triggered CheckHealth",
            auto_remediated=True
        )
        return True
    except Exception as e:
        print(f"[ArrWatchdog] Failed to auto-remediate allowedHosts for {app_name}: {e}", file=sys.stderr)
        return False


def _auto_remediate_notification_health(app_name: str, port: int, api_key: str) -> bool:
    """Tier 1: Trigger CheckHealth to re-evaluate transient notification failures."""
    cmd_url = f"http://{HOST_1_IP}:{port}/api/v3/command"
    try:
        req_cmd = urllib.request.Request(
            cmd_url,
            data=json.dumps({"name": "CheckHealth"}).encode("utf-8"),
            headers={"X-Api-Key": api_key, "Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req_cmd, timeout=8):
            pass

        time.sleep(1)
        remaining = fetch_health(app_name, port, api_key)
        is_cleared = not any((h.get("source") == "NotificationStatusCheck") for h in remaining)
        if is_cleared:
            _log_triage_action(
                app=app_name,
                category="health",
                action="auto_cleared_stale_notification_health",
                details="Triggered CheckHealth and verified transient notification failure cleared",
                auto_remediated=True
            )
            return True
        return False
    except Exception as e:
        print(f"[ArrWatchdog] Failed to auto-remediate notification health for {app_name}: {e}", file=sys.stderr)
        return False


NON_UPGRADE_PATTERNS = [
    r"not a (?:custom format )?upgrade for existing",
    r"not an upgrade for existing",
    r"do(?:es)? not improve on existing",
    r"existing file meets cutoff",
    r"equal or higher preference"
]
NON_UPGRADE_RE = re.compile("|".join(NON_UPGRADE_PATTERNS), re.IGNORECASE)

ID_MISMATCH_PATTERNS = [
    r"matched to (?:series|movie) by id.*automatic import is not possible",
]
ID_MISMATCH_RE = re.compile("|".join(ID_MISMATCH_PATTERNS), re.IGNORECASE | re.DOTALL)

BENIGN_MANUAL_IMPORT_REJECTION_RE = re.compile(
    r"matched to (?:series|movie) by id|unknown (?:series|movie)",
    re.IGNORECASE,
)

_TITLE_STOPWORDS = frozenset(
    {"the", "a", "an", "of", "and", "or", "in", "on", "at", "to", "for", "by", "with"}
)
_RELEASE_SPLIT_RE = re.compile(
    r"[.\s_-]+(?:"
    r"S\d{1,2}(?:E\d{1,2})?"
    r"|2160p|1080p|720p|480p|576p|4k|uhd"
    r"|web[-.\s_]?dl|webdl|webrip|bluray|blu[-.\s_]?ray|bdrip|brrip|hdtv|sdtv|dvdrip|remux"
    r"|x264|x265|h\.?264|h\.?265|hevc|av1"
    r")\b",
    re.IGNORECASE,
)


def _normalize_title_tokens(title: str, strip_release_tokens: bool = False) -> list[str]:
    """Fold Unicode to ASCII and return normalized lowercase alphanumeric tokens."""
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    if strip_release_tokens:
        text = _RELEASE_SPLIT_RE.split(text, maxsplit=1)[0]
    text = text.replace("&", " and ")
    text = re.sub(r"['\u2018\u2019`]", "", text)
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", text.lower()) if tok]
    if strip_release_tokens and len(tokens) > 1 and re.fullmatch(r"(?:19|20)\d{2}", tokens[-1]):
        tokens.pop()
    return tokens


def _is_legitimate_title_match(release_title: str, target_title: str) -> bool:
    """Return True when a release's base title matches target_title (e.g. dropped prefix variants)."""
    base_tokens = _normalize_title_tokens(release_title, strip_release_tokens=True)
    target_tokens = _normalize_title_tokens(target_title, strip_release_tokens=False)
    if not base_tokens or not target_tokens:
        return False

    base_compact = "".join(base_tokens)
    target_compact = "".join(target_tokens)
    if base_compact == target_compact:
        return True

    def _meets_min_specificity(tokens: list[str], compact: str) -> bool:
        meaningful = [t for t in tokens if t not in _TITLE_STOPWORDS]
        return len(meaningful) >= 2 or len(compact) >= 6

    if not (_meets_min_specificity(base_tokens, base_compact) and _meets_min_specificity(target_tokens, target_compact)):
        return False

    base_phrase = " ".join(base_tokens)
    target_phrase = " ".join(target_tokens)
    if f" {base_phrase} " in f" {target_phrase} " or f" {target_phrase} " in f" {base_phrase} ":
        return True

    base_set = set(base_tokens)
    target_set = set(target_tokens)
    return base_set.issubset(target_set) or target_set.issubset(base_set)


def _is_benign_manual_import_rejection(rejection) -> tuple[bool, str]:
    """Return (is_benign, reason_text) for a manualimport entry rejection."""
    if isinstance(rejection, dict):
        reason = str(rejection.get("reason") or rejection.get("message") or "").strip()
    else:
        reason = str(rejection or "").strip()
    if not reason:
        return False, "unspecified rejection"
    return bool(BENIGN_MANUAL_IMPORT_REJECTION_RE.search(reason)), reason


def _auto_manual_import_download(app_name: str, port: int, api_key: str, item: dict) -> tuple[bool, str]:
    """Preview and trigger ManualImport for a verified title-variant grab using downloadId only."""
    download_id = item.get("downloadId")
    if not download_id:
        return False, "missing downloadId"

    preview_url = (
        f"http://{HOST_1_IP}:{port}/api/v3/manualimport"
        f"?downloadId={urllib.parse.quote(str(download_id))}&filterExistingFiles=false"
    )
    req_get = urllib.request.Request(preview_url, headers={"X-Api-Key": api_key})
    try:
        with urllib.request.urlopen(req_get, timeout=20) as resp:
            entries = json.loads(resp.read().decode())
    except Exception as e:
        return False, f"manualimport preview failed: {e}"

    if not isinstance(entries, list) or not entries:
        return False, "manualimport preview returned no files"

    files_payload: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return False, "invalid manualimport entry"

        for rej in entry.get("rejections") or []:
            is_benign, reason = _is_benign_manual_import_rejection(rej)
            if not is_benign:
                return False, f"hard rejection: {reason}"

        path = entry.get("path")
        quality = entry.get("quality")
        if not path or not quality:
            return False, "missing path or quality in manualimport entry"

        file_entry = {
            "path": path,
            "quality": quality,
            "languages": entry.get("languages") or [],
            "releaseGroup": entry.get("releaseGroup") or "",
            "downloadId": entry.get("downloadId") or download_id,
        }

        if app_name == "Sonarr":
            series_obj = entry.get("series")
            series_id = series_obj.get("id") if isinstance(series_obj, dict) else None
            if series_id is None:
                series_id = item.get("seriesId")
            episodes = entry.get("episodes") or []
            episode_ids = [
                ep.get("id") for ep in episodes if isinstance(ep, dict) and ep.get("id") is not None
            ]
            if series_id is None or not episode_ids:
                return False, "missing seriesId or episodeIds in manualimport entry"
            file_entry["seriesId"] = series_id
            file_entry["episodeIds"] = episode_ids
        else:
            movie_obj = entry.get("movie")
            movie_id = movie_obj.get("id") if isinstance(movie_obj, dict) else None
            if movie_id is None:
                movie_id = item.get("movieId")
            if movie_id is None:
                return False, "missing movieId in manualimport entry"
            file_entry["movieId"] = movie_id

        files_payload.append(file_entry)

    cmd_url = f"http://{HOST_1_IP}:{port}/api/v3/command"
    cmd_payload = {
        "name": "ManualImport",
        "files": files_payload,
        "importMode": "auto",
    }
    req_post = urllib.request.Request(
        cmd_url,
        data=json.dumps(cmd_payload).encode("utf-8"),
        headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req_post, timeout=25) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code in (200, 201):
                return True, f"Triggered ManualImport for {len(files_payload)} file(s)"
            return False, f"unexpected ManualImport HTTP status {status_code}"
    except Exception as e:
        return False, f"ManualImport command failed: {e}"


def _extract_release_show_prefix(title: str) -> str:
    """Extract normalized show prefix prior to Sxx / SxxExx token for sibling poison detection."""
    parts = re.split(r"[.\s_-]+S\d{1,2}(?:E\d{1,2})?\b", title or "", maxsplit=1, flags=re.IGNORECASE)
    if len(parts) > 1 and parts[0].strip():
        return re.sub(r"[^a-z0-9]+", "", parts[0].lower())
    return ""


def _collect_same_download_siblings(
    queue: list[dict],
    raw_download_id: str,
    purged_queue_ids: set[int],
) -> tuple[list[int], list[int]]:
    """Mark all queue rows sharing downloadId as purged and collect their episode/movie IDs."""
    if not raw_download_id:
        return [], []
    collected_ep_ids: list[int] = []
    collected_movie_ids: list[int] = []
    for row in queue:
        if row.get("downloadId") == raw_download_id:
            row_id = row.get("id")
            if row_id is not None:
                purged_queue_ids.add(row_id)
            ep_id = row.get("episodeId")
            if ep_id is not None and ep_id not in collected_ep_ids:
                collected_ep_ids.append(ep_id)
            mv_id = row.get("movieId")
            if mv_id is not None and mv_id not in collected_movie_ids:
                collected_movie_ids.append(mv_id)
    return collected_ep_ids, collected_movie_ids


def trigger_replacement_search(
    app_name: str,
    port: int,
    api_key: str,
    episode_ids: list[int] | None = None,
    movie_ids: list[int] | None = None,
) -> bool:
    """Trigger EpisodeSearch (Sonarr) or MoviesSearch (Radarr) after blocklisting a poisoned grab."""
    url = f"http://{HOST_1_IP}:{port}/api/v3/command"
    if app_name == "Sonarr" and episode_ids:
        payload = {"name": "EpisodeSearch", "episodeIds": sorted(set(episode_ids))}
    elif app_name == "Radarr" and movie_ids:
        payload = {"name": "MoviesSearch", "movieIds": sorted(set(movie_ids))}
    else:
        return False
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status in (200, 201)
    except Exception as e:
        print(f"[ArrWatchdog] Failed to trigger replacement search on {app_name}: {e}", file=sys.stderr)
        return False


def remove_queue_item(port: int, api_key: str, queue_id: int, remove_from_client: bool = True, blocklist: bool = True) -> bool:
    """Delete an unwanted queue item, removing files from download client and blocklisting."""
    url = (
        f"http://{HOST_1_IP}:{port}/api/v3/queue/{queue_id}"
        f"?removeFromClient={'true' if remove_from_client else 'false'}"
        f"&blocklist={'true' if blocklist else 'false'}"
    )
    req = urllib.request.Request(url, headers={"X-Api-Key": api_key}, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.status in (200, 204)
    except Exception as e:
        print(f"[ArrWatchdog] Failed to remove queue item {queue_id}: {e}", file=sys.stderr)
        return False


def _auto_remediate_media_management(app_name: str, port: int, api_key: str) -> tuple[bool, str]:
    """Ensure downloadPropersAndRepacks is set to doNotPrefer to defer upgrade evaluation to Custom Formats."""
    url = f"http://{HOST_1_IP}:{port}/api/v3/config/mediamanagement"
    try:
        req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
        with urllib.request.urlopen(req, timeout=8) as resp:
            cfg = json.loads(resp.read().decode())

        old_val = cfg.get("downloadPropersAndRepacks")
        if old_val == "doNotPrefer":
            return False, ""

        cfg["downloadPropersAndRepacks"] = "doNotPrefer"
        req_put = urllib.request.Request(
            url,
            data=json.dumps(cfg).encode("utf-8"),
            headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
            method="PUT"
        )
        with urllib.request.urlopen(req_put, timeout=8):
            pass

        _log_triage_action(
            app=app_name,
            category="config",
            action="auto_configured_proper_repack_policy",
            details=f"Changed downloadPropersAndRepacks from '{old_val}' to 'doNotPrefer' to prevent grabbing non-upgrades",
            auto_remediated=True
        )
        return True, old_val or "unknown"
    except Exception as e:
        print(f"[ArrWatchdog] Failed to auto-remediate media management for {app_name}: {e}", file=sys.stderr)
        return False, ""


def run_watchdog(auto_fix: bool = True, force_dispatch: bool = False) -> tuple[bool, str, list[dict]]:
    sonarr_key, radarr_key = _get_api_keys()
    state = _load_state()
    seen_warnings = state.setdefault("seen_warnings", {})
    seen_health = state.setdefault("seen_health", {})

    findings = []
    remediated = []
    active_keys = set()
    active_health_keys = set()
    health_alerts = []
    health_resolutions = []

    apps = [
        ("Radarr", RADARR_PORT, radarr_key, "movie"),
        ("Sonarr", SONARR_PORT, sonarr_key, "series")
    ]

    now_ts = time.time()
    now_str = datetime.now(PT).strftime("%Y-%m-%d %I:%M %p PT")

    for app_name, port, key, entity_type in apps:
        # Tier 1 Auto-Remediation: Preventative proper/repack configuration drift
        if auto_fix and key:
            changed, old_val = _auto_remediate_media_management(app_name, port, key)
            if changed:
                remediated.append({
                    "app": app_name,
                    "title": "MediaManagement.downloadPropersAndRepacks",
                    "path": "Media Management Settings",
                    "reason": f"Config drift detected ('{old_val}'). Auto-remediated to 'doNotPrefer' to defer upgrade scoring to Custom Formats."
                })

        # 1. Inspect queue & download imports
        queue = fetch_queue(app_name, port, key)
        purged_queue_ids: set[int] = set()
        purged_download_ids: set[str] = set()
        for item in queue:
            if item.get("id") in purged_queue_ids or (
                item.get("downloadId") and item.get("downloadId") in purged_download_ids
            ):
                continue
            tracked_status = item.get("trackedDownloadStatus", "").lower()
            status = item.get("status", "").lower()
            status_msgs = item.get("statusMessages", [])
            item_title = item.get("title") or "Unknown"
            download_id = item.get("downloadId") or str(item.get("id"))
            unique_key = f"{app_name}:{download_id}"
            active_keys.add(unique_key)

            has_error_msg = False
            msg_texts = []
            for sm in status_msgs:
                t = sm.get("title", "")
                m = sm.get("messages", [])
                full_msg = f"{t}: {'; '.join(m)}" if m else t
                msg_texts.append(full_msg)
                low_m = full_msg.lower()
                if any(w in low_m for w in ["denied", "failed to import", "unauthorized", "missing", "error"]):
                    has_error_msg = True

            is_warning = tracked_status in ("warning", "error") or has_error_msg

            # Benign metadata holds (e.g. TBA title waiting for Skyhook sync) are not queue failures
            is_only_tba = bool(msg_texts and all("tba title" in m.lower() for m in msg_texts))
            if is_only_tba and not has_error_msg:
                continue

            if not is_warning:
                continue

            entity = item.get(entity_type) or {}
            target_path = entity.get("path") or ""
            nas_path = target_path
            if target_path.startswith("/data/"):
                nas_path = f"/volume1{target_path}"

            is_perm_issue = False
            owner_uid = None
            if nas_path:
                quoted_path = shlex.quote(nas_path)
                code, out, _ = _ssh_cmd(f"ls -ldn {quoted_path} 2>/dev/null")
                if code == 0 and out.strip():
                    parts = out.strip().split()
                    if len(parts) >= 3:
                        owner_uid = parts[2]
                        if owner_uid == "0":
                            is_perm_issue = True

            remediation_done = False
            if is_perm_issue and auto_fix and nas_path:
                quoted_path = shlex.quote(nas_path)
                fix_code, _, fix_err = _ssh_cmd(f"sudo chown -R 1026:100 {quoted_path}")
                if fix_code == 0:
                    remediation_done = True
                    trigger_arr_refresh(port, key)
                    remediated_entry = {
                        "app": app_name,
                        "title": item_title,
                        "path": nas_path,
                        "reason": "Owned by root (UID 0). Auto-remediated to 1026:100 and refreshed scan."
                    }
                    remediated.append(remediated_entry)
                    _log_triage_action(
                        app=app_name,
                        category="queue_permission",
                        action="auto_chown_uid_0",
                        details=f"Path: {nas_path} | Item: {item_title}",
                        auto_remediated=True
                    )

            # Tier 1 Auto-Remediation: Inferior non-upgrade releases blocked at import
            is_non_upgrade = bool(msg_texts and any(NON_UPGRADE_RE.search(m) for m in msg_texts))
            if not remediation_done and is_non_upgrade and auto_fix:
                queue_item_id = item.get("id")
                if queue_item_id and remove_queue_item(port, key, queue_item_id, remove_from_client=True, blocklist=True):
                    remediation_done = True
                    purged_queue_ids.add(queue_item_id)
                    raw_download_id = item.get("downloadId")
                    if raw_download_id:
                        purged_download_ids.add(raw_download_id)
                        _collect_same_download_siblings(queue, raw_download_id, purged_queue_ids)
                    matching_msg = next((m for m in msg_texts if NON_UPGRADE_RE.search(m)), "Rejected non-upgrade")
                    remediated_entry = {
                        "app": app_name,
                        "title": item_title,
                        "path": "Download Queue",
                        "reason": f"Rejected by {app_name} as inferior non-upgrade ({matching_msg}). Auto-purged from download client and blocklisted."
                    }
                    remediated.append(remediated_entry)
                    _log_triage_action(
                        app=app_name,
                        category="queue_non_upgrade",
                        action="auto_purged_and_blocklisted",
                        details=f"Item: {item_title} (ID: {queue_item_id}) | Reason: {matching_msg}",
                        auto_remediated=True
                    )

            # Tier 1 Auto-Remediation: Indexer ID-mismatch / wrong-series poison grabs blocked at import
            is_id_mismatch = bool(msg_texts and any(ID_MISMATCH_RE.search(m) for m in msg_texts))
            if not remediation_done and is_id_mismatch and auto_fix:
                target_title = entity.get("title") or ""
                if _is_legitimate_title_match(item_title, target_title):
                    ok, import_reason = _auto_manual_import_download(app_name, port, key, item)
                    if ok:
                        remediation_done = True
                        queue_item_id = item.get("id")
                        if queue_item_id is not None:
                            purged_queue_ids.add(queue_item_id)
                        raw_download_id = item.get("downloadId")
                        if raw_download_id:
                            purged_download_ids.add(raw_download_id)
                            _collect_same_download_siblings(queue, raw_download_id, purged_queue_ids)
                        remediated.append({
                            "app": app_name,
                            "title": item_title,
                            "path": "Download Queue",
                            "reason": f"Legitimate title-variant ID match for '{target_title}'. {import_reason}."
                        })
                        _log_triage_action(
                            app=app_name,
                            category="queue_id_mismatch_import",
                            action="auto_manual_import",
                            details=f"Item: {item_title} | Target: {target_title} | {import_reason}",
                            auto_remediated=True,
                        )
                else:
                    queue_item_id = item.get("id")
                    if queue_item_id and remove_queue_item(port, key, queue_item_id, remove_from_client=True, blocklist=True):
                        remediation_done = True
                        purged_queue_ids.add(queue_item_id)
                        raw_download_id = item.get("downloadId")
                        if raw_download_id:
                            purged_download_ids.add(raw_download_id)
                        same_dl_eps, same_dl_movies = _collect_same_download_siblings(
                            queue, raw_download_id or "", purged_queue_ids
                        )
                        affected_ep_ids = list(same_dl_eps)
                        if item.get("episodeId") and item["episodeId"] not in affected_ep_ids:
                            affected_ep_ids.append(item["episodeId"])
                        affected_movie_ids = list(same_dl_movies)
                        if item.get("movieId") and item["movieId"] not in affected_movie_ids:
                            affected_movie_ids.append(item["movieId"])
                        sibling_count = 0

                        # Also purge any queued sibling episodes for the same series sharing the mismatched show prefix
                        bad_prefix = _extract_release_show_prefix(item_title)
                        target_series_id = item.get("seriesId")
                        if bad_prefix and target_series_id:
                            for sib in queue:
                                sib_id = sib.get("id")
                                if not sib_id or sib_id in purged_queue_ids:
                                    continue
                                if sib.get("seriesId") == target_series_id and _extract_release_show_prefix(sib.get("title", "")) == bad_prefix:
                                    if remove_queue_item(port, key, sib_id, remove_from_client=True, blocklist=True):
                                        purged_queue_ids.add(sib_id)
                                        sib_dl_id = sib.get("downloadId")
                                        if sib_dl_id:
                                            purged_download_ids.add(sib_dl_id)
                                            sib_eps, sib_movies = _collect_same_download_siblings(
                                                queue, sib_dl_id, purged_queue_ids
                                            )
                                            for ep in sib_eps:
                                                if ep not in affected_ep_ids:
                                                    affected_ep_ids.append(ep)
                                            for mv in sib_movies:
                                                if mv not in affected_movie_ids:
                                                    affected_movie_ids.append(mv)
                                        sibling_count += 1
                                        if sib.get("episodeId") and sib["episodeId"] not in affected_ep_ids:
                                            affected_ep_ids.append(sib["episodeId"])

                        re_searched = trigger_replacement_search(
                            app_name,
                            port,
                            key,
                            episode_ids=affected_ep_ids,
                            movie_ids=affected_movie_ids,
                        )
                        sib_note = f" (+{sibling_count} poisoned sibling grab(s))" if sibling_count else ""
                        search_note = " and triggered replacement search" if re_searched else ""
                        remediated_entry = {
                            "app": app_name,
                            "title": item_title,
                            "path": "Download Queue",
                            "reason": (
                                f"Indexer ID-mismatch poison grab blocked by {app_name}{sib_note}. "
                                f"Auto-purged from download client, blocklisted{search_note}."
                            ),
                        }
                        remediated.append(remediated_entry)
                        _log_triage_action(
                            app=app_name,
                            category="queue_id_mismatch",
                            action="auto_purged_blocklisted_and_researched",
                            details=(
                                f"Item: {item_title} (ID: {queue_item_id}){sib_note} | "
                                f"Re-searched episodes={affected_ep_ids} movies={affected_movie_ids} (ok={re_searched})"
                            ),
                            auto_remediated=True,
                        )

            if not remediation_done:
                findings.append({
                    "app": app_name,
                    "title": item_title,
                    "download_id": download_id,
                    "status": tracked_status or status,
                    "messages": msg_texts,
                    "path": nas_path,
                    "owner_uid": owner_uid,
                    "is_perm_issue": is_perm_issue
                })

        # 2. Inspect /api/v3/health with 3-tier triage
        health_items = fetch_health(app_name, port, key)
        for h in health_items:
            source = h.get("source") or "General"
            htype = (h.get("type") or "warning").lower()
            msg = h.get("message") or ""

            if htype not in ("error", "warning"):
                continue

            # Tier 1 Auto-Remediations:
            if source == "AllowedHostsCheck":
                if auto_fix:
                    if _auto_remediate_allowed_hosts(app_name, port, key):
                        remediated.append({
                            "app": app_name,
                            "title": "AllowedHostsCheck",
                            "path": "General Settings",
                            "reason": "AllowedHosts was unconfigured. Auto-applied LAN host whitelist and triggered health refresh."
                        })
                        continue
                # Suppress from user-facing outage alerts
                continue

            if source == "NotificationStatusCheck":
                if auto_fix:
                    if _auto_remediate_notification_health(app_name, port, key):
                        remediated.append({
                            "app": app_name,
                            "title": "NotificationStatusCheck",
                            "path": "Notification Settings",
                            "reason": "Transient notification timeout detected. Auto-triggered CheckHealth refresh and verified cleared."
                        })
                        continue

            # Tier 2 Filter: Suppress benign advisory sources and cancellations
            if source in IGNORED_HEALTH_SOURCES or "TaskCanceledException" in msg:
                continue

            hkey = f"{app_name}:{source}"
            active_health_keys.add(hkey)

            # Determine appropriate debounce threshold
            is_critical = (source in CRITICAL_HEALTH_SOURCES) or (htype == "error")
            debounce_limit = HEALTH_DEBOUNCE_CRITICAL if is_critical else HEALTH_DEBOUNCE_NON_CRITICAL

            if hkey not in seen_health:
                seen_health[hkey] = {
                    "app": app_name,
                    "source": source,
                    "type": htype,
                    "message": msg,
                    "is_critical": is_critical,
                    "first_seen_ts": now_ts,
                    "first_seen_str": now_str,
                    "alerted": False
                }
            else:
                seen_health[hkey]["message"] = msg
                seen_health[hkey]["type"] = htype
                seen_health[hkey]["is_critical"] = is_critical
                elapsed = now_ts - seen_health[hkey].get("first_seen_ts", now_ts)
                if (elapsed >= debounce_limit or force_dispatch) and not seen_health[hkey].get("alerted", False):
                    seen_health[hkey]["alerted"] = True
                    health_alerts.append({
                        "app": app_name,
                        "source": source,
                        "type": htype,
                        "message": msg,
                        "is_critical": is_critical,
                        "elapsed_mins": int(elapsed / 60),
                        "first_seen_str": seen_health[hkey].get("first_seen_str", now_str)
                    })

    # Clean up stale queue warnings
    stale_keys = [k for k in seen_warnings if k not in active_keys]
    for k in stale_keys:
        del seen_warnings[k]

    new_warnings = []
    for f in findings:
        ukey = f"{f['app']}:{f['download_id']}"
        sig = f"{f['status']}|{','.join(f['messages'])}"
        if seen_warnings.get(ukey) != sig or force_dispatch:
            seen_warnings[ukey] = sig
            new_warnings.append(f)

    # Check for resolved health issues
    stale_health_keys = [k for k in list(seen_health.keys()) if k not in active_health_keys]
    for k in stale_health_keys:
        entry = seen_health[k]
        if entry.get("alerted", False):
            dur_mins = int((now_ts - entry.get("first_seen_ts", now_ts)) / 60)
            health_resolutions.append({
                "app": entry["app"],
                "source": entry["source"],
                "message": entry["message"],
                "is_critical": bool(entry.get("is_critical", False)),
                "duration_mins": max(dur_mins, 1)
            })
        del seen_health[k]

    state["last_check_at"] = now_str
    _save_state(state)

    # Successful Tier 1 auto-remediations are logged silently to AUDIT_LOG_FILE (0 chat noise).
    # Only surface un-remediated queue warnings, sustained health alerts, or outage resolutions.
    lines = []

    if new_warnings:
        if lines:
            lines.append("")
        lines.append("⚠️ **Arr Queue Warnings Detected**")
        for w in new_warnings:
            lines.append(f"• **{w['app']}**: `{w['title']}`")
            for m in w["messages"]:
                lines.append(f"  ──► Issue: {m}")
            if w.get("is_perm_issue"):
                lines.append(f"  ──► Root cause: Directory owned by root (`{w['path']}`). Run `sudo chown -R 1026:100`.")

    if health_alerts:
        if lines:
            lines.append("")
        has_critical = any(ha.get("is_critical") for ha in health_alerts)
        if has_critical:
            lines.append("🚨 **Arr Health Outage Alert (Critical Pipeline Blocker)**")
        else:
            lines.append("⚠️ **Arr Health Advisory (Non-Critical Warning)**")
        for ha in health_alerts:
            severity = "CRITICAL" if ha.get("is_critical") else ha['type'].upper()
            lines.append(f"• **{ha['app']}**: `{ha['source']}` ({severity})")
            lines.append(f"  ──► Details: {ha['message']}")
            lines.append(f"  ──► Persisting since: {ha['first_seen_str']} ({ha['elapsed_mins']} mins ago)")

    if health_resolutions:
        if lines:
            lines.append("")
        lines.append("✅ **Arr Health Issue Resolved**")
        for hr in health_resolutions:
            lines.append(f"• **{hr['app']}**: `{hr['source']}`")
            lines.append(f"  ──► The following issue is resolved (cleared after {hr['duration_mins']} mins): {hr['message']}")

    summary_text = "\n".join(lines)
    has_activity = bool(new_warnings or health_alerts or health_resolutions)

    return has_activity, summary_text, findings + remediated + health_alerts + health_resolutions


def main():
    parser = argparse.ArgumentParser(description="Autonomous Arr Queue & Health Triage Watchdog")
    parser.add_argument("--no-auto-fix", action="store_true", help="Disable automatic root permission remediation")
    parser.add_argument("--force", action="store_true", help="Ignore state cache and evaluate all warnings")
    parser.add_argument("--dispatch", action="store_true", help="Dispatch report via outbox if issues found")
    parser.add_argument("--quiet", action="store_true", help="Suppress output if no action taken")
    args = parser.parse_args()

    has_activity, summary, items = run_watchdog(auto_fix=not args.no_auto_fix, force_dispatch=args.force)

    if has_activity:
        print(summary)
        if args.dispatch:
            from tools.outbox import queue_outbox_message
            queue_outbox_message(
                channel="homelab",
                content=summary
            )
            # Mirror sustained critical health alerts or restoral notices to #server-updates
            # Non-critical advisories (like webhook notifications) stay in #homelab only
            has_critical = any(
                item.get("is_critical") for item in items if isinstance(item, dict) and item.get("is_critical")
            )
            if has_critical:
                queue_outbox_message(
                    channel="server-updates",
                    content=summary
                )
            print("[ArrWatchdog] Dispatched notification to outbox.", file=sys.stderr)
    elif not args.quiet:
        print("[ArrWatchdog] All Radarr and Sonarr queues and health checks nominal (0 issues).")

    sys.exit(0)


if __name__ == "__main__":
    main()
