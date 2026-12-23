"""Stdlib-only free/public Substack RSS & Atom feed ingestion provider and CLI."""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

_USER_AGENT = "FriesTrader-SubstackRSS/1.0 (+https://github.com/tsiyuk/FriesTrader_IBKR)"
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_BLOCK_TAGS = frozenset({"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr"})
_PAYWALL_PHRASES = (
    "this post is for paid subscribers",
    "paid subscribers only",
    "subscribe to continue reading",
    "become a paid subscriber",
    "unlock this post",
)

DEFAULT_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "semiconductors": (
        "半导体",
        "费半",
        "费城半导体",
        "芯片",
        "存储板块",
        "存储",
        "晶圆",
        "光刻",
        "SOXX",
        "SMH",
        "SOX",
        "semiconductor",
        "semiconductors",
        "chipmaker",
        "chipmakers",
        "chips",
        "foundry",
        "HBM",
    ),
    "ai_infra": (
        "算力",
        "数据中心",
        "大模型",
        "人工智能",
        "AI基础设施",
        "AI资本开支",
        "GPU",
        "data center",
        "datacenter",
        "AI capex",
        "hyperscaler",
        "hyperscalers",
        "AI networking",
        "cloud compute",
        "LLM",
    ),
    "us_indices": (
        "美股大盘",
        "大盘",
        "标普",
        "标普500",
        "纳指",
        "纳指100",
        "纳斯达克",
        "道指",
        "罗素",
        "SPX",
        "SPY",
        "QQQ",
        "QQQM",
        "NDX",
        "IWM",
        "DIA",
        "Nasdaq-100",
        "Nasdaq 100",
        "S&P 500",
        "S&P500",
        "Dow Jones",
    ),
    "macro": (
        "美联储",
        "联储",
        "美元流动性",
        "流动性",
        "实际收益率",
        "信用利差",
        "美债",
        "短债",
        "国债",
        "加息",
        "降息",
        "衰退",
        "通胀",
        "非农",
        "Fed",
        "FOMC",
        "SOFR",
        "PMI",
        "PCE",
        "CPI",
        "NFP",
        "Treasury",
        "real yield",
        "credit spread",
        "liquidity",
        "recession",
        "rate cut",
        "rate hike",
        "RMP",
    ),
    "precious_metals": (
        "黄金",
        "白银",
        "金银",
        "贵金属",
        "金价",
        "银价",
        "GLD",
        "GLDM",
        "SLV",
        "XAU",
        "XAG",
        "gold",
        "silver",
        "precious metals",
        "bullion",
    ),
    "power_utilities": (
        "核电",
        "小堆",
        "电力",
        "电网",
        "公用事业",
        "核能",
        "XLU",
        "SMR",
        "nuclear",
        "utilities",
        "power grid",
        "electricity",
    ),
    "options_flows": (
        "期权",
        "期权墙",
        "期权定价",
        "隐含波动率",
        "波动率",
        "gamma",
        "delta",
        "VIX",
        "0DTE",
        "expected move",
        "implied volatility",
        "options wall",
    ),
    "crypto": (
        "比特币",
        "以太坊",
        "加密货币",
        "币圈",
        "BTC",
        "ETH",
        "IBIT",
        "Bitcoin",
        "Ethereum",
        "crypto",
    ),
}

