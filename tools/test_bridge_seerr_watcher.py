"""Unit tests for tools/bridge_seerr_watcher.py."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if sys.path[0] != REPO_ROOT:
    sys.path.insert(0, REPO_ROOT)

import tools.bridge_seerr_watcher as bsw
from tools.seerr_card_sync import DEFAULT_CHANNEL_ID


class FakeEmbed:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


def _make_discord_msg(
    msg_id: str = "1001",
    channel_id: int | None = DEFAULT_CHANNEL_ID,
    webhook_id: int | str | None = 1453553876241350687,
    title: str = "Movie Request Automatically Approved: Dune (2021)",
    status: str = "Processing",
    use_to_dict: bool = True,
) -> SimpleNamespace:
    embed_dict = {
        "title": title,
        "fields": [
            {"name": "Requested By", "value": "ryan", "inline": True},
            {"name": "Request Status", "value": status, "inline": True},
        ],
    }
    embed_obj: Any = FakeEmbed(embed_dict) if use_to_dict else embed_dict
    channel = SimpleNamespace(id=channel_id) if channel_id is not None else None
    return SimpleNamespace(
        id=msg_id,
        channel=channel,
        webhook_id=webhook_id,
        embeds=[embed_obj],
        created_at=datetime(2026, 12, 6, 12, 0, tzinfo=UTC),
    )


def _make_raw_msg(
    msg_id: str,
    ts_epoch: float,
    status: str = "Processing",
    webhook_id: str | None = "wh-1",
    title: str = "Movie Request Automatically Approved: Dune (2021)",
) -> dict[str, Any]:
    iso_ts = datetime.fromtimestamp(ts_epoch, tz=UTC).isoformat()
    return {
        "id": msg_id,
        "webhook_id": webhook_id,
        "timestamp": iso_ts,
        "embeds": [{
            "title": title,
            "fields": [
                {"name": "Requested By", "value": "ryan", "inline": True},
                {"name": "Request Status", "value": status, "inline": True},
            ],
        }],
    }


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0):
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def test_zero_polls_when_idle_and_webhook_wakes_watcher():
    clock = FakeClock()
    calls: list[set[str]] = []

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        mids = set(kwargs["message_ids"])
        calls.append(mids)
        return {
            "scanned": len(mids),
            "candidates": len(mids),
            "updated": 1,
            "skipped": 0,
            "errors": 0,
            "changes": [],
            "tracked_states": {
                mid: {
                    "status": "Available",
                    "has_active_queue": False,
                    "has_progress": False,
                    "updated": True,
                }
                for mid in mids
            },
        }

    watcher = bsw.SeerrFastWatcher(poll_interval=0.01, sync_fn=fake_sync, clock=clock)

    async def scenario() -> None:
        task = asyncio.create_task(watcher.run_forever())
        try:
            await asyncio.sleep(0.05)
            assert calls == []
            assert not watcher._tracked

            msg = _make_discord_msg(msg_id="m-wake", status="Processing")
            assert watcher.notify_message(msg) is True

            await asyncio.sleep(0.05)
            assert calls == [{"m-wake"}]
            assert watcher._tracked == {}

            # Remains completely idle after card finishes
            await asyncio.sleep(0.05)
            assert len(calls) == 1
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())


def test_ignores_non_webhook_other_channel_and_terminal_messages():
    watcher = bsw.SeerrFastWatcher(clock=FakeClock())

    assert watcher.notify_message(_make_discord_msg(msg_id="1", channel_id=999999)) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="2", channel_id=None)) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="3", webhook_id=None)) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="4", title="Radarr Grabbed: Dune")) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="5", status="Available")) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="6", status="Declined")) is False
    assert watcher.notify_message(_make_discord_msg(msg_id="7", status="Failed")) is False
    assert watcher.notify_message(object()) is False
    assert watcher._tracked == {}
    assert not watcher._wake_event.is_set()

    # Plain dict embed + Pending Approval / Partially Available are accepted
    assert watcher.notify_message(
        _make_discord_msg(msg_id="8", status="Pending Approval", use_to_dict=False)
    ) is True
    assert watcher.notify_message(
        _make_discord_msg(msg_id="9", status="Partially Available", use_to_dict=True)
    ) is True
    assert set(watcher._tracked.keys()) == {"8", "9"}


def test_removes_cards_on_title_case_terminal_statuses():
    clock = FakeClock()
    statuses = iter(["Available", "Declined", "Failed"])

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        return {
            "tracked_states": {
                mid: {
                    "status": next(statuses),
                    "has_active_queue": False,
                    "has_progress": False,
                    "updated": True,
                }
                for mid in sorted(kwargs["message_ids"])
            }
        }

    watcher = bsw.SeerrFastWatcher(sync_fn=fake_sync, clock=clock)
    watcher.notify_message(_make_discord_msg(msg_id="m1"))
    watcher.notify_message(_make_discord_msg(msg_id="m2"))
    watcher.notify_message(_make_discord_msg(msg_id="m3"))

    asyncio.run(watcher.poll_once())
    assert watcher._tracked == {}


def test_keeps_active_queue_downloads_alive_past_10m_and_drops_idle_searching():
    clock = FakeClock(initial=1_000.0)
    queue_active = True

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        states: dict[str, Any] = {}
        for mid in kwargs["message_ids"]:
            if mid == "m-dl":
                states[mid] = {
                    "status": "Processing",
                    "has_active_queue": queue_active,
                    "has_progress": True,
                    "updated": False,  # Unchanged since previous poll, must still stay alive!
                }
            elif mid == "m-idle":
                states[mid] = {
                    "status": "Processing",
                    "has_active_queue": False,
                    "has_progress": True,
                    "updated": False,
                }
        return {"tracked_states": states}

    watcher = bsw.SeerrFastWatcher(
        search_idle_timeout=600.0,
        max_track_seconds=21600.0,
        sync_fn=fake_sync,
        clock=clock,
    )
    watcher.notify_message(_make_discord_msg(msg_id="m-dl"))
    watcher.notify_message(_make_discord_msg(msg_id="m-idle"))

    # At +590s: both still tracked
    clock.advance(590.0)
    asyncio.run(watcher.poll_once())
    assert set(watcher._tracked.keys()) == {"m-dl", "m-idle"}

    # At +610s (> 600s idle): m-idle dropped, m-dl kept alive by active queue even with updated=False
    clock.advance(20.0)
    asyncio.run(watcher.poll_once())
    assert set(watcher._tracked.keys()) == {"m-dl"}

    # Even at +1800s (30 min): m-dl still alive while queue is active
    clock.advance(1190.0)
    asyncio.run(watcher.poll_once())
    assert set(watcher._tracked.keys()) == {"m-dl"}

    # Queue clears and 600s pass without activity -> m-dl dropped
    queue_active = False
    clock.advance(500.0)
    asyncio.run(watcher.poll_once())
    assert "m-dl" in watcher._tracked
    clock.advance(110.0)
    asyncio.run(watcher.poll_once())
    assert watcher._tracked == {}


def test_enforces_6h_hard_cap_even_with_active_queue():
    clock = FakeClock(initial=10_000.0)

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        return {
            "tracked_states": {
                mid: {
                    "status": "Processing",
                    "has_active_queue": True,
                    "has_progress": True,
                    "updated": True,
                }
                for mid in kwargs["message_ids"]
            }
        }

    watcher = bsw.SeerrFastWatcher(
        search_idle_timeout=600.0,
        max_track_seconds=21600.0,
        sync_fn=fake_sync,
        clock=clock,
    )
    watcher.notify_message(_make_discord_msg(msg_id="m-long"))

    clock.advance(21590.0)
    asyncio.run(watcher.poll_once())
    assert "m-long" in watcher._tracked

    clock.advance(10.0)
    asyncio.run(watcher.poll_once())
    assert watcher._tracked == {}


def test_mid_poll_webhook_arrival_is_not_evicted():
    clock = FakeClock(initial=5_000.0)
    watcher: bsw.SeerrFastWatcher

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        # Simulate a new webhook arriving in Discord while poll #1 is in flight
        watcher.notify_message(_make_discord_msg(msg_id="m-arrived-mid-poll"))
        return {
            "tracked_states": {
                mid: {
                    "status": "Available",
                    "has_active_queue": False,
                    "has_progress": False,
                    "updated": True,
                }
                for mid in kwargs["message_ids"]
            }
        }

    watcher = bsw.SeerrFastWatcher(sync_fn=fake_sync, clock=clock)
    watcher.notify_message(_make_discord_msg(msg_id="m-initial"))

    asyncio.run(watcher.poll_once())
    assert "m-initial" not in watcher._tracked
    assert "m-arrived-mid-poll" in watcher._tracked


def test_pre_startup_webhook_not_lost_on_run_forever_start():
    clock = FakeClock()
    polled: list[set[str]] = []

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        polled.append(set(kwargs["message_ids"]))
        return {
            "tracked_states": {
                mid: {
                    "status": "Available",
                    "has_active_queue": False,
                    "has_progress": False,
                    "updated": True,
                }
                for mid in kwargs["message_ids"]
            }
        }

    watcher = bsw.SeerrFastWatcher(poll_interval=0.01, sync_fn=fake_sync, clock=clock)
    assert watcher.notify_message(_make_discord_msg(msg_id="m-prestart")) is True

    async def scenario() -> None:
        task = asyncio.create_task(watcher.run_forever())
        try:
            await asyncio.sleep(0.05)
            assert polled == [{"m-prestart"}]
            assert watcher._tracked == {}
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())


def test_bootstrap_recent_filters_age_and_seeds_active_download():
    now = 1_700_000_000.0
    clock = FakeClock(initial=now)

    raw_messages = [
        # 12 min old active download -> included with created_at=msg_ts, last_activity_at=now
        _make_raw_msg("m-12m", now - 720.0, status="Processing"),
        # 16 min old -> ignored (> 15 min bootstrap cap)
        _make_raw_msg("m-16m", now - 960.0, status="Processing"),
        # 2 min old but already Available -> ignored
        _make_raw_msg("m-avail", now - 120.0, status="Available"),
        # 1 min old non-webhook -> ignored
        _make_raw_msg("m-nonwh", now - 60.0, status="Processing", webhook_id=None),
    ]

    fetch_args: list[tuple[Any, int]] = []

    def fake_fetch(channel_id: Any, limit: int) -> list[dict[str, Any]]:
        fetch_args.append((channel_id, limit))
        return raw_messages

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        return {
            "tracked_states": {
                mid: {
                    "status": "Processing",
                    "has_active_queue": True,
                    "has_progress": True,
                    "updated": False,
                }
                for mid in kwargs["message_ids"]
            }
        }

    watcher = bsw.SeerrFastWatcher(sync_fn=fake_sync, fetch_messages_fn=fake_fetch, clock=clock)
    count = watcher.bootstrap_recent()

    assert count == 1
    assert fetch_args == [(DEFAULT_CHANNEL_ID, 10)]
    assert set(watcher._tracked.keys()) == {"m-12m"}
    entry = watcher._tracked["m-12m"]
    assert abs(entry.created_at - (now - 720.0)) < 1e-3
    assert entry.last_activity_at == now
    assert watcher._wake_event.is_set()

    # Subsequent poll does NOT evict the 12m-old active download on search_idle_timeout
    clock.advance(10.0)
    asyncio.run(watcher.poll_once())
    assert "m-12m" in watcher._tracked

    # Bootstrap fails soft on fetch errors
    failing_watcher = bsw.SeerrFastWatcher(
        fetch_messages_fn=lambda _ch, _lim: (_ for _ in ()).throw(RuntimeError("discord down")),
        clock=clock,
    )
    assert failing_watcher.bootstrap_recent() == 0


def test_poll_once_fails_soft_and_module_helpers(monkeypatch):
    clock = FakeClock()

    def failing_sync(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("transient seerr error")

    watcher = bsw.SeerrFastWatcher(sync_fn=failing_sync, clock=clock)
    watcher.notify_message(_make_discord_msg(msg_id="m-err"))
    res = asyncio.run(watcher.poll_once())
    assert res is None
    assert "m-err" in watcher._tracked

    # Module-level singleton & fail-soft notify_seerr_message
    monkeypatch.setattr(bsw, "_DEFAULT_WATCHER", None)
    w1 = bsw.get_seerr_watcher()
    w2 = bsw.get_seerr_watcher()
    assert w1 is w2
    assert bsw.notify_seerr_message(_make_discord_msg(msg_id="m-singleton")) is True
    assert "m-singleton" in w1._tracked

    monkeypatch.setattr(bsw, "get_seerr_watcher", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bsw.notify_seerr_message(_make_discord_msg(msg_id="m-failsoft")) is False


def test_seerr_watcher_loop_and_missing_state_eviction(monkeypatch):
    clock = FakeClock()

    def empty_states_sync(**_kwargs: Any) -> dict[str, Any]:
        return {"tracked_states": {}}

    watcher = bsw.SeerrFastWatcher(
        poll_interval=0.01,
        sync_fn=empty_states_sync,
        fetch_messages_fn=lambda _ch, _lim: [],
        clock=clock,
    )
    watcher.notify_message(_make_discord_msg(msg_id="m-missing"))

    # Missing from tracked_states -> pruned cleanly
    asyncio.run(watcher.poll_once())
    assert watcher._tracked == {}

    # seerr_watcher_loop exits immediately under vulcan agent
    from tools import bridge_state

    monkeypatch.setattr(bridge_state, "is_vulcan_agent", lambda: True)
    asyncio.run(bsw.seerr_watcher_loop(bot=None, watcher=watcher))

    # Normal startup runs bootstrap_recent and enters run_forever
    monkeypatch.setattr(bridge_state, "is_vulcan_agent", lambda: False)
    bootstrapped_calls: list[int] = []
    monkeypatch.setattr(
        watcher,
        "bootstrap_recent",
        lambda: bootstrapped_calls.append(1) or 0,
    )

    async def run_loop_briefly() -> None:
        task = asyncio.create_task(bsw.seerr_watcher_loop(bot=None, watcher=watcher))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_loop_briefly())
    assert bootstrapped_calls == [1]


def test_periodic_idle_plex_poll_and_non_starvation():
    plex_calls: list[float] = []
    clock = FakeClock(initial=1000.0)

    def fake_plex_poll() -> dict[str, Any]:
        plex_calls.append(clock())
        return {"action": "polled", "posted": 0}

    idle_watcher = bsw.SeerrFastWatcher(
        poll_interval=0.01,
        plex_poll_interval=0.02,
        plex_poll_fn=fake_plex_poll,
        clock=clock,
    )

    async def run_idle() -> None:
        task = asyncio.create_task(idle_watcher.run_forever())
        try:
            await asyncio.sleep(0.08)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run_idle())
    assert len(plex_calls) >= 2

    # Active download loop must not starve Plex polling once plex_poll_interval elapses
    active_plex_calls: list[float] = []
    active_clock = FakeClock(initial=2000.0)
    sync_count = 0

    def fake_active_sync(**kwargs: Any) -> dict[str, Any]:
        nonlocal sync_count
        sync_count += 1
        if sync_count == 2:
            active_clock.advance(125.0)
        return {
            "tracked_states": {
                mid: {
                    "status": "Processing",
                    "has_active_queue": True,
                    "has_progress": True,
                    "updated": False,
                }
                for mid in kwargs["message_ids"]
            }
        }

    def fake_active_plex_poll() -> dict[str, Any]:
        active_plex_calls.append(active_clock())
        return {"action": "polled"}

    active_watcher = bsw.SeerrFastWatcher(
        poll_interval=0.01,
        plex_poll_interval=120.0,
        sync_fn=fake_active_sync,
        plex_poll_fn=fake_active_plex_poll,
        clock=active_clock,
    )
    active_watcher.notify_message(_make_discord_msg(msg_id="m-active", status="Processing"))

    async def run_active() -> None:
        task = asyncio.create_task(active_watcher.run_forever())
        try:
            await asyncio.sleep(0.06)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run_active())
    assert active_plex_calls == [2125.0]
    assert sync_count >= 2


def test_plex_poll_fails_soft_without_breaking_watcher():
    clock = FakeClock()
    plex_attempts = 0
    synced_ids: list[set[str]] = []

    def flaky_plex_poll() -> dict[str, Any]:
        nonlocal plex_attempts
        plex_attempts += 1
        if plex_attempts == 1:
            raise RuntimeError("plex offline")
        return {"action": "polled"}

    def fake_sync(**kwargs: Any) -> dict[str, Any]:
        mids = set(kwargs["message_ids"])
        synced_ids.append(mids)
        return {
            "tracked_states": {
                mid: {
                    "status": "Available",
                    "has_active_queue": False,
                    "has_progress": False,
                    "updated": True,
                }
                for mid in mids
            }
        }

    watcher = bsw.SeerrFastWatcher(
        poll_interval=0.01,
        plex_poll_interval=0.02,
        sync_fn=fake_sync,
        plex_poll_fn=flaky_plex_poll,
        clock=clock,
    )

    async def scenario() -> None:
        task = asyncio.create_task(watcher.run_forever())
        try:
            await asyncio.sleep(0.07)
            assert plex_attempts >= 2
            assert watcher.notify_message(_make_discord_msg(msg_id="m-after-err")) is True
            await asyncio.sleep(0.05)
            assert synced_ids == [{"m-after-err"}]
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())


def test_shelfmark_book_cards_registered_in_notify_and_bootstrap():
    now = 1_700_000_000.0
    clock = FakeClock(initial=now)
    watcher = bsw.SeerrFastWatcher(clock=clock)

    def make_shelfmark_msg(
        msg_id: str,
        title: str = "Book Request Automatically Approved: Cage of Souls (2019)",
        status: str = "Processing",
        author_name: str | None = "Shelfmark",
    ) -> SimpleNamespace:
        embed_dict = {
            "title": title,
            "fields": [
                {"name": "Author", "value": "Adrian Tchaikovsky", "inline": True},
                {"name": "Requested By", "value": "iacoley", "inline": True},
                {"name": "Request Status", "value": status, "inline": True},
            ],
        }
        author_obj = SimpleNamespace(name=author_name) if author_name is not None else None
        return SimpleNamespace(
            id=msg_id,
            channel=SimpleNamespace(id=DEFAULT_CHANNEL_ID),
            webhook_id="wh-shelfmark",
            author=author_obj,
            embeds=[FakeEmbed(embed_dict)],
            created_at=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
        )

    # Active Shelfmark book & audiobook messages wake and register
    assert watcher.notify_message(make_shelfmark_msg("sm-book")) is True
    assert watcher.notify_message(
        make_shelfmark_msg(
            "sm-audio",
            title="Audiobook Request Pending: Project Hail Mary",
            status="Pending Approval",
            author_name=None,
        )
    ) is True
    # Non-Shelfmark author or terminal status ignored
    assert watcher.notify_message(
        make_shelfmark_msg("sm-wrong-author", author_name="Radarr")
    ) is False
    assert watcher.notify_message(
        make_shelfmark_msg("sm-avail", status="Available")
    ) is False
    assert set(watcher._tracked.keys()) == {"sm-book", "sm-audio"}

    # Bootstrap picks up recent Shelfmark webhook messages (with author.username or author.name)
    raw_messages = [
        {
            "id": "sm-boot-1",
            "webhook_id": "wh-1",
            "author": {"username": "Shelfmark"},
            "timestamp": datetime.fromtimestamp(now - 120.0, tz=UTC).isoformat(),
            "embeds": [{
                "title": "Book Request Automatically Approved: Dune (1965)",
                "fields": [
                    {"name": "Author", "value": "Frank Herbert", "inline": True},
                    {"name": "Request Status", "value": "Processing", "inline": True},
                ],
            }],
        },
        {
            "id": "sm-boot-2",
            "webhook_id": "wh-1",
            "author": {"name": "Shelfmark"},
            "timestamp": datetime.fromtimestamp(now - 60.0, tz=UTC).isoformat(),
            "embeds": [{
                "title": "Audiobook Request Automatically Approved: The Lions of Al-Rassan (1995)",
                "fields": [
                    {"name": "Author", "value": "Guy Gavriel Kay", "inline": True},
                    {"name": "Request Status", "value": "Processing", "inline": True},
                ],
            }],
        },
        {
            "id": "sm-boot-ignored",
            "webhook_id": "wh-1",
            "author": {"username": "OtherBot"},
            "timestamp": datetime.fromtimestamp(now - 60.0, tz=UTC).isoformat(),
            "embeds": [{
                "title": "Book Request Automatically Approved: Ignored",
                "fields": [{"name": "Request Status", "value": "Processing", "inline": True}],
            }],
        },
    ]

    boot_watcher = bsw.SeerrFastWatcher(
        fetch_messages_fn=lambda _ch, _lim: raw_messages,
        clock=clock,
    )
    added = boot_watcher.bootstrap_recent()
    assert added == 2
    assert set(boot_watcher._tracked.keys()) == {"sm-boot-1", "sm-boot-2"}
