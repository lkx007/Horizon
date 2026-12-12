"""Read public X posts through the official recent-search API.

Recent search (``GET /2/tweets/search/recent``) is the supported way to read
public posts from a scheduled job. It is pay-per-use and requires
``X_BEARER_TOKEN``. A missing token is a credentials failure, not an empty
success. This module does not scrape x.com or reuse browser cookies.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from html import unescape

import httpx
from dateutil.parser import isoparse

from ..models import ContentItem, SourceType, TwitterConfig
from .base import BaseScraper, FetchResult

logger = logging.getLogger(__name__)

SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
_SEARCH_WINDOW = timedelta(days=7)
_PAGE_CAP = 3
_TWEET_FIELDS = ",".join(
    [
        "created_at",
        "public_metrics",
        "conversation_id",
        "lang",
        "author_id",
        "note_tweet",
        "referenced_tweets",
        "in_reply_to_user_id",
    ]
)


def _operator_suffix(*, exclude_replies: bool, exclude_retweets: bool) -> str:
    parts: list[str] = []
    if exclude_retweets:
        parts.append("-is:retweet")
    if exclude_replies:
        parts.append("-is:reply")
    if not parts:
        return ""
    return " " + " ".join(parts)


def _handles(users: list[str]) -> list[str]:
    """Screen names, without @, in first-seen order."""
    seen: set[str] = set()
    handles: list[str] = []
    for raw in users:
        handle = raw.strip().lstrip("@")
        key = handle.casefold()
        if not handle or key in seen:
            continue
        seen.add(key)
        handles.append(handle)
    return handles


def recent_search_queries(
    users: list[str],
    keywords: list[str],
    *,
    exclude_replies: bool = True,
    exclude_retweets: bool = True,
) -> list[str]:
    """One recent-search query per account, then one per keyword.

    A shared ``OR`` would return the newest posts across every account and
    let a high-volume account crowd out a quiet lab. Separate queries keep
    each account's own posts, still inside the caller's time window.
    """
    suffix = _operator_suffix(
        exclude_replies=exclude_replies,
        exclude_retweets=exclude_retweets,
    )
    queries = [f"from:{handle}{suffix}" for handle in _handles(users)]
    for raw in keywords:
        keyword = raw.strip()
        if keyword:
            queries.append(f"{keyword}{suffix}")
    return queries


def recent_search_start(since: datetime, now: datetime) -> datetime:
    """UTC start_time the recent-search API will accept.

    The API only serves about the last seven days, and it rejects a
    start_time in the last few seconds. Callers still drop posts older
    than ``since``.
    """
    since_utc = _as_utc(since).replace(microsecond=0)
    now_utc = _as_utc(now).replace(microsecond=0)
    earliest = now_utc - _SEARCH_WINDOW + timedelta(minutes=5)
    latest = now_utc - timedelta(seconds=30)
    if since_utc < earliest:
        return earliest
    if since_utc > latest:
        return latest
    return since_utc


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _format_time(moment: datetime) -> str:
    return _as_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _api_error(response: httpx.Response) -> RuntimeError:
    detail = ""
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        raw = body.get("detail") or body.get("title") or body.get("error")
        if isinstance(raw, dict):
            raw = raw.get("message") or raw.get("detail")
        if isinstance(raw, str):
            detail = raw.replace("\n", " ").strip()[:200]
    suffix = f": {detail}" if detail else ""
    return RuntimeError(
        f"X API recent search failed (HTTP {response.status_code}){suffix}"
    )


class XApiScraper(BaseScraper):
    """Fetch public posts with the X API v2 recent-search endpoint."""

    def __init__(self, config: TwitterConfig, http_client: httpx.AsyncClient):
        super().__init__(config, http_client)
        self.config = config

    async def fetch(self, since: datetime) -> FetchResult:
        result = FetchResult()
        if not self.config.enabled:
            return result

        queries = recent_search_queries(
            self.config.users,
            self.config.keywords,
            exclude_replies=self.config.exclude_replies,
            exclude_retweets=self.config.exclude_retweets,
        )
        if not queries:
            logger.debug("No X accounts or keywords configured, skipping.")
            return result

        token_env = self.config.bearer_token_env
        token = (os.environ.get(token_env) or "").strip()
        if not token:
            result.fail(
                "credentials",
                ValueError(
                    f"Missing environment variable: {token_env}. "
                    "X API recent search is pay-per-use and needs a bearer token."
                ),
            )
            return result

        for index, query in enumerate(queries):
            await result.collect(
                f"search:{index}",
                self._search(token, query, since),
            )
        result.items = list({item.id: item for item in result.items}.values())
        logger.info("Fetched %d X posts via the official API.", len(result.items))
        return result

    async def _search(
        self,
        token: str,
        query: str,
        since: datetime,
    ) -> list[ContentItem]:
        wanted = max(self.config.fetch_limit, 0)
        if wanted == 0:
            return []

        now = datetime.now(timezone.utc)
        start = recent_search_start(since, now)
        headers = {"Authorization": f"Bearer {token}"}
        raw_posts: list[dict] = []
        users: dict[str, dict] = {}
        next_token: str | None = None
        pages = 0

        while len(raw_posts) < wanted and pages < _PAGE_CAP:
            remaining = wanted - len(raw_posts)
            params = {
                "query": query,
                "max_results": min(100, max(10, remaining)),
                "start_time": _format_time(start),
                "tweet.fields": _TWEET_FIELDS,
                "expansions": "author_id",
                "user.fields": "name,username",
            }
            if next_token:
                params["next_token"] = next_token
            response = await self.client.get(
                SEARCH_URL,
                headers=headers,
                params=params,
                timeout=30.0,
                follow_redirects=False,
            )
            if response.status_code != 200:
                raise _api_error(response)
            body = response.json()
            if not isinstance(body, dict):
                raise RuntimeError("X API recent search returned a non-object body")
            data = body.get("data") or []
            if body.get("errors") and not data:
                raise RuntimeError("X API recent search returned errors and no posts")
            if not isinstance(data, list):
                raise RuntimeError("X API recent search returned malformed posts")
            for row in data:
                if isinstance(row, dict):
                    raw_posts.append(row)
            includes = body.get("includes") or {}
            for user in includes.get("users") or []:
                if isinstance(user, dict) and user.get("id"):
                    users[str(user["id"])] = user
            meta = body.get("meta") or {}
            next_token = meta.get("next_token")
            pages += 1
            if not next_token or not data:
                break

        items: list[ContentItem] = []
        for raw in raw_posts[:wanted]:
            parsed = self._parse_post(raw, users, since)
            if parsed:
                items.append(parsed)
        return items

    def _parse_post(
        self,
        post: dict,
        users: dict[str, dict],
        since: datetime,
    ) -> ContentItem | None:
        try:
            if self._is_retweet(post) or self._is_excluded_reply(post):
                return None

            created_at = post.get("created_at")
            tweet_id = str(post.get("id") or "")
            if not created_at or not tweet_id:
                return None
            published_at = isoparse(created_at)
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=timezone.utc)
            if published_at < _as_utc(since):
                return None

            text = self._post_text(post)
            if not text:
                return None

            user = users.get(str(post.get("author_id") or "")) or {}
            username = str(user.get("username") or "").strip().lstrip("@")
            name = str(user.get("name") or username or "unknown")
            if username:
                author = f"{name} (@{username})"
                url = f"https://x.com/{username}/status/{tweet_id}"
            else:
                author = name
                url = f"https://x.com/i/status/{tweet_id}"

            metrics = post.get("public_metrics") or {}
            title_body = text[:50].replace("\n", " ").strip()
            if len(text) > 50:
                title_body += "..."
            screen = username or "unknown"

            return ContentItem(
                id=self._generate_id(SourceType.TWITTER.value, "tweet", tweet_id),
                source_type=SourceType.TWITTER,
                title=f"@{screen}: {title_body}",
                url=url,
                content=text,
                author=author,
                published_at=published_at,
                profile=self.config.profile,
                metadata={
                    "tweet_id": tweet_id,
                    "conversation_id": str(post.get("conversation_id") or tweet_id),
                    "screen_name": screen,
                    "favorite_count": int(metrics.get("like_count") or 0),
                    "retweet_count": int(metrics.get("retweet_count") or 0),
                    "reply_count": int(metrics.get("reply_count") or 0),
                    "view_count": metrics.get("impression_count"),
                    "lang": post.get("lang"),
                    "category": self.config.category,
                },
            )
        except Exception as exc:
            logger.debug("Failed to parse X post: %s", exc)
            return None

    def _is_retweet(self, post: dict) -> bool:
        if not self.config.exclude_retweets:
            return False
        refs = post.get("referenced_tweets") or []
        return any(
            isinstance(ref, dict) and ref.get("type") == "retweeted" for ref in refs
        )

    def _is_excluded_reply(self, post: dict) -> bool:
        return bool(self.config.exclude_replies and post.get("in_reply_to_user_id"))

    @staticmethod
    def _post_text(post: dict) -> str:
        note = post.get("note_tweet")
        note_text = ""
        if isinstance(note, dict):
            note_text = str(note.get("text") or "")
        elif isinstance(note, str):
            note_text = note
        text = note_text.strip() or str(post.get("text") or "").strip()
        return unescape(text).strip()