DEFAULT_SYMBOL_PROFILES: dict[str, dict[str, tuple[str, ...]]] = {
    "AAPL": {"aliases": ("Apple", "苹果"), "categories": ("us_indices",)},
    "MSFT": {"aliases": ("Microsoft", "微软", "Azure"), "categories": ("ai_infra",)},
    "NVDA": {"aliases": ("Nvidia", "英伟达"), "categories": ("semiconductors", "ai_infra")},
    "AVGO": {"aliases": ("Broadcom", "博通"), "categories": ("semiconductors", "ai_infra")},
    "AMD": {"aliases": ("Advanced Micro Devices", "超威", "超微半导体"), "categories": ("semiconductors", "ai_infra")},
    "AMZN": {"aliases": ("Amazon", "亚马逊", "AWS"), "categories": ("ai_infra",)},
    "GOOG": {"aliases": ("GOOGL", "Alphabet", "Google", "谷歌"), "categories": ("ai_infra",)},
    "GOOGL": {"aliases": ("GOOG", "Alphabet", "Google", "谷歌"), "categories": ("ai_infra",)},
    "META": {"aliases": ("Meta Platforms", "脸书", "扎克伯格"), "categories": ("ai_infra",)},
    "CRWV": {"aliases": ("CoreWeave",), "categories": ("ai_infra",)},
    "ANT": {"aliases": ("Anthropic", "Claude"), "categories": ("ai_infra",)},
    "OKLO": {"aliases": ("Oklo", "小堆"), "categories": ("power_utilities", "ai_infra")},
    "VST": {"aliases": ("Vistra",), "categories": ("power_utilities", "ai_infra")},
    "XLU": {"aliases": ("公用事业", "Utilities", "电力板块"), "categories": ("power_utilities",)},
    "QQQ": {
        "aliases": ("QQQM", "NDX", "Nasdaq-100", "Nasdaq 100", "纳指", "纳指100", "纳斯达克", "纳斯达克100"),
        "categories": ("us_indices", "macro", "options_flows"),
    },
    "QQQM": {
        "aliases": ("QQQ", "NDX", "Nasdaq-100", "Nasdaq 100", "纳指", "纳指100", "纳斯达克", "纳斯达克100"),
        "categories": ("us_indices", "macro", "options_flows"),
    },
    "SPY": {
        "aliases": ("SPX", "VOO", "S&P 500", "S&P500", "标普", "标普500", "大盘"),
        "categories": ("us_indices", "macro", "options_flows"),
    },
    "SOXX": {
        "aliases": ("SMH", "SOX", "费半", "费城半导体", "半导体板块", "半导体", "芯片"),
        "categories": ("semiconductors", "ai_infra"),
    },
    "GLDM": {"aliases": ("GLD", "黄金", "金银", "金价", "gold"), "categories": ("precious_metals", "macro")},
    "SLV": {"aliases": ("白银", "金银", "银价", "silver"), "categories": ("precious_metals", "macro")},
    "TSLA": {"aliases": ("Tesla", "特斯拉"), "categories": ("us_indices",)},
    "MU": {"aliases": ("Micron", "美光"), "categories": ("semiconductors", "ai_infra")},
    "TSM": {"aliases": ("TSMC", "台积电"), "categories": ("semiconductors", "ai_infra")},
    "IBIT": {"aliases": ("BTC", "Bitcoin", "比特币"), "categories": ("crypto",)},
}

_VALID_MATCH_MODES = ("soft", "broad", "strict")


@dataclass(slots=True)
class SubstackFeedConfig:
    name: str
    url: str
    feed_url: str
    tags: list[str] = field(default_factory=list)
    enabled: bool = True
    notes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "url": self.url,
            "feed_url": self.feed_url,
            "tags": list(self.tags),
            "enabled": self.enabled,
        }
        if self.notes:
            data["notes"] = self.notes
        return data


