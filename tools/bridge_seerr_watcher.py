"""Event-driven 10s Discord bridge watcher for active Seerr webhook cards.

Tracks only newly posted active Seerr webhook cards in #media-requests (and
recently active downloads within 15 minutes on startup/reload). Sleeps completely
with zero HTTP polling or CPU wakeups when idle.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

for _path in [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]:
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from tools.deliver_image import get_discord_token
    from tools.now_available_publisher import poll_plex_recently_added
    from tools.seerr_card_sync import (
        DEFAULT_CHANNEL_ID,
        SYNCABLE_STATUSES,
        TERMINAL_STATUSES,
        _fetch_discord_messages,
        _parse_iso_ts,
        parse_seerr_embed,
        parse_shelfmark_embed,
        sync_seerr_cards,
    )
except ImportError:
    from deliver_image import get_discord_token
    from now_available_publisher import poll_plex_recently_added
    from seerr_card_sync import (
        DEFAULT_CHANNEL_ID,
        SYNCABLE_STATUSES,
        TERMINAL_STATUSES,
        _fetch_discord_messages,
        _parse_iso_ts,
        parse_seerr_embed,
        parse_shelfmark_embed,
        sync_seerr_cards,
    )

POLL_INTERVAL_SECONDS = 10.0
SEARCH_IDLE_TIMEOUT_SECONDS = 600.0
MAX_TRACK_SECONDS = 21600.0
BOOTSTRAP_MAX_AGE_SECONDS = 900.0
BOOTSTRAP_MESSAGE_LIMIT = 10
PLEX_POLL_INTERVAL_SECONDS = 120.0


@dataclass
class TrackedSeerrCard:
    """Tracking state for an active Seerr webhook card."""

    message_id: str
    created_at: float
    last_activity_at: float


def _default_fetch_messages(channel_id: int | str, limit: int) -> list[dict[str, Any]]:
    """Fetch recent Discord messages using a short-lived requests Session."""
    session = requests.Session()
    try:
        token = get_discord_token()
        return _fetch_discord_messages(session, token, channel_id, limit)
    finally:
        session.close()


def _extract_embed_dict(embed: Any) -> dict[str, Any] | None:
    if hasattr(embed, "to_dict") and callable(embed.to_dict):
        raw = embed.to_dict()
        return raw if isinstance(raw, dict) else None
    if isinstance(embed, dict):
        return embed
    return None


def _parse_syncable_card(
    embed_dict: dict[str, Any],
    message_ts: str,
    author_name: str,
) -> dict[str, Any] | None:
    """Parse an active Seerr or Shelfmark embed if its status is syncable."""
    parsed = parse_seerr_embed(embed_dict, message_ts=message_ts) or parse_shelfmark_embed(
        embed_dict,
        message_ts=message_ts,
        author_name=author_name,
    )
    if not parsed:
        return None
    if parsed["current_status"].strip().lower() not in SYNCABLE_STATUSES:
        return None
    return parsed


class SeerrFastWatcher:
    """Event-driven 10s watcher that wakes only while active Seerr cards are tracked."""

    def __init__(
        self,
        channel_id: int | str = DEFAULT_CHANNEL_ID,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        search_idle_timeout: float = SEARCH_IDLE_TIMEOUT_SECONDS,
        max_track_seconds: float = MAX_TRACK_SECONDS,
        bootstrap_max_age: float = BOOTSTRAP_MAX_AGE_SECONDS,
        sync_fn: Callable[..., dict[str, Any]] | None = None,
        fetch_messages_fn: Callable[[int | str, int], list[dict[str, Any]]] | None = None,
        clock: Callable[[], float] | None = None,
        plex_poll_interval: float = PLEX_POLL_INTERVAL_SECONDS,
        plex_poll_fn: Callable[[], Any] | None = None,
    ) -> None:
        self.channel_id = channel_id
        self.poll_interval = float(poll_interval)
        self.search_idle_timeout = float(search_idle_timeout)
        self.max_track_seconds = float(max_track_seconds)
        self.bootstrap_max_age = float(bootstrap_max_age)
        self._sync_fn = sync_fn or sync_seerr_cards
        self._fetch_messages_fn = fetch_messages_fn
        self._clock = clock or time.time
        self.plex_poll_interval = float(plex_poll_interval)
        self._plex_poll_fn = plex_poll_fn or poll_plex_recently_added
        self._last_plex_poll_at = float(self._clock())
        self._tracked: dict[str, TrackedSeerrCard] = {}
        self._wake_event = asyncio.Event()

    def notify_message(self, msg: Any) -> bool:
        """Register an active Seerr webhook card from on_message and wake the watcher."""
        try:
            channel_id = getattr(getattr(msg, "channel", None), "id", None)
            if channel_id is None or str(channel_id) != str(self.channel_id):
                return False
            if not getattr(msg, "webhook_id", None):
                return False

            raw_id = getattr(msg, "id", None)
            if not raw_id:
                return False
            msg_id = str(raw_id)

            raw_embeds = getattr(msg, "embeds", None) or []
            created_attr = getattr(msg, "created_at", None)
            if created_attr is not None and hasattr(created_attr, "isoformat"):
                message_ts = created_attr.isoformat()
            else:
                message_ts = str(getattr(msg, "timestamp", "") or "")

            author_obj = getattr(msg, "author", None)
            author_name = str(
                getattr(author_obj, "name", None)
                or getattr(author_obj, "username", None)
                or ""
            ).strip()

            for embed in raw_embeds:
                embed_dict = _extract_embed_dict(embed)
                if not embed_dict:
                    continue
                if not _parse_syncable_card(embed_dict, message_ts, author_name):
                    continue

                now = float(self._clock())
                existing = self._tracked.get(msg_id)
                if existing is None:
                    self._tracked[msg_id] = TrackedSeerrCard(
                        message_id=msg_id,
                        created_at=now,
                        last_activity_at=now,
                    )
                else:
                    existing.last_activity_at = now
                self._wake_event.set()
                return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed inspecting message in SeerrFastWatcher: %s", exc)
        return False

    def bootstrap_recent(
        self,
        fetch_messages_fn: Callable[[int | str, int], list[dict[str, Any]]] | None = None,
    ) -> int:
        """Register recently posted active Seerr cards so reloads resume live progress."""
        fetcher = fetch_messages_fn or self._fetch_messages_fn or _default_fetch_messages
        try:
            messages = fetcher(self.channel_id, BOOTSTRAP_MESSAGE_LIMIT)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SeerrFastWatcher bootstrap_recent failed: %s", exc)
            return 0

        if not isinstance(messages, list):
            return 0

        now = float(self._clock())
        added = 0
        for msg in messages[:BOOTSTRAP_MESSAGE_LIMIT]:
            if not isinstance(msg, dict) or not msg.get("webhook_id"):
                continue
            raw_id = msg.get("id")
            if not raw_id:
                continue
            msg_id = str(raw_id)

            ts_raw = str(msg.get("timestamp") or "")
            msg_ts = _parse_iso_ts(ts_raw)
            if msg_ts is None or (now - msg_ts) > self.bootstrap_max_age:
                continue

            author_obj = msg.get("author")
            author_name = (
                str(author_obj.get("username") or author_obj.get("name") or "").strip()
                if isinstance(author_obj, dict)
                else ""
            )

            for embed in msg.get("embeds") or []:
                embed_dict = _extract_embed_dict(embed)
                if not embed_dict:
                    continue
                if not _parse_syncable_card(embed_dict, ts_raw, author_name):
                    continue

                if msg_id not in self._tracked:
                    self._tracked[msg_id] = TrackedSeerrCard(
                        message_id=msg_id,
                        created_at=msg_ts,
                        last_activity_at=now,
                    )
                    added += 1
                    self._wake_event.set()
                break

        return added

    async def poll_once(self) -> dict[str, Any] | None:
        """Run one targeted sync pass for currently tracked message IDs and prune finished/stale ones."""
        if not self._tracked:
            return None

        polled_ids = set(self._tracked.keys())
        try:
            summary = await asyncio.to_thread(
                self._sync_fn,
                channel_id=self.channel_id,
                limit=25,
                dry_run=False,
                message_ids=polled_ids,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("SeerrFastWatcher poll_once failed: %s", exc)
            return None

        now = float(self._clock())
        tracked_states = summary.get("tracked_states") if isinstance(summary, dict) else {}
        if not isinstance(tracked_states, dict):
            tracked_states = {}

        for msg_id in polled_ids:
            entry = self._tracked.get(msg_id)
            if entry is None:
                continue

            state = tracked_states.get(msg_id)
            if not isinstance(state, dict):
                self._tracked.pop(msg_id, None)
                continue

            norm_status = str(state.get("status") or "").strip().lower()
            if norm_status in TERMINAL_STATUSES:
                self._tracked.pop(msg_id, None)
                continue

            if state.get("has_active_queue") or state.get("updated"):
                entry.last_activity_at = now

            if (now - entry.last_activity_at) >= self.search_idle_timeout:
                self._tracked.pop(msg_id, None)
                continue

            if (now - entry.created_at) >= self.max_track_seconds:
                self._tracked.pop(msg_id, None)

        return summary

    async def _poll_plex_now(self) -> Any:
        """Run one Plex recently-added poll in a worker thread, failing soft."""
        self._last_plex_poll_at = float(self._clock())
        if self._plex_poll_fn is None:
            return None
        try:
            return await asyncio.to_thread(self._plex_poll_fn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("SeerrFastWatcher Plex poll failed: %s", exc)
            return None

    async def _maybe_poll_plex(self) -> Any:
        """Poll Plex recently-added when plex_poll_interval has elapsed."""
        if self.plex_poll_interval <= 0:
            return None
        now = float(self._clock())
        if (now - self._last_plex_poll_at) < self.plex_poll_interval:
            return None
        return await self._poll_plex_now()

    async def run_forever(self) -> None:
        """Sleep when idle until webhook or Plex poll interval; poll every 10s while cards exist."""
        while True:
            try:
                if not self._tracked:
                    self._wake_event.clear()
                    if not self._tracked:
                        if self.plex_poll_interval > 0:
                            elapsed = float(self._clock()) - self._last_plex_poll_at
                            remaining = max(0.0, self.plex_poll_interval - elapsed)
                            try:
                                await asyncio.wait_for(self._wake_event.wait(), timeout=remaining)
                            except TimeoutError:
                                await self._poll_plex_now()
                        else:
                            await self._wake_event.wait()
                    continue

                await self.poll_once()
                await self._maybe_poll_plex()

                if not self._tracked:
                    continue

                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("SeerrFastWatcher loop error: %s", exc)
                await asyncio.sleep(self.poll_interval)


_DEFAULT_WATCHER: SeerrFastWatcher | None = None


def get_seerr_watcher() -> SeerrFastWatcher:
    """Return the process-wide singleton SeerrFastWatcher."""
    global _DEFAULT_WATCHER
    if _DEFAULT_WATCHER is None:
        _DEFAULT_WATCHER = SeerrFastWatcher()
    return _DEFAULT_WATCHER


def notify_seerr_message(msg: Any) -> bool:
    """Sync, non-blocking, fail-soft hook for bridge on_message."""
    try:
        return get_seerr_watcher().notify_message(msg)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notify_seerr_message failed: %s", exc)
        return False


async def seerr_watcher_loop(
    bot: Any,
    watcher: SeerrFastWatcher | None = None,
) -> None:
    """Background asyncio loop for event-driven 10s Seerr webhook card updates."""
    del bot
    try:
        from tools.bridge_state import is_vulcan_agent

        if is_vulcan_agent():
            return
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping vulcan check in seerr_watcher_loop: %s", exc)

    active_watcher = watcher or get_seerr_watcher()
    try:
        bootstrapped = await asyncio.to_thread(active_watcher.bootstrap_recent)
        print(f"[Bridge SeerrWatcher] Worker initialized (bootstrapped={bootstrapped}).")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[Bridge SeerrWatcher] Bootstrap error (continuing): {exc}")

    await active_watcher.run_forever()
