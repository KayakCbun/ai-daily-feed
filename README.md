# AI 每日精译 · AI Daily Feed

每天自动抓取顶级 AI 模型厂商、开源工程生态、国内头部模型团队及独立研究者的最新高价值博客，筛选并高质量翻译为中文（含核心导读卡片 + 完整中文精译），发布为标准 RSS 订阅源，供 NetNewsWire 等阅读器跨设备订阅阅读。

## 订阅地址

- **RSS 订阅源**：`https://kayakcbun.github.io/ai-daily-feed/feed.xml`
- **网页归档**：`https://kayakcbun.github.io/ai-daily-feed/`

## 在 NetNewsWire 中订阅

1. 在 Mac / iPhone / iPad 上安装免费开源的 **NetNewsWire**（App Store 或 [netnewswire.com](https://netnewswire.com/)）。
2. 开启 iCloud 同步（设置 → Accounts → iCloud）。
3. 点击 `+` 新增订阅（New Feed），粘贴：`https://kayakcbun.github.io/ai-daily-feed/feed.xml`。

## 自定义信源

编辑 [sources.json](./sources.json) 即可随时增删监控的博客或切换 `enabled: false`。

## 脚本说明（纯 Python 3 标准库，零外部依赖）

- `scripts/fetch_candidates.py`：并发抓取近 48 小时所有官方博客 RSS/Atom、网页及 **X.com 官方账号实时推文（通过 FxEmbed API）**，过滤噪声并与 `state/seen.json` 去重，输出 `state/candidates.json`。
- `scripts/fetch_article.py <url>`：提取指定文章的干净正文文本；自动识别 `x.com/.../status/<id>` 链接并通过 FxEmbed `/2/thread/{id}` 展开完整线程、X Article、引用推文与配图。
- `scripts/build_and_publish.py`：将 `articles/` 下的中文精译 JSON 构建为 `docs/feed.xml` 与 `docs/index.html`，更新去重记录，并可通过 `--push` 推送至 GitHub Pages。
