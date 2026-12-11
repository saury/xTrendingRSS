# X (Twitter) Trending RSS Feed

自动生成每日两期（**早报 06:00 / 晚报 18:00**，北京时间）X (Twitter) 热门话题 RSS 订阅源，由 **Antigravity CLI Schedule** 驱动高质量 AI 中文摘要与智能去重。

## ✨ 特色功能

- ☀️🌙 **每日早晚两期** - 北京时间 06:00（早报 `YYYY-MM-DD-am`）与 18:00（晚报 `YYYY-MM-DD-pm`）
- 🧹 **双重去重机制** - 脚本级 48 小时历史与批内精确/模糊去重 + Antigravity AI 语义去重，避免早晚报或连续几天重复刷屏
- 🤖 **高质量 AI 摘要** - 直接由 Antigravity Agent 生成精准中文摘要与「本期看点」（已移除旧版智谱 GLM-4-Flash）
- 🗂️ **分类整理** - 按类别自动分组（AI · News, Politics, Technology, Business 等）
- 📈 **趋势追踪** - 保留 7 天历史记录，自动清理过期条目

## 🏗️ 工作流程（两阶段架构）

1. **抓取与去重 (`fetch`)**：每次只发一次 `bird news` 请求获取最新热门话题，自动完成：
   - 对比过去 48 小时（默认 4 期）的 `trending_history.json` 进行精确/模糊去重；
   - 过滤低讨论量短词噪声（默认 `MIN_POST_COUNT=1000`）；
   - 输出候选 JSON。默认不调用 `bird search`（`CONTEXT_TWEETS=0`），避免密集搜索请求触发 X 账号风控（真人验证 / 临时锁号）；如需开启可设置 `CONTEXT_TWEETS=3`，会逐条限速搜索。
2. **AI 语义去重与摘要（Antigravity Agent）**：读取候选 JSON 和近期已报道标题列表，剔除语义重复话题；完整新闻标题直接提炼摘要，短词热搜通过 `search_web` 联网核实真实热议事件后再写摘要，无法核实的直接剔除，宁缺毋滥。
3. **生成与发布 (`build` + `git push`)**：将 AI 增强后的 JSON 写入 HTML 摘要、更新 `trending_history.json`、生成 `trending.xml`，验证 XML 后提交推送到 GitHub。

## 🚀 本地配置与运行

### 前置要求

- Python 3.9+
- Node.js 22+ (`@steipete/bird` 要求)
- Antigravity CLI (`agy`)

### 安装与配置

```bash
# 1. 创建虚拟环境并安装 Python 依赖
uv venv .venv && source .venv/bin/activate
uv pip install -r requirements.txt

# 2. 安装 bird CLI
npm install

# 3. 配置 X (Twitter) Cookies
cp .env.example .env
# 编辑 .env 填入 TWITTER_AUTH_TOKEN 和 TWITTER_CT0
```

### 命令用法

```bash
# 阶段 1：抓取并去重，输出候选 JSON
.venv/bin/python fetch_trending.py fetch -o .tmp_raw.json

# 阶段 2：从 AI 增强后的 JSON 生成 RSS
.venv/bin/python fetch_trending.py build -i .tmp_enriched.json

# 备用：不带 AI 摘要的快速端到端运行
.venv/bin/python fetch_trending.py run

# 验证 RSS XML 格式
xmllint --noout trending.xml

# 运行单元测试
.venv/bin/python -m pytest test_fetch_trending.py -v
```

## ⏰ Antigravity CLI 定时调度

GitHub Actions 定时任务（`.github/workflows/update-rss.yml`）已停用，改为通过 Antigravity CLI 的 `/schedule`（cron: `0 6,18 * * *`，北京时间每天 06:00 与 18:00）自动触发执行。

## 📱 订阅 RSS

```
https://raw.githubusercontent.com/saury/xTrendingRSS/main/trending.xml
```

推荐阅读器：Reeder, NetNewsWire, Feedly, Inoreader

## 📁 项目文件

```
xTrendingRSS/
├── fetch_trending.py         # 主程序（fetch / build / run 子命令）
├── test_fetch_trending.py    # 单元测试套件
├── requirements.txt          # Python 依赖（feedgen, python-dotenv, pytest）
├── package.json              # Node.js 依赖（@steipete/bird）
├── .env.example              # 环境变量模板
├── .github/workflows/
│   ├── update-rss.yml        # 已停用定时触发（仅保留手动触发）
│   └── test-pr.yml           # PR 自动测试
├── trending.xml              # 生成的 RSS 订阅文件
└── trending_history.json     # 7 天历史记录（含已报道话题元数据用于去重）
```

## License

MIT License - 详见 [LICENSE](LICENSE)
