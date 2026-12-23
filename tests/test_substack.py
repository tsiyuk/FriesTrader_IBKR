"""Unit tests for stdlib-only Substack RSS/Atom ingestion, CLI, and read-only MCP tool."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

from friestrader.brokers.mock import MockBroker
from friestrader.config import Settings
from friestrader.data.substack import (
    SubstackFeedProvider,
    discover_rss_url_from_html,
    html_to_text,
    main as substack_main,
    match_categories_in_text,
    match_symbols_in_text,
    normalize_substack_feed_url,
    parse_rss_xml,
    soft_match_symbols_in_text,
)
from friestrader.mcp_server import build_mcp_server
from friestrader.service import TradingService


def _rss_sample(recent_dt: datetime, old_dt: datetime) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Semi Research Notes</title>
    <link>https://semiresearch.substack.com</link>
    <item>
      <title>Deep Dive on $AVGO AI Networking</title>
      <link>https://semiresearch.substack.com/p/avgo-ai-networking</link>
      <dc:creator>Alice Analyst</dc:creator>
      <pubDate>{format_datetime(recent_dt)}</pubDate>
      <description><![CDATA[<p>Quick summary on AVGO and (META) capex.</p>]]></description>
      <content:encoded><![CDATA[
        <style>.hidden {{ display: none; }}</style>
        <script>alert('ignore me')</script>
        <p>Broadcom ($AVGO) posted huge AI demand while (META) kept capex elevated.</p>
        <p>Notice the word ant or important should not match, nor metadata match the other ticker.</p>
      ]]></content:encoded>
    </item>
    <item>
      <title>Paid Preview Only</title>
      <link>https://semiresearch.substack.com/p/paid-preview</link>
      <pubDate>{format_datetime(recent_dt - timedelta(days=1))}</pubDate>
      <description><![CDATA[<p>Short preview. This post is for paid subscribers only.</p>]]></description>
    </item>
    <item>
      <title>Old AVGO Post</title>
      <link>https://semiresearch.substack.com/p/old-avgo</link>
      <pubDate>{format_datetime(old_dt)}</pubDate>
      <description><![CDATA[<p>Old AVGO note outside lookback window.</p>]]></description>
    </item>
  </channel>
</rss>
"""


def _atom_sample(recent_dt: datetime) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Macro Desk</title>
  <entry>
    <title>Why ANT and NVDA Matter</title>
    <link rel="alternate" href="https://macrodesk.example.com/p/ant-nvda" />
    <author><name>Bob Macro</name></author>
    <published>{recent_dt.isoformat().replace("+00:00", "Z")}</published>
    <summary>Thoughts on ANT governance and NVDA margins.</summary>
  </entry>
