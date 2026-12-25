#!/usr/bin/env python3
"""Fetch recent AI blog candidates from sources.json, deduplicated against state/seen.json.

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import gzip
import html
import json
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "sources.json"
STATE_DIR = ROOT / "state"
SEEN_PATH = STATE_DIR / "seen.json"
CANDIDATES_PATH = STATE_DIR / "candidates.json"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FXEMBED_SEM = threading.Semaphore(1)


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    # Strip UTM and tracking params
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = [
        (k, v)
        for k, v in query_pairs
        if not k.lower().startswith("utm_")
        and k.lower() not in {"ref", "source", "fbclid", "gclid"}
    ]
    path = parsed.path.rstrip("/") or "/"
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower() or "https",
            parsed.netloc.lower(),
            path,
            urllib.parse.urlencode(filtered),
            "",
        )
    )


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    # Try RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    # Try ISO 8601 (Atom updated/published)
    cleaned = value
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    for fmt in (None, "%Y-%m-%d", "%Y/%m/%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.fromisoformat(cleaned) if fmt is None else datetime.strptime(value, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def http_get(url: str, timeout: int = 12, retries: int = 2) -> bytes:
    ctx = ssl.create_default_context()
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip" or data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                return data
        except Exception as err:
            last_err = err
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
    assert last_err is not None
    raise last_err


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def find_child_text(elem: ET.Element, *names: str) -> str:
    targets = {n.lower() for n in names}
    for child in elem:
        if local_name(child.tag) in targets:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def parse_rss_or_atom(raw_xml: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    # Strip any stray leading whitespace/BOM
    cleaned = raw_xml.lstrip(b"\xef\xbb\xbf \t\r\n")
    root = ET.fromstring(cleaned)
    root_tag = local_name(root.tag)
    items: list[dict[str, Any]] = []

    if root_tag == "feed":
        # Atom
        for entry in root:
            if local_name(entry.tag) != "entry":
                continue
            title = strip_html(find_child_text(entry, "title"))
            link = ""
            for child in entry:
                if local_name(child.tag) == "link":
                    href = child.attrib.get("href", "").strip()
                    rel = child.attrib.get("rel", "alternate").lower()
                    if href and (rel == "alternate" or not link):
                        link = href
                        if rel == "alternate":
                            break
            if not link:
                link = find_child_text(entry, "id")
            if not link or not title:
                continue
            link = urllib.parse.urljoin(source["url"], link)
            pub_str = find_child_text(entry, "published", "updated")
            pub_dt = parse_datetime(pub_str)
            content_raw = find_child_text(entry, "content")
            summary_raw = find_child_text(entry, "summary")
            summary = strip_html(summary_raw or content_raw)[:500]
            items.append(
                {
                    "title": title,
                    "url": link,
                    "norm_url": normalize_url(link),
                    "published_at": pub_dt.isoformat().replace("+00:00", "Z") if pub_dt else None,
                    "summary": summary,
                    "feed_content_len": len(strip_html(content_raw)),
                }
            )
    else:
        # RSS 2.0 / RDF
        channel = None
        for child in root:
            if local_name(child.tag) == "channel":
                channel = child
                break
        containers = [channel] if channel is not None else [root]
        for container in containers:
            for item in container:
                if local_name(item.tag) != "item":
                    continue
                title = strip_html(find_child_text(item, "title"))
                link = find_child_text(item, "link", "guid")
                if not link or not title:
                    continue
                link = urllib.parse.urljoin(source["url"], link)
                pub_str = find_child_text(item, "pubdate", "date", "published", "updated")
                pub_dt = parse_datetime(pub_str)
                content_raw = find_child_text(item, "encoded", "content")
                desc_raw = find_child_text(item, "description", "summary")
                summary = strip_html(desc_raw or content_raw)[:500]
                items.append(
                    {
                        "title": title,
                        "url": link,
                        "norm_url": normalize_url(link),
                        "published_at": pub_dt.isoformat().replace("+00:00", "Z") if pub_dt else None,
                        "summary": summary,
                        "feed_content_len": len(strip_html(content_raw)),
                    }
                )
    return items


class LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._cur_href: str | None = None
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href")
            if href:
                self._cur_href = href
                self._cur_text = []

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._cur_href is not None:
            text = re.sub(r"\s+", " ", "".join(self._cur_text)).strip()
            self.links.append((self._cur_href, text))
            self._cur_href = None
            self._cur_text = []


def parse_html_links(raw_html: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    text = raw_html.decode("utf-8", "ignore")
    parser = LinkExtractor()
    parser.feed(text)
    pattern = re.compile(source.get("link_pattern", ".*"))
    seen_local: set[str] = set()
    items: list[dict[str, Any]] = []
    for href, anchor_text in parser.links:
        full_url = urllib.parse.urljoin(source["url"], href)
        norm = normalize_url(full_url)
        if not pattern.match(full_url) or norm in seen_local:
            continue
        title = anchor_text.strip()
        if len(title) < 8:
            # Fallback to slug
            slug = urllib.parse.urlsplit(full_url).path.rstrip("/").rsplit("/", 1)[-1]
            title = slug.replace("-", " ").title()
        seen_local.add(norm)
        # Try to extract YYYY/MM/DD from URL if present
        pub_dt = None
        m = re.search(r"/(202\d)/(\d{2})/(\d{2})/", full_url)
        if m:
            pub_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        items.append(
            {
                "title": title[:200],
                "url": full_url,
                "norm_url": norm,
                "published_at": pub_dt.isoformat().replace("+00:00", "Z") if pub_dt else None,
                "summary": "",
                "feed_content_len": 0,
            }
        )
        if len(items) >= 8:
            break
    return items


def parse_x_fxembed(raw_json: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    data = json.loads(raw_json.decode("utf-8", "ignore"))
    results = data.get("results") or []
    handle = source.get("handle", "")
    min_likes = int(source.get("min_likes", 50))
    items: list[dict[str, Any]] = []

    for tw in results:
        if not isinstance(tw, dict):
            continue
        # Skip replies to other users
        if tw.get("replying_to"):
            continue
        likes = int(tw.get("likes") or 0)
        views = int(tw.get("views") or 0)
        reposts = int(tw.get("reposts") or 0)
        is_repost = bool(tw.get("reposted_by"))
        is_note = bool(tw.get("is_note_tweet"))
        article = tw.get("article") if isinstance(tw.get("article"), dict) else None

        # Skip routine reposts unless viral (>= 2000 likes) or an X Article
        if is_repost and not article and likes < 2000:
            continue
        # Skip low-signal short tweets unless note tweet or X Article
        if not is_note and not article and likes < min_likes:
            continue

        url = tw.get("url") or f"https://x.com/{handle}/status/{tw.get('id', '')}"
        ts = tw.get("created_timestamp")
        if ts:
            pub_dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        else:
            pub_dt = parse_datetime(tw.get("created_at"))

        text = (tw.get("text") or "").strip()
        quote = tw.get("quote") if isinstance(tw.get("quote"), dict) else None
        if article and article.get("title"):
            title = f"[X Article] {article['title']}"
            body_preview = article.get("preview_text") or text
        else:
            first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            title = (first_line[:110] + ("…" if len(first_line) > 110 else "")) or f"@{handle} update"
            if is_repost:
                orig_author = (tw.get("author") or {}).get("screen_name", "")
                if orig_author and orig_author.lower() != handle.lower():
                    title = f"[RT @{orig_author}] {title}"
            body_preview = text

        meta_bits = [f"❤ {likes}"]
        if reposts:
            meta_bits.append(f"🔁 {reposts}")
        if views:
            meta_bits.append(f"👁 {views}")
        if is_note:
            meta_bits.append("长推")
        if article:
            meta_bits.append("X Article")
        summary = f"({' | '.join(meta_bits)}) {body_preview}"
        if quote and quote.get("text"):
            q_author = (quote.get("author") or {}).get("screen_name", "")
            summary += f" [引用 @{q_author}: {quote['text'][:160]}]"

        items.append(
            {
                "title": title,
                "url": url,
                "norm_url": normalize_url(url),
                "published_at": pub_dt.isoformat().replace("+00:00", "Z") if pub_dt else None,
                "summary": summary[:600],
                "feed_content_len": len(text),
            }
        )
    return items


def fetch_source(source: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    try:
        src_type = source.get("type", "rss")
        if src_type == "x_fxembed":
            handle = source["handle"]
            api_url = f"https://api.fxtwitter.com/2/profile/{urllib.parse.quote(handle)}/statuses?count=12"
            with FXEMBED_SEM:
                try:
                    raw = http_get(api_url, timeout=12, retries=2)
                finally:
                    time.sleep(0.8)
            items = parse_x_fxembed(raw, source)
        elif src_type == "html_links":
            raw = http_get(source["url"])
            items = parse_html_links(raw, source)
        else:
            raw = http_get(source["url"])
            items = parse_rss_or_atom(raw, source)
        return source, items, None
    except Exception as err:
        return source, [], str(err)


def load_seen() -> dict[str, Any]:
    if not SEEN_PATH.exists():
        return {"urls": {}}
    try:
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("urls"), dict):
            return data
    except Exception:
        pass
    return {"urls": {}}


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch recent AI blog candidates.")
    ap.add_argument("--hours", type=int, default=48, help="Lookback window in hours (default: 48)")
    ap.add_argument(
        "--max-per-source",
        type=int,
        default=5,
        help="Max candidates kept per source (default: 5)",
    )
    ap.add_argument(
        "--include-seen",
        action="store_true",
        help="Include URLs already in state/seen.json (useful for debugging)",
    )
    args = ap.parse_args()

    config = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    sources = [s for s in config.get("sources", []) if s.get("enabled", True)]
    seen = load_seen()
    seen_urls: dict[str, Any] = seen.get("urls", {})

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=args.hours)

    all_candidates: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    global_dedup: set[str] = set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch_source, src) for src in sources]
        for fut in concurrent.futures.as_completed(futures):
            source, items, err = fut.result()
            if err:
                src_url = source.get("url") or f"https://x.com/{source.get('handle', '')}"
                errors.append({"source": source["name"], "url": src_url, "error": err})
                continue
            kept = 0
            for item in items:
                norm = item["norm_url"]
                if not norm or norm in global_dedup:
                    continue
                if not args.include_seen and norm in seen_urls:
                    continue
                pub_dt = parse_datetime(item.get("published_at"))
                # For RSS/Atom items with a valid timestamp, apply the time window.
                # For HTML-link items without a timestamp, include up to 3 unseen top links.
                if pub_dt is not None and pub_dt < cutoff:
                    continue
                if pub_dt is None and source.get("type") == "html_links" and kept >= 3:
                    continue
                global_dedup.add(norm)
                all_candidates.append(
                    {
                        "source_id": source["id"],
                        "source": source["name"],
                        "category": source["category"],
                        "language": source.get("language", "en"),
                        "title": item["title"],
                        "url": item["url"],
                        "norm_url": norm,
                        "published_at": item["published_at"],
                        "summary": item["summary"],
                        "feed_content_len": item["feed_content_len"],
                    }
                )
                kept += 1
                if kept >= args.max_per_source:
                    break

    # Sort newest first (items without dates go after dated ones)
    all_candidates.sort(
        key=lambda c: c.get("published_at") or "0000-00-00T00:00:00Z",
        reverse=True,
    )

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": now.isoformat().replace("+00:00", "Z"),
        "lookback_hours": args.hours,
        "total_sources": len(sources),
        "failed_sources": errors,
        "candidate_count": len(all_candidates),
        "candidates": all_candidates,
    }
    CANDIDATES_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"Fetched {len(sources)} sources ({len(errors)} failed), "
        f"found {len(all_candidates)} unseen candidate(s) within {args.hours}h."
    )
    if errors:
        print("Failed sources:")
        for e in errors:
            print(f"  - {e['source']}: {e['error']}")
    if all_candidates:
        print("\nCandidates:")
        for idx, c in enumerate(all_candidates, 1):
            pub = (c["published_at"] or "no-date")[:16]
            print(f"  {idx:2d}. [{c['category']}] {c['source']} ({pub}) | {c['title']}")
            print(f"      {c['url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
