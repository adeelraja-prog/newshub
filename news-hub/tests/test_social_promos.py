import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import social_promos as sp


class SocialPollingTests(unittest.TestCase):
    def test_first_poll_seeds_without_backfill(self):
        now = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
        post = {"platform": "x", "id": "123", "title": "First post", "text": "First post",
                "url": "https://x.com/adeelraja/status/123", "created_at": now.isoformat()}
        state = {}
        with patch.dict(sp.POLLERS, {"x": (lambda: ([post], None), 2)}):
            result = sp.poll_social(state, now)
        self.assertEqual(result["seeded"]["x"], 1)
        self.assertEqual(result["new"], [])
        self.assertIn("123", state["social_seen"]["x"])

    def test_second_poll_queues_only_new_post(self):
        now = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
        post1 = {"platform": "x", "id": "123", "title": "First", "text": "First",
                 "url": "https://x.com/adeelraja/status/123"}
        post2 = {"platform": "x", "id": "124", "title": "Second", "text": "Second",
                 "url": "https://x.com/adeelraja/status/124"}
        state = {"social_seen": {"x": ["123"]}, "social_last_checked": {"x": (now-timedelta(hours=3)).isoformat()}}
        with patch.dict(sp.POLLERS, {"x": (lambda: ([post2, post1], None), 2)}):
            result = sp.poll_social(state, now)
        self.assertEqual([p["id"] for p in result["new"]], ["124"])

    def test_interval_skips_recent_poll(self):
        now = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
        state = {"social_seen": {"x": []}, "social_last_checked": {"x": (now-timedelta(minutes=30)).isoformat()}}
        with patch.dict(sp.POLLERS, {"x": (lambda: self.fail("should not poll"), 2)}):
            result = sp.poll_social(state, now)
        self.assertIn("x", result["skipped"])

    def test_caption_includes_source_and_original_link(self):
        caption = sp.promo_caption({"platform": "tiktok", "text": "A new clip",
                                    "url": "https://www.tiktok.com/@adeelrajaviews/video/123"})
        self.assertIn("TikTok", caption)
        self.assertIn("https://www.tiktok.com/", caption)


if __name__ == "__main__":
    unittest.main()
