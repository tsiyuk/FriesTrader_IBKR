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
    match_symbols_in_text,
    normalize_substack_feed_url,
    parse_rss_xml,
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

