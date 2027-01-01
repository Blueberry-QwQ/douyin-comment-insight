# 抖音视频评论数据分析可视化系统

> **DOU · PULSE** —— 把评论区，读成一幅情绪地图。

一个从抖音公开视频页采集评论、完成清洗与算法分析、存入 SQLite，并以交互式 Web 看板呈现的课程设计项目。看板包含情绪光谱、时间脉搏、关键词星云、地域声量、评论时段节律、领域对比、视频矩阵、评论明细与 AI 洞察。

本仓库只保留可运行源代码、运行数据与 GitHub Pages 展示所需静态文件。课程报告、报告模板、报告源文件、个人提交材料和视频录制说明不在公开仓库中。

- GitHub：<https://github.com/Blueberry-QwQ/douyin-comment-insight>
- 公网展示：<https://blueberry-qwq.github.io/douyin-comment-insight/>（GitHub Pages 入口 + jsDelivr 静态资产加速）

## 项目解决什么问题

一条热门视频下面往往有几千条评论，人工逐条读很难快速判断：

- 评论主要在聊什么，有没有争议点；
- 情绪整体偏正向、负向还是分化；
- 不同内容领域、不同视频之间的讨论差异；
- 哪些评论值得进一步阅读和追踪。

系统把“采集 → 清洗 → 入库 → 分析 → 可视化 → AI 解读”串成可复现流水线，面向短视频运营、内容创作者和舆情观察场景。

## 当前数据快照

| 指标 | 结果 |
|---|---|
| 公开视频 | 57 个（9 个内容领域） |
| 一级评论 | 546 条 |
| 有效文本 | 478 条（87.5%） |
| 正向 / 中性 / 负向 | 258（47.3%）/ 245（44.9%）/ 43（7.9%） |
| 可见样本最活跃时段 | 18:00–19:00（47 条） |
| 主要领域 | 健身跟练 106 条、舞蹈艺术 103 条、科技AI 78 条、手工创意 68 条 |
| 自动化测试 | 30 个 pytest 用例全部通过 |
| 批量入库优化 | 546 行：1036.38 ms → 2.40 ms（约 433 倍） |
| 看板缓存优化 | 领域筛选重复响应：9.93 ms → 0.83 ms（约 12 倍） |

数据边界：匿名访问时每个视频最多显示 10 条一级评论；这里分析的是多视频、跨领域的“公开可见样本”，不是平台全量舆论，也不是对全部评论的随机抽样。

## 功能

### 数据采集

- 使用 Playwright 驱动本机 Edge，访问抖音公开视频详情页；
- 监听真实的 `/aweme/v1/web/comment/list/` 响应，按 cursor 翻页；
- 关闭登录营销弹窗、滚动评论区、在登录墙/`has_more=0` 处停止；
- 记录每页请求 cursor、响应 cursor、返回条数、`has_more`、`total` 到 `page_meta`；
- 保存视频标题、作者、发布时间、点赞/评论/分享/收藏总数，以及一级评论的正文、点赞、回复数、时间、IP 属地和匿名用户哈希；
- 不保存评论者昵称、头像和用户主页链接；原始 JSON 不提交到仓库。

### 清洗与算法分析

- Unicode 规范化、URL/@/平台表情 token/标点清洗，保留原文与表情 token；
- 可解释情感词典：否定/负面短语优先，正面短语，平台表情有限加权；无明确线索记为中性；
- SnowNLP 概率保留在数据库作为对照字段；
- jieba 分词 + 自定义停用词 + TF-IDF 关键词；
- 时间、小时、地域、领域、互动等聚合分析；
- 完成 TF-IDF + KMeans / LDA 主题聚类对照实验，并解释为何没有把不稳定的聚类当作主界面结论。

### Web 看板

- Python Flask 提供 JSON API；
- Vue 3 + ECharts 深色单页看板，支持响应式布局；
- 按内容领域、视频筛选；评论关键词搜索、情绪筛选、排序和分页；
- AI 洞察卡片：由后端统计与真实评论样本驱动，支持 OpenAI 兼容接口；无密钥时回退缓存；
- 提供 GitHub Pages 静态展示版；同一套前端通过静态适配器读取预计算数据包。

### 自定义采集任务（仅本地运行）

- 本地入口：启动后打开 <http://127.0.0.1:5000/collect>；
- 支持四种输入：单个视频链接/ID、多视频列表、博主主页系列、领域高赞候选；
- 博主和领域模式先给出候选视频，用户勾选确认后再采集；
- 后台排队执行，显示视频/评论进度、失败原因，支持取消；
- 每个任务写入独立 SQLite 数据库，不覆盖 57 个视频的基础快照；
- 支持“每视频点赞 Top N”和“全局最低点赞数”两种高赞筛选，看板可实时调整；
- 默认只采集一级评论，可选择尝试展开公开可见的楼中楼回复（默认关闭）；
- 新任务的 AI 摘要优先调用已配置的 OpenAI 兼容接口，失败或未配置时使用本地规则摘要；
- 领域候选基于已收录领域种子及其公开相关推荐：匿名抖音搜索页在测试环境会进入验证码中间页，项目不绕过该限制，因此候选池不是“全平台点赞排行榜”；
- 默认仅匿名公开访问，不包含登录态模式；任务数据保存在本地 `data/tasks/`，不提交到 Git。

