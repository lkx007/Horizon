"""X AI-frontier collection stays on the 24-hour window and the official API."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from rich.console import Console

from src.ai.summarizer import DailySummarizer
from src.models import (
    AIConfig,
    ClassificationResult,
    CollectionConfig,
    ContentAnalysis,
    ContentItem,
    HackerNewsConfig,
    ProcessingConfig,
    ProcessingResult,
    ProfileSettingsConfig,
    RSSSourceConfig,
    RedditConfig,
    SourceType,
    SourcesConfig,
    TelegramConfig,
    TwitterConfig,
)
from src.orchestrator import HorizonOrchestrator
from src.processing.profiles import ProfileRegistry
from src.processing.windows import profile_window_hours, restrict_items
from src.scrapers.base import FetchResult
from src.scrapers.x_api import (
    XApiScraper,
    recent_search_queries,
    recent_search_start,
)
from src.storage.manager import StorageManager

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)


def _config(**kwargs) -> TwitterConfig:
    values = dict(enabled=True, mode="x-api", users=["OpenAI"], fetch_limit=10)
    values.update(kwargs)
    return TwitterConfig(**values)


def _post(
    tweet_id: str = "99",
    username: str = "OpenAI",
    name: str = "OpenAI",
    text: str = "We are releasing GPT-6.3 Astra.",
    created_at: str = "2026-12-12T00:30:00.000Z",
    **extra,
) -> dict:
    post = {
        "id": tweet_id,
        "text": text,
        "author_id": f"user-{username}",
        "created_at": created_at,
        "conversation_id": tweet_id,
        "lang": "en",
        "public_metrics": {
            "like_count": 3,
            "retweet_count": 1,
            "reply_count": 0,
            "impression_count": 20,
        },
    }
    post.update(extra)
    return {
        "data": [post],
        "includes": {
            "users": [
                {"id": f"user-{username}", "name": name, "username": username}
            ]
        },
        "meta": {"result_count": 1},
    }


def _run_fetch(config: TwitterConfig, handler, since: datetime):
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    try:
        return asyncio.run(XApiScraper(config, client).fetch(since))
    finally:
        asyncio.run(client.aclose())


def test_missing_bearer_token_is_a_credentials_failure(monkeypatch):
    monkeypatch.delenv("X_BEARER_TOKEN", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"should not call X: {request.url}")

    result = _run_fetch(_config(), handler, NOW - timedelta(hours=24))
    assert result.items == []
    assert result.status == "failure"
    assert "credentials" in result.failures
    assert "X_BEARER_TOKEN" in result.failures["credentials"]


def test_blank_bearer_token_is_a_credentials_failure(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "  ")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    result = _run_fetch(_config(), handler, NOW - timedelta(hours=24))
    assert result.status == "failure"
    assert "credentials" in result.failures


def test_recent_search_reads_post_url_author_and_date(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    since = datetime(2026, 12, 11, 1, 2, 3, tzinfo=timezone.utc)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["params"] = dict(request.url.params)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=_post())

    result = _run_fetch(
        _config(profile="x-frontier", fetch_limit=10),
        handler,
        since,
    )
    assert result.status == "success"
    assert len(result.items) == 1
    item = result.items[0]
    assert str(item.url) == "https://x.com/OpenAI/status/99"
    assert item.author == "OpenAI (@OpenAI)"
    assert item.published_at == datetime(2026, 12, 12, 0, 30, tzinfo=timezone.utc)
    assert item.profile == "x-frontier"
    assert item.source_type == SourceType.TWITTER
    assert item.metadata["screen_name"] == "OpenAI"
    assert item.metadata["lang"] == "en"
    assert seen["params"]["start_time"] == "2026-12-11T01:02:03Z"
    assert seen["params"]["query"] == "from:OpenAI -is:retweet -is:reply"
    assert "test-token" not in seen["url"]
    assert seen["auth"] == "Bearer test-token"
    assert seen["url"].startswith("https://api.x.com/2/tweets/search/recent")


def test_note_tweet_text_and_chinese_post_are_kept(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    body = _post(
        tweet_id="77",
        username="dotey",
        name="宝玉",
        text="short",
        lang="zh",
        note_tweet={"text": "中文长文：实验室推迟了开源权重，并写明了原因。"},
    )

    result = _run_fetch(
        _config(users=["dotey"]),
        lambda request: httpx.Response(200, json=body),
        NOW - timedelta(hours=24),
    )
    assert result.status == "success"
    item = result.items[0]
    assert item.content.startswith("中文长文")
    assert item.author == "宝玉 (@dotey)"
    assert str(item.url) == "https://x.com/dotey/status/77"
    assert item.metadata["lang"] == "zh"


def test_drops_old_posts_reposts_and_replies(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    rows = [
        _post(tweet_id="old", created_at="2026-12-10T00:00:00.000Z")["data"][0],
        _post(tweet_id="rt", referenced_tweets=[{"type": "retweeted", "id": "1"}])["data"][0],
        _post(tweet_id="reply", in_reply_to_user_id="other")["data"][0],
        _post(tweet_id="keep")["data"][0],
    ]
    payload = {
        "data": rows,
        "includes": _post()["includes"],
        "meta": {"result_count": len(rows)},
    }
    result = _run_fetch(
        _config(),
        lambda request: httpx.Response(200, json=payload),
        NOW - timedelta(hours=24),
    )
    assert [item.metadata["tweet_id"] for item in result.items] == ["keep"]


def test_one_account_failure_keeps_the_other_account(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if query.startswith("from:OpenAI"):
            return httpx.Response(401, json={"title": "Unauthorized"})
        return httpx.Response(
            200,
            json=_post(
                tweet_id="55",
                username="deepseek_ai",
                name="DeepSeek",
                text="DeepSeek described the open-weight delay.",
            ),
        )

    result = _run_fetch(
        _config(users=["OpenAI", "deepseek_ai"], profile="x-frontier"),
        handler,
        NOW - timedelta(hours=24),
    )
    assert result.status == "partial_failure"
    assert len(result.items) == 1
    assert str(result.items[0].url) == "https://x.com/deepseek_ai/status/55"
    assert any("401" in message for message in result.failures.values())


def test_http_error_is_not_an_empty_success(monkeypatch):
    monkeypatch.setenv("X_BEARER_TOKEN", "test-token")
    result = _run_fetch(
        _config(),
        lambda request: httpx.Response(
            403, json={"detail": "CreditsDepleted"}
        ),
        NOW - timedelta(hours=24),
    )
    assert result.items == []
    assert result.status == "failure"
    assert "403" in next(iter(result.failures.values()))
    assert "CreditsDepleted" in next(iter(result.failures.values()))


def test_queries_are_per_account_without_an_engagement_filter():
    queries = recent_search_queries(
        ["@OpenAI", "OpenAI", " deepseek_ai ", ""],
        ["Spring AI"],
    )
    assert queries == [
        "from:OpenAI -is:retweet -is:reply",
        "from:deepseek_ai -is:retweet -is:reply",
        "Spring AI -is:retweet -is:reply",
    ]
    assert all(" OR " not in query for query in queries)
    assert all("min_faves" not in query and "filter:likes" not in query for query in queries)


def test_start_time_stays_inside_the_requested_day():
    since = datetime(2026, 12, 11, 1, 2, 3, 400000, tzinfo=timezone.utc)
    now = datetime(2026, 12, 12, 1, 2, 3, tzinfo=timezone.utc)
    assert recent_search_start(since, now) == datetime(
        2026, 12, 11, 1, 2, 3, tzinfo=timezone.utc
    )
    older = recent_search_start(now - timedelta(days=10), now)
    assert older > now - timedelta(days=7)
    assert older < now - timedelta(days=6)


def test_rejects_unknown_twitter_mode():
    with pytest.raises(ValidationError, match="twitter.mode"):
        TwitterConfig(mode="guest")


def test_github_runtime_routes_x_posts_without_widening_other_windows(monkeypatch):
    monkeypatch.setenv("LWN_KEY", "test")
    config = StorageManager(
        str(ROOT / "data"), str(ROOT / "data" / "config.github.json")
    ).load_config()
    registry = ProfileRegistry.load(ROOT / "profiles", config.processing.default_profile)
    registry.validate_source_references(config.sources.model_dump(mode="json"))

    assert config.ai.provider.value == "ali"
    assert config.ai.model == "qwen-plus"
    assert config.collection.time_window_hours == 24
    assert config.processing.profile_settings["ai-native"].time_window_hours == 168
    assert config.processing.profile_settings["x-frontier"].time_window_hours is None
    assert config.processing.profile_settings["x-frontier"].threshold == 7.0
    for profile_id in ("tech-news", "tech-blog", "finance-news"):
        assert config.processing.profile_settings[profile_id].time_window_hours is None
    assert config.digest.profile_order[-1] == "x-frontier"
    assert [section.id for section in config.digest.topic_sections["x-frontier"]] == [
        "x-frontier-launch",
        "x-frontier-practice",
        "x-frontier-industry",
    ]
    twitter = config.sources.twitter
    assert twitter is not None
    assert twitter.enabled is True
    assert twitter.mode == "x-api"
    assert twitter.profile == "x-frontier"
    assert twitter.keywords == []
    assert twitter.exclude_replies is True
    assert twitter.exclude_retweets is True
    assert twitter.bearer_token_env == "X_BEARER_TOKEN"
    assert "deepseek_ai" in twitter.users
    assert "Alibaba_Qwen" in twitter.users
    assert "dotey" in twitter.users
    assert config.sources.rss[0].profile == "tech-news"

    settings = config.processing.profile_settings
    default = config.collection.time_window_hours

    def hours(profile_id: str) -> int:
        return profile_window_hours(profile_id, settings, default)

    assert hours("x-frontier") == 24
    assert hours("ai-native") == 168
    now = datetime(2026, 12, 12, 8, tzinfo=timezone.utc)
    old_tweet = _item("old-tweet", now - timedelta(hours=48), "x-frontier")
    native = _item("native", now - timedelta(hours=48), "ai-native")
    fresh = _item("fresh", now - timedelta(hours=2), "tech-news")
    kept = restrict_items(
        [old_tweet, native, fresh],
        now=now,
        known_ids=sorted(registry.ids),
        window_for=hours,
    )
    assert [item.id for item in kept] == ["native", "fresh"]

    queries = recent_search_queries(
        twitter.users,
        twitter.keywords,
        exclude_replies=twitter.exclude_replies,
        exclude_retweets=twitter.exclude_retweets,
    )
    assert len(queries) == len(twitter.users)
    assert "from:deepseek_ai -is:retweet -is:reply" in queries
    assert all(" OR " not in query for query in queries)

    workflow = (ROOT / ".github" / "workflows" / "daily-summary.yml").read_text(
        encoding="utf-8"
    )
    assert "X_BEARER_TOKEN" in workflow
    assert "uv run horizon --hours 24" in workflow
    assert "--hours 168" not in workflow
    assert "DASHSCOPE_API_KEY" in workflow

    profile = registry.get("x-frontier")
    assert profile.definition.display_names["zh"] == "X 上的 AI 前沿"
    combined = "\n".join(
        [profile.match_prompt, profile.analysis_prompt, profile.enrichment_prompt]
    )
    assert "source type `twitter`" in profile.match_prompt
    assert "tech-news" in profile.match_prompt
    for section_id in (
        "x-frontier-launch",
        "x-frontier-practice",
        "x-frontier-industry",
    ):
        assert section_id in combined
    assert "like" in profile.analysis_prompt.lower()


def test_digest_places_x_posts_after_existing_sections():
    registry = ProfileRegistry.load(ROOT / "profiles", "tech-news")
    config = StorageManager(
        str(ROOT / "data"), str(ROOT / "data" / "config.github.json")
    ).load_config()
    published = datetime(2026, 12, 12, 1, 30, tzinfo=timezone.utc)
    news = _item(
        "news",
        published,
        "tech-news",
        title="A kernel patch",
        url="https://example.com/kernel",
        author="LWN",
        summary="The kernel changed.",
        tags=["linux"],
    )
    practice = _item(
        "practice",
        published,
        "ai-native",
        title="A harness note",
        url="https://example.com/harness",
        author="Anthropic",
        summary="The team changed its review loop.",
        tags=["ai-native-workflow"],
    )
    post = _item(
        "post",
        published,
        "x-frontier",
        title="@OpenAI: GPT-6.3 Astra",
        url="https://x.com/OpenAI/status/99",
        author="OpenAI (@OpenAI)",
        summary="OpenAI announced GPT-6.3 Astra.",
        tags=["x-frontier-launch"],
    )
    summarizer = DailySummarizer(
        profile_names=registry.names,
        profile_order=config.digest.profile_order,
        topic_sections=config.digest.topic_sections,
    )

    chinese = asyncio.run(
        summarizer.generate_summary(
            [post, practice, news], "2026-12-12", 40, language="zh"
        )
    )
    assert chinese.index("## 科技新闻") < chinese.index("## AI Native 实践")
    assert chinese.index("## AI Native 实践") < chinese.index("## X 上的 AI 前沿")
    assert "https://x.com/OpenAI/status/99" in chinese
    assert r"OpenAI \(@OpenAI\)" in chinese
    assert "12月12日 01:30" in chinese
    assert "https://example.com/kernel" in chinese
    assert chinese.index("https://example.com/kernel") < chinese.index(
        "https://x.com/OpenAI/status/99"
    )
    assert "### 模型与产品发布" in chinese
    assert "### Agent 与 AI Native 工程" not in chinese.split("## X 上的 AI 前沿", 1)[1]

    english = asyncio.run(
        summarizer.generate_summary([post, news], "2026-12-12", 40, language="en")
    )
    assert english.index("## Technology News") < english.index("## X AI frontier")
    assert "https://x.com/OpenAI/status/99" in english
    assert r"OpenAI \(@OpenAI\)" in english
    assert "Dec 12, 01:30" in english
    assert "### Model and product launches" in english


def test_fetch_uses_24h_for_x_and_7d_for_ai_native(monkeypatch):
    recorded: list[tuple] = []

    class RecordingX:
        def __init__(self, config, client):
            self.config = config

        async def fetch(self, since):
            recorded.append(("x", since, self.config.mode, self.config.profile))
            return FetchResult()

    class RecordingRSS:
        def __init__(self, sources, client, extractors=None):
            self.sources = sources

        async def fetch(self, since):
            recorded.append(("rss", since, tuple(source.profile for source in self.sources)))
            return FetchResult()

    def reject_apify(*args, **kwargs):
        raise AssertionError("Apify scraper should not run for x-api mode")

    monkeypatch.setattr("src.orchestrator.XApiScraper", RecordingX)
    monkeypatch.setattr("src.orchestrator.RSSScraper", RecordingRSS)
    monkeypatch.setattr("src.orchestrator.TwitterScraper", reject_apify)
    registry = ProfileRegistry.load(ROOT / "profiles", "tech-news")
    orchestrator = HorizonOrchestrator(
        _runtime_config(),
        StorageManager(str(ROOT / "data"), str(ROOT / "data" / "config.github.json")),
        profiles=registry,
    )
    since = NOW - timedelta(hours=24)
    asyncio.run(
        orchestrator.fetch_all_sources(since, default_window_hours=24, now=NOW)
    )
    assert ("x", since, "x-api", "x-frontier") in recorded
    assert ("rss", NOW - timedelta(hours=168), ("ai-native",)) in recorded


def test_x_api_reply_expansion_does_not_call_apify(monkeypatch):
    constructed: list[object] = []

    class Boom:
        def __init__(self, *args, **kwargs):
            constructed.append(args)

    monkeypatch.setattr("src.orchestrator.TwitterScraper", Boom)
    orchestrator = object.__new__(HorizonOrchestrator)
    orchestrator.console = Console(file=StringIO())
    orchestrator.config = SimpleNamespace(
        sources=SimpleNamespace(
            twitter=TwitterConfig(
                enabled=True,
                mode="x-api",
                fetch_reply_text=True,
                users=["OpenAI"],
            )
        )
    )
    asyncio.run(
        orchestrator._expand_twitter_discussion(
            [_item("post", NOW, "x-frontier", url="https://x.com/OpenAI/status/99")]
        )
    )
    assert constructed == []


def _runtime_config():
    from src.models import Config

    return Config(
        ai=AIConfig(provider="openai", model="test", api_key_env="TEST_API_KEY"),
        processing=ProcessingConfig(
            profiles_dir=str(ROOT / "profiles"),
            profile_settings={
                "ai-native": ProfileSettingsConfig(
                    threshold=7.0, time_window_hours=168
                ),
                "x-frontier": ProfileSettingsConfig(threshold=7.0, topic_dedup=True),
            },
        ),
        collection=CollectionConfig(time_window_hours=24),
        sources=SourcesConfig(
            hackernews=HackerNewsConfig(enabled=False),
            reddit=RedditConfig(enabled=False),
            telegram=TelegramConfig(enabled=False),
            twitter=TwitterConfig(
                enabled=True,
                mode="x-api",
                users=["OpenAI"],
                profile="x-frontier",
            ),
            rss=[
                RSSSourceConfig(
                    name="Native",
                    url="https://example.com/native.xml",
                    profile="ai-native",
                )
            ],
        ),
    )


def _item(
    item_id: str,
    published_at: datetime,
    profile: str,
    *,
    title: str = "Item",
    url: str = "https://example.com/item",
    author: str = "Author",
    summary: str = "Summary.",
    tags: list[str] | None = None,
) -> ContentItem:
    return ContentItem(
        id=item_id,
        source_type=SourceType.TWITTER if profile == "x-frontier" else SourceType.RSS,
        title=title,
        url=url,
        content="Body",
        author=author,
        published_at=published_at,
        profile=profile,
        processing=ProcessingResult(
            classification=ClassificationResult(
                profile=profile, method="source_override"
            ),
            analysis=ContentAnalysis(
                score=8,
                reason="substantive",
                summary=summary,
                tags=tags or [],
            ),
        ),
    )