</feed>
"""


def test_normalize_substack_feed_url() -> None:
    assert normalize_substack_feed_url("https://example.substack.com") == "https://example.substack.com/feed"
    assert normalize_substack_feed_url("https://example.substack.com/") == "https://example.substack.com/feed"
    assert normalize_substack_feed_url("https://example.substack.com/p/my-article?utm=1") == "https://example.substack.com/feed"
    assert normalize_substack_feed_url("https://example.substack.com/feed") == "https://example.substack.com/feed"
    assert normalize_substack_feed_url("https://blog.example.com/rss.xml") == "https://blog.example.com/rss.xml"
    assert normalize_substack_feed_url("@semianalysis") == "https://semianalysis.substack.com/feed"
    assert normalize_substack_feed_url("semianalysis") == "https://semianalysis.substack.com/feed"
    assert normalize_substack_feed_url("custom.domain.com/p/foo") == "https://custom.domain.com/feed"

    with pytest.raises(ValueError):
        normalize_substack_feed_url("file:///etc/passwd")
    with pytest.raises(ValueError):
        normalize_substack_feed_url("   ")


def test_discover_rss_url_from_html() -> None:
    html = """
    <html><head>
      <link rel="stylesheet" href="/app.css" />
      <link rel="alternate" type="application/rss+xml" title="RSS" href="/custom/rss.xml" />
    </head></html>
    """
    assert discover_rss_url_from_html(html, "https://writer.example.com/p/post") == "https://writer.example.com/custom/rss.xml"
    assert discover_rss_url_from_html("<html></html>", "https://writer.example.com/") is None


def test_parse_rss_and_atom_and_html_stripping() -> None:
    now = datetime.now(timezone.utc)
    rss_xml = _rss_sample(now - timedelta(days=2), now - timedelta(days=40))
    ch_title, posts = parse_rss_xml(rss_xml, feed_name="", feed_url="https://semiresearch.substack.com/feed", tags=["semis"])
    assert ch_title == "Semi Research Notes"
    assert len(posts) == 3
    assert posts[0].author == "Alice Analyst"
    assert "alert(" not in posts[0].excerpt
    assert "display: none" not in posts[0].excerpt
    assert "Broadcom ($AVGO)" in posts[0].excerpt
    assert posts[0].is_likely_paywalled_preview is False
    assert posts[1].is_likely_paywalled_preview is True
    assert html_to_text("<p>Hello&nbsp;<b>World</b></p><script>bad()</script>") == "Hello World"

    atom_xml = _atom_sample(now - timedelta(days=1))
    atom_title, atom_posts = parse_rss_xml(atom_xml, feed_name="", feed_url="https://macrodesk.example.com/feed")
    assert atom_title == "Macro Desk"
    assert len(atom_posts) == 1
    assert atom_posts[0].url == "https://macrodesk.example.com/p/ant-nvda"
    assert atom_posts[0].author == "Bob Macro"


def test_match_symbols_case_sensitive() -> None:
    text = "The ant climbed an important tree, and metadata had no news on $AVGO or (META), wait ANT!"
    assert match_symbols_in_text(text, ["ANT", "META", "AVGO", "NVDA"]) == ["ANT", "META", "AVGO"]
    assert match_symbols_in_text("ant important metadata", ["ANT", "META"]) == []


def test_provider_filtering_error_isolation_and_empty_config(tmp_path: Path) -> None:
    cfg = tmp_path / "substack_feeds.json"
    empty_provider = SubstackFeedProvider(cfg)
    empty_res = empty_provider.get_posts()
    assert empty_res["feeds_configured"] == 0
    assert empty_res["posts"] == []
    assert "friestrader-substack --add" in empty_res["note"]

    now = datetime.now(timezone.utc)
    rss_xml = _rss_sample(now - timedelta(days=2), now - timedelta(days=40))
    atom_xml = _atom_sample(now - timedelta(days=1))

    def _fake_fetch(url: str, timeout: float) -> str:
        if "semiresearch.substack.com" in url:
            return rss_xml
        if "macrodesk.example.com" in url:
            return atom_xml
        if "broken.substack.com" in url:
            raise RuntimeError("HTTP 503")
        raise AssertionError(f"Unexpected URL: {url}")

    cfg.write_text(
        json.dumps(
            {
                "feeds": [
                    {"name": "Semi Notes", "url": "https://semiresearch.substack.com", "feed_url": "https://semiresearch.substack.com/feed", "tags": ["ai"]},
                    {"name": "Macro Desk", "url": "https://macrodesk.example.com", "feed_url": "https://macrodesk.example.com/feed", "tags": ["macro"]},
                    {"name": "Broken Feed", "url": "https://broken.substack.com", "feed_url": "https://broken.substack.com/feed", "enabled": True},
                    {"name": "Disabled Feed", "url": "https://disabled.substack.com", "feed_url": "https://disabled.substack.com/feed", "enabled": False},
                ]
            }
        ),
        encoding="utf-8",
    )

    provider = SubstackFeedProvider(cfg, fetcher=_fake_fetch)
    res = provider.get_posts(symbols=["AVGO", "ANT"], lookback_days=14, max_posts=10)
    assert res["feeds_configured"] == 3
    assert res["feeds_fetched"] == 2
    assert len(res["errors"]) == 1
    assert res["errors"][0]["feed_name"] == "Broken Feed"
    assert [p["title"] for p in res["posts"]] == [
        "Why ANT and NVDA Matter",
        "Deep Dive on $AVGO AI Networking",
    ]
    assert res["posts"][0]["matched_symbols"] == ["ANT"]
    assert res["posts"][1]["matched_symbols"] == ["AVGO"]

    q_res = provider.get_posts(query="capex", lookback_days=14)
    assert len(q_res["posts"]) == 1
    assert q_res["posts"][0]["feed_name"] == "Semi Notes"


def test_cli_add_list_and_mcp_phase_a_integration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "substack_feeds.json"
    rc_add = substack_main(
        [
            "--config",
            str(cfg_path),
            "--add",
            "@semianalysis",
            "--name",
            "SemiAnalysis",
            "--tags",
            "ai,semis",
            "--no-verify",
        ]
    )
    assert rc_add == 0
    assert "SemiAnalysis" in capsys.readouterr().out

    rc_list = substack_main(["--config", str(cfg_path), "--list", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["feeds"]) == 1
    assert listed["feeds"][0]["feed_url"] == "https://semianalysis.substack.com/feed"

    # Wire fake provider into Phase A read-only MCPServer
    now = datetime.now(timezone.utc)
    sample_xml = _rss_sample(now - timedelta(days=1), now - timedelta(days=60))
    provider = SubstackFeedProvider(cfg_path, fetcher=lambda url, timeout: sample_xml)

    (tmp_path / "risk_rules.json").write_text(
        json.dumps({"account_number": "AUTO", "broker": {"provider": "mock", "environment": "paper"}}),
        encoding="utf-8",
    )
    settings = Settings.load(repo_root=tmp_path, read_only_override=True)
    service = TradingService(settings=settings, broker=MockBroker(settings), substack_provider=provider)
    mcp = build_mcp_server(service=service, read_only=True)

    async def _call() -> dict:
        tools = {t.name for t in await mcp.list_tools()}
        assert "get_substack_posts" in tools
        assert "place_equity_order" not in tools
        res = await mcp.call_tool("get_substack_posts", {"symbols": "AVGO", "lookback_days": 14})
        return json.loads(res.content[0].text)

    data = asyncio.run(_call())
    assert data["count"] == 1
    assert data["posts"][0]["matched_symbols"] == ["AVGO"]


def test_substack_read_more_paywall_and_subtitle_fallback() -> None:
    now = datetime.now(timezone.utc)
    rich_text = " ".join(["Macro liquidity thesis remains constructive across rates."] * 14)
    assert len(rich_text) >= 600
    truncated_snippet = ("S" * 340) + "…"
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Substack</title>
    <item>
      <title>Read-More Only Stub</title>
      <link>https://example.substack.com/p/stub</link>
      <pubDate>{format_datetime(now)}</pubDate>
      <description><![CDATA[<p>Helpful subtitle preview for paid post.</p>]]></description>
      <content:encoded><![CDATA[<p><a href="https://example.substack.com/p/stub">Read more</a></p>]]></content:encoded>
    </item>
    <item>
      <title>Short Teaser</title>
      <link>https://example.substack.com/p/teaser</link>
      <pubDate>{format_datetime(now - timedelta(hours=1))}</pubDate>
      <description><![CDATA[<p>Short teaser subtitle.</p>]]></description>
      <content:encoded><![CDATA[<p>Key level reached on QQQ, full breakdown below.</p><p><a href="https://example.substack.com/p/teaser">Read more</a></p>]]></content:encoded>
    </item>
    <item>
      <title>Ellipsis Truncated</title>
      <link>https://example.substack.com/p/ellipsis</link>
      <pubDate>{format_datetime(now - timedelta(hours=2))}</pubDate>
      <description><![CDATA[<p>Recap subtitle.</p>]]></description>
      <content:encoded><![CDATA[<p>{truncated_snippet}</p><p><a href="https://example.substack.com/p/ellipsis">Read more</a></p>]]></content:encoded>
    </item>
    <item>
      <title>Rich Free Section</title>
      <link>https://example.substack.com/p/rich</link>
      <pubDate>{format_datetime(now - timedelta(hours=3))}</pubDate>
      <description><![CDATA[<p>Long free analysis.</p>]]></description>
      <content:encoded><![CDATA[<p>{rich_text}</p><p><a href="https://example.substack.com/p/rich">Read more</a></p>]]></content:encoded>
    </item>
  </channel>
</rss>
"""
    _name, posts = parse_rss_xml(rss_xml, feed_name="", feed_url="https://example.substack.com/feed")
    assert len(posts) == 4

    # 1. Read-more-only content falls back to description subtitle and flags paywall preview
    assert posts[0].excerpt == "Helpful subtitle preview for paid post."
    assert posts[0].is_likely_paywalled_preview is True

    # 2. Short teaser (<260 chars) strips trailing Read more and flags paywall preview
    assert posts[1].excerpt == "Key level reached on QQQ, full breakdown below."
    assert "Read more" not in posts[1].excerpt
    assert posts[1].is_likely_paywalled_preview is True

    # 3. Ellipsis-truncated snippet (<600 chars) strips Read more and flags paywall preview
    assert posts[2].excerpt.endswith("…")
    assert "Read more" not in posts[2].excerpt
    assert posts[2].is_likely_paywalled_preview is True

    # 4. Rich free section (>=600 chars) strips Read more and stays non-paywalled
    assert "Read more" not in posts[3].excerpt
    assert posts[3].excerpt.startswith("Macro liquidity thesis")
    assert posts[3].is_likely_paywalled_preview is False