@dataclass(slots=True)
class SubstackPost:
    feed_name: str
    feed_url: str
    title: str
    url: str
    author: str | None
    published_at: str | None
    published_date: str | None
    summary: str
    excerpt: str
    tags: list[str]
    matched_symbols: list[str]
    is_likely_paywalled_preview: bool
    matched_categories: list[str] = field(default_factory=list)
    match_reasons: list[str] = field(default_factory=list)

    def to_dict(self, include_excerpt: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "feed_name": self.feed_name,
            "feed_url": self.feed_url,
            "title": self.title,
            "url": self.url,
            "author": self.author,
            "published_at": self.published_at,
            "published_date": self.published_date,
            "summary": self.summary,
            "tags": list(self.tags),
            "matched_symbols": list(self.matched_symbols),
            "matched_categories": list(self.matched_categories),
            "match_reasons": list(self.match_reasons),
            "is_likely_paywalled_preview": self.is_likely_paywalled_preview,
        }
        if include_excerpt:
            data["excerpt"] = self.excerpt
        return data


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _is_http_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def normalize_substack_feed_url(raw: str) -> str:
    """Normalize a Substack homepage, article URL, @handle, or /feed URL into an RSS URL."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Substack URL or handle cannot be empty.")

    if cleaned.startswith("@"):
        handle = cleaned[1:].strip()
        if not _HANDLE_RE.match(handle):
            raise ValueError(f"Invalid Substack handle: {raw!r}")
        return f"https://{handle}.substack.com/feed"

    if "://" not in cleaned and "." not in cleaned and "/" not in cleaned:
        if not _HANDLE_RE.match(cleaned):
            raise ValueError(f"Invalid Substack handle or URL: {raw!r}")
        return f"https://{cleaned}.substack.com/feed"

    candidate = cleaned if "://" in cleaned else f"https://{cleaned}"
    parsed = urllib.parse.urlparse(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid Substack URL (only http/https allowed): {raw!r}")

    path = parsed.path or ""
    lower_path = path.lower()
    if (
        lower_path.endswith("/feed")
        or lower_path.endswith("/feed/")
        or lower_path.endswith(".xml")
        or lower_path.endswith(".rss")
    ):
        return f"{scheme}://{parsed.netloc}{path}"

    return f"{scheme}://{parsed.netloc}/feed"


def _homepage_url(feed_or_page_url: str) -> str:
    parsed = urllib.parse.urlparse(feed_or_page_url)
    return f"{parsed.scheme.lower()}://{parsed.netloc}/"


class _RSSLinkDiscoveryParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "link":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        rel = attr_map.get("rel", "").lower().split()
        link_type = attr_map.get("type", "").lower()
        href = attr_map.get("href", "").strip()
        if "alternate" in rel and ("rss+xml" in link_type or "atom+xml" in link_type) and href:
            resolved = urllib.parse.urljoin(self.base_url, href)
            if _is_http_url(resolved):
                self.found.append(resolved)


def discover_rss_url_from_html(html: str, base_url: str) -> str | None:
    """Scan HTML <link rel='alternate' type='application/rss+xml|atom+xml'> tags for a feed URL."""
    parser = _RSSLinkDiscoveryParser(base_url)
    parser.feed(html or "")
    return parser.found[0] if parser.found else None


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style"}:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = html_lib.unescape("".join(self._parts))
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        non_empty = [line for line in lines if line]
        return "\n".join(non_empty)


def html_to_text(raw_html: str) -> str:
    """Convert HTML fragment into clean plain text with scripts/styles stripped."""
    if not raw_html:
        return ""
    extractor = _HTMLTextExtractor()
    extractor.feed(raw_html)
    extractor.close()
    return extractor.get_text()


def _parse_datetime(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _strip_read_more_tail(text: str) -> tuple[str, bool]:
    stripped = (text or "").strip()
    if not stripped:
        return "", False
    if stripped.lower() == "read more":
        return "", True
    lines = stripped.splitlines()
    if lines and lines[-1].strip().lower() == "read more":
        cleaned = "\n".join(lines[:-1]).strip()
        return cleaned, True
    return stripped, False


def _detect_paywall_preview(full_text: str) -> bool:
    cleaned, had_read_more = _strip_read_more_tail(full_text)
    if had_read_more:
        if len(cleaned) < 260:
            return True
        if len(cleaned) < 600 and (cleaned.endswith("…") or cleaned.endswith("...")):
            return True
    if len(cleaned) < 600:
        lower = cleaned.lower()
        return any(phrase in lower for phrase in _PAYWALL_PHRASES)
    return False


def match_symbols_in_text(text: str, symbols: list[str]) -> list[str]:
    """Case-sensitive ticker matching (avoids false positives like 'ant' or 'metadata')."""
    if not text or not symbols:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for raw_sym in symbols:
        sym = raw_sym.strip().upper()
        if not sym or sym in seen:
            continue
        pattern = re.compile(rf"(?:^|[^A-Za-z0-9_.])\$?{re.escape(sym)}(?![A-Za-z0-9_])")
        if pattern.search(text):
            seen.add(sym)
            matched.append(sym)
    return matched


def _dedupe_strings(items: list[str] | tuple[str, ...], *, lower: bool = False) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = str(raw).strip()
        if lower:
            s = s.lower()
        if not s:
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _term_in_text(text: str, term: str) -> bool:
    if not text or not term:
        return False
    t = term.strip()
    if not t:
        return False
    if any(ord(ch) > 127 for ch in t):
        return t.lower() in text.lower()
    if len(t) <= 5 and any(ch.isalpha() for ch in t) and t == t.upper():
        return re.search(rf"(?:^|[^A-Za-z0-9_.])\$?{re.escape(t)}(?![A-Za-z0-9_])", text) is not None
    return re.search(rf"(?:^|[^A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", text, flags=re.IGNORECASE) is not None


def merge_category_keywords(custom: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Merge built-in DEFAULT_CATEGORY_KEYWORDS with optional custom JSON overrides."""
    merged: dict[str, list[str]] = {k.lower(): list(v) for k, v in DEFAULT_CATEGORY_KEYWORDS.items()}
    if isinstance(custom, dict):
        for raw_cat, raw_terms in custom.items():
            cat = str(raw_cat).strip().lower()
            if not cat or not isinstance(raw_terms, list):
                continue
            existing = merged.get(cat, [])
            merged[cat] = _dedupe_strings([*existing, *[str(x) for x in raw_terms]])
    return merged


def merge_symbol_profiles(custom: dict[str, Any] | None = None) -> dict[str, dict[str, list[str]]]:
    """Merge built-in DEFAULT_SYMBOL_PROFILES with optional custom JSON overrides."""
    merged: dict[str, dict[str, list[str]]] = {
        sym.upper(): {
            "aliases": list(profile.get("aliases", ())),
            "categories": [c.lower() for c in profile.get("categories", ())],
        }
        for sym, profile in DEFAULT_SYMBOL_PROFILES.items()
    }
    if isinstance(custom, dict):
        for raw_sym, raw_prof in custom.items():
            sym = str(raw_sym).strip().upper()
            if not sym or not isinstance(raw_prof, dict):
                continue
            cur = merged.get(sym, {"aliases": [], "categories": []})
            extra_aliases = raw_prof.get("aliases") if isinstance(raw_prof.get("aliases"), list) else []
            extra_cats = raw_prof.get("categories") if isinstance(raw_prof.get("categories"), list) else []
            merged[sym] = {
                "aliases": _dedupe_strings([*cur["aliases"], *[str(a) for a in extra_aliases]]),
                "categories": _dedupe_strings([*cur["categories"], *[str(c) for c in extra_cats]], lower=True),
            }
    return merged


