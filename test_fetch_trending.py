#!/usr/bin/env python3
"""
Tests for fetch_trending.py

Tests timezone handling, AM/PM edition keys, deduplication, URL conversion,
history management, and RSS feed generation.
"""

import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

# Import functions from fetch_trending.py
sys.path.insert(0, os.path.dirname(__file__))
from fetch_trending import (
    BEIJING_TZ,
    TwitterAuthError,
    _build_search_query,
    _extract_compact_tweets,
    _sanitize_error_text,
    build_and_save_digest,
    clean_old_history,
    convert_twitter_url,
    create_digest_html,
    create_rss_feed,
    deduplicate_topics,
    enrich_short_topics_with_tweets,
    extract_headlines_from_html,
    fetch_topic_tweets,
    filter_low_signal_topics,
    get_date_key,
    get_edition,
    get_edition_key,
    get_edition_title,
    is_short_keyword_topic,
    is_similar_headline,
    load_history,
    normalize_text,
    save_history,
)


class TestTimezoneHandling:
    """Test timezone conversion and date key generation."""

    def test_get_date_key_with_beijing_time(self):
        """Test that date key uses Beijing timezone correctly."""
        utc_time = datetime(2026, 2, 6, 22, 0, 0, tzinfo=timezone.utc)
        beijing_time = utc_time.astimezone(BEIJING_TZ)

        result = get_date_key(beijing_time)
        assert result == "2026-02-07", f"Expected 2026-02-07, got {result}"

    def test_get_date_key_year_transition(self):
        """Test date key generation across year boundary."""
        utc_time = datetime(2025, 12, 31, 22, 0, 0, tzinfo=timezone.utc)
        beijing_time = utc_time.astimezone(BEIJING_TZ)

        result = get_date_key(beijing_time)
        assert result == "2026-01-01", f"Expected 2026-01-01, got {result}"

    def test_get_date_key_month_transition(self):
        """Test date key generation across month boundary."""
        utc_time = datetime(2026, 2, 28, 22, 0, 0, tzinfo=timezone.utc)
        beijing_time = utc_time.astimezone(BEIJING_TZ)

        result = get_date_key(beijing_time)
        assert result == "2026-03-01", f"Expected 2026-03-01, got {result}"

    def test_get_date_key_same_day(self):
        """Test date key when UTC and Beijing time are same day."""
        utc_time = datetime(2026, 2, 6, 15, 0, 0, tzinfo=timezone.utc)
        beijing_time = utc_time.astimezone(BEIJING_TZ)

        result = get_date_key(beijing_time)
        assert result == "2026-02-06", f"Expected 2026-02-06, got {result}"

    def test_get_date_key_default_uses_beijing_time(self):
        """Test that get_date_key() without arguments uses Beijing timezone."""
        result = get_date_key()

        assert len(result) == 10
        assert result[4] == '-' and result[7] == '-'

        beijing_now = datetime.now(BEIJING_TZ)
        expected = beijing_now.strftime('%Y-%m-%d')
        assert result == expected


class TestEditionHandling:
    """Test twice-daily AM/PM edition keys and titles."""

    def test_morning_edition_at_6am_beijing(self):
        dt = datetime(2026, 12, 9, 6, 0, 0, tzinfo=BEIJING_TZ)
        assert get_edition(dt) == "am"
        assert get_edition_key(dt) == "2026-12-09-am"
        assert get_edition_title("2026-12-09-am") == "X Trending 早报 - 2026-12-09"

    def test_evening_edition_at_6pm_beijing(self):
        dt = datetime(2026, 12, 9, 18, 0, 0, tzinfo=BEIJING_TZ)
        assert get_edition(dt) == "pm"
        assert get_edition_key(dt) == "2026-12-09-pm"
        assert get_edition_title("2026-12-09-pm") == "X Trending 晚报 - 2026-12-09"

    def test_explicit_edition_override(self):
        dt = datetime(2026, 12, 9, 18, 0, 0, tzinfo=BEIJING_TZ)
        assert get_edition_key(dt, edition="am") == "2026-12-09-am"

    def test_invalid_edition_raises(self):
        with pytest.raises(ValueError):
            get_edition(edition="noon")

    def test_legacy_edition_title_compatibility(self):
        assert get_edition_title("2026-12-06") == "X Trending Topics - 2026-12-06"