### AI 洞察

- 缓存优先：当前展示由 DSH DeepSeek 模型离线生成并写入数据库的洞察；
- 配置 `.env` 后可点击“重新解读”在线调用 OpenAI 兼容 `/chat/completions`；
- 结构化 JSON：`headline / summary / key_findings / sentiment_insight / content_insight / recommendations / cautions / quotes`；
- 引用评论必须来自样本且按 cid 回查；调用失败回退缓存，不阻塞主看板。

## 数据与伦理边界

1. 只访问公开视频详情页，不登录、不绕过验证码/风控、不使用账号池；
2. 未登录时单个视频最多可见 10 条一级评论，本项目尊重该限制，通过多视频扩展样本；
3. 用户 ID 写入数据库前使用 SHA-256 截断哈希，不保存昵称、头像、个人主页；
4. 看板只展示评论文本与公开聚合信息，不做个体画像或追踪；
5. 样本不是随机抽样，也不代表全量评论；舞蹈/健身类偏多，美食/萌宠偏少；
6. 数据仅用于课程学习与研究，原始抓取缓存不提交到仓库。

## 快速开始

建议环境：Windows 10/11、Python 3.12、Microsoft Edge。

```powershell
cd douyin-comment-insight
python -m venv --system-site-packages .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 直接启动看板（仓库自带数据快照）
.\start_dashboard.cmd
# 或者
.\.venv\Scripts\python.exe app.py
```

打开 <http://127.0.0.1:5000> 查看看板；打开 <http://127.0.0.1:5000/collect> 使用本地自定义采集任务。

如需从头重建：

```powershell
# 1. 采集：已有 data/raw/videos/*.json 时会跳过
.\.venv\Scripts\python.exe scripts\crawl_douyin.py --ids-file data\seeds.txt

# 2. 清洗、分析并重建 SQLite（会自动写入 AI 洞察缓存）
.\.venv\Scripts\python.exe scripts\build_database.py

# 3. 重新生成静态展示页（docs/）
.\.venv\Scripts\python.exe scripts\build_static_site.py

# 4. 测试与优化基准
.\.venv\Scripts\python.exe -m pytest -q tests
.\.venv\Scripts\python.exe scripts\benchmark.py
```

> 爬虫依赖抖音页面与平台策略，后续可能因验证码或页面改版失效；仓库中的数据库与静态页使用已经采集并处理完成的快照。公网页面不会自动跟本地数据同步，更新后需要重新构建并发布。

查看 API：

```powershell
curl http://127.0.0.1:5000/api/health
curl http://127.0.0.1:5000/api/dashboard
curl "http://127.0.0.1:5000/api/comments?page=1&page_size=12&sort=latest"
curl http://127.0.0.1:5000/api/insights
```

## AI 重新生成配置

复制 `.env.example` 为 `.env`，填写 OpenAI 兼容接口：

```dotenv
AI_API_BASE=https://your-openai-compatible-endpoint/v1
AI_API_KEY=your-key
AI_MODEL=your-model
```

`app.py` 会读取环境变量，密钥不写入代码、数据库或前端。未配置时，页面仍可展示已缓存的 AI 洞察；点击“重新解读”会返回缓存并显示提示。

## 目录结构

```text
douyin-comment-insight/
├─ app.py                         Flask 应用与 JSON API
├─ start_dashboard.cmd            一键启动本地看板
├─ douyin_insight/                清洗、情感、关键词、AI、数据库模块
│  ├─ collector.py                匿名任务采集与候选检索
│  ├─ tasks.py                    任务队列、状态、取消与批次索引
│  ├─ domain_pool.py              领域种子与公开相关推荐候选池
│  ├─ task_analysis.py            单任务 SQLite 构建
│  └─ task_ai.py                  任务 AI 在线生成与规则降级
├─ scripts/
│  ├─ crawl_douyin.py             公开评论采集（匿名、分页）
│  ├─ build_database.py           清洗、分析、构建 SQLite
│  ├─ author_ai_insights.py       AI 洞察种子校验与生成
│  ├─ seed_ai_insights.py         写入 AI 洞察缓存
│  ├─ download_covers.py          下载封面
│  ├─ build_static_site.py        构建 docs/ 静态展示页
│  ├─ benchmark.py                优化基准
│  └─ show_evidence.py            展示采集与数据统计证据
├─ static/                        Vue 3 + ECharts 看板与本地 vendor
│  └─ collect/                    本地自定义采集任务页面
├─ data/                          种子、入选视频、AI 缓存、最终 SQLite
│  └─ tasks/                      本地任务索引与结果库（运行时生成，不提交）
├─ tests/                         pytest 测试
└─ docs/                          GitHub Pages 静态展示页构建产物
```

## 验证

- `pytest -q tests`：30 passed。
- 本地 Flask 与公网静态页面均用真实浏览器检查过：首屏 4 个 KPI、6 个图表、57 张视频卡片；领域筛选、评论搜索、负向筛选和分页正常。
- 公网静态资源使用提交版本固定，避免 CDN 缓存到新旧混杂的文件。

## License

代码用于课程学习。前端依赖 Vue、ECharts、echarts-wordcloud 的许可证文件位于 `static/vendor/`。采集的公开评论样本请勿用于商业用途或对个人进行再识别。
