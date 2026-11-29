import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import main


class PoliticalCoverageTests(unittest.TestCase):
    def test_pakistan_political_headline_gets_politics_category(self):
        self.assertEqual(main.infer_political_category(
            "PTI opposition leaders challenge the government's parliamentary decision"), "politics")

    def test_us_political_headline_gets_us_politics_category(self):
        self.assertEqual(main.infer_political_category(
            "US Congress debates the presidential election bill"), "us_politics")

    def test_non_political_headline_is_not_misclassified(self):
        self.assertEqual(main.infer_political_category(
            "Pakistan cricket team announces its squad"), "other")

    def test_political_candidate_is_reserved_ahead_of_other_categories(self):
        routine = {"id": "sports", "category": "sports", "event": "Pakistan cricket"}
        political = {"id": "politics", "category": "politics", "event": "Party leaders meet"}
        selected = main.reserve_political_story([routine], [political])
        self.assertEqual(selected["id"], "politics")


class SocialPromotionQueueTests(unittest.TestCase):
    def test_new_social_posts_enter_facebook_link_queue(self):
        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        post = {"platform": "x", "id": "123", "title": "New post", "text": "New post text",
                "url": "https://x.com/adeelraja/status/123", "created_at": t0.isoformat()}
        state, queue = {}, {"items": []}
        with patch.object(main.sp, "poll_social", return_value={"new": [post], "checked": {"x": 1},
                "seeded": {}, "skipped": [], "errors": []}):
            info = main.social_promotions_step(state, queue, t0)
        self.assertEqual(len(info["new"]), 1)
        self.assertEqual(queue["items"][0]["type"], "social_link")
        self.assertEqual(queue["items"][0]["source_platform"], "x")
        self.assertEqual(queue["items"][0]["link"], post["url"])

    def test_social_post_is_not_queued_twice(self):
        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        post = {"platform": "x", "id": "123", "title": "New post", "text": "New post text",
                "url": "https://x.com/adeelraja/status/123"}
        state, queue = {}, {"items": [{"qid": "social-x-123", "status": "published"}]}
        with patch.object(main.sp, "poll_social", return_value={"new": [post], "checked": {},
                "seeded": {}, "skipped": [], "errors": []}):
            main.social_promotions_step(state, queue, t0)
        self.assertEqual(len(queue["items"]), 1)


class PromotionCooldownTests(unittest.TestCase):
    def test_x_promo_waits_two_hours_after_last_x_promo(self):
        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        queue = {"items": [
            {"status": "published", "source_platform": "x",
             "published": {"time": (t0-timedelta(hours=1)).isoformat()}},
            {"qid": "x-new", "type": "social_link", "source_platform": "x",
             "priority": "promo", "status": "queued", "not_before": t0.isoformat()},
            {"qid": "news", "priority": "normal", "status": "queued", "not_before": t0.isoformat(),
             "meta": {"scores": {"composite": 50}}}
        ]}
        selected, _ = main.pick_due(queue, t0)
        self.assertEqual(selected["qid"], "news")

    def test_youtube_promo_uses_four_hour_cooldown(self):
        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        queue = {"items": [
            {"status": "published", "type": "youtube",
             "published": {"time": (t0-timedelta(hours=3)).isoformat()}},
            {"qid": "yt-new", "type": "youtube", "priority": "promo", "status": "queued",
             "not_before": t0.isoformat()},
            {"qid": "news", "priority": "normal", "status": "queued", "not_before": t0.isoformat(),
             "meta": {"scores": {"composite": 50}}}
        ]}
        selected, _ = main.pick_due(queue, t0)
        self.assertEqual(selected["qid"], "news")