class TestDeduplication:
    """Test deduplication across recent editions, legacy HTML, and same batch."""

    def test_normalize_text(self):
        assert normalize_text("#Bitcoin!") == "bitcoin"
        assert normalize_text("  'New York'  ") == "new york"
        assert normalize_text("Grok 4.8") == "grok 4 8"

    def test_short_tags_do_not_false_positive_fuzzy_match(self):
        assert not is_similar_headline("java", "gaza")
        assert is_similar_headline("java", "java")

    def test_long_near_duplicate_headlines_match(self):
        a = normalize_text("Nvidia CEO Huang Grilled in Senate on China Chips")
        b = normalize_text("NVIDIA CEO Huang Grilled in Senate on China Chip Sales")
        assert is_similar_headline(a, b)

    def test_extract_headlines_from_legacy_html(self):
        sample_html = (
            '<li><strong><a href="https://x.com/search?q=BTC" target="_blank">#Bitcoin</a></strong></li>'
            '<li><strong><a href="https://x.com/search?q=AI" target="_blank">Google&#x27;s Gemini 4</a></strong></li>'
        )
        extracted = extract_headlines_from_html(sample_html)
        assert extracted == ["#Bitcoin", "Google's Gemini 4"]

    def test_deduplicate_against_recent_and_legacy_history(self):
        now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        history = {
            "2026-12-09-am": {
                "timestamp": (now - timedelta(hours=12)).isoformat(),
                "count": 2,
                "topics": [
                    {
                        "id": "evt-1",
                        "headline": "Bitcoin Drops Below $42,000 on AI Crypto Threat Fears",
                        "normalized_headline": normalize_text("Bitcoin Drops Below $42,000 on AI Crypto Threat Fears"),
                    },
                    {
                        "id": "evt-2",
                        "headline": "#NVDA",
                        "normalized_headline": "nvda",
                    },
                ],
                "html": "",
            },
            # Legacy HTML-only entry within 48h window
            "2026-12-08": {
                "timestamp": (now - timedelta(hours=30)).isoformat(),
                "count": 1,
                "html": '<a href="https://x.com" target="_blank">Legacy Headline Topic</a>',
            },
            # Old entry outside 48h window -> should NOT block re-appearance
            "2026-12-05": {
                "timestamp": (now - timedelta(hours=96)).isoformat(),
                "count": 1,
                "topics": [
                    {
                        "id": "old-1",
                        "headline": "Old Topic Returning",
                        "normalized_headline": "old topic returning",
                    }
                ],
                "html": "",
            },
        }

        incoming = [
            {"id": "evt-1", "headline": "Bitcoin Drops Below $42,000 on AI Crypto Threat Fears"},
            {"id": "evt-new", "headline": "NVDA"},  # Same normalized headline as #NVDA
            {"id": "evt-legacy", "headline": "Legacy Headline Topic"},  # In legacy HTML
            {"id": "evt-fresh-1", "headline": "Brand New AI Breakthrough Announced Today"},
            {"id": "evt-fresh-dup", "headline": "Brand New AI Breakthrough Announced Today!"},  # In-batch dup
            {"id": "evt-returning", "headline": "Old Topic Returning"},  # Older than 48h -> allowed
        ]

        unique, dropped, recent_headlines = deduplicate_topics(
            topics=incoming,
            history=history,
            reference_time=now,
            dedup_hours=48,
        )

        unique_headlines = [t["headline"] for t in unique]
        assert unique_headlines == [
            "Brand New AI Breakthrough Announced Today",
            "Old Topic Returning",
        ]
        assert len(dropped) == 4
        assert "Legacy Headline Topic" in recent_headlines

    def test_exclude_current_edition_when_rerunning(self):
        now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        history = {
            "2026-12-09-pm": {
                "timestamp": now.isoformat(),
                "count": 1,
                "topics": [{"id": "evt-1", "headline": "Same Edition Topic"}],
                "html": "",
            }
        }
        incoming = [{"id": "evt-1", "headline": "Same Edition Topic"}]

        unique, dropped, _ = deduplicate_topics(
            topics=incoming,
            history=history,
            reference_time=now,
            exclude_edition_key="2026-12-09-pm",
        )
        assert len(unique) == 1
        assert len(dropped) == 0