def match_categories_in_text(
    text: str,
    categories: list[str] | None = None,
    category_keywords: dict[str, list[str]] | None = None,
    post_tags: list[str] | None = None,
) -> dict[str, list[str]]:
    """Return {category: [matched_terms]} across requested categories (or all categories)."""
    cat_map = category_keywords if category_keywords is not None else merge_category_keywords()
    targets = _dedupe_strings(categories, lower=True) if categories is not None else list(cat_map.keys())
    lower_tags = {str(t).strip().lower() for t in (post_tags or []) if str(t).strip()}
    hits: dict[str, list[str]] = {}
    for cat in targets:
        matched_terms: list[str] = []
        if categories is not None and cat in lower_tags:
            matched_terms.append(f"tag:{cat}")
        for kw in cat_map.get(cat, []):
            if _term_in_text(text, kw) and kw not in matched_terms:
                matched_terms.append(kw)
        if matched_terms:
            hits[cat] = matched_terms
    return hits


def soft_match_symbols_in_text(
    text: str,
    symbols: list[str],
    *,
    include_categories: bool = False,
    symbol_profiles: dict[str, dict[str, list[str]]] | None = None,
    category_keywords: dict[str, list[str]] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Match tickers using exact symbol, multilingual aliases, and optional sector categories."""
    if not text or not symbols:
        return [], [], []
    profiles = symbol_profiles if symbol_profiles is not None else merge_symbol_profiles()
    cat_kw = category_keywords if category_keywords is not None else merge_category_keywords()

    matched_symbols: list[str] = []
    extra_categories: list[str] = []
    match_reasons: list[str] = []
    seen_syms: set[str] = set()
    seen_cats: set[str] = set()

    for raw_sym in symbols:
        sym = raw_sym.strip().upper()
        if not sym or sym in seen_syms:
            continue
        seen_syms.add(sym)
        sym_reasons: list[str] = []

        if match_symbols_in_text(text, [sym]):
            sym_reasons.append(f"{sym}:exact_ticker")

        profile = profiles.get(sym, {})
        alias_hits = 0
        for alias in profile.get("aliases", []):
            if _term_in_text(text, alias):
                sym_reasons.append(f"{sym}:alias({alias})")
                alias_hits += 1
                if alias_hits >= 2:
                    break

        if include_categories:
            sym_cats = profile.get("categories", [])
            if sym_cats:
                cat_hits = match_categories_in_text(text, sym_cats, cat_kw)
                for cat, kws in cat_hits.items():
                    sym_reasons.append(f"{sym}:category({cat}:{kws[0]})")
                    if cat not in seen_cats:
                        seen_cats.add(cat)
                        extra_categories.append(cat)

        if sym_reasons:
            matched_symbols.append(sym)
            match_reasons.extend(sym_reasons)

    return matched_symbols, extra_categories, match_reasons


def _parse_rss_xml_with_fulltext(
    xml_text: str,
    feed_name: str,
    feed_url: str,
    tags: list[str] | None = None,
    max_chars: int = 1500,
) -> tuple[str, list[tuple[SubstackPost, str, datetime | None]]]:
    cleaned_xml = (xml_text or "").strip()
    if not cleaned_xml:
        raise ValueError("Empty RSS/Atom response body.")

    root = ET.fromstring(cleaned_xml)
    root_tag = _local_tag(root.tag)
    clamped_max = max(200, min(int(max_chars), 8000))
    feed_tags = list(tags or [])
    items_out: list[tuple[SubstackPost, str, datetime | None]] = []

    if root_tag == "rss" or root_tag == "rdf":
        channel = next((child for child in root if _local_tag(child.tag) == "channel"), root)
        channel_title = ""
        for child in channel:
            if _local_tag(child.tag) == "title" and child.text:
                channel_title = html_to_text(child.text)
                break
        effective_name = (feed_name or "").strip() or channel_title or feed_url

        for elem in channel:
            if _local_tag(elem.tag) != "item":
                continue
            title = ""
            link = ""
            author: str | None = None
            pub_raw: str | None = None
            description_raw = ""
            content_raw = ""
            for child in elem:
                ctag = _local_tag(child.tag)
                if ctag == "title" and child.text:
                    title = html_to_text(child.text)
                elif ctag == "link" and child.text and not link:
                    link = child.text.strip()
                elif ctag == "creator" and child.text:
                    author = child.text.strip()
                elif ctag == "author" and child.text and not author:
                    author = child.text.strip()
                elif ctag in {"pubdate", "date", "published"} and child.text and not pub_raw:
                    pub_raw = child.text.strip()
                elif ctag == "description" and child.text:
                    description_raw = child.text
                elif ctag == "encoded" and child.text:
                    content_raw = child.text

            desc_text = html_to_text(description_raw)
            raw_content_text = html_to_text(content_raw) if content_raw else ""
            cleaned_content, _had_rm = _strip_read_more_tail(raw_content_text)
            full_text = cleaned_content if cleaned_content else desc_text
            summary = _truncate(desc_text or full_text, 400)
            excerpt = _truncate(full_text, clamped_max)
            dt = _parse_datetime(pub_raw)
            post = SubstackPost(
                feed_name=effective_name,
                feed_url=feed_url,
                title=title or "(untitled)",
                url=link or feed_url,
                author=author or channel_title or None,
                published_at=dt.isoformat().replace("+00:00", "Z") if dt else None,
                published_date=dt.strftime("%Y-%m-%d") if dt else None,
                summary=summary,
                excerpt=excerpt,
                tags=list(feed_tags),
                matched_symbols=[],
                is_likely_paywalled_preview=_detect_paywall_preview(raw_content_text or desc_text),
            )
            items_out.append((post, full_text, dt))
        return effective_name, items_out

    if root_tag == "feed":
        channel_title = ""
        for child in root:
            if _local_tag(child.tag) == "title" and child.text:
                channel_title = html_to_text(child.text)
                break
        effective_name = (feed_name or "").strip() or channel_title or feed_url

        for elem in root:
            if _local_tag(elem.tag) != "entry":
                continue
            title = ""
            link = ""
            author: str | None = None
            pub_raw: str | None = None
            summary_raw = ""
            content_raw = ""
            for child in elem:
                ctag = _local_tag(child.tag)
                if ctag == "title" and child.text:
                    title = html_to_text(child.text)
                elif ctag == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href and (not link or rel == "alternate"):
                        link = href
                elif ctag == "author":
                    for sub in child:
                        if _local_tag(sub.tag) == "name" and sub.text:
                            author = sub.text.strip()
                            break
                elif ctag == "published" and child.text:
                    pub_raw = child.text.strip()
                elif ctag == "updated" and child.text and not pub_raw:
                    pub_raw = child.text.strip()
                elif ctag == "summary" and child.text:
                    summary_raw = child.text
                elif ctag == "content" and child.text:
                    content_raw = child.text

            desc_text = html_to_text(summary_raw)
            raw_content_text = html_to_text(content_raw) if content_raw else ""
            cleaned_content, _had_rm = _strip_read_more_tail(raw_content_text)
            full_text = cleaned_content if cleaned_content else desc_text
            summary = _truncate(desc_text or full_text, 400)
            excerpt = _truncate(full_text, clamped_max)
            dt = _parse_datetime(pub_raw)
            post = SubstackPost(
                feed_name=effective_name,
                feed_url=feed_url,
                title=title or "(untitled)",
                url=link or feed_url,
                author=author or channel_title or None,
                published_at=dt.isoformat().replace("+00:00", "Z") if dt else None,
                published_date=dt.strftime("%Y-%m-%d") if dt else None,
                summary=summary,
                excerpt=excerpt,
                tags=list(feed_tags),
                matched_symbols=[],
                is_likely_paywalled_preview=_detect_paywall_preview(raw_content_text or desc_text),
            )
            items_out.append((post, full_text, dt))
        return effective_name, items_out

    raise ValueError(f"Unsupported XML feed root element: <{root.tag}>")


def parse_rss_xml(
    xml_text: str,
    feed_name: str,
    feed_url: str,
    tags: list[str] | None = None,
    max_chars: int = 1500,
) -> tuple[str, list[SubstackPost]]:
    """Parse RSS 2.0 or Atom XML text into (channel_title_or_name, [SubstackPost, ...])."""
    effective_name, rows = _parse_rss_xml_with_fulltext(
        xml_text=xml_text,
        feed_name=feed_name,
        feed_url=feed_url,
        tags=tags,
        max_chars=max_chars,
    )
    return effective_name, [post for post, _full, _dt in rows]


def _default_http_fetch(url: str, timeout: float) -> str:
    if not _is_http_url(url):
        raise ValueError(f"Refusing non-http(s) URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme validated above
        charset = resp.headers.get_content_charset() or "utf-8"
        raw = resp.read()
    return raw.decode(charset, errors="replace")


class SubstackFeedProvider:
    """Loads free/public Substack RSS feeds from substack_feeds.json and queries recent posts."""

    def __init__(
        self,
        config_path: Path,
        fetcher: Callable[[str, float], str] | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.config_path = Path(config_path)
        self._fetcher = fetcher or _default_http_fetch
        self.timeout_seconds = float(timeout_seconds)

    def _read_raw_config(self) -> dict[str, Any]:
        if not self.config_path.is_file():
            return {"feeds": []}
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{self.config_path} must contain a JSON object.")
        if not isinstance(data.get("feeds"), list):
            data["feeds"] = []
        return data

    def load_feeds(self, include_disabled: bool = False) -> list[SubstackFeedConfig]:
        data = self._read_raw_config()
        feeds: list[SubstackFeedConfig] = []
        for entry in data.get("feeds", []):
            if not isinstance(entry, dict):
                continue
            enabled = bool(entry.get("enabled", True))
            if not enabled and not include_disabled:
                continue
            raw_feed_url = str(entry.get("feed_url") or entry.get("url") or "").strip()
            if not raw_feed_url:
                continue
            feed_url = normalize_substack_feed_url(raw_feed_url)
            url = str(entry.get("url") or _homepage_url(feed_url)).strip()
            name = str(entry.get("name") or urllib.parse.urlparse(feed_url).netloc).strip()
            raw_tags = entry.get("tags") or []
            tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
            notes = str(entry.get("notes")).strip() if entry.get("notes") else None
            feeds.append(
                SubstackFeedConfig(
                    name=name,
                    url=url,
                    feed_url=feed_url,
                    tags=tags,
                    enabled=enabled,
                    notes=notes,
                )
            )
        return feeds

    def _fetch_and_parse(
        self,
        feed: SubstackFeedConfig,
        max_chars: int,
    ) -> tuple[str, str, list[tuple[SubstackPost, str, datetime | None]]]:
        """Fetch feed XML, retrying HTML auto-discovery for custom domains if /feed fails."""
        try:
            xml_text = self._fetcher(feed.feed_url, self.timeout_seconds)
            eff_name, rows = _parse_rss_xml_with_fulltext(
                xml_text=xml_text,
                feed_name=feed.name,
                feed_url=feed.feed_url,
                tags=feed.tags,
                max_chars=max_chars,
            )
            return feed.feed_url, eff_name, rows
        except Exception as primary_exc:
            parsed = urllib.parse.urlparse(feed.feed_url)
            host = parsed.netloc.lower()
            if host.endswith(".substack.com"):
                raise primary_exc
            homepage = _homepage_url(feed.url or feed.feed_url)
            html = self._fetcher(homepage, self.timeout_seconds)
            discovered = discover_rss_url_from_html(html, homepage)
            if not discovered or discovered == feed.feed_url:
                raise primary_exc
            xml_text = self._fetcher(discovered, self.timeout_seconds)
            eff_name, rows = _parse_rss_xml_with_fulltext(
                xml_text=xml_text,
                feed_name=feed.name,
                feed_url=discovered,
                tags=feed.tags,
                max_chars=max_chars,
            )
            return discovered, eff_name, rows

    def add_feed(
        self,
        raw_url: str,
        name: str | None = None,
        tags: list[str] | None = None,
        verify: bool = True,
    ) -> SubstackFeedConfig:
        """Resolve, optionally verify via HTTP/XML, and save a feed into substack_feeds.json."""
        feed_url = normalize_substack_feed_url(raw_url)
        homepage = _homepage_url(feed_url)
        clean_tags = [t.strip() for t in (tags or []) if t and t.strip()]
        resolved_name = (name or "").strip()

        if verify:
            temp_feed = SubstackFeedConfig(name=resolved_name, url=homepage, feed_url=feed_url, tags=clean_tags)
            discovered_url, discovered_name, _rows = self._fetch_and_parse(temp_feed, max_chars=400)
            feed_url = discovered_url
            if not resolved_name:
                resolved_name = discovered_name

        if not resolved_name:
            resolved_name = urllib.parse.urlparse(feed_url).netloc

        new_cfg = SubstackFeedConfig(
            name=resolved_name,
            url=homepage,
            feed_url=feed_url,
            tags=clean_tags,
            enabled=True,
        )

        raw = self._read_raw_config()
        feeds_list = raw.get("feeds", [])
        updated = False
        for idx, existing in enumerate(feeds_list):
            if isinstance(existing, dict) and str(existing.get("feed_url") or "").strip() == feed_url:
                feeds_list[idx] = new_cfg.to_dict()
                updated = True
                break
        if not updated:
            feeds_list.append(new_cfg.to_dict())
        raw["feeds"] = feeds_list
        raw.setdefault(
            "note",
            "Configure free/public Substack publications here. Paste any homepage URL "
            "(https://example.substack.com), article URL (https://example.substack.com/p/...), "
            "@handle, or direct /feed URL; FriesTrader automatically resolves the RSS feed.",
        )

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return new_cfg

    def load_taxonomies(self) -> tuple[dict[str, dict[str, list[str]]], dict[str, list[str]]]:
        """Load built-in symbol profiles and category keywords merged with optional JSON overrides."""
        raw = self._read_raw_config()
        symbol_profiles = merge_symbol_profiles(raw.get("symbol_profiles"))
        category_keywords = merge_category_keywords(raw.get("category_keywords"))
        return symbol_profiles, category_keywords

    def get_posts(
        self,
        symbols: list[str] | None = None,
        categories: list[str] | None = None,
        match_mode: str = "soft",
        query: str | None = None,
        lookback_days: int = 14,
        max_posts: int = 15,
        include_excerpt: bool = True,
        max_chars: int = 1500,
        feed_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch, filter, and sort recent posts across configured or ad-hoc Substack RSS feeds."""
        mode = (match_mode or "soft").strip().lower()
        if mode not in _VALID_MATCH_MODES:
            raise ValueError(f"Unsupported match_mode {match_mode!r}; expected one of {_VALID_MATCH_MODES}.")

        symbol_profiles, category_keywords = self.load_taxonomies()
        norm_cats = _dedupe_strings(categories or [], lower=True)

        if feed_urls:
            feeds = [
                SubstackFeedConfig(
                    name=urllib.parse.urlparse(normalize_substack_feed_url(u)).netloc,
                    url=_homepage_url(normalize_substack_feed_url(u)),
                    feed_url=normalize_substack_feed_url(u),
                )
                for u in feed_urls
            ]
        else:
            feeds = self.load_feeds()

        if not feeds:
            return {
                "config_path": str(self.config_path),
                "feeds_configured": 0,
                "feeds_fetched": 0,
                "lookback_days": lookback_days,
                "match_mode": mode,
                "categories_filter": norm_cats,
                "available_categories": sorted(category_keywords.keys()),
                "posts": [],
                "count": 0,
                "errors": [],
                "note": (
                    "No Substack feeds configured in substack_feeds.json. "
                    "Add one with: friestrader-substack --add <url>"
                ),
            }

        norm_syms = _dedupe_strings([s.upper() for s in (symbols or []) if s and s.strip()])
        query_lower = (query or "").strip().lower()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=int(lookback_days))
            if lookback_days and int(lookback_days) > 0
            else None
        )
        cap = max(1, min(int(max_posts), 50))

        matched_rows: list[tuple[str, dict[str, Any]]] = []
        errors: list[dict[str, str]] = []
        feeds_fetched = 0

        for feed in feeds:
            try:
                _resolved_url, _eff_name, rows = self._fetch_and_parse(feed, max_chars=max_chars)
                feeds_fetched += 1
            except Exception as exc:
                errors.append({"feed_name": feed.name, "feed_url": feed.feed_url, "error": str(exc)})
                continue

            for post, full_text, dt in rows:
                if cutoff is not None and dt is not None and dt < cutoff:
                    continue
                searchable = f"{post.title}\n{full_text}"
                all_cat_hits = match_categories_in_text(searchable, None, category_keywords, post_tags=post.tags)
                post.matched_categories = list(all_cat_hits.keys())
                reasons: list[str] = []

                if norm_syms:
                    if mode == "strict":
                        hits = match_symbols_in_text(searchable, norm_syms)
                        if not hits:
                            continue
                        post.matched_symbols = hits
                        reasons.extend(f"{s}:exact_ticker" for s in hits)
                    else:
                        hits, extra_cats, sym_reasons = soft_match_symbols_in_text(
                            searchable,
                            norm_syms,
                            include_categories=(mode == "broad"),
                            symbol_profiles=symbol_profiles,
                            category_keywords=category_keywords,
                        )
                        if not hits:
                            continue
                        post.matched_symbols = hits
                        reasons.extend(sym_reasons)
                        for cat in extra_cats:
                            if cat not in post.matched_categories:
                                post.matched_categories.append(cat)

                if norm_cats:
                    req_cat_hits = match_categories_in_text(
                        searchable, norm_cats, category_keywords, post_tags=post.tags
                    )
                    if not req_cat_hits:
                        continue
                    for cat, kws in req_cat_hits.items():
                        if cat not in post.matched_categories:
                            post.matched_categories.append(cat)
                        reasons.append(f"category:{cat}({kws[0]})")

                if query_lower:
                    q_blob = (
                        f"{post.title}\n{full_text}\n{post.feed_name}\n"
                        f"{' '.join(post.tags)}\n{' '.join(post.matched_categories)}"
                    ).lower()
                    if query_lower not in q_blob:
                        continue

                post.match_reasons = reasons
                sort_key = post.published_at or ""
                matched_rows.append((sort_key, post.to_dict(include_excerpt=include_excerpt)))

        matched_rows.sort(key=lambda pair: pair[0], reverse=True)
        posts_out = [row for _key, row in matched_rows[:cap]]

        return {
            "config_path": str(self.config_path),
            "feeds_configured": len(feeds),
            "feeds_fetched": feeds_fetched,
            "lookback_days": lookback_days,
            "match_mode": mode,
            "categories_filter": norm_cats,
            "available_categories": sorted(category_keywords.keys()),
            "posts": posts_out,
            "count": len(posts_out),
            "errors": errors,
        }


