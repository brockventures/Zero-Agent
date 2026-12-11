"""Unit test suite for tools/gift_feed.py."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

CURRENT_DIR = Path(__file__).resolve().parent.parent
if str(CURRENT_DIR) in sys.path:
    sys.path.remove(str(CURRENT_DIR))
sys.path.insert(0, str(CURRENT_DIR))

import tools.gift_feed as gf


class TestGiftFeed(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.feed_file = self.temp_path / "gift_feed.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_default_recipients_and_env_path_resolution(self) -> None:
        env_file = self.temp_path / "env_feed.json"
        with patch.dict(os.environ, {"GIFT_FEED_DATA_PATH": str(env_file)}, clear=False):
            self.assertEqual(gf.resolve_data_path(), env_file)
            feed = gf.load_feed()
        self.assertEqual(
            list(feed["recipients"].keys()),
            ["Emily", "Rosie", "Isaac", "Genevieve", "Mom", "GG Dita", "Kara"],
        )
        self.assertEqual(feed["items"], [])

    def test_add_items_upsert_and_preserve_votes(self) -> None:
        res1 = gf.add_items(
            [
                {
                    "id": "gift-mom-1",
                    "recipient": "mom",
                    "title": "Heirloom Copper Watering Can",
                    "price": "$68.50",
                    "source": "Uncommon Goods",
                    "url": "https://example.com/watering-can",
                    "image_url": "https://example.com/watering-can.jpg",
                    "why": "Durable and looks great on the porch.",
                    "round": 1,
                },
                {
                    "recipient": "Isaac",
                    "title": "Mechanical Switch Tester Kit",
                    "price": 24,
                    "source": "Drop",
                    "url": "https://example.com/switch-kit",
                    "why": "Fun tactile desk toy.",
                    "round": 1,
                },
            ],
            data_path=self.feed_file,
        )
        self.assertEqual(res1["added"], 2)
        self.assertEqual(res1["updated"], 0)
        self.assertEqual(res1["items"][0]["recipient"], "Mom")
        self.assertEqual(res1["items"][0]["price"], 68.5)
        self.assertTrue(res1["items"][1]["id"].startswith("gift-"))

        gf.record_vote("gift-mom-1", "up", "Love the copper finish", data_path=self.feed_file)

        # Upsert metadata on round 2 without clobbering existing vote/note
        res2 = gf.add_items(
            [
                {
                    "id": "gift-mom-1",
                    "recipient": "Mom",
                    "title": "Heirloom Copper Watering Can (Large)",
                    "price": 72,
                    "source": "Uncommon Goods",
                    "why": "Updated size for outdoor beds.",
                    "round": 2,
                }
            ],
            data_path=self.feed_file,
        )
        self.assertEqual(res2["added"], 0)
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(res2["items"][0]["vote"], "up")
        self.assertEqual(res2["items"][0]["feedback_note"], "Love the copper finish")
        self.assertEqual(res2["items"][0]["title"], "Heirloom Copper Watering Can (Large)")

    def test_record_vote_lifecycle_and_validation(self) -> None:
        gf.add_items(
            [
                {
                    "id": "g1",
                    "recipient": "Emily",
                    "title": "Linen Robe",
                    "price": 95,
                    "source": "Wirecutter",
                }
            ],
            data_path=self.feed_file,
        )

        # Thumbs up + note
        item = gf.record_vote("g1", "up", "Check navy color", data_path=self.feed_file)
        self.assertEqual(item["vote"], "up")
        self.assertEqual(item["feedback_note"], "Check navy color")

        # Update only note without overwriting vote
        item_note = gf.record_vote("g1", feedback_note="Size M preferred", data_path=self.feed_file)
        self.assertEqual(item_note["vote"], "up")
        self.assertEqual(item_note["feedback_note"], "Size M preferred")

        # Mark purchased without erasing note
        item_bought = gf.record_vote("g1", "purchased", data_path=self.feed_file)
        self.assertEqual(item_bought["vote"], "purchased")
        self.assertEqual(item_bought["feedback_note"], "Size M preferred")

        # Toggle back to None (unrated)
        item_cleared = gf.record_vote("g1", None, data_path=self.feed_file)
        self.assertIsNone(item_cleared["vote"])

        with self.assertRaises(KeyError):
            gf.record_vote("missing-id", "up", data_path=self.feed_file)

        with self.assertRaises(ValueError):
            gf.record_vote("g1", "maybe", data_path=self.feed_file)

    def test_concurrent_atomic_votes(self) -> None:
        items = [
            {"id": f"item-{i}", "recipient": "Rosie", "title": f"Gift {i}", "price": 10 + i}
            for i in range(12)
        ]
        gf.add_items(items, data_path=self.feed_file)

        def _worker(idx: int) -> dict:
            return gf.record_vote(
                f"item-{idx}",
                "up" if idx % 2 == 0 else "down",
                f"note-{idx}",
                data_path=self.feed_file,
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(12)))

        self.assertEqual(len(results), 12)
        loaded = gf.load_feed(data_path=self.feed_file)
        self.assertEqual(len(loaded["items"]), 12)
        for idx, item in enumerate(loaded["items"]):
            self.assertEqual(item["vote"], "up" if idx % 2 == 0 else "down")
            self.assertEqual(item["feedback_note"], f"note-{idx}")

    def test_update_recipient_and_summary(self) -> None:
        rec1 = gf.update_recipient("Mom", budget="$75", notes="Loves gardening", data_path=self.feed_file)
        self.assertEqual(rec1["budget"], 75)
        self.assertEqual(rec1["notes"], "Loves gardening")

        # Updating notes only preserves budget
        rec2 = gf.update_recipient("Mom", notes="Loves gardening and loose leaf tea", data_path=self.feed_file)
        self.assertEqual(rec2["budget"], 75)
        self.assertEqual(rec2["notes"], "Loves gardening and loose leaf tea")

        # Explicit clear_budget resets budget to None
        rec3 = gf.update_recipient("Mom", clear_budget=True, data_path=self.feed_file)
        self.assertIsNone(rec3["budget"])
        self.assertEqual(rec3["notes"], "Loves gardening and loose leaf tea")

        with self.assertRaises(ValueError):
            gf.update_recipient("Mom", budget=-10, data_path=self.feed_file)

        gf.add_items(
            [
                {"id": "m1", "recipient": "Mom", "title": "Tea Kettle", "price": 55, "source": "Wirecutter", "vote": "purchased", "feedback_note": "Ordered"},
                {"id": "m2", "recipient": "Mom", "title": "Garden Kneeler", "price": 38, "source": "Strategist", "vote": "up"},
                {"id": "k1", "recipient": "Kara", "title": "Scented Candle", "price": 30, "vote": "down", "feedback_note": "No strong scents"},
                {"id": "g2", "recipient": "Genevieve", "title": "Watercolor Set", "price": 25},
            ],
            data_path=self.feed_file,
        )

        full_summary = gf.summarize_feedback(data_path=self.feed_file)
        self.assertEqual(full_summary["total_items"], 4)
        self.assertEqual(full_summary["counts"], {"up": 1, "down": 1, "purchased": 1, "unrated": 1})
        self.assertEqual(full_summary["purchased_spend"], 55.0)
        self.assertEqual(len(full_summary["notes"]), 2)
        self.assertIn("Tea Kettle", full_summary["markdown"])
        self.assertIn("No strong scents", full_summary["markdown"])

        mom_summary = gf.summarize_feedback(recipient="mom", data_path=self.feed_file)
        self.assertEqual(mom_summary["recipient_filter"], "Mom")
        self.assertEqual(mom_summary["total_items"], 2)
        self.assertEqual(mom_summary["purchased_spend"], 55.0)

    def test_render_gift_feed_html_self_contained_and_xss_safe(self) -> None:
        gf.add_items(
            [
                {
                    "id": "xss-1",
                    "recipient": "GG Dita",
                    "title": "Cozy Shawl </script><script>alert(1)</script>",
                    "price": 45,
                    "source": "Uncommon Goods",
                    "url": "https://example.com/shawl",
                    "why": "Soft wool blend",
                }
            ],
            data_path=self.feed_file,
        )

        html = gf.render_gift_feed_html(data_path=self.feed_file)
        self.assertIn("Family Gift Feed", html)
        self.assertIn("GG Dita", html)
        self.assertIn("/api/gifts/vote", html)
        self.assertIn("/api/gifts/recipient", html)
        self.assertIn("/api/gifts/request-more", html)
        self.assertIn("more-ideas-btn", html)
        self.assertIn("+ Request More Ideas", html)
        self.assertIn("Copy Feedback for Zero", html)
        # Zero external CDN dependencies
        for cdn in ("cdn.tailwindcss.com", "fonts.googleapis.com", "unpkg.com", "cdn.jsdelivr.net"):
            self.assertNotIn(cdn, html)
        # Script breakout prevented
        self.assertNotIn("</script><script>alert(1)</script>", html)
        self.assertIn("<\\/script><script>alert(1)<\\/script>", html)

    def test_cli_subcommands(self) -> None:
        payload_file = self.temp_path / "round1.json"
        payload_file.write_text(
            json.dumps(
                [
                    {
                        "id": "cli-1",
                        "recipient": "Isaac",
                        "title": "LEGO Architecture Skyline",
                        "price": 59.99,
                        "source": "LEGO",
                    }
                ]
            ),
            encoding="utf-8",
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gf._cli_main(["--data-path", str(self.feed_file), "add-json", str(payload_file)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["added"], 1)

        buf_list = io.StringIO()
        with redirect_stdout(buf_list):
            rc = gf._cli_main(["--data-path", str(self.feed_file), "list", "--recipient", "Isaac", "--json"])
        self.assertEqual(rc, 0)
        listed = json.loads(buf_list.getvalue())
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], "cli-1")

        gf.record_vote("cli-1", "up", "Great pick", data_path=self.feed_file)
        buf_sum = io.StringIO()
        with redirect_stdout(buf_sum):
            rc = gf._cli_main(["--data-path", str(self.feed_file), "summary", "--recipient", "Isaac", "--json"])
        self.assertEqual(rc, 0)
        summary = json.loads(buf_sum.getvalue())
        self.assertEqual(summary["counts"]["up"], 1)

    def test_request_more_ideas_and_pending_clearing(self) -> None:
        initial = gf.load_feed(data_path=self.feed_file)
        self.assertEqual(initial["pending_requests"], {})

        gf.add_items(
            [
                {
                    "id": "r1-rosie-1",
                    "recipient": "Rosie",
                    "title": "Watercolor Sketchbook",
                    "price": 24,
                    "round": 1,
                }
            ],
            data_path=self.feed_file,
        )

        with patch(
            "tools.outbox.queue_outbox_message",
            side_effect=[
                {"id": "outbox-rosie-1", "status": "queued", "suppressed": False},
                {"id": "outbox-all-1", "status": "queued", "suppressed": False},
                {"id": "outbox-mom-1", "status": "queued", "suppressed": False},
            ],
        ) as mock_outbox:
            res1 = gf.request_more_ideas(
                recipient="rosie",
                count=5,
                note="More art supplies",
                data_path=self.feed_file,
            )
            self.assertTrue(res1["ok"])
            self.assertFalse(res1["already_pending"])
            self.assertEqual(res1["outbox_id"], "outbox-rosie-1")
            self.assertIn("Rosie", res1["pending_requests"])
            self.assertEqual(res1["request"]["count"], 5)
            self.assertEqual(res1["request"]["note"], "More art supplies")
            self.assertEqual(mock_outbox.call_count, 1)

            kwargs = mock_outbox.call_args.kwargs
            self.assertEqual(kwargs["channel"], "shopping")
            self.assertEqual(kwargs["source_turn"], "gift_feed_ui")
            self.assertEqual(kwargs["dedupe_window"], 120)
            self.assertEqual(kwargs["msg_type"], "agent_turn")
            self.assertTrue(kwargs["is_agent_turn"])
            self.assertIn("Rosie", kwargs["content"])
            self.assertIn("Round 2", kwargs["content"])
            self.assertIn("More art supplies", kwargs["content"])
            self.assertIn("python3 /workspace/tools/gift_feed.py summary", kwargs["content"])
            self.assertIn("python3 /workspace/tools/gift_feed.py add-json", kwargs["content"])
            self.assertIn("https://zero.brock.ventures/gifts", kwargs["content"])
            self.assertIn("#shopping", kwargs["content"])

            # Immediate duplicate within cooldown should not hit outbox
            res_dup = gf.request_more_ideas(recipient="Rosie", count=4, data_path=self.feed_file)
            self.assertTrue(res_dup["ok"])
            self.assertTrue(res_dup["already_pending"])
            self.assertEqual(res_dup["request"]["outbox_id"], "outbox-rosie-1")
            self.assertEqual(mock_outbox.call_count, 1)

            # ALL target uses separate key and queues another turn
            res_all = gf.request_more_ideas(recipient=None, count=4, data_path=self.feed_file)
            self.assertTrue(res_all["ok"])
            self.assertFalse(res_all["already_pending"])
            self.assertEqual(res_all["outbox_id"], "outbox-all-1")
            self.assertIn("ALL", res_all["pending_requests"])
            self.assertIn("Rosie", res_all["pending_requests"])
            self.assertIn("all rated recipients", mock_outbox.call_args.kwargs["content"])
            self.assertEqual(mock_outbox.call_count, 2)

            # Mom target remains independent
            res_mom = gf.request_more_ideas(recipient="Mom", count=3, data_path=self.feed_file)
            self.assertTrue(res_mom["ok"])
            self.assertFalse(res_mom["already_pending"])
            self.assertEqual(mock_outbox.call_count, 3)

        loaded = gf.load_feed(data_path=self.feed_file)
        self.assertEqual(set(loaded["pending_requests"].keys()), {"Rosie", "ALL", "Mom"})

        # Adding a new item for Rosie clears Rosie and ALL, but preserves Mom
        gf.add_items(
            [
                {
                    "id": "r2-rosie-1",
                    "recipient": "Rosie",
                    "title": "Gouache Paint Set",
                    "price": 34,
                    "round": 2,
                }
            ],
            data_path=self.feed_file,
        )
        after_add = gf.load_feed(data_path=self.feed_file)
        self.assertNotIn("Rosie", after_add["pending_requests"])
        self.assertNotIn("ALL", after_add["pending_requests"])
        self.assertIn("Mom", after_add["pending_requests"])

    def test_request_more_ideas_validation_and_cooldown_expiry(self) -> None:
        with self.assertRaises(ValueError):
            gf.request_more_ideas(recipient="NonExistentPerson", data_path=self.feed_file)
        with self.assertRaises(ValueError):
            gf.request_more_ideas(recipient="Mom", count=0, data_path=self.feed_file)
        with self.assertRaises(ValueError):
            gf.request_more_ideas(recipient="Mom", count=13, data_path=self.feed_file)
        with self.assertRaises(TypeError):
            gf.request_more_ideas(recipient="Mom", count=True, data_path=self.feed_file)
        with self.assertRaises(ValueError):
            gf.request_more_ideas(recipient="Mom", note="x" * 501, data_path=self.feed_file)

        # Seed a stale pending request (expired cooldown) and verify re-request fires outbox
        feed = gf.load_feed(data_path=self.feed_file)
        feed["pending_requests"]["Mom"] = {
            "requested_at": "2020-01-01T00:00:00+00:00",
            "count": 4,
            "note": "",
            "outbox_id": "old-outbox",
        }
        gf.save_feed(feed, data_path=self.feed_file)

        with patch(
            "tools.outbox.queue_outbox_message",
            return_value={"id": "new-outbox-mom", "status": "queued", "suppressed": False},
        ) as mock_outbox:
            res = gf.request_more_ideas(recipient="Mom", data_path=self.feed_file, cooldown_seconds=120)
            self.assertFalse(res["already_pending"])
            self.assertEqual(res["outbox_id"], "new-outbox-mom")
            self.assertEqual(mock_outbox.call_count, 1)


if __name__ == "__main__":
    unittest.main()
