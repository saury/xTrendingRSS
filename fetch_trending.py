#!/usr/bin/env python3
"""
Fetch X (Twitter) trending topics and generate twice-daily RSS feed.

Uses the bird CLI to fetch trending data.
Supports a two-stage workflow designed for Antigravity CLI Schedule:
  1. `fetch`: Fetch raw trending topics and deduplicate against recent editions.
  2. `build`: Build HTML digest, update history, and regenerate trending.xml
              from AI-enriched JSON produced by Antigravity.
  3. `run`:   Fetch + deduplicate + build without AI summaries (fallback/testing).

Generates two editions per day (Asia/Shanghai):
  - Morning edition (早报): 06:00 -> YYYY-MM-DD-am
  - Evening edition (晚报): 18:00 -> YYYY-MM-DD-pm
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from feedgen.feed import FeedGenerator


HISTORY_FILE = 'trending_history.json'
HISTORY_DAYS = 7  # Keep digests for 7 days
DEDUP_HOURS = 48  # Deduplicate topics against the past 48 hours (4 editions)
MIN_POST_COUNT = 1000  # Drop low-volume short keyword trends below this post count
CONTEXT_TWEETS = 0  # Sample tweets per short keyword; 0 = disabled (bird search can trigger X anti-bot account locks)
SIMILARITY_THRESHOLD = 0.78  # Fuzzy headline match threshold for long headlines
SEARCH_DELAY_SECONDS = 1.5  # Polite delay between sequential bird search calls
AUTH_ERROR_MARKERS = (
    'temporarily locked',
    'denied by access control',
    'could not authenticate',
    'bad authentication',
    'invalid or expired token',
    'unauthorized',
)
BEIJING_TZ = ZoneInfo('Asia/Shanghai')  # Beijing time (UTC+8, no DST)

EDITION_LABELS = {
    'am': '早报',
    'pm': '晚报',
}

EDITION_TIMES = {
    'am': '06:00',
    'pm': '18:00',
}


class TwitterAuthError(RuntimeError):
    """Raised when X rejects the credentials or locks the account."""


def _sanitize_error_text(text: str, secrets: tuple = ()) -> str:
    """
    Redact credentials from CLI error output and truncate it.

    Args:
        text: Raw error text (stderr/stdout/exception message)
        secrets: Secret values that must never appear in logs

    Returns:
        Sanitized text, at most 300 characters
    """
    cleaned = (text or '').strip()
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, '[REDACTED]')
    cleaned = re.sub(r'(--auth-token|--ct0)(\s+|=)\S+', r'\1\2[REDACTED]', cleaned)
    return cleaned[:300]


def _is_auth_or_lock_error(output_text: str) -> bool:
    """Return True if CLI output indicates an authentication problem or account lock."""
    lowered = (output_text or '').lower()
    return any(marker in lowered for marker in AUTH_ERROR_MARKERS)


def normalize_text(text: str) -> str:
    """
    Normalize a topic headline for deduplication comparison.

    Lowercases, removes leading hashtags/quotes and punctuation,
    and collapses whitespace while preserving Unicode word characters.
    """
    if not text:
        return ''
    cleaned = text.strip().lower()
    cleaned = re.sub(r'[^\w\s]', ' ', cleaned, flags=re.UNICODE)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


def is_similar_headline(
    norm_a: str,
    norm_b: str,
    threshold: float = SIMILARITY_THRESHOLD,
) -> bool:
    """
    Check whether two normalized headlines are identical or near-duplicates.

    Fuzzy matching is only applied when both headlines are at least 10 characters
    long to avoid false positives on short one-word trends (e.g., 'java' vs 'gaza').
    """
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if len(norm_a) >= 10 and len(norm_b) >= 10:
        return SequenceMatcher(None, norm_a, norm_b).ratio() >= threshold
    return False


def extract_headlines_from_html(html_content: str) -> list[str]:
    """
    Fallback extractor for legacy history entries without a 'topics' array.
    Extracts topic headlines from rendered anchor tags.
    """
    if not html_content:
        return []
    matches = re.findall(r'target="_blank">([^<]+)</a>', html_content)
    return [html_lib.unescape(match).strip() for match in matches if match.strip()]


def get_date_key(dt: Optional[datetime] = None) -> str:
    """
    Get date key in YYYY-MM-DD format using Beijing time (Asia/Shanghai timezone).

    Args:
        dt: Datetime object (default: now in Beijing timezone)

    Returns:
        Date string in YYYY-MM-DD format
    """
    if dt is None:
        dt = datetime.now(BEIJING_TZ)
    else:
        dt = dt.astimezone(BEIJING_TZ) if dt.tzinfo else dt.replace(tzinfo=BEIJING_TZ)
    return dt.strftime('%Y-%m-%d')


def get_edition(
    dt: Optional[datetime] = None,
    edition: Optional[str] = None,
) -> str:
    """
    Determine edition ('am' for morning, 'pm' for evening) in Beijing time.

    Args:
        dt: Datetime object (default: now in Beijing timezone)
        edition: Optional explicit override ('am' or 'pm')

    Returns:
        'am' or 'pm'
    """
    if edition is not None:
        normalized = edition.strip().lower()
        if normalized not in EDITION_LABELS:
            raise ValueError(f"Invalid edition '{edition}'. Expected 'am' or 'pm'.")
        return normalized

    if dt is None:
        dt = datetime.now(BEIJING_TZ)
    else:
        dt = dt.astimezone(BEIJING_TZ) if dt.tzinfo else dt.replace(tzinfo=BEIJING_TZ)

    return 'am' if dt.hour < 12 else 'pm'


def get_edition_key(
    dt: Optional[datetime] = None,
    edition: Optional[str] = None,
) -> str:
    """
    Get edition key in YYYY-MM-DD-{am|pm} format using Beijing time.

    Args:
        dt: Datetime object (default: now in Beijing timezone)
        edition: Optional explicit edition override ('am' or 'pm')

    Returns:
        Edition key string such as '2026-12-09-am'
    """
    date_str = get_date_key(dt)
    resolved_edition = get_edition(dt, edition)
    return f"{date_str}-{resolved_edition}"


def get_edition_title(edition_key: str, edition: Optional[str] = None) -> str:
    """
    Build a human-readable RSS entry title for an edition key.

    Supports both new keys ('YYYY-MM-DD-am'/'YYYY-MM-DD-pm') and legacy
    keys ('YYYY-MM-DD').
    """
    if edition in EDITION_LABELS:
        date_part = edition_key.rsplit('-', 1)[0] if edition_key.endswith(f'-{edition}') else edition_key
        return f"X Trending {EDITION_LABELS[edition]} - {date_part}"

    if edition_key.endswith('-am'):
        return f"X Trending {EDITION_LABELS['am']} - {edition_key[:-3]}"
    if edition_key.endswith('-pm'):
        return f"X Trending {EDITION_LABELS['pm']} - {edition_key[:-3]}"

    return f"X Trending Topics - {edition_key}"


def get_trending_data(auth_token: str, ct0: str, count: int = 20) -> list[dict]:
    """
    Fetch raw trending topics using bird CLI.

    Args:
        auth_token: Twitter auth_token cookie
        ct0: Twitter ct0 cookie
        count: Number of trending items to fetch

    Returns:
        List of trending topic dictionaries
    """
    cmd = [
        'npx', '@steipete/bird', 'news',
        '-n', str(count),
        '--json',
        '--auth-token', auth_token,
        '--ct0', ct0,
    ]

    print(f"Executing: {' '.join(cmd[:6])}... [auth hidden]", file=sys.stderr)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
        )

        trending_data = json.loads(result.stdout)

        if not trending_data:
            print("Warning: No trending data returned", file=sys.stderr)
            return []

        print(f"✓ Fetched {len(trending_data)} trending topics", file=sys.stderr)
        return trending_data

    except subprocess.CalledProcessError as e:
        secrets = (auth_token, ct0)
        print(f"Error running bird CLI (exit code {e.returncode})", file=sys.stderr)
        print(f"STDOUT: {_sanitize_error_text(e.stdout, secrets)}", file=sys.stderr)
        print(f"STDERR: {_sanitize_error_text(e.stderr, secrets)}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Error parsing JSON output: {e}", file=sys.stderr)
        if 'result' in locals():
            print(f"Output was: {result.stdout}", file=sys.stderr)
        sys.exit(1)
    except FileNotFoundError:
        print("Error: bird CLI not found. Please run 'npm install' first.", file=sys.stderr)
        sys.exit(1)


def load_history(history_file: str = HISTORY_FILE) -> dict:
    """
    Load trending history from JSON file.

    Returns:
        Dictionary mapping edition/date keys to digest data
    """
    history_path = Path(history_file)
    if not history_path.exists():
        return {}

    try:
        with open(history_path, 'r', encoding='utf-8') as f:
            history = json.load(f)
            print(f"✓ Loaded history with {len(history)} digests", file=sys.stderr)
            return history
    except json.JSONDecodeError:
        print("Warning: Could not parse history file, starting fresh", file=sys.stderr)
        return {}


def save_history(history: dict, history_file: str = HISTORY_FILE) -> None:
    """
    Save trending history to JSON file.

    Args:
        history: Dictionary mapping edition/date keys to digest data
        history_file: Path to history JSON file
    """
    with open(history_file, 'w', encoding='utf-8') as f:
        json.dump(history, f, indent=2, ensure_ascii=False)
    print(f"✓ Saved history with {len(history)} digests", file=sys.stderr)


def clean_old_history(history: dict, cutoff_date: datetime) -> dict:
    """
    Remove history items older than the cutoff date.

    Args:
        history: Dictionary mapping edition/date keys to digest data
        cutoff_date: Remove items older than this date

    Returns:
        Cleaned history dictionary
    """
    cleaned = {}
    removed_count = 0

    for entry_key, digest_data in history.items():
        digest_date = datetime.fromisoformat(digest_data['timestamp'])
        if digest_date >= cutoff_date:
            cleaned[entry_key] = digest_data
        else:
            removed_count += 1

    if removed_count > 0:
        print(f"✓ Removed {removed_count} old digests from history", file=sys.stderr)

    return cleaned


def collect_recent_topics(
    history: dict,
    reference_time: Optional[datetime] = None,
    dedup_hours: int = DEDUP_HOURS,
    exclude_edition_key: Optional[str] = None,
) -> tuple[list[str], set[str], set[str]]:
    """
    Collect headlines and identifiers from recent history editions for deduplication.

    Args:
        history: History dictionary
        reference_time: Reference UTC time (default: now UTC)
        dedup_hours: Lookback window in hours
        exclude_edition_key: Optional edition key to exclude (e.g. when re-running same edition)

    Returns:
        Tuple of (recent_raw_headlines, seen_normalized_headlines, seen_ids)
    """
    if reference_time is None:
        reference_time = datetime.now(timezone.utc)

    cutoff = reference_time - timedelta(hours=dedup_hours)
    recent_headlines: list[str] = []
    seen_normalized: set[str] = set()
    seen_ids: set[str] = set()

    # Process newest editions first
    sorted_entries = sorted(
        history.items(),
        key=lambda item: item[1].get('timestamp', ''),
        reverse=True,
    )

    for entry_key, digest_data in sorted_entries:
        if exclude_edition_key and entry_key == exclude_edition_key:
            continue

        ts_str = digest_data.get('timestamp')
        if not ts_str:
            continue
        digest_time = datetime.fromisoformat(ts_str)
        if digest_time < cutoff:
            continue

        stored_topics = digest_data.get('topics')
        if isinstance(stored_topics, list) and stored_topics:
            for topic in stored_topics:
                headline = topic.get('headline', '').strip()
                if headline:
                    recent_headlines.append(headline)
                    norm = topic.get('normalized_headline') or normalize_text(headline)
                    if norm:
                        seen_normalized.add(norm)
                topic_id = topic.get('id', '').strip()
                if topic_id:
                    seen_ids.add(topic_id)
        else:
            # Backward compatibility with legacy HTML-only history entries
            for headline in extract_headlines_from_html(digest_data.get('html', '')):
                recent_headlines.append(headline)
                norm = normalize_text(headline)
                if norm:
                    seen_normalized.add(norm)

    return recent_headlines, seen_normalized, seen_ids


def deduplicate_topics(
    topics: list[dict],
    history: dict,
    reference_time: Optional[datetime] = None,
    dedup_hours: int = DEDUP_HOURS,
    exclude_edition_key: Optional[str] = None,
) -> tuple[list[dict], list[dict], list[str]]:
    """
    Remove topics already covered in recent editions or duplicated within the same batch.

    Args:
        topics: Freshly fetched trending topic dicts
        history: Loaded history dictionary
        reference_time: Reference UTC datetime
        dedup_hours: Lookback window in hours
        exclude_edition_key: Optional current edition key to exclude from history check

    Returns:
        Tuple of (unique_topics, dropped_topics, recent_headlines)
    """
    recent_headlines, seen_normalized, seen_ids = collect_recent_topics(
        history=history,
        reference_time=reference_time,
        dedup_hours=dedup_hours,
        exclude_edition_key=exclude_edition_key,
    )

    unique_topics: list[dict] = []
    dropped_topics: list[dict] = []
    batch_normalized: list[str] = []
    batch_ids: set[str] = set()

    for topic in topics:
        headline = topic.get('headline', '').strip()
        norm_headline = normalize_text(headline)
        topic_id = str(topic.get('id', '')).strip()

        reason: Optional[str] = None

        if topic_id and (topic_id in seen_ids or topic_id in batch_ids):
            reason = 'duplicate_id'
        elif norm_headline and any(
            is_similar_headline(norm_headline, prev) for prev in seen_normalized
        ):
            reason = 'covered_in_recent_edition'
        elif norm_headline and any(
            is_similar_headline(norm_headline, prev) for prev in batch_normalized
        ):
            reason = 'duplicate_in_batch'

        if reason:
            dropped_copy = dict(topic)
            dropped_copy['dedup_reason'] = reason
            dropped_topics.append(dropped_copy)
        else:
            unique_topics.append(topic)
            if norm_headline:
                batch_normalized.append(norm_headline)
            if topic_id:
                batch_ids.add(topic_id)

    return unique_topics, dropped_topics, recent_headlines


def convert_twitter_url(url: str, headline: str = '') -> str:
    """
    Convert twitter:// protocol URLs to https://x.com URLs.

    Args:
        url: Original URL from bird CLI (may be twitter:// protocol)
        headline: Topic headline (used as fallback for search)

    Returns:
        Valid https://x.com URL
    """
    if url.startswith('twitter://search/'):
        query = url.replace('twitter://search/?query=', '')
        return f'https://x.com/search?q={query}'
    elif url.startswith('twitter://trending/'):
        if headline:
            query = urllib.parse.quote(headline)
            return f'https://x.com/search?q={query}&src=trend_click'
        return 'https://x.com/explore'
    elif url.startswith('eventsummary-'):
        if headline:
            query = urllib.parse.quote(headline)
            return f'https://x.com/search?q={query}&src=trend_click'
        return 'https://x.com/explore'

    return url


def create_digest_html(
    trending_data: list[dict],
    date_str: str,
    edition: Optional[str] = None,
    edition_summary: str = '',
    model_name: str = '',
) -> str:
    """
    Create HTML content for a trending digest edition with AI-generated summaries.

    Args:
        trending_data: List of trending topic dictionaries (may include 'ai_summary_zh')
        date_str: Date string (YYYY-MM-DD) or edition key
        edition: Optional edition ('am' or 'pm')
        edition_summary: Optional Chinese overview of this edition's highlights
        model_name: Optional AI attribution label

    Returns:
        HTML string
    """
    html_parts: list[str] = []

    if edition in EDITION_LABELS:
        edition_label = EDITION_LABELS[edition]
        header_title = f"📊 X Trending {edition_label} - {date_str}"
    else:
        header_title = f"📊 X Trending Topics - {date_str}"

    html_parts.append(f'<h2>{header_title}</h2>')
    html_parts.append(f'<p><strong>本期精选话题数：</strong>{len(trending_data)}（已去重）</p>')

    has_ai_summaries = any(item.get('ai_summary_zh') for item in trending_data)
    ai_label = model_name or 'Antigravity AI'
    if edition_summary:
        safe_overview = html_lib.escape(edition_summary.strip())
        html_parts.append(
            f'<div style="background:#f7f9fc;padding:10px 12px;margin:8px 0;'
            f'border-left:4px solid #1d9bf0;border-radius:4px;">'
            f'<strong>✨ 本期看点：</strong>{safe_overview}</div>'
        )
    elif has_ai_summaries:
        html_parts.append(f'<p><em>🤖 中文摘要由 {html_lib.escape(ai_label)} 生成</em></p>')

    html_parts.append('<hr/>')

    # Group by category
    categories: dict[str, list[dict]] = {}
    for item in trending_data:
        category = item.get('category', 'Other') or 'Other'
        categories.setdefault(category, []).append(item)

    # Render each category
    for category, items in sorted(categories.items()):
        html_parts.append(f'<h3>📂 {html_lib.escape(category)}</h3>')
        html_parts.append('<ol>')

        for item in items:
            headline = item.get('headline', 'Trending Topic')
            raw_url = item.get('url', item.get('id', 'https://x.com/explore'))
            url = convert_twitter_url(raw_url, headline)
            description = item.get('description', '')
            ai_summary = item.get('ai_summary_zh', '')
            post_count = item.get('postCount', 0)
            time_ago = item.get('timeAgo', '')

            safe_url = html_lib.escape(url, quote=True)
            safe_headline = html_lib.escape(headline)

            html_parts.append('<li>')
            html_parts.append(f'<strong><a href="{safe_url}" target="_blank">{safe_headline}</a></strong>')

            if ai_summary:
                safe_summary = html_lib.escape(ai_summary.strip())
                html_parts.append(
                    f'<br/><div style="background:#f0f8ff;padding:8px;margin:4px 0;'
                    f'border-left:3px solid #4a90e2;"><strong>🤖 AI 摘要：</strong>{safe_summary}</div>'
                )

            if description:
                safe_desc = html_lib.escape(description.strip())
                html_parts.append(f'<br/><em>{safe_desc}</em>')

            metadata = []
            if post_count:
                metadata.append(f'{post_count:,} posts')
            if time_ago:
                metadata.append(f'Updated: {html_lib.escape(str(time_ago))}')

            if metadata:
                html_parts.append(f'<br/><small>{" • ".join(metadata)}</small>')

            html_parts.append('</li>')

        html_parts.append('</ol>')

    # Footer
    html_parts.append('<hr/>')
    beijing_time = datetime.now(BEIJING_TZ)
    html_parts.append(
        f'<p><small>Generated at {beijing_time.strftime("%Y-%m-%d %H:%M")} Beijing Time (UTC+8)</small></p>'
    )
    if has_ai_summaries or edition_summary:
        html_parts.append(f'<p><small>AI summaries curated by {html_lib.escape(ai_label)}</small></p>')

    return '\n'.join(html_parts)


def create_rss_feed(
    history: dict,
    output_path: str = 'trending.xml',
    feed_url: Optional[str] = None,
) -> None:
    """
    Generate RSS 2.0 feed from digest history.

    Args:
        history: Dictionary mapping edition/date keys to digest data
        output_path: Output file path for RSS XML
        feed_url: Self-referencing URL for the RSS feed
    """
    fg = FeedGenerator()
    fg.id(feed_url or 'https://github.com/saury/xTrendingRSS')
    fg.title('X (Twitter) Trending Digest (早报/晚报)')
    fg.author({'name': 'X Trending RSS Bot', 'email': 'bot@example.com'})

    # Add self-referencing link first
    if feed_url:
        fg.link(href=feed_url, rel='self')

    # Main channel link (must be last for feedgen)
    fg.link(href='https://x.com/explore', rel='alternate')

    fg.logo('https://abs.twimg.com/icons/apple-touch-icon-192x192.png')
    fg.subtitle('Twice-daily deduplicated AI-curated trending topics from X (Twitter)')
    fg.language('zh-CN')

    update_time = datetime.now(timezone.utc)
    fg.updated(update_time)

    # feedgen prepends entries in LIFO order, so iterate oldest-first to emit newest-first XML
    sorted_history = sorted(
        history.items(),
        key=lambda x: x[1]['timestamp'],
        reverse=False,
    )

    for entry_key, digest_data in sorted_history:
        fe = fg.add_entry()

        # Unique GUID per edition (preserves legacy YYYY-MM-DD GUIDs)
        fe.id(f"x-trending-digest-{entry_key}")

        edition = digest_data.get('edition')
        title = digest_data.get('title') or get_edition_title(entry_key, edition)
        fe.title(title)

        html_content = digest_data['html']
        fe.content(html_content, type='CDATA')

        edition_summary = digest_data.get('edition_summary', '')
        if edition_summary:
            fe.description(edition_summary)
        else:
            fe.description(
                f"{title} — {digest_data['count']} trending topics from X (Twitter)"
            )

        fe.link(href='https://x.com/explore')

        digest_time = datetime.fromisoformat(digest_data['timestamp'])
        fe.published(digest_time)
        fe.updated(digest_time)

        category_term = EDITION_LABELS.get(edition, 'Daily Digest') if edition else 'Daily Digest'
        fe.category(term=category_term)

    rss_str = fg.rss_str(pretty=True)

    output_file = Path(output_path)
    output_file.write_bytes(rss_str)

    print(f"✓ RSS feed generated: {output_path}", file=sys.stderr)
    print(f"✓ Feed contains {len(history)} digests", file=sys.stderr)


def is_short_keyword_topic(topic: dict) -> bool:
    """
    Determine whether a topic is a short keyword/tag trend lacking full sentence context.

    Returns False for AI-curated full-sentence news cards (category starting with 'AI ·'),
    topics that already have a non-empty description, or multi-word headlines (>= 5 words).
    """
    category = str(topic.get('category', '') or '').strip()
    if category.startswith('AI ·'):
        return False

    description = str(topic.get('description', '') or '').strip()
    if description:
        return False

    headline = str(topic.get('headline', '') or '').strip()
    if len(headline.split()) >= 5:
        return False

    return True


def filter_low_signal_topics(
    topics: list[dict],
    min_post_count: int = MIN_POST_COUNT,
) -> tuple[list[dict], list[dict]]:
    """
    Filter out low-volume short keyword trends that tend to be noisy.

    Rules:
    - If min_post_count <= 0, no filtering is applied.
    - Full-sentence/AI news cards are always kept.
    - Short keyword topics whose explicit postCount is > 0 and < min_post_count are dropped.
    - Short keyword topics where X omits postCount (None or 0) are kept.

    Returns:
        Tuple of (kept_topics, filtered_out_topics)
    """
    if min_post_count <= 0:
        return list(topics), []

    kept: list[dict] = []
    filtered: list[dict] = []

    for topic in topics:
        post_count = topic.get('postCount')
        if (
            is_short_keyword_topic(topic)
            and isinstance(post_count, int)
            and 0 < post_count < min_post_count
        ):
            dropped_copy = dict(topic)
            dropped_copy['filter_reason'] = f'low_post_count<{min_post_count}'
            filtered.append(dropped_copy)
        else:
            kept.append(topic)

    return kept, filtered


def _build_search_query(headline: str, min_faves: int = 20) -> str:
    """Build an X search query string for a short trending keyword."""
    cleaned = headline.strip()
    if ' ' in cleaned and not (cleaned.startswith('"') and cleaned.endswith('"')):
        base = f'"{cleaned}"'
    else:
        base = cleaned

    if min_faves > 0:
        return f'{base} min_faves:{min_faves} -filter:replies'
    return f'{base} -filter:replies'


def _extract_compact_tweets(raw_tweets: list[dict], limit: int = 3) -> list[dict]:
    """Extract compact, clean tweet snippets for AI summarization context."""
    snippets: list[dict] = []
    for tweet in raw_tweets[:limit]:
        raw_text = str(tweet.get('text', '') or '').strip()
        if not raw_text:
            continue
        clean_text = html_lib.unescape(raw_text)
        clean_text = re.sub(r'\s+', ' ', clean_text).strip()
        if len(clean_text) > 280:
            clean_text = clean_text[:277] + '...'

        author_info = tweet.get('author') or {}
        username = author_info.get('username', '') if isinstance(author_info, dict) else ''

        snippets.append({
            'author': f'@{username}' if username else '',
            'text': clean_text,
            'likes': int(tweet.get('likeCount', 0) or 0),
            'retweets': int(tweet.get('retweetCount', 0) or 0),
        })
    return snippets


def fetch_topic_tweets(
    headline: str,
    auth_token: str,
    ct0: str,
    count: int = 3,
    timeout_ms: int = 10000,
) -> list[dict]:
    """
    Fetch representative top tweets for a short keyword trend via bird CLI.

    First tries `min_faves:20 -filter:replies` for higher signal; if empty,
    falls back to `-filter:replies`. Returns [] on any error so the pipeline
    never fails due to a single search lookup.
    """
    if not headline or count <= 0:
        return []

    for min_faves in (20, 0):
        query = _build_search_query(headline, min_faves=min_faves)
        cmd = [
            'npx', '@steipete/bird', 'search',
            query,
            '-n', str(count),
            '--json',
            '--timeout', str(timeout_ms),
            '--auth-token', auth_token,
            '--ct0', ct0,
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                timeout=max(15, timeout_ms // 1000 + 5),
            )
            data = json.loads(result.stdout)
            if isinstance(data, list) and data:
                return _extract_compact_tweets(data, limit=count)
        except subprocess.CalledProcessError as e:
            combined = f"{e.stderr or ''} {e.stdout or ''}"
            sanitized = _sanitize_error_text(combined, (auth_token, ct0))
            if _is_auth_or_lock_error(combined):
                raise TwitterAuthError(sanitized) from None
            print(
                f"  ⚠️  Tweet context lookup failed for '{headline}' "
                f"(exit code {e.returncode}): {sanitized}",
                file=sys.stderr,
            )
            return []
        except subprocess.TimeoutExpired:
            print(f"  ⚠️  Tweet context lookup timed out for '{headline}'", file=sys.stderr)
            return []
        except (json.JSONDecodeError, FileNotFoundError) as e:
            print(
                f"  ⚠️  Tweet context lookup failed for '{headline}': {type(e).__name__}",
                file=sys.stderr,
            )
            return []

    return []


def enrich_short_topics_with_tweets(
    topics: list[dict],
    auth_token: str,
    ct0: str,
    context_tweets: int = CONTEXT_TWEETS,
    delay_seconds: float = SEARCH_DELAY_SECONDS,
) -> int:
    """
    Sequentially fetch representative tweets for short keyword topics in-place.

    Searches run one at a time with a polite delay so that an authentication
    problem or account lock aborts immediately (TwitterAuthError propagates)
    instead of firing a burst of failing requests.

    Returns:
        Number of topics enriched with at least one sample tweet.
    """
    if context_tweets <= 0:
        return 0

    targets = [topic for topic in topics if is_short_keyword_topic(topic)]
    if not targets:
        return 0

    print(
        f"🔍 Fetching up to {context_tweets} sample tweets for {len(targets)} short keyword topics...",
        file=sys.stderr,
    )

    enriched_count = 0
    for index, topic in enumerate(targets):
        tweets = fetch_topic_tweets(
            topic.get('headline', ''),
            auth_token,
            ct0,
            context_tweets,
        )
        if tweets:
            topic['sample_tweets'] = tweets
            enriched_count += 1
        if delay_seconds > 0 and index < len(targets) - 1:
            time.sleep(delay_seconds)

    print(
        f"✓ Enriched {enriched_count}/{len(targets)} short keyword topics with tweet context",
        file=sys.stderr,
    )
    return enriched_count


def build_topic_records(topics: list[dict]) -> list[dict]:
    """Build compact topic metadata records saved in history for future deduplication."""
    records = []
    for topic in topics:
        headline = topic.get('headline', '').strip()
        records.append({
            'id': str(topic.get('id', '')).strip(),
            'headline': headline,
            'normalized_headline': normalize_text(headline),
            'category': topic.get('category', ''),
            'url': topic.get('url', ''),
        })
    return records


def cmd_fetch(args: argparse.Namespace) -> None:
    """Stage 1: Fetch trending topics and deduplicate against recent editions."""
    auth_token = os.getenv('TWITTER_AUTH_TOKEN')
    ct0 = os.getenv('TWITTER_CT0')

    if not auth_token or not ct0:
        print("Error: Missing required environment variables", file=sys.stderr)
        print("Please set TWITTER_AUTH_TOKEN and TWITTER_CT0 in .env", file=sys.stderr)
        sys.exit(1)

    count = args.count or int(os.getenv('TRENDING_COUNT', '20'))
    dedup_hours = args.dedup_hours if args.dedup_hours is not None else int(
        os.getenv('DEDUP_HOURS', str(DEDUP_HOURS))
    )
    min_posts = args.min_posts if args.min_posts is not None else int(
        os.getenv('MIN_POST_COUNT', str(MIN_POST_COUNT))
    )
    context_tweets = 0 if args.no_context else (
        args.context_tweets if args.context_tweets is not None else int(
            os.getenv('CONTEXT_TWEETS', str(CONTEXT_TWEETS))
        )
    )

    now_beijing = datetime.now(BEIJING_TZ)
    now_utc = now_beijing.astimezone(timezone.utc)
    date_str = get_date_key(now_beijing)
    edition = get_edition(now_beijing, args.edition)
    edition_key = f"{date_str}-{edition}"

    history = load_history()
    raw_topics = get_trending_data(auth_token, ct0, count)

    unique_topics, dropped_topics, recent_headlines = deduplicate_topics(
        topics=raw_topics,
        history=history,
        reference_time=now_utc,
        dedup_hours=dedup_hours,
        exclude_edition_key=edition_key,
    )

    signal_topics, low_signal_topics = filter_low_signal_topics(
        unique_topics,
        min_post_count=min_posts,
    )

    print(
        f"✓ Dedup & filter ({edition_key}): fetched={len(raw_topics)}, "
        f"dedup_dropped={len(dropped_topics)}, low_signal_dropped={len(low_signal_topics)}, "
        f"kept={len(signal_topics)} (lookback={dedup_hours}h, min_posts={min_posts})",
        file=sys.stderr,
    )

    try:
        enriched_context_count = enrich_short_topics_with_tweets(
            signal_topics,
            auth_token=auth_token,
            ct0=ct0,
            context_tweets=context_tweets,
        )
    except TwitterAuthError as e:
        print(
            f"Error: X authentication/account error during tweet context lookup: {e}",
            file=sys.stderr,
        )
        sys.exit(2)

    payload = {
        'edition_key': edition_key,
        'edition': edition,
        'edition_label': EDITION_LABELS[edition],
        'date': date_str,
        'fetched_at': now_utc.isoformat(),
        'dedup_hours': dedup_hours,
        'min_post_count': min_posts,
        'fetched_count': len(raw_topics),
        'dropped_count': len(dropped_topics),
        'low_signal_dropped_count': len(low_signal_topics),
        'context_enriched_count': enriched_context_count,
        'candidate_count': len(signal_topics),
        'recent_headlines': recent_headlines,
        'dropped_topics': [
            {
                'headline': item.get('headline', ''),
                'dedup_reason': item.get('dedup_reason', ''),
            }
            for item in dropped_topics
        ],
        'low_signal_topics': [
            {
                'headline': item.get('headline', ''),
                'postCount': item.get('postCount', 0),
                'filter_reason': item.get('filter_reason', ''),
            }
            for item in low_signal_topics
        ],
        'topics': signal_topics,
    }

    output_json = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(output_json, encoding='utf-8')
        print(f"✓ Wrote candidate topics to {args.output}", file=sys.stderr)
    else:
        print(output_json)


def build_and_save_digest(
    topics: list[dict],
    edition: Optional[str] = None,
    date_str: Optional[str] = None,
    edition_summary: str = '',
    model_name: str = '',
    output_file: Optional[str] = None,
    feed_url: Optional[str] = None,
) -> bool:
    """
    Build HTML digest, update history JSON, and regenerate RSS XML.

    Returns:
        True if a new/updated digest was written, False if skipped (empty topics).
    """
    if not topics:
        print("⚠️  No new topics after deduplication. Skipping RSS update.", file=sys.stderr)
        return False

    now_beijing = datetime.now(BEIJING_TZ)
    now_utc = now_beijing.astimezone(timezone.utc)

    resolved_date = date_str or get_date_key(now_beijing)
    resolved_edition = get_edition(now_beijing, edition)
    edition_key = f"{resolved_date}-{resolved_edition}"
    title = get_edition_title(edition_key, resolved_edition)

    history = load_history()
    cutoff_date = now_utc - timedelta(days=HISTORY_DAYS)
    history = clean_old_history(history, cutoff_date)

    if edition_key in history:
        print(f"⚠️  Digest for {edition_key} already exists; updating with latest data...", file=sys.stderr)

    html_content = create_digest_html(
        trending_data=topics,
        date_str=resolved_date,
        edition=resolved_edition,
        edition_summary=edition_summary,
        model_name=model_name,
    )

    history[edition_key] = {
        'timestamp': now_utc.isoformat(),
        'date': resolved_date,
        'edition': resolved_edition,
        'title': title,
        'count': len(topics),
        'edition_summary': edition_summary,
        'topics': build_topic_records(topics),
        'html': html_content,
    }

    print(f"✓ Created {title} with {len(topics)} topics", file=sys.stderr)

    save_history(history)

    resolved_output = output_file or os.getenv('OUTPUT_FILE', 'trending.xml')
    resolved_feed_url = feed_url or os.getenv(
        'FEED_URL',
        'https://raw.githubusercontent.com/saury/xTrendingRSS/main/trending.xml',
    )
    create_rss_feed(history, resolved_output, resolved_feed_url)
    return True


def cmd_build(args: argparse.Namespace) -> None:
    """Stage 2: Build RSS digest from AI-enriched JSON file."""
    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Error: Input file not found: {args.input}", file=sys.stderr)
        sys.exit(1)

    try:
        data = json.loads(input_path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as e:
        print(f"Error parsing input JSON: {e}", file=sys.stderr)
        sys.exit(1)

    topics = data.get('topics', []) if isinstance(data, dict) else data
    edition = args.edition or (data.get('edition') if isinstance(data, dict) else None)
    date_str = args.date or (data.get('date') if isinstance(data, dict) else None)
    edition_summary = data.get('edition_summary', '') if isinstance(data, dict) else ''
    model_name = data.get('model_name', 'Antigravity AI') if isinstance(data, dict) else 'Antigravity AI'

    build_and_save_digest(
        topics=topics,
        edition=edition,
        date_str=date_str,
        edition_summary=edition_summary,
        model_name=model_name,
        output_file=args.output,
    )


def cmd_run(args: argparse.Namespace) -> None:
    """Fallback single-step mode: fetch + deduplicate + build without AI summaries."""
    auth_token = os.getenv('TWITTER_AUTH_TOKEN')
    ct0 = os.getenv('TWITTER_CT0')

    if not auth_token or not ct0:
        print("Error: Missing required environment variables", file=sys.stderr)
        print("Please set TWITTER_AUTH_TOKEN and TWITTER_CT0 in .env", file=sys.stderr)
        sys.exit(1)

    count = args.count or int(os.getenv('TRENDING_COUNT', '20'))
    dedup_hours = args.dedup_hours if args.dedup_hours is not None else int(
        os.getenv('DEDUP_HOURS', str(DEDUP_HOURS))
    )

    now_beijing = datetime.now(BEIJING_TZ)
    now_utc = now_beijing.astimezone(timezone.utc)
    edition = get_edition(now_beijing, args.edition)
    edition_key = get_edition_key(now_beijing, edition)

    history = load_history()
    raw_topics = get_trending_data(auth_token, ct0, count)
    unique_topics, dropped_topics, _ = deduplicate_topics(
        topics=raw_topics,
        history=history,
        reference_time=now_utc,
        dedup_hours=dedup_hours,
        exclude_edition_key=edition_key,
    )

    print(
        f"✓ Dedup result ({edition_key}): fetched={len(raw_topics)}, "
        f"kept={len(unique_topics)}, dropped={len(dropped_topics)}",
        file=sys.stderr,
    )

    build_and_save_digest(
        topics=unique_topics,
        edition=edition,
        output_file=args.output,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        description='X (Twitter) Twice-Daily Trending RSS Generator',
    )
    subparsers = parser.add_subparsers(dest='command')

    # fetch subcommand
    fetch_parser = subparsers.add_parser(
        'fetch',
        help='Fetch trending topics and deduplicate against recent editions (outputs JSON)',
    )
    fetch_parser.add_argument('-n', '--count', type=int, default=None, help='Number of topics to fetch (default: 20)')
    fetch_parser.add_argument('--dedup-hours', type=int, default=None, help='Lookback window in hours for dedup (default: 48)')
    fetch_parser.add_argument('--min-posts', type=int, default=None, help='Min postCount for short keyword trends (default: 1000, 0 to disable)')
    fetch_parser.add_argument('--context-tweets', type=int, default=None, help='Number of sample tweets to fetch per short keyword (default: 0 = disabled to avoid X rate limits / account locks)')
    fetch_parser.add_argument('--no-context', action='store_true', help='Skip fetching sample tweets for short keyword trends')
    fetch_parser.add_argument('--edition', choices=['am', 'pm'], default=None, help='Force edition (am/pm)')
    fetch_parser.add_argument('-o', '--output', type=str, default=None, help='Write JSON output to file instead of stdout')

    # build subcommand
    build_parser_cmd = subparsers.add_parser(
        'build',
        help='Build HTML digest and regenerate RSS from AI-enriched JSON',
    )
    build_parser_cmd.add_argument('-i', '--input', required=True, help='Path to enriched JSON file')
    build_parser_cmd.add_argument('--edition', choices=['am', 'pm'], default=None, help='Override edition (am/pm)')
    build_parser_cmd.add_argument('--date', type=str, default=None, help='Override date (YYYY-MM-DD)')
    build_parser_cmd.add_argument('-o', '--output', type=str, default=None, help='RSS XML output file path')

    # run subcommand
    run_parser = subparsers.add_parser(
        'run',
        help='Fetch, deduplicate, and build RSS directly without AI summaries',
    )
    run_parser.add_argument('-n', '--count', type=int, default=None, help='Number of topics to fetch (default: 20)')
    run_parser.add_argument('--dedup-hours', type=int, default=None, help='Lookback window in hours for dedup (default: 48)')
    run_parser.add_argument('--edition', choices=['am', 'pm'], default=None, help='Force edition (am/pm)')
    run_parser.add_argument('-o', '--output', type=str, default=None, help='RSS XML output file path')

    return parser


def main() -> None:
    """Main CLI entry point."""
    load_dotenv()

    parser = build_parser()
    args = parser.parse_args()

    if args.command == 'fetch':
        cmd_fetch(args)
    elif args.command == 'build':
        cmd_build(args)
    else:
        # Default to 'run' when invoked without a subcommand
        if not hasattr(args, 'count'):
            args.count = None
            args.dedup_hours = None
            args.edition = None
            args.output = None
        cmd_run(args)


if __name__ == '__main__':
    main()
