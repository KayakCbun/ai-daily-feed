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


def format_inline_md(text: str) -> str:
    """Convert inline Markdown (code, images, links, bold, italic) to safe HTML."""
    # Preserve inline code spans first
    code_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        code_tokens.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _stash_code, text)
    text = html.escape(text)

    # Images: ![alt](url)
    text = re.sub(
        r"!\[([^\]]*)\]\((https?://[^)\s]+)\)",
        r'<figure style="margin:1.2em 0;"><img src="\2" alt="\1" style="max-width:100%;height:auto;border-radius:8px;" /><figcaption style="font-size:0.85em;color:#666;margin-top:0.4em;">\1</figcaption></figure>',
        text,
    )
    # Links: [label](url)
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>',
        text,
    )
    # Bold: **text**
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    # Italic: *text* (avoid matching inside words/numbers)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", text)

    for idx, token in enumerate(code_tokens):
        text = text.replace(f"\x00CODE{idx}\x00", token)
    return text


def markdown_to_html(md: str) -> str:
    """Lightweight, reliable Markdown-to-HTML renderer for RSS & web articles."""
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
                i += 1  # consume closing fence
            code_html = html.escape("\n".join(code_lines))
            lang_attr = f' class="language-{html.escape(lang)}"' if lang else ""
            out.append(
                f'<pre style="background:#f4f5f7;padding:12px 14px;border-radius:8px;overflow-x:auto;font-size:0.9em;line-height:1.5;"><code{lang_attr}>{code_html}</code></pre>'
            )
            continue

        # Horizontal rule
        if re.match(r"^([-*_])\1{2,}$", stripped):
            out.append("<hr />")
            i += 1
            continue

        # Heading
        m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m:
            level = min(len(m.group(1)) + 1, 4)  # h2..h4 inside article body
            out.append(f"<h{level}>{format_inline_md(m.group(2).strip())}</h{level}>")
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                quote_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            quote_html = "<br />".join(format_inline_md(q) for q in quote_lines)
            out.append(
                f'<blockquote style="border-left:3px solid #cbd5e1;margin:1em 0;padding:0.4em 1em;color:#475569;">{quote_html}</blockquote>'
            )
            continue

        # Unordered list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*+]\s+", "", lines[i].strip())
                items.append(f"<li>{format_inline_md(item_text)}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f"<li>{format_inline_md(item_text)}</li>")
                i += 1
            out.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Markdown table
        if "|" in stripped and i + 1 < n and re.match(r"^\|?[\s:-]+\|[\s|:-]+$", lines[i + 1].strip()):
            header_cells = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            thead = "<tr>" + "".join(
                f'<th style="border:1px solid #e2e8f0;padding:6px 10px;text-align:left;background:#f8fafc;">{format_inline_md(c)}</th>'
                for c in header_cells
            ) + "</tr>"
            tbody = "".join(
                "<tr>"
                + "".join(
                    f'<td style="border:1px solid #e2e8f0;padding:6px 10px;">{format_inline_md(c)}</td>'
                    for c in row
                )
                + "</tr>"
                for row in rows
            )
            out.append(
                f'<table style="border-collapse:collapse;width:100%;margin:1em 0;font-size:0.92em;"><thead>{thead}</thead><tbody>{tbody}</tbody></table>'
            )
            continue

        # Paragraph (collect consecutive plain lines)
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
        out.append(f"<p>{format_inline_md(' '.join(para_lines))}</p>")

    return "\n".join(out)


def render_article_html(article: dict[str, Any]) -> str:
    """Render full RSS item HTML: executive takeaway card + full Chinese translation + source footer."""
    source = html.escape(article.get("source", "AI Blog"))
    category = html.escape(article.get("category", "AI 资讯"))
    orig_title = html.escape(article.get("original_title", ""))
    orig_url = html.escape(article.get("url", ""))
    why_read = html.escape(article.get("why_read", ""))
    takeaways = article.get("takeaways") or []
    body_md = article.get("body_markdown", "")

    takeaway_items = "".join(
        f"<li style=\"margin-bottom:0.35em;\">{format_inline_md(str(t))}</li>"
        for t in takeaways
    )

    guide_box = (
        '<div style="background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #2563eb;'
        'border-radius:8px;padding:14px 16px;margin-bottom:20px;">'
        f'<div style="font-size:0.85em;color:#475569;margin-bottom:8px;">'
        f'<strong>{category}</strong> · {source}</div>'
        + (f'<p style="margin:0 0 10px 0;font-weight:600;color:#0f172a;">推荐理由：{why_read}</p>' if why_read else "")
        + (f'<div style="font-weight:600;margin-bottom:6px;color:#0f172a;">核心导读</div><ul style="margin:0;padding-left:1.3em;">{takeaway_items}</ul>' if takeaway_items else "")
        + "</div>"
    )

    body_html = markdown_to_html(body_md)

    footer = (
        '<hr style="border:none;border-top:1px solid #e2e8f0;margin:24px 0 14px;" />'
        '<p style="font-size:0.88em;color:#64748b;">'
        f'原文标题：{orig_title}<br />'
        f'原文链接：<a href="{orig_url}" target="_blank" rel="noopener noreferrer">{orig_url}</a>'
        "</p>"
    )

    return guide_box + "\n" + body_html + "\n" + footer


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
        if pub_dt < cutoff:
            continue
        seen_ids.add(key)
        data["_pub_dt"] = pub_dt
        articles.append(data)

    articles.sort(key=lambda a: a["_pub_dt"], reverse=True)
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

    cards: list[str] = []
    for idx, art in enumerate(articles):
        t_zh = html.escape(art.get("title_zh") or art.get("original_title") or "Untitled")
        orig_url = html.escape(art.get("url", "#"))
        source = html.escape(art.get("source", ""))
        category = html.escape(art.get("category", ""))
        date_str = art["_pub_dt"].astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        why_read = html.escape(art.get("why_read", ""))
        full_html = render_article_html(art)
        open_attr = " open" if idx < 3 else ""

        cards.append(
            f"""      <article class="card">
        <div class="meta">
          <span class="badge">{category}</span>
          <span>{source}</span>
          <span>·</span>
          <time>{date_str}</time>
        </div>
        <h2><a href="{orig_url}" target="_blank" rel="noopener noreferrer">{t_zh}</a></h2>
        <p class="why">{why_read}</p>
        <details{open_attr}>
          <summary>展开 / 收起完整精译</summary>
          <div class="content">{full_html}</div>
        </details>
      </article>"""
        )

    body_content = (
        "\n".join(cards)
        if cards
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
      --bg: #f8fafc;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #2563eb;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b1120;
        --card: #111827;
        --text: #e2e8f0;
        --muted: #94a3b8;
        --border: #1f2937;
        --accent: #60a5fa;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.75;
    }}
    .wrap {{ max-width: 820px; margin: 0 auto; padding: 36px 20px 64px; }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      padding-bottom: 24px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 28px;
    }}
    header h1 {{ margin: 0 0 6px; font-size: 1.65rem; }}
    header p {{ margin: 0; color: var(--muted); font-size: 0.95rem; }}
    .rss-btn {{
      display: inline-block;
      background: var(--accent);
      color: #fff;
      text-decoration: none;
      padding: 10px 16px;
      border-radius: 8px;
      font-weight: 600;
      font-size: 0.9rem;
      white-space: nowrap;
    }}
    .stats {{ color: var(--muted); font-size: 0.85rem; margin-bottom: 20px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px 24px;
      margin-bottom: 18px;
    }}
    .meta {{
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 0.85rem;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .badge {{
      background: rgba(37, 99, 235, 0.12);
      color: var(--accent);
      padding: 2px 8px;
      border-radius: 999px;
      font-weight: 600;
      font-size: 0.78rem;
    }}
    .card h2 {{ margin: 0 0 8px; font-size: 1.25rem; line-height: 1.4; }}
    .card h2 a {{ color: inherit; text-decoration: none; }}
    .card h2 a:hover {{ color: var(--accent); }}
    .why {{ margin: 0 0 12px; color: var(--muted); font-size: 0.95rem; }}
    details summary {{
      cursor: pointer;
      color: var(--accent);
      font-weight: 600;
      font-size: 0.9rem;
      user-select: none;
    }}
    .content {{ margin-top: 16px; }}
    .content img {{ max-width: 100%; height: auto; border-radius: 8px; }}
    .content pre {{ overflow-x: auto; color: #0f172a; }}
    .empty {{
      text-align: center;
      padding: 48px 20px;
      color: var(--muted);
      background: var(--card);
      border: 1px dashed var(--border);
      border-radius: 12px;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>{title}</h1>
        <p>{desc}</p>
      </div>
      <a class="rss-btn" href="./feed.xml">订阅 RSS (feed.xml)</a>
    </header>
    <div class="stats">已收录近 60 天精选译文 {len(articles)} 篇 · 最后更新：{updated_str} · RSS 地址：<code>{feed_url}</code></div>
{body_content}
  </div>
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