def test_multilingual_soft_and_broad_symbol_matching() -> None:
    zh_text = "苹果走弱，纳指和QQQM承压，费半半导体反弹，金银也有资金避险。"
    syms, extra_cats, reasons = soft_match_symbols_in_text(
        zh_text, ["AAPL", "QQQ", "SOXX", "GLDM", "SLV", "AVGO"]
    )
    assert syms == ["AAPL", "QQQ", "SOXX", "GLDM", "SLV"]
    assert extra_cats == []
    assert "AAPL:alias(苹果)" in reasons
    assert any(r.startswith("QQQ:alias(") for r in reasons)
    assert "SOXX:alias(费半)" in reasons
    assert "GLDM:alias(金银)" in reasons
    assert "SLV:alias(金银)" in reasons
    assert "AVGO" not in syms

    # Lowercase English words must not trigger short uppercase tickers or AI acronyms
    noise = "the ant climbed metadata and said nothing important"
    noisy_syms, _cats, _reasons = soft_match_symbols_in_text(noise, ["ANT", "META", "AAPL"])
    assert noisy_syms == []
    assert match_categories_in_text(noise, ["ai_infra"], {"ai_infra": ["AI", "AI capex"]}) == {}

    # Broad mode expands AVGO via semiconductors category keywords without naming Broadcom
    broad_syms, broad_cats, broad_reasons = soft_match_symbols_in_text(
        "今天费半和芯片板块反弹明显", ["AVGO", "ANT"], include_categories=True
    )
    assert broad_syms == ["AVGO"]
    assert broad_cats == ["semiconductors"]
    assert any(r.startswith("AVGO:category(semiconductors:") for r in broad_reasons)


