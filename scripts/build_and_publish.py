#!/usr/bin/env python3
"""Build docs/feed.xml (RSS 2.0) and docs/index.html from translated articles,
update state/seen.json, and optionally commit & push to GitHub Pages.

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "sources.json"
ARTICLES_DIR = ROOT / "articles"
DOCS_DIR = ROOT / "docs"
STATE_DIR = ROOT / "state"
SEEN_PATH = STATE_DIR / "seen.json"
CANDIDATES_PATH = STATE_DIR / "candidates.json"


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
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


def parse_iso_dt(value: str | None) -> datetime:
    if value:
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    return datetime.now(timezone.utc)


def estimate_reading_minutes(text: str) -> int:
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin_words = len(re.findall(r"[A-Za-z0-9_]+", text))
    total_units = cjk_chars + latin_words * 1.5
    return max(1, round(total_units / 420))


def format_inline_md(text: str) -> str:
    """Convert inline Markdown (code, images, links, bold, italic) to Medium-style HTML."""
    code_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        code_tokens.append(
            '<code style="font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;'
            'font-size:0.86em;padding:0.15em 0.4em;border-radius:4px;'
            f'background:rgba(127,127,127,0.12);">{html.escape(m.group(1))}</code>'
        )
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _stash_code, text)
    text = html.escape(text)

    # Images: ![alt](url) -> centered Medium-style figure
    def _render_img(m: re.Match[str]) -> str:
        alt, src = m.group(1).strip(), m.group(2).strip()
        cap = (
            f'<figcaption style="margin-top:0.65em;font-size:0.84em;opacity:0.62;text-align:center;line-height:1.5;">{alt}</figcaption>'
            if alt
            else ""
        )
        return (
            '<figure style="margin:2em 0;text-align:center;">'
            f'<img src="{src}" alt="{alt}" style="max-width:100%;height:auto;border-radius:4px;display:block;margin:0 auto;" />'
            f"{cap}</figure>"
        )

    text = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", _render_img, text)
    # Links: subtle editorial underline
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" rel="noopener noreferrer" style="color:inherit;text-decoration:underline;text-underline-offset:3px;text-decoration-color:rgba(127,127,127,0.5);">\1</a>',
        text,
    )
    # Bold & italic
    text = re.sub(r"\*\*(.+?)\*\*", r'<strong style="font-weight:650;">\1</strong>', text)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", text)

    for idx, token in enumerate(code_tokens):
        text = text.replace(f"\x00CODE{idx}\x00", token)
    return text


def markdown_to_html(md: str) -> str:
    """Medium-inspired Markdown-to-HTML renderer (theme-adaptive for Light/Dark/Sepia readers)."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_html = html.escape("\n".join(code_lines))
            lang_badge = (
                f'<div style="font-size:0.75em;opacity:0.55;margin-bottom:8px;text-transform:uppercase;letter-spacing:0.06em;">{html.escape(lang)}</div>'
                if lang
                else ""
            )
            out.append(
                '<pre style="margin:1.8em 0;padding:18px 20px;border-radius:6px;'
                'background:rgba(127,127,127,0.08);border:1px solid rgba(127,127,127,0.14);'
                'overflow-x:auto;font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;'
                f'font-size:0.86em;line-height:1.6;">{lang_badge}<code>{code_html}</code></pre>'
            )
            continue

        # Horizontal rule -> Medium's iconic centered three-dot break
        if re.match(r"^([-*_])\1{2,}$", stripped):
            out.append(
                '<div style="text-align:center;letter-spacing:0.7em;margin:2.4em 0;opacity:0.42;font-size:0.95em;">• • •</div>'
            )
            i += 1
            continue

        # Heading
        m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m:
            raw_level = len(m.group(1))
            level = min(raw_level + 1, 4)
            heading_text = format_inline_md(m.group(2).strip())
            if level == 2:
                out.append(
                    f'<h2 style="margin:2.2em 0 0.75em;font-size:1.38em;font-weight:700;line-height:1.35;letter-spacing:-0.015em;">{heading_text}</h2>'
                )
            elif level == 3:
                out.append(
                    f'<h3 style="margin:1.7em 0 0.6em;font-size:1.14em;font-weight:650;line-height:1.4;">{heading_text}</h3>'
                )
            else:
                out.append(
                    f'<h4 style="margin:1.4em 0 0.5em;font-size:1.02em;font-weight:650;line-height:1.45;">{heading_text}</h4>'
                )
            i += 1
            continue

        # Blockquote -> Medium editorial pull-quote
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                quote_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            quote_html = "<br />".join(format_inline_md(q) for q in quote_lines)
            out.append(
                '<blockquote style="margin:1.8em 0;padding:4px 0 4px 20px;'
                'border-left:3px solid currentColor;opacity:0.84;'
                f'font-size:1.04em;line-height:1.8;">{quote_html}</blockquote>'
            )
            continue

        # Unordered list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*+]\s+", "", lines[i].strip())
                items.append(f'<li style="margin:0.55em 0;line-height:1.82;">{format_inline_md(item_text)}</li>')
                i += 1
            out.append('<ul style="margin:1.3em 0;padding-left:1.5em;">' + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f'<li style="margin:0.55em 0;line-height:1.82;">{format_inline_md(item_text)}</li>')
                i += 1
            out.append('<ol style="margin:1.3em 0;padding-left:1.5em;">' + "".join(items) + "</ol>")
            continue

        # Markdown table -> crisp Medium minimal hairline table
        if "|" in stripped and i + 1 < n and re.match(r"^\|?[\s:-]+\|[\s|:-]+$", lines[i + 1].strip()):
            header_cells = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            thead = "<tr>" + "".join(
                '<th style="border-bottom:2px solid rgba(127,127,127,0.28);padding:10px 12px;'
                f'text-align:left;font-weight:650;font-size:0.88em;opacity:0.85;">{format_inline_md(c)}</th>'
                for c in header_cells
            ) + "</tr>"
            tbody = "".join(
                "<tr>"
                + "".join(
                    '<td style="border-bottom:1px solid rgba(127,127,127,0.14);padding:10px 12px;'
                    f'vertical-align:top;line-height:1.6;">{format_inline_md(c)}</td>'
                    for c in row
                )
                + "</tr>"
                for row in rows
            )
            out.append(
                '<div style="overflow-x:auto;margin:1.8em 0;">'
                '<table style="border-collapse:collapse;width:100%;font-size:0.92em;">'
                f"<thead>{thead}</thead><tbody>{tbody}</tbody></table></div>"
            )
            continue

        # Paragraph
        para_lines: list[str] = []
        while i < n:
            s = lines[i].strip()
            if (
                not s
                or s.startswith(("```", "#", ">"))
                or re.match(r"^([-*_])\1{2,}$", s)
                or re.match(r"^[-*+]\s+", s)
                or re.match(r"^\d+\.\s+", s)
            ):
                break
            para_lines.append(s)
            i += 1
        para_text = " ".join(para_lines)
        # Standalone image paragraph doesn't need <p> wrapper
        if re.fullmatch(r"!\[[^\]]*\]\(https?://[^)\s]+\)", para_text):
            out.append(format_inline_md(para_text))
        else:
            out.append(f'<p style="margin:1.35em 0;line-height:1.88;letter-spacing:0.01em;">{format_inline_md(para_text)}</p>')

    return "\n".join(out)