class YouTubeChannelResolutionTests(unittest.TestCase):
    def test_new_pakistan_inside_handle_is_configured(self):
        channel = next(c for c in main.yt.CHANNELS if c['handle'] == '@pakistaninsideadeelraja')
        self.assertEqual(channel['name'], 'Pakistan Inside Adeel Raja')
        self.assertEqual(channel['id'], '')

    def test_handle_resolves_and_is_cached(self):
        channel = {'name': 'Pakistan Inside Adeel Raja', 'id': '', 'handle': '@pakistaninsideadeelraja'}
        response = type('Response', (), {'text': '"externalId":"UC1234567890123456789012"',
                                         'raise_for_status': lambda self: None})()
        with patch.object(main.yt.requests, 'get', return_value=response) as get:
            first = main.yt.resolve_channel_id(channel, {})
            second = main.yt.resolve_channel_id(channel, {})
        self.assertEqual(first, 'UC1234567890123456789012')
        self.assertEqual(second, first)
        get.assert_called_once()

class YouTubePromotionTests(unittest.TestCase):
    def test_first_run_does_not_backfill_yesterdays_videos(self):
        t0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        video = {"video_id": "abcdefghijk", "channel": "Adeel Raja",
                 "title": "A recent video", "link": "https://www.youtube.com/watch?v=abcdefghijk",
                 "ts": t0 - timedelta(days=1), "description": "Video description"}
        state, queue = {}, {"items": []}
        with patch.object(main.yt, "fetch_videos", return_value=([video], [])):
            info = main.youtube_step(state, queue, t0)
        self.assertEqual(info["seeded"], 1)
        self.assertEqual(queue["items"], [])
        self.assertIn("abcdefghijk", state["yt_seen"])

    def test_new_video_is_queued_as_a_facebook_link_post(self):
        t0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        video = {"video_id": "abcdefghijk", "channel": "Adeel Raja",
                 "title": "A recent video", "link": "https://www.youtube.com/watch?v=abcdefghijk",
                 "ts": t0, "description": "Video description"}
        state, queue = {"yt_seen": {}}, {"items": []}
        with patch.object(main.yt, "fetch_videos", return_value=([video], [])), \
             patch.object(main, "gemini_json", return_value={"stories": [{"n": 1, "caption": "نئی ویڈیو دیکھیے"}]}):
            info = main.youtube_step(state, queue, t0)
        self.assertEqual(len(info["new"]), 1)
        self.assertEqual(queue["items"][0]["type"], "youtube")
        self.assertEqual(queue["items"][0]["priority"], "promo")
        self.assertEqual(queue["items"][0]["link"], video["link"])
        self.assertIn(video["link"], queue["items"][0]["caption"])


if __name__ == "__main__":
    unittest.main()


class TrustedPublisherFastLaneTests(unittest.TestCase):
    def test_only_approved_pakistani_publishers_bypass_second_source_check(self):
        geo = {"source": "Geo News", "link": "https://www.geo.tv/news/123",
               "publisher_url": "https://www.geo.tv/news/123", "title": "Pakistan political update"}
        al_jazeera = {"source": "Al Jazeera", "link": "https://www.aljazeera.com/news/2026/11/29/example",
                      "publisher_url": "https://www.aljazeera.com/news/2026/11/29/example",
                      "title": "Netanyahu proposes rotational government"}
        self.assertTrue(main.is_fast_lane_member(geo))
        self.assertFalse(main.is_fast_lane_member(al_jazeera))

    def test_google_news_wrapper_does_not_qualify_as_trusted_publisher(self):
        wrapper = {"source": "Geo News Fast Lane",
                   "link": "https://news.google.com/rss/articles/example",
                   "publisher_url": "https://news.google.com/rss/articles/example",
                   "title": "Pakistan political update"}
        self.assertFalse(main.is_fast_lane_member(wrapper))


class ReportRankingIntegrityTests(unittest.TestCase):
    def test_unscored_trusted_publishers_are_excluded_from_ranked_lists(self):
        rows = [
            {"event": "Trusted publisher item", "direct_source": True},
            {"event": "Assessed item", "direct_source": False, "editorial_lane": "assessed"},
            {"event": "Publisher lane item", "editorial_lane": "publisher_fast_lane"},
        ]
        self.assertEqual([x["event"] for x in main.assessed_ranked_items(rows)], ["Assessed item"])