def _format_posts_text(payload: dict[str, Any]) -> str:
    if payload.get("note"):
        return str(payload["note"])
    mode_suffix = f", mode={payload['match_mode']}" if payload.get("match_mode") else ""
    lines = [
        f"Substack RSS: {payload['count']} post(s) from {payload['feeds_fetched']}/{payload['feeds_configured']} feed(s) "
        f"(lookback={payload['lookback_days']}d{mode_suffix})"
    ]
    for post in payload["posts"]:
        date_str = post.get("published_date") or "unknown-date"
        paywall = " [paywall-preview]" if post.get("is_likely_paywalled_preview") else ""
        syms = f" [tickers: {', '.join(post['matched_symbols'])}]" if post.get("matched_symbols") else ""
        cats = f" [categories: {', '.join(post['matched_categories'])}]" if post.get("matched_categories") else ""
        lines.append(f"\n- [{date_str}] {post['feed_name']} | {post['title']}{syms}{cats}{paywall}")
        lines.append(f"  {post['url']}")
        if post.get("match_reasons"):
            lines.append(f"  match: {', '.join(post['match_reasons'])}")
        preview = post.get("excerpt") or post.get("summary") or ""
        if preview:
            lines.append(f"  {preview}")
    if payload.get("errors"):
        lines.append("\nFeed errors:")
        for err in payload["errors"]:
            lines.append(f"  - {err['feed_name']} ({err['feed_url']}): {err['error']}")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="friestrader-substack",
        description="Manage and read free/public Substack RSS feeds for FriesTrader Phase A research.",
    )
    parser.add_argument("--repo-root", default=None, help="Path to FriesTrader repository root.")
    parser.add_argument("--config", default=None, help="Override path to substack_feeds.json.")
    parser.add_argument("--list", action="store_true", help="List configured Substack feeds.")
    parser.add_argument(
        "--list-categories",
        action="store_true",
        help="List built-in and custom sector/topic categories and keywords.",
    )
    parser.add_argument("--add", default=None, help="Add a Substack homepage, article URL, @handle, or /feed URL.")
    parser.add_argument("--name", default=None, help="Display name override when using --add.")
    parser.add_argument("--tags", default=None, help="Comma-separated tags when using --add (e.g. ai,semis).")
    parser.add_argument("--no-verify", action="store_true", help="Skip HTTP/XML verification when using --add.")
    parser.add_argument(
        "--url",
        action="append",
        default=None,
        help="Preview posts from one or more Substack URLs/handles without saving (repeatable).",
    )
    parser.add_argument("--symbols", default=None, help="Comma-separated tickers filter (e.g. AVGO,META,NVDA).")
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated sector/topic category filter (e.g. semiconductors,macro).",
    )
    parser.add_argument(
        "--match-mode",
        choices=_VALID_MATCH_MODES,
        default="soft",
        help="Ticker matching mode: soft (aliases, default), broad (aliases+sectors), strict (exact ticker).",
    )
    parser.add_argument("--query", default=None, help="Case-insensitive keyword filter.")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14).")
    parser.add_argument("--max-posts", type=int, default=15, help="Max posts to return (default: 15).")
    parser.add_argument("--max-chars", type=int, default=None, help="Max excerpt length per post.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.config:
        config_path = Path(args.config).expanduser().resolve()
    else:
        base_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
        config_path = base_root / "substack_feeds.json"

    provider = SubstackFeedProvider(config_path=config_path)

    try:
        if args.add:
            tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
            added = provider.add_feed(
                raw_url=args.add,
                name=args.name,
                tags=tags,
                verify=not args.no_verify,
            )
            if args.json:
                print(json.dumps(added.to_dict(), indent=2, ensure_ascii=False))
            else:
                print(f"Added Substack feed: {added.name} -> {added.feed_url}")
            return 0

        if args.list_categories:
            symbol_profiles, category_keywords = provider.load_taxonomies()
            if args.json:
                print(
                    json.dumps(
                        {
                            "config_path": str(config_path),
                            "categories": category_keywords,
                            "symbol_profiles_count": len(symbol_profiles),
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            else:
                for cat in sorted(category_keywords.keys()):
                    sample = ", ".join(category_keywords[cat][:8])
                    extra = f" (+{len(category_keywords[cat]) - 8} more)" if len(category_keywords[cat]) > 8 else ""
                    print(f"- {cat}: {sample}{extra}")
            return 0

        if args.list:
            feeds = provider.load_feeds(include_disabled=True)
            if args.json:
                print(json.dumps({"config_path": str(config_path), "feeds": [f.to_dict() for f in feeds]}, indent=2, ensure_ascii=False))
            elif not feeds:
                print(f"No Substack feeds configured in {config_path}.")
            else:
                for f in feeds:
                    status = "enabled" if f.enabled else "disabled"
                    tag_str = f" [{', '.join(f.tags)}]" if f.tags else ""
                    print(f"- {f.name} ({status}){tag_str}: {f.feed_url}")
            return 0

        norm_syms = [s.strip().upper() for s in (args.symbols or "").split(",") if s.strip()] or None
        norm_cats = [c.strip().lower() for c in (args.categories or "").split(",") if c.strip()] or None
        max_chars = args.max_chars if args.max_chars is not None else (1500 if args.json else 600)
        feed_urls = args.url or None
        payload = provider.get_posts(
            symbols=norm_syms,
            categories=norm_cats,
            match_mode=args.match_mode,
            query=args.query,
            lookback_days=args.days,
            max_posts=args.max_posts,
            include_excerpt=True,
            max_chars=max_chars,
            feed_urls=feed_urls,
        )
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(_format_posts_text(payload))
        return 0
    except (ValueError, urllib.error.URLError, ET.ParseError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