def render_article_html(article: dict[str, Any]) -> str:
    """Render Medium-style RSS article HTML: kicker + deck subtitle + minimalist TL;DR + prose + source colophon."""
    source = html.escape(article.get("source", "AI Blog"))
    category = html.escape(article.get("category", "AI 资讯"))
    orig_title = html.escape(article.get("original_title", ""))
    orig_url = html.escape(article.get("url", ""))
    why_read = html.escape(article.get("why_read", ""))
    takeaways = article.get("takeaways") or []
    body_md = article.get("body_markdown", "")
    read_mins = estimate_reading_minutes(body_md)

    kicker = (
        '<div style="font-size:0.84em;opacity:0.65;letter-spacing:0.03em;margin-bottom:12px;">'
        f'<strong style="font-weight:600;">{category}</strong> &nbsp;·&nbsp; {source} &nbsp;·&nbsp; 约 {read_mins} 分钟阅读'
        "</div>"
    )

    deck = (
        f'<p style="margin:0 0 22px;font-size:1.1em;line-height:1.68;opacity:0.78;font-weight:400;">{why_read}</p>'
        if why_read
        else ""
    )

    takeaway_items = "".join(
        f'<li style="margin:0.5em 0;line-height:1.75;">{format_inline_md(str(t))}</li>'
        for t in takeaways
    )
    guide_box = (
        '<div style="background:rgba(127,127,127,0.06);border-left:3px solid currentColor;'
        'border-radius:0 6px 6px 0;padding:16px 20px;margin:0 0 28px;">'
        '<div style="font-size:0.78em;font-weight:700;letter-spacing:0.1em;text-transform:uppercase;opacity:0.6;margin-bottom:8px;">'
        '核心导读 · TL;DR</div>'
        f'<ul style="margin:0;padding-left:1.3em;">{takeaway_items}</ul>'
        "</div>"
        if takeaway_items
        else ""
    )

    body_html = markdown_to_html(body_md)

    colophon = (
        '<div style="text-align:center;letter-spacing:0.7em;margin:2.4em 0 1.6em;opacity:0.4;">• • •</div>'
        '<div style="padding:14px 18px;border-radius:6px;background:rgba(127,127,127,0.05);'
        'font-size:0.86em;line-height:1.7;opacity:0.72;">'
        f'<div><strong>原文标题：</strong>{orig_title}</div>'
        f'<div><strong>原文出处：</strong><a href="{orig_url}" target="_blank" rel="noopener noreferrer" style="color:inherit;text-decoration:underline;text-underline-offset:3px;">{orig_url}</a></div>'
        "</div>"
    )

    return (
        '<div style="max-width:680px;margin:0 auto;font-size:16.5px;line-height:1.88;">'
        + kicker
        + deck
        + guide_box
        + body_html
        + colophon
        + "</div>"
    )