def test_category_filtering_custom_overrides_cli_and_mcp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(timezone.utc)
    xml_feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Macro &amp; Chips</title>
    <item>
      <title>费半反弹与苹果走势</title>
      <link>https://macrochips.substack.com/p/chips-apple</link>
      <pubDate>{format_datetime(now - timedelta(hours=2))}</pubDate>
      <description><![CDATA[<p>芯片板块出现资金回流，苹果仍压制纳指。</p>]]></description>
    </item>
    <item>
      <title>美元流动性日历</title>
      <link>https://macrochips.substack.com/p/liquidity</link>
      <pubDate>{format_datetime(now - timedelta(hours=4))}</pubDate>
      <description><![CDATA[<p>美联储开启短债购买，信用利差收窄，关注SOFR与自定义词量子计算。</p>]]></description>
    </item>
  </channel>
</rss>
"""
    cfg_path = tmp_path / "substack_feeds.json"
    cfg_path.write_text(
        json.dumps(
            {
                "feeds": [
                    {
                        "name": "Macro & Chips",
                        "url": "https://macrochips.substack.com/",
                        "feed_url": "https://macrochips.substack.com/feed",
                        "tags": ["macro"],
                        "enabled": True,
                    }
                ],
                "symbol_profiles": {
                    "CUSTOM": {"aliases": ["量子计算"], "categories": ["quantum"]},
                },
                "category_keywords": {
                    "quantum": ["量子计算"],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    provider = SubstackFeedProvider(cfg_path, fetcher=lambda url, timeout: xml_feed)

    # Unfiltered pull still auto-tags matched_categories
    unfiltered = provider.get_posts(lookback_days=7)
    assert unfiltered["count"] == 2
    assert "semiconductors" in unfiltered["posts"][0]["matched_categories"]
    assert "us_indices" in unfiltered["posts"][0]["matched_categories"]
    assert "macro" in unfiltered["posts"][1]["matched_categories"]
    assert "quantum" in unfiltered["posts"][1]["matched_categories"]

    # Soft vs strict vs broad matching
    soft_aapl = provider.get_posts(symbols=["AAPL"], match_mode="soft", lookback_days=7)
    assert [p["title"] for p in soft_aapl["posts"]] == ["费半反弹与苹果走势"]
    strict_aapl = provider.get_posts(symbols=["AAPL"], match_mode="strict", lookback_days=7)
    assert strict_aapl["count"] == 0
    broad_avgo = provider.get_posts(symbols=["AVGO"], match_mode="broad", lookback_days=7)
    assert [p["title"] for p in broad_avgo["posts"]] == ["费半反弹与苹果走势"]
    assert any(r.startswith("AVGO:category(semiconductors:") for r in broad_avgo["posts"][0]["match_reasons"])

    # Custom alias & category override
    custom_sym = provider.get_posts(symbols=["CUSTOM"], match_mode="soft", lookback_days=7)
    assert [p["title"] for p in custom_sym["posts"]] == ["美元流动性日历"]
    cat_macro = provider.get_posts(categories=["macro"], lookback_days=7)
    assert cat_macro["count"] == 2  # post 1 via feed tag 'macro', post 2 via liquidity keywords
    cat_semi = provider.get_posts(categories=["semiconductors"], lookback_days=7)
    assert [p["title"] for p in cat_semi["posts"]] == ["费半反弹与苹果走势"]

    # CLI --list-categories
    rc = substack_main(["--config", str(cfg_path), "--list-categories", "--json"])
    assert rc == 0
    cat_payload = json.loads(capsys.readouterr().out)
    assert "semiconductors" in cat_payload["categories"]
    assert "quantum" in cat_payload["categories"]

    # Invalid match_mode raises ValueError
    with pytest.raises(ValueError):
        provider.get_posts(match_mode="fuzzy")

    # MCP tool accepts categories (comma-separated string and list) and match_mode
    (tmp_path / "risk_rules.json").write_text(
        json.dumps({"account_number": "AUTO", "broker": {"provider": "mock", "environment": "paper"}}),
        encoding="utf-8",
    )
    settings = Settings.load(repo_root=tmp_path, read_only_override=True)
    service = TradingService(settings=settings, broker=MockBroker(settings), substack_provider=provider)
    mcp = build_mcp_server(service=service, read_only=True)

    async def _call() -> tuple[dict, dict, dict]:
        r1 = await mcp.call_tool("get_substack_posts", {"symbols": "AAPL", "match_mode": "soft", "lookback_days": 7})
        r2 = await mcp.call_tool("get_substack_posts", {"categories": "semiconductors,quantum", "lookback_days": 7})
        r3 = await mcp.call_tool("get_substack_posts", {"categories": ["quantum"], "lookback_days": 7})
        return (
            json.loads(r1.content[0].text),
            json.loads(r2.content[0].text),
            json.loads(r3.content[0].text),
        )

    res_soft, res_cats_str, res_cats_list = asyncio.run(_call())
    assert [p["title"] for p in res_soft["posts"]] == ["费半反弹与苹果走势"]
    assert res_cats_str["count"] == 2
    assert [p["title"] for p in res_cats_list["posts"]] == ["美元流动性日历"]