class TestTwitterURLConversion:
    """Test Twitter URL conversion functionality."""

    def test_convert_twitter_search_url(self):
        url = "twitter://search/?query=%23Python"
        result = convert_twitter_url(url, "Python Trending")
        assert result.startswith("https://x.com/search?q=")
        assert "%23Python" in result

    def test_convert_twitter_trending_url_with_headline(self):
        url = "twitter://trending/12345"
        result = convert_twitter_url(url, "Breaking News")
        assert result.startswith("https://x.com/search?q=")
        assert "Breaking" in result or "Breaking%20News" in result
        assert "src=trend_click" in result

    def test_convert_twitter_trending_url_without_headline(self):
        url = "twitter://trending/12345"
        assert convert_twitter_url(url, "") == "https://x.com/explore"

    def test_convert_event_summary_with_headline(self):
        url = "eventsummary-12345"
        result = convert_twitter_url(url, "Major Event")
        assert result.startswith("https://x.com/search?q=")
        assert "src=trend_click" in result

    def test_convert_event_summary_without_headline(self):
        url = "eventsummary-12345"
        assert convert_twitter_url(url, "") == "https://x.com/explore"

    def test_convert_https_url_unchanged(self):
        url = "https://x.com/explore"
        assert convert_twitter_url(url, "Test") == url