def load_articles(retention_days: int) -> list[dict[str, Any]]:
    if not ARTICLES_DIR.exists():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    articles: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for path in sorted(ARTICLES_DIR.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as err:
            print(f"WARN: skipping invalid JSON {path}: {err}", file=sys.stderr)
            continue
        url = data.get("url", "")
        norm = normalize_url(url)
        key = norm or data.get("id") or path.stem
        if key in seen_ids:
            continue
        pub_dt = parse_iso_dt(data.get("published_at") or data.get("fetched_date"))
        fetched_dt = parse_iso_dt(data.get("fetched_date")) if data.get("fetched_date") else pub_dt
        if max(pub_dt, fetched_dt) < cutoff:
            continue
        seen_ids.add(key)
        data["_pub_dt"] = pub_dt
        data["_sort_dt"] = max(pub_dt, fetched_dt)
        articles.append(data)

    articles.sort(key=lambda a: (a["_sort_dt"], a["_pub_dt"]), reverse=True)
    return articles


def xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def cdata(text: str) -> str:
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def build_rss(feed_cfg: dict[str, Any], articles: list[dict[str, Any]]) -> str:
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    title = xml_escape(feed_cfg["title"])
    site_url = xml_escape(feed_cfg["site_url"])
    feed_url = xml_escape(feed_cfg["feed_url"])
    desc = xml_escape(feed_cfg["description"])
    lang = xml_escape(feed_cfg.get("language", "zh-CN"))

    items_xml: list[str] = []
    for art in articles:
        item_title = art.get("title_zh") or art.get("original_title") or "Untitled"
        item_url = art.get("url", feed_cfg["site_url"])
        pub_rfc = email.utils.format_datetime(art["_pub_dt"])
        category = art.get("category", "AI")
        source = art.get("source", "")
        summary = art.get("why_read") or ("；".join(art.get("takeaways", [])[:3]))
        content_html = render_article_html(art)
        guid = normalize_url(item_url) or art.get("id", item_title)

        items_xml.append(
            f"""    <item>
      <title>{xml_escape(item_title)}</title>
      <link>{xml_escape(item_url)}</link>
      <guid isPermaLink="false">{xml_escape(guid)}</guid>
      <pubDate>{pub_rfc}</pubDate>
      <category>{xml_escape(category)}</category>
      <dc:creator>{xml_escape(source)}</dc:creator>
      <description>{cdata(summary)}</description>
      <content:encoded>{cdata(content_html)}</content:encoded>
    </item>"""
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{title}</title>
    <link>{site_url}</link>
    <atom:link href="{feed_url}" rel="self" type="application/rss+xml" />
    <description>{desc}</description>
    <language>{lang}</language>
    <lastBuildDate>{now_rfc}</lastBuildDate>
{chr(10).join(items_xml)}
  </channel>
</rss>
"""


def build_index_html(feed_cfg: dict[str, Any], articles: list[dict[str, Any]]) -> str:
    title = html.escape(feed_cfg["title"])
    desc = html.escape(feed_cfg["description"])
    feed_url = html.escape(feed_cfg["feed_url"])
    updated_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M CST")

    categories = []
    for art in articles:
        cat = art.get("category", "AI 资讯")
        if cat not in categories:
            categories.append(cat)

    filter_pills = '<button class="pill active" data-cat="all">全部</button>' + "".join(
        f'<button class="pill" data-cat="{html.escape(c)}">{html.escape(c)}</button>'
        for c in categories
    )

    entries: list[str] = []
    for idx, art in enumerate(articles):
        t_zh = html.escape(art.get("title_zh") or art.get("original_title") or "Untitled")
        orig_url = html.escape(art.get("url", "#"))
        source = html.escape(art.get("source", ""))
        category = html.escape(art.get("category", ""))
        date_str = art["_pub_dt"].astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        why_read = html.escape(art.get("why_read", ""))
        read_mins = estimate_reading_minutes(art.get("body_markdown", ""))
        full_html = render_article_html(art)
        open_attr = " open" if idx == 0 else ""

        entries.append(
            f"""      <article class="story" data-cat="{category}">
        <div class="story-meta">
          <span class="cat">{category}</span>
          <span class="dot">·</span>
          <span>{source}</span>
          <span class="dot">·</span>
          <time>{date_str}</time>
          <span class="dot">·</span>
          <span>约 {read_mins} 分钟阅读</span>
        </div>
        <h2 class="story-title"><a href="{orig_url}" target="_blank" rel="noopener noreferrer">{t_zh}</a></h2>
        <p class="story-deck">{why_read}</p>
        <details{open_attr}>
          <summary><span class="open-label">阅读完整精译</span><span class="close-label">收起正文</span></summary>
          <div class="story-body">{full_html}</div>
        </details>
      </article>"""
        )

    body_content = (
        "\n".join(entries)
        if entries
        else '<div class="empty">暂无已发布文章，等待首次抓取与精译运行。</div>'
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title}</title>
  <link rel="alternate" type="application/rss+xml" title="{title}" href="./feed.xml" />
  <style>
    :root {{
      --bg: #ffffff;
      --surface: #fafafa;
      --ink: #242424;
      --muted: #6b6b6b;
      --hairline: #eeeeee;
      --accent: #1a8917;
      --pill-bg: #f2f2f2;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #121212;
        --surface: #1a1a1a;
        --ink: #e8e6e3;
        --muted: #9e9e9e;
        --hairline: #262626;
        --accent: #4ade80;
        --pill-bg: #222222;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "Helvetica Neue", sans-serif;
      background: var(--bg);
      color: var(--ink);
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
    }}
    .topbar {{
      border-bottom: 1px solid var(--hairline);
      position: sticky;
      top: 0;
      background: color-mix(in srgb, var(--bg) 92%, transparent);
      backdrop-filter: blur(10px);
      z-index: 10;
    }}
    .topbar-inner {{
      max-width: 728px;
      margin: 0 auto;
      padding: 16px 24px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }}
    .brand {{
      font-family: Georgia, "Songti SC", "STSong", "Noto Serif SC", serif;
      font-size: 1.3rem;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--ink);
      text-decoration: none;
    }}
    .rss-btn {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: var(--accent);
      color: #fff;
      text-decoration: none;
      padding: 7px 15px;
      border-radius: 999px;
      font-size: 0.85rem;
      font-weight: 500;
      white-space: nowrap;
      transition: opacity 0.15s ease;
    }}
    @media (prefers-color-scheme: dark) {{
      .rss-btn {{ color: #052e16; font-weight: 600; }}
    }}
    .rss-btn:hover {{ opacity: 0.88; }}
    .wrap {{
      max-width: 728px;
      margin: 0 auto;
      padding: 40px 24px 88px;
    }}
    .hero {{
      margin-bottom: 28px;
    }}
    .hero p {{
      margin: 0 0 12px;
      color: var(--muted);
      font-size: 1rem;
      line-height: 1.65;
    }}
    .hero-meta {{
      font-size: 0.83rem;
      color: var(--muted);
    }}
    .hero-meta code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.9em;
      background: var(--pill-bg);
      padding: 2px 6px;
      border-radius: 4px;
    }}
    .filters {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      padding: 16px 0 24px;
      border-bottom: 1px solid var(--hairline);
      margin-bottom: 8px;
    }}
    .pill {{
      border: none;
      background: var(--pill-bg);
      color: var(--muted);
      padding: 6px 14px;
      border-radius: 999px;
      font-size: 0.84rem;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .pill:hover {{ color: var(--ink); }}
    .pill.active {{
      background: var(--ink);
      color: var(--bg);
      font-weight: 500;
    }}
    .story {{
      padding: 32px 0;
      border-bottom: 1px solid var(--hairline);
    }}
    .story.hidden {{ display: none; }}
    .story-meta {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      font-size: 0.83rem;
      color: var(--muted);
      margin-bottom: 10px;
    }}
    .story-meta .cat {{
      color: var(--ink);
      font-weight: 500;
    }}
    .story-meta .dot {{ opacity: 0.45; }}
    .story-title {{
      margin: 0 0 10px;
      font-size: 1.55rem;
      font-weight: 750;
      line-height: 1.32;
      letter-spacing: -0.02em;
    }}
    .story-title a {{
      color: inherit;
      text-decoration: none;
    }}
    .story-title a:hover {{ text-decoration: underline; text-underline-offset: 4px; }}
    .story-deck {{
      margin: 0 0 16px;
      color: var(--muted);
      font-size: 1.02rem;
      line-height: 1.65;
    }}
    details summary {{
      list-style: none;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      cursor: pointer;
      color: var(--accent);
      font-size: 0.9rem;
      font-weight: 500;
      user-select: none;
      padding: 4px 0;
    }}
    details summary::-webkit-details-marker {{ display: none; }}
    details[open] .open-label {{ display: none; }}
    details:not([open]) .close-label {{ display: none; }}
    .story-body {{
      margin-top: 24px;
      padding-top: 24px;
      border-top: 1px dashed var(--hairline);
    }}
    .empty {{
      text-align: center;
      padding: 64px 20px;
      color: var(--muted);
    }}
  </style>
</head>
<body>
  <nav class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="./">{title}</a>
      <a class="rss-btn" href="./feed.xml">订阅 RSS</a>
    </div>
  </nav>
  <main class="wrap">
    <section class="hero">
      <p>{desc}</p>
      <div class="hero-meta">近 60 天收录 {len(articles)} 篇 · 最后更新 {updated_str} · 订阅源 <code>{feed_url}</code></div>
    </section>
    <div class="filters">{filter_pills}</div>
{body_content}
  </main>
  <script>
    document.querySelectorAll('.pill').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('.pill').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const cat = btn.dataset.cat;
        document.querySelectorAll('.story').forEach(el => {{
          el.classList.toggle('hidden', cat !== 'all' && el.dataset.cat !== cat);
        }});
      }});
    }});
  </script>
</body>
</html>
"""


def update_seen(articles: list[dict[str, Any]], mark_candidates: bool) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    seen: dict[str, Any] = {"urls": {}}
    if SEEN_PATH.exists():
        try:
            loaded = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("urls"), dict):
                seen = loaded
        except Exception:
            pass

    urls: dict[str, Any] = seen["urls"]
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    added = 0

    for art in articles:
        norm = normalize_url(art.get("url", ""))
        if norm and urls.get(norm, {}).get("status") != "published":
            urls[norm] = {
                "status": "published",
                "title": art.get("title_zh") or art.get("original_title", ""),
                "updated_at": now_iso,
            }
            added += 1

    if mark_candidates and CANDIDATES_PATH.exists():
        try:
            cand_data = json.loads(CANDIDATES_PATH.read_text(encoding="utf-8"))
            for c in cand_data.get("candidates", []):
                norm = c.get("norm_url") or normalize_url(c.get("url", ""))
                if norm and norm not in urls:
                    urls[norm] = {
                        "status": "skipped",
                        "title": c.get("title", ""),
                        "updated_at": now_iso,
                    }
                    added += 1
        except Exception as err:
            print(f"WARN: failed reading candidates.json: {err}", file=sys.stderr)

    # Prune entries older than 120 days to keep seen.json compact
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat().replace("+00:00", "Z")
    seen["urls"] = {
        k: v
        for k, v in urls.items()
        if (v.get("updated_at") or now_iso) >= cutoff_iso
    }
    SEEN_PATH.write_text(
        json.dumps(seen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return added


def git_push(message: str) -> None:
    def run_git(*git_args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *git_args],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            check=check,
        )

    run_git("add", "docs/", "articles/", "state/seen.json", "sources.json")
    status = run_git("status", "--porcelain")
    if not status.stdout.strip():
        print("No git changes to commit.")
        return
    run_git("commit", "-m", message)
    env_proxy = (
        os.environ.get("https_proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("http_proxy")
        or os.environ.get("HTTP_PROXY")
        or ""
    )
    push_variants = []
    if env_proxy:
        push_variants.append(["-c", f"http.proxy={env_proxy}", "-c", f"https.proxy={env_proxy}", "push", "origin", "main"])
    push_variants.append(["-c", "http.proxy=", "-c", "https.proxy=", "push", "origin", "main"])
    last_err = ""
    for attempt in range(3):
        cmd = push_variants[min(attempt, len(push_variants) - 1)]
        push = run_git(*cmd, check=False)
        if push.returncode == 0:
            print(f"Pushed to GitHub: {message}")
            return
        last_err = push.stderr
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    print(f"ERROR pushing to origin main:\n{last_err}", file=sys.stderr)
    raise SystemExit(1)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build RSS feed & web archive, optionally push.")
    ap.add_argument(
        "--mark-candidates-seen",
        action="store_true",
        help="Mark unselected items in state/candidates.json as seen/skipped.",
    )
    ap.add_argument("--push", action="store_true", help="Commit and push changes to GitHub.")
    ap.add_argument("--message", default="", help="Custom git commit message.")
    args = ap.parse_args()

    cfg = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    feed_cfg = cfg["feed"]
    retention_days = int(feed_cfg.get("retention_days", 60))
    max_feed_items = int(feed_cfg.get("max_feed_items", 150))
    max_index_items = int(feed_cfg.get("max_index_items", 100))

    articles = load_articles(retention_days)
    feed_articles = articles[:max_feed_items]
    index_articles = articles[:max_index_items]
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DOCS_DIR / ".nojekyll").write_text("", encoding="utf-8")
    (DOCS_DIR / "feed.xml").write_text(build_rss(feed_cfg, feed_articles), encoding="utf-8")
    (DOCS_DIR / "index.html").write_text(build_index_html(feed_cfg, index_articles), encoding="utf-8")

    seen_added = update_seen(articles, mark_candidates=args.mark_candidates_seen)
    print(
        f"Built docs/feed.xml and docs/index.html with {len(articles)} article(s) "
        f"(updated {seen_added} seen record(s))."
    )

    if args.push:
        today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        msg = args.message or f"chore(feed): update AI daily feed ({today}, {len(articles)} articles)"
        git_push(msg)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
