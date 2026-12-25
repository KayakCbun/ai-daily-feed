#!/usr/bin/env python3
"""Fetch a single article URL and extract clean readable Markdown-like text for translation.

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import ssl
import sys
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "nav",
    "footer",
    "aside",
    "form",
    "button",
    "iframe",
    "template",
}


class ArticleExtractor(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.title = ""
        self.meta_description = ""
        self.published_time = ""
        self._in_title = False
        self._skip_depth = 0
        self._article_depth = 0
        self._has_article_tag = False
        self._in_pre = False
        self._in_code = False
        self._cur_href: str | None = None
        self._chunks_all: list[str] = []
        self._chunks_article: list[str] = []

    def _emit(self, text: str) -> None:
        self._chunks_all.append(text)
        if self._article_depth > 0:
            self._chunks_article.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag == "meta":
            prop = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "").strip()
            if prop in {"og:title", "twitter:title"} and content and not self.title:
                self.title = content
            elif prop in {"description", "og:description"} and content and not self.meta_description:
                self.meta_description = content
            elif prop in {"article:published_time", "og:article:published_time", "date"} and content and not self.published_time:
                self.published_time = content
            return

        if tag == "title":
            self._in_title = True
            return

        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return

        # Skip obvious header/nav containers by role or aria-label
        role = attr_map.get("role", "").lower()
        if role in {"navigation", "banner", "contentinfo", "complementary"}:
            self._skip_depth += 1
            return

        if self._skip_depth > 0:
            return

        if tag in {"article", "main"}:
            self._has_article_tag = True
            self._article_depth += 1

        if tag in {"h1", "h2", "h3", "h4"}:
            level = int(tag[1])
            self._emit(f"\n\n{'#' * level} ")
        elif tag in {"p", "div", "section"}:
            self._emit("\n\n")
        elif tag == "br":
            self._emit("\n")
        elif tag == "li":
            self._emit("\n- ")
        elif tag == "blockquote":
            self._emit("\n\n> ")
        elif tag == "pre":
            self._in_pre = True
            self._emit("\n\n```\n")
        elif tag == "code" and not self._in_pre:
            self._in_code = True
            self._emit("`")
        elif tag == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:")):
                self._cur_href = urllib.parse.urljoin(self.base_url, href)
        elif tag == "img":
            src = attr_map.get("src", "").strip()
            alt = attr_map.get("alt", "").strip()
            if src and not src.startswith("data:"):
                full_src = urllib.parse.urljoin(self.base_url, src)
                if not any(x in full_src.lower() for x in ("avatar", "icon", "logo", "favicon", "1x1")):
                    self._emit(f"\n\n![{alt}]({full_src})\n\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag in {"article", "main"} and self._article_depth > 0:
            self._article_depth -= 1
        if tag == "pre":
            self._in_pre = False
            self._emit("\n```\n\n")
        elif tag == "code" and self._in_code:
            self._in_code = False
            self._emit("`")
        elif tag == "a" and self._cur_href:
            self._emit(f" ({self._cur_href})")
            self._cur_href = None
        elif tag in {"h1", "h2", "h3", "h4", "p"}:
            self._emit("\n\n")

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            cleaned = re.sub(r"\s+", " ", data).strip()
            if cleaned:
                self.title = cleaned
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._emit(data)
        else:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
            if cleaned.strip():
                self._emit(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._chunks_article) if (self._has_article_tag and len("".join(self._chunks_article).strip()) > 300) else "".join(self._chunks_all)
        raw = html.unescape(raw)
        # Clean excessive blank lines and spaces
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned_lines: list[str] = []
        blank_count = 0
        for line in lines:
            if not line.strip():
                blank_count += 1
                if blank_count <= 1:
                    cleaned_lines.append("")
            else:
                blank_count = 0
                cleaned_lines.append(line)
        return "\n".join(cleaned_lines).strip()


def _format_fx_tweet(tw: dict[str, Any], index: int | None = None) -> str:
    parts: list[str] = []
    author = tw.get("author") or {}
    handle = author.get("screen_name", "")
    name = author.get("name", handle)
    header = f"### Thread #{index}" if index and index > 1 else f"## {name} (@{handle})"
    parts.append(header)
    meta = []
    if tw.get("created_at"):
        meta.append(tw["created_at"])
    if tw.get("likes") is not None:
        meta.append(f"Likes: {tw['likes']}")
    if tw.get("reposts") is not None:
        meta.append(f"Reposts: {tw['reposts']}")
    if tw.get("views") is not None:
        meta.append(f"Views: {tw['views']}")
    if meta:
        parts.append(" | ".join(meta))

    text = (tw.get("text") or "").strip()
    if text:
        parts.append(text)

    # X Article content if available
    article = tw.get("article")
    if isinstance(article, dict):
        if article.get("title"):
            parts.append(f"\n### [X Article] {article['title']}")
        content = article.get("content")
        blocks = content.get("blocks", []) if isinstance(content, dict) else []
        if blocks:
            for blk in blocks:
                bt = (blk.get("text") or "").strip()
                if bt:
                    parts.append(bt)
        elif article.get("preview_text"):
            parts.append(article["preview_text"])

    # Media photos
    media = tw.get("media")
    if isinstance(media, dict):
        for photo in media.get("photos") or []:
            purl = photo.get("url")
            alt = (photo.get("altText") or "").strip()
            if purl:
                parts.append(f"![{alt}]({purl})")

    # Quoted tweet
    quote = tw.get("quote")
    if isinstance(quote, dict) and quote.get("text"):
        qa = (quote.get("author") or {}).get("screen_name", "")
        parts.append(f"\n> Quoted @{qa} ({quote.get('url', '')}):\n> " + quote["text"].replace("\n", "\n> "))

    return "\n\n".join(parts)


def fetch_x_thread(url: str, max_chars: int = 36000) -> dict[str, Any]:
    m = re.search(r"(?:x\.com|twitter\.com)/[^/]+/status/(\d+)", url)
    if not m:
        raise ValueError(f"Not a valid X status URL: {url}")
    status_id = m.group(1)
    ctx = ssl.create_default_context()

    data: dict[str, Any] | None = None
    for endpoint in (
        f"https://api.fxtwitter.com/2/thread/{status_id}",
        f"https://api.fxtwitter.com/2/status/{status_id}",
    ):
        try:
            req = urllib.request.Request(endpoint, headers={"User-Agent": "ai-daily-feed/1.0"})
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
                break
        except Exception:
            continue
    if not data:
        raise RuntimeError(f"Failed to fetch X status {status_id} from FxEmbed")

    thread = data.get("thread")
    if not isinstance(thread, list) or not thread:
        single = data.get("status") or data.get("tweet")
        thread = [single] if isinstance(single, dict) else []
    if not thread:
        raise RuntimeError(f"Empty thread payload for X status {status_id}")

    first = thread[0]
    author = first.get("author") or {}
    handle = author.get("screen_name", "")
    article = first.get("article") if isinstance(first.get("article"), dict) else None
    if article and article.get("title"):
        title = article["title"]
    else:
        first_line = next((ln.strip() for ln in (first.get("text") or "").splitlines() if ln.strip()), "")
        title = f"@{handle}: {first_line[:100]}" if handle else first_line[:100]

    body = "\n\n---\n\n".join(_format_fx_tweet(tw, idx) for idx, tw in enumerate(thread, 1))
    truncated = False
    if len(body) > max_chars:
        body = body[:max_chars] + "\n\n[...内容过长已截断...]"
        truncated = True

    return {
        "url": first.get("url") or url,
        "title": title,
        "published_time": first.get("created_at") or "",
        "meta_description": f"X thread ({len(thread)} post(s)) by @{handle}",
        "char_count": len(body),
        "truncated": truncated,
        "content": body,
    }


def fetch_url(url: str, max_chars: int = 36000) -> dict[str, Any]:
    if re.search(r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/[^/]+/status/\d+", url):
        return fetch_x_thread(url, max_chars=max_chars)
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
        final_url = resp.geturl()
        raw = resp.read().decode("utf-8", "ignore")

    parser = ArticleExtractor(final_url)
    parser.feed(raw)
    body = parser.get_text()
    truncated = False
    if len(body) > max_chars:
        body = body[:max_chars] + "\n\n[...内容过长已截断...]"
        truncated = True

    return {
        "url": final_url,
        "title": parser.title,
        "published_time": parser.published_time,
        "meta_description": parser.meta_description,
        "char_count": len(body),
        "truncated": truncated,
        "content": body,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch and extract readable article text.")
    ap.add_argument("url", help="Article URL to fetch")
    ap.add_argument("--max-chars", type=int, default=24000, help="Max characters to output")
    ap.add_argument("--json", action="store_true", help="Output as JSON")
    args = ap.parse_args()

    try:
        result = fetch_url(args.url, max_chars=args.max_chars)
    except Exception as err:
        print(f"ERROR fetching {args.url}: {err}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"TITLE: {result['title']}")
        print(f"URL: {result['url']}")
        if result["published_time"]:
            print(f"PUBLISHED: {result['published_time']}")
        if result["meta_description"]:
            print(f"DESCRIPTION: {result['meta_description']}")
        print(f"CHARS: {result['char_count']} (truncated={result['truncated']})")
        print("=" * 72)
        print(result["content"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