class TestHistoryAndRSSGeneration:
    """Test history loading, saving, cleaning, and RSS XML output."""

    def test_load_history_nonexistent_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                assert load_history() == {}
            finally:
                os.chdir(old_cwd)

    def test_save_and_load_history(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                test_history = {
                    "2026-02-06-am": {
                        "timestamp": "2026-02-06T22:00:00+00:00",
                        "count": 20,
                        "html": "<h2>Test</h2>",
                    }
                }
                save_history(test_history)
                loaded = load_history()
                assert loaded == test_history
            finally:
                os.chdir(old_cwd)

    def test_clean_old_history(self):
        test_history = {
            "2026-01-01": {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "count": 10,
                "html": "<h2>Old</h2>",
            },
            "2026-02-05-am": {
                "timestamp": "2026-02-05T00:00:00+00:00",
                "count": 15,
                "html": "<h2>Recent</h2>",
            },
            "2026-02-06-pm": {
                "timestamp": "2026-02-06T10:00:00+00:00",
                "count": 20,
                "html": "<h2>Very Recent</h2>",
            },
        }

        cutoff_date = datetime(2026, 2, 5, 0, 0, 0, tzinfo=timezone.utc)
        result = clean_old_history(test_history, cutoff_date)

        assert "2026-01-01" not in result
        assert "2026-02-05-am" in result
        assert "2026-02-06-pm" in result
        assert len(result) == 2

    def test_build_and_save_digest_skips_empty_topics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                written = build_and_save_digest(topics=[], edition="am")
                assert written is False
                assert not os.path.exists("trending.xml")
            finally:
                os.chdir(old_cwd)

    def test_build_and_save_digest_generates_valid_xml_with_legacy_and_new(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                # Seed a recent legacy entry
                legacy_ts = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
                save_history({
                    "2026-12-08": {
                        "timestamp": legacy_ts,
                        "count": 1,
                        "html": "<h2>Legacy</h2>",
                    }
                })

                topics = [
                    {
                        "id": "t1",
                        "headline": "Test AI News <2026>",
                        "url": "https://x.com/search?q=test",
                        "category": "AI · News",
                        "ai_summary_zh": "这是一条高质量中文摘要。",
                        "postCount": 12345,
                        "timeAgo": "2 hours ago",
                    }
                ]

                written = build_and_save_digest(
                    topics=topics,
                    edition="am",
                    date_str="2026-12-09",
                    edition_summary="本期聚焦 AI 新进展。",
                    output_file="trending.xml",
                )
                assert written is True

                # Verify well-formed XML
                tree = ET.parse("trending.xml")
                root = tree.getroot()
                items = root.findall("./channel/item")
                assert len(items) == 2
                guids = {item.findtext("guid") for item in items}
                assert "x-trending-digest-2026-12-09-am" in guids
                assert "x-trending-digest-2026-12-08" in guids
            finally:
                os.chdir(old_cwd)


class TestNoiseFilterAndTweetContext:
    """Test low-signal noise filtering and short-keyword tweet context helpers."""

    def test_is_short_keyword_topic(self):
        # Full AI news card -> False
        assert not is_short_keyword_topic({
            "headline": "Sony Sets December 2027 Deadline to End New PlayStation Disc Production",
            "category": "AI · Entertainment",
        })
        # Topic with explicit description -> False
        assert not is_short_keyword_topic({
            "headline": "Carney",
            "category": "Politics · Trending",
            "description": "Canadian PM responds to by-election",
        })
        # Long non-AI sentence (>= 5 words) -> False
        assert not is_short_keyword_topic({
            "headline": "Major Storm Hits East Coast Overnight",
            "category": "News · Trending",
        })
        # Short keyword tag -> True
        assert is_short_keyword_topic({
            "headline": "Carney",
            "category": "Politics · Trending",
        })
        assert is_short_keyword_topic({
            "headline": "サティスファクション",
            "category": "Trending in Japan",
        })

    def test_filter_low_signal_topics(self):
        topics = [
            # AI card with low postCount -> still kept
            {"headline": "Short AI Card", "category": "AI · News", "postCount": 500},
            # Short keyword with high postCount -> kept
            {"headline": "Carney", "category": "Politics · Trending", "postCount": 35000},
            # Short keyword without postCount (e.g. Japan trend) -> kept
            {"headline": "サティスファクション", "category": "Trending in Japan"},
            # Short keyword with low postCount -> filtered out
            {"headline": "Ted Cruz", "category": "Politics · Trending", "postCount": 53},
            {"headline": "JSON", "category": "Technology · Trending", "postCount": 982},
        ]

        kept, filtered = filter_low_signal_topics(topics, min_post_count=1000)
        assert [t["headline"] for t in kept] == ["Short AI Card", "Carney", "サティスファクション"]
        assert [t["headline"] for t in filtered] == ["Ted Cruz", "JSON"]

    def test_filter_disabled_when_zero(self):
        topics = [{"headline": "Ted Cruz", "category": "Politics · Trending", "postCount": 53}]
        kept, filtered = filter_low_signal_topics(topics, min_post_count=0)
        assert len(kept) == 1
        assert len(filtered) == 0

    def test_build_search_query_quotes_multiword(self):
        assert _build_search_query("Carney", 20) == "Carney min_faves:20 -filter:replies"
        assert _build_search_query("Ted Cruz", 20) == '"Ted Cruz" min_faves:20 -filter:replies'
        assert _build_search_query("死亡男性", 0) == "死亡男性 -filter:replies"

    def test_extract_compact_tweets(self):
        raw = [
            {
                "text": "Breaking &amp; huge news!\nMore details here.",
                "author": {"username": "newsbot"},
                "likeCount": 120,
                "retweetCount": 45,
            },
            {
                "text": "   ",  # Empty text skipped
                "author": {"username": "empty"},
            },
        ]
        snippets = _extract_compact_tweets(raw, limit=3)
        assert len(snippets) == 1
        assert snippets[0]["author"] == "@newsbot"
        assert snippets[0]["text"] == "Breaking & huge news! More details here."
        assert snippets[0]["likes"] == 120
        assert snippets[0]["retweets"] == 45


class TestCredentialSafetyAndAuthFailFast:
    """Test credential redaction and fail-fast handling of locked/denied accounts."""

    FAKE_TOKEN = "fake_auth_token_abc123"
    FAKE_CT0 = "fake_ct0_xyz789"

    def _make_error(self, stderr: str) -> subprocess.CalledProcessError:
        cmd = [
            'npx', '@steipete/bird', 'search', 'Knesset',
            '--auth-token', self.FAKE_TOKEN, '--ct0', self.FAKE_CT0,
        ]
        return subprocess.CalledProcessError(1, cmd, output='', stderr=stderr)

    def test_sanitize_error_text_redacts_secrets(self):
        raw = f"failed --auth-token {self.FAKE_TOKEN} --ct0={self.FAKE_CT0} token {self.FAKE_TOKEN}"
        result = _sanitize_error_text(raw, (self.FAKE_TOKEN, self.FAKE_CT0))
        assert self.FAKE_TOKEN not in result
        assert self.FAKE_CT0 not in result
        assert len(_sanitize_error_text("x" * 1000)) == 300

    def test_fetch_topic_tweets_redacts_credentials_on_error(self, capsys):
        error = self._make_error(f"boom with {self.FAKE_TOKEN} and {self.FAKE_CT0}")
        with mock.patch('fetch_trending.subprocess.run', side_effect=error):
            result = fetch_topic_tweets('Knesset', self.FAKE_TOKEN, self.FAKE_CT0)
        assert result == []
        captured = capsys.readouterr()
        assert self.FAKE_TOKEN not in captured.err
        assert self.FAKE_CT0 not in captured.err

    def test_fetch_topic_tweets_raises_auth_error_on_account_lock(self):
        error = self._make_error(
            "Authorization: Denied by access control: this account is temporarily locked."
        )
        with mock.patch('fetch_trending.subprocess.run', side_effect=error):
            with pytest.raises(TwitterAuthError) as exc_info:
                fetch_topic_tweets('Knesset', self.FAKE_TOKEN, self.FAKE_CT0)
        assert self.FAKE_TOKEN not in str(exc_info.value)
        assert self.FAKE_CT0 not in str(exc_info.value)

    def test_enrich_short_topics_fails_fast_on_auth_error(self):
        topics = [
            {"headline": "Alpha", "category": "Politics · Trending"},
            {"headline": "Beta", "category": "Politics · Trending"},
            {"headline": "Gamma", "category": "Politics · Trending"},
        ]
        with mock.patch(
            'fetch_trending.fetch_topic_tweets',
            side_effect=TwitterAuthError("locked"),
        ) as mocked:
            with pytest.raises(TwitterAuthError):
                enrich_short_topics_with_tweets(
                    topics, self.FAKE_TOKEN, self.FAKE_CT0, context_tweets=3, delay_seconds=0
                )
        assert mocked.call_count == 1

    def test_enrich_short_topics_skips_when_context_tweets_zero(self):
        topics = [
            {"headline": "Alpha", "category": "Politics · Trending"},
            {"headline": "Beta", "category": "Politics · Trending"},
        ]
        with mock.patch('fetch_trending.fetch_topic_tweets') as mocked:
            result = enrich_short_topics_with_tweets(topics, self.FAKE_TOKEN, self.FAKE_CT0)
        assert result == 0
        assert mocked.call_count == 0


class TestDateKeyFormat:
    """Test date key format consistency."""

    def test_date_key_format(self):
        test_time = datetime(2026, 2, 6, 12, 0, 0, tzinfo=BEIJING_TZ)
        result = get_date_key(test_time)

        assert len(result) == 10
        assert result[4] == '-'
        assert result[7] == '-'

        year, month, day = result.split('-')
        assert year == "2026"
        assert month == "02"
        assert day == "06"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
