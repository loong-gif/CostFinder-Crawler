# CostFinder 系统文档：数据管线、写入与监控

接 [CostFinders.md](../CostFinders.md)。

## 3. 数据管线

### 3.1 统一入口

全部数据处理经 `python scripts/promo_pipeline.py <command>` 运行，仓库不允许一次性脚本（pre-commit 钩子与 `tests/test_no_one_off_scripts.py` 检查）。Python 代码不直接写数据库。

| 阶段 | 命令 | 作用 |
| --- | --- | --- |
| 1 | `select-city`、`discover-businesses` → `register-businesses` | 选择下一个扫描城市，由 Google Maps 抓取服务发现城市里的诊所并登记 |
| 1–6 | `scheduled-discovery` | 在监控主机上推进定时发现批次，从商家发现到服务关联 |
| 2 | `topic-search` | 按主题搜索（例如 `botox price`）找出诊所与种子页面 |
| 2 | `discover-pages` → `review-pages` → `render-pages` | 由商家域名发现促销页与会员页，ego-lite 渲染核验后决定是否加入 |
| 3 | `crawl`、`recrawl-sources` | 自托管 Firecrawl 抓取到本地原始存储；为已有促销与会员来源生成重抓清单 |
| 4 | `visibility-manifest`、`extract-pages`、`upload-sheet-memberships` | 渲染核验内容并生成可见性清单；原始抓取 → `clinic_promotions` / `clinic_memberships`；写入上传表中已核验的会员计划 |
| 5 | `extract-offers` | `promotion_content` / `benefits` → Offer 与 Item |
| 6 | `link-services` | 识别服务，回填 `clinic_services` 与 `service_id` |
| 维护 | `merge-promotions`、`enforce-promotion-rules`、`correct-rows`、`split-offers`、`rename-items`、`delete-offer-shells`、`deactivate-expired` | 合并重复促销、停用违规促销、按修正清单启用或停用、拆分多服务 Offer、重写项目名、删除空壳 Offer、停用过期促销 |
| 监控 | `monitor`、`quality`、`qa-dashboard`、`batch-gate`、`crawl-schedule`、`crawl-record` | 优惠变化同步、数据质量审计、QA 看板、批次闸门、抓取排期 |
| 运维 | `run-task`、`notify-run`、`failure-dispatch`、`pending-sql`、`read-snapshot`、`state-docs-import`、`state-retention`、`egress-proxy`、`deploy-firecrawl-monitor`、`service-access`、`sync-host-env`、`sync-host-code` | 定时任务记录、通知、失败分派、待执行 SQL、只读快照、记录文件导入状态库、历史清理、出网分流、部署、主机密钥与代码同步 |

### 3.2 商家发现与登记

- 抓取服务：google-maps-scraper，运行在监控主机 8081 端口。
- 过滤线（`config/discovery_filters.py`）：`review_count >= 50`、`score >= 4.0`、必须有官网。首次发现即达标直接登记；低于线后上升的需连续两次达标。现有低于线的商家只标记不删除。
- 登记动作（insert / promote / link / refresh）按 `google_place_id` 判重，重复执行不会重复登记。同一网站对应多家商家时按街道地址匹配，并要求城市一致；仍无法判定的地点下一轮重新判定。登记与主题搜索都按 `config/discovery_filters.py` 中的 Google Maps 类别精确词典（`NON_CLINIC_CATEGORIES`）排除非诊所地点，多个类别以第一个类别为准；已有商家遇到该类别只标记不删除。
- 城市调度：已覆盖城市按商家数量每 14 至 60 天重新发现一次；新城市每周最多选一个，试点达标商家不少于 15 家才转为活跃城市。
- 主题搜索批次（`scheduled-discovery topic`）：先在 Google Maps 发现城市地点，再运行主题搜索，只登记搜索命中网站的诊所，不设评论数门槛。
- 坐标区域批次（`scheduled-discovery area`）：按中心坐标与半径在区域内铺一组 Google Maps 搜索中心点，按地点坐标与中心的距离截掉半径以外的地点，按过滤线登记；主题批次给出 `--center` 时同样按距离匹配（`docs/crawl_scheduling.md`）。

### 3.3 页面发现

1. 自托管 Firecrawl `/v2/map` 取站点链接，只返回首页时用首页渲染后的链接补充。
2. 按 URL 路径整词词典（`utils/promo_page_discovery.py` 的 `path_kind`：special、promo、offer、deal、package、membership、black-friday、pricing 等）挑出候选页并定下种类（促销 / 会员 / 价目），排除博客、标签、资源文件、语言重复页、条款页与已入库页面。站内搜索命中的同站页面全部作为候选。
3. 抓取候选页后每页问决策模型一次「页面是否写了促销」（整页 markdown 一个问题）；会员页写了月费、价目页写了单价也算有效。证据行是写了金额或百分比的行，其中的数字必须出现在按 HTML 与 CSS 计算出的可见文本中；写了促销却没有金额的页面（买赠）交给渲染核验。
4. 促销或会员页本身没有任何金额时，沿正文区域的促销链接再抓一层（`--hops 1`）。
5. 页面标题与路径共同指向其他城市时，审核与抽取都排除该页面。

### 3.4 抓取

- 全部抓取使用监控主机上的自托管 Firecrawl。监控主机运行 WSL1，Firecrawl 内的浏览器引擎不可用，只使用 fastMode 抓取、`/v2/map` 与 `/v1/search`。
- fastMode 失败、状态码 ≥ 400、正文为空或拿到拦截页时，改用 ego-lite（Windows 版 Chromium）抓取。拦截页不能证明优惠下架，只有 404/410 或明确下架才停用。
- 出网分流：部分网站在网络层丢弃监控主机的连接。抓取发现 443 端口连不上时，把主域名加入名单，经本机 mihomo 代理改走 Apify 美国住宅代理再抓一次。Firecrawl、监控任务与 ego-lite（经 Chromium PAC 策略）共用同一份名单（`utils/egress_proxy.py`）。
- 每次抓取使用新的原始数据目录，抽取只读取本次抓取结果。
- 发现批次只请求一次 Firecrawl：页面发现按页面抽取的请求抓取（正文 markdown 加 rawHtml），结果存在 `pages/scrapes/`；抓取阶段直接用这份结果补条款页、全站横幅与 OCR，原始记录沿用页面发现的抓取时间作为证据时间。结果超过证据时长一半（12 小时）时重新抓取，证据过期退回抓取阶段时同样重新抓取（`utils/discovery_scrapes.py`）。

### 3.5 可见性证据

只有用户在页面上能看到的内容才能写入。可见性证据只有两种来源：

- 爬虫 HTML（`crawler_html_filtered`）：`rawHtml` 连同页面样式表按 1440px 宽度的层叠规则计算可见性（`utils/crawler_visibility.py`）。正文足够、样式表齐全、规则都能判定、没有轮播与疑似促销图片、每条价格事实都在可见文本里时，页面只用爬虫内容处理，不渲染。
- ego-lite 渲染（`browser_render`）：对文本节点检查布局矩形与祖先的 `display`、`visibility`、`opacity`；正常点开 Show More、标签页、下拉菜单与通知卡片，交互后可见即算可见。每次渲染只截一张整页图，OCR 图块从中裁切。

图片里的促销与会员权益由监控主机上的 PaddleOCR 服务（PP-OCRv6，8082 端口）识别，只出现在图片中的内容记为 `image_only` 并保留图片地址与识别文本。未经过滤的 Markdown 与 LLM 判断不算可见性证据。页面状态分为 `visible_match`、`image_only`、`not_visible`、`page_not_accessible`；页面打不开时不判定为内容消失。

### 3.6 抽取

- `extract-pages`：先判定页面类型，促销页写 `clinic_promotions`，会员页只写 `clinic_memberships`。促销内容保留完整、可见的优惠卡片及其条款；会员权益与页面权益清单逐项比对。顺着卡片上的条款链接取得条款段落，作为该卡片的补充证据。只在促销中心页写入导航栏或通知区的全站横幅优惠，去重后保留一条。页面消失或促销移除时停用对应行，未见到的权益清为 `NULL`。
- `extract-offers`：从 `promotion_content` 或 `benefits` 抽取 Offer 与 Item。抽取模型（Gemini，由 `LLM_MODEL` 配置；达到月度支出上限后使用 CPA 备用模型）只负责切分卡片与匹配服务；百分比、单价、数量、日期、新客标志、条件由代码从卡片与条款原文确定性提取，保证同一输入两次运行结果相同。内容变化时重新抽取，按指纹唯一匹配的 Offer 保留原 ID 与已有的有效服务关联。完全重复的 Offer 保留最小 ID；金额矛盾时以页面标价为准；唯一匹配到的未激活 Offer 重新激活。
- `link-services`：确定性规则与决策模型的枚举选择共同决定服务关联。页面没写品牌的通用项目保持通用服务（例如 Neurotoxin），枚举中没有对应值的项目保持未关联。关联不一致的项目交给 `relink`，不进入人工审查。
- 校验失败只拒绝该页面，不拒绝整个计划。

### 3.7 决策模型

关于含义的判断（这段文字是什么 Offer、这个名称是不是服务名、页面是促销页还是文章、价格是不是促销价）交给 StartLux Decision 27B AutoThink（经 Bamboo Relay 调用），不使用关键词或 URL 词的正则。StartLux 请求失败或回答缺少必需字段时，同一进程之后的请求改由 Gemini Decision 1 回答，两者都失败时命令终止。

| 模块 | 判断内容 |
| --- | --- |
| `utils/decision_questions.py` | Offer 类型（咨询、会员费、零售产品、礼品卡、片段、纯赠品等）、条款段落、item 名称、卡片条件、新客与会员限制、单个价格是否为优惠价 |
| `utils/page_decisions.py` | 页面类型、价格行是否指向服务、其他城市或分店的页面、模板文字与识别乱码、搜索结果是否为本诊所优惠 |
| `utils/service_decisions.py` | 词典之外的服务类别、未写品牌的注射项目、枚举之外的设备、会员承诺期 |
| `utils/price_decisions.py` | 价格角色（常规、促销、会员、起价、套餐总价、市场均价）、图片种类、页面是否写明促销、不带货币符号的数字是否为价格 |

回答按（模型、状态文本、问题）缓存在状态库，同一内容重复处理时判断不变。价格、日期、单位的格式解析，结构检查，精确词典，可见性检查以及与数据库一致的 blanket 与折扣证据模式仍用确定性代码。

---

## 4. 写入与数据库保护

### 4.1 两步写入

1. `plan`：生成只读快照查询 `read.sql`，由 Supabase CLI（本机）或 Management API 只读端点（监控主机）执行，加载时逐表核对行数，再生成 `plan.json`。
2. `apply-sql --plan`：把计划渲染为单个 DO 块，经 Supabase MCP 执行：
   - 锁定相关行，核对计划生成时的每一行全部列与 `updated_at` 未变化；
   - 写入（Offer 先未激活插入，Item 写完后激活），每条 DML 影响行数恰为 1；
   - 写后核对请求字段、派生优惠、价格不变量、来源归属与 blanket 规则。

任一核对失败整体回滚，不存在部分写入。写入一律按身份键 upsert，禁止清空后写回。

### 4.2 监控主机的待执行 SQL

```mermaid
sequenceDiagram
  participant H as 监控主机
  participant M as 本机 Mac（launchd 每 5 分钟）
  participant DB as Supabase（经 MCP）
  H->>H: 冻结计划渲染为 DO 块，写入 state/pending_sql/
  M->>H: ssh 拉取待执行文件
  M->>DB: 每个文件一个事务：已执行检查 + DO 块 + 批次闸门 B–J + 登记行
  alt 执行成功
    M->>H: 文件移入 applied/
  else 核对失败
    M->>H: 文件移入 rejected/，事件重新规划
  end
```

- 监控主机不持有写权限，只生成 SQL；写入只在本机经钥匙串中的可写令牌执行（`pending-sql --apply`）。
- 依据页面内容的写入要求证据不超过 24 小时，否则 raise `evidence_expired`；批次闸门 B–J 在同一事务内对本次改动的 Offer 运行，有违规整体回滚。
- 同一文件同一内容已有登记行时不再执行，中途终止后重新运行与一次完整运行结果相同。
- 自托管 Firecrawl 故障期间生成的文件不执行。

### 4.3 数据库硬约束

被拒绝的写入说明计划有误：修正计划，不放宽触发器。

| 约束 | 实现 |
| --- | --- |
| 促销与会员身份键 | 唯一索引 `uq_clinic_promotions_business_source_key`、`uq_clinic_memberships_business_source_name` |
| hub 合并、标题非空、过期活动、价目页折扣证据 | 触发器 `trg_guard_clinic_promotion` |
| 过期促销停用 | `fn_deactivate_expired_promotions()`，下游 Offer 由 `trg_cascade_promotion_active_to_offers` 停用 |
| blanket 优惠不关联具体服务 | `trg_guard_blanket_offer_item`、`trg_guard_blanket_offer_master` |
| 内容不含链接 | `trg_guard_promotion_content_links`、`trg_guard_membership_content_links` |
| 只允许 upsert | 禁止 TRUNCATE；单条语句删除超过 50 行即报错 |
| 不新增表和列 | DDL 前后比较 public 下的表数与列数 |
| `is_offer_extracted` 派生 | `trg_derive_is_offer_extracted`、`trg_sync_is_offer_extracted` |
| Offer 激活条件 | `prevent_incomplete_offer_activation`（见 2.12） |
| 价格与来源约束 | CHECK：价格非负、优惠价不高于常规价、百分比范围、来源互斥、会员一致性、有效 Offer 必须有折扣 |
| 有效 Offer 去重 | 唯一索引 `idx_promo_offer_active_fingerprint` |

### 4.4 批次闸门

`promo_pipeline.py batch-gate` 只读运行全部检查；B–J 同时作为每个待执行 SQL 的写前检查。登记在 `gate_retained.json` 的保留行带有记录的理由。

| 检查 | 含义 |
| --- | --- |
| A | public 下存在 `qa_*`、`bak_*`、`*backup*` 临时表 |
| B | 有效 Offer 的原文含 `(est.)` |
| C | 有效 blanket 优惠关联了具体服务（同类别内的折扣除外） |
| D | 同一商家同一来源下重复的 blanket 原文 |
| E | `discount_price` 在原文中找不到依据（原文总价、总价 ÷ 数量、按百分比或金额推算、`per_unit` 的单价都不相符） |
| F | 原文写 `from $X` 但 `price_model` 不是 `from` |
| G | `total` Offer 写明固定数量 N ≥ 2，但没有 Item 交付 N（门槛表述、剂量范围、买赠除外） |
| H | 会员 Offer 的来源标出非会员价，但 `regular_price` 缺失或不高于优惠价 |
| I | 没有 Item 的 Offer（有效的一律报出，未激活超过 24 小时的报出） |
| J | 有效的非套餐 Offer 含多个 Item，或单个 Item 读起来是未拆分的 `A, B or C` 列表 |

---

## 5. 监控与自动维护

### 5.1 优惠监控

- 监控队列每次运行由 `clinic_promotions` 与 `clinic_memberships` 的 `source_url` 动态生成，每桶 50 页，页面不换桶（换桶会丢失 Firecrawl 的基线）。
- 页面是否变化只由自托管 Firecrawl 的 `/v2/monitor` 判定：每天 UTC 06:00 检查全部页面，正文有差异时由判定模型对照目标（促销、价格、折扣、单位数、会员费与权益、活动日期；忽略导航、倒计时、评价、博客）判断变化是否有意义。官方自托管版本不支持这一功能，项目在官方镜像上打补丁（`infra/firecrawl/`）。
- 周日 00:30（太平洋时间）的主任务抓取并处理判定为有意义变化的页面；新出现的页面只建立基线。Firecrawl 抓不到的页面（约 3%）每 7 天由项目自己的抓取处理一次。
- 只渲染需要处理的页面；已处理过的页面只在页面变化或满 7 天时再处理。
- 小时重试任务只回抓最近失败的页面，两个入口共用 `.monitor.lock`。

### 5.2 自动处理

AI 能依据证据确认的事项自动处理，人工审查只保留三类：身份证据无法判定、跨域跳到第三方、人工保护。

- 失败分类：站点一侧的失败（抓取失败、页面无法访问）按天计数；流水线自身的问题从不移出监控。
- 基础设施故障：抓取前检查 ego-lite、OCR 服务、Firecrawl 与 mihomo，任一失败则本轮记为基础设施故障；上一次成功的页面有 30% 以上因同一原因失败时，该原因同样记为基础设施故障，不计入任何来源的天数。
- 站点失败满 14 天时移出监控，30 天后复查，成功即恢复。
- 审查事件在来源下一次抓取成功后用新证据重新处理；仍属三类人工审查的存档为「等待人工决定」，不再需要的存档为「已解决」。
- 每个动作只追加记录，运行报告与飞书通知汇总移出、恢复、复查未恢复、等待人工决定、已解决与基础设施故障的数量。

### 5.3 数据质量任务

每天上海时间 09:00 依次运行 `deactivate-expired` 和 `quality --management-api --recheck`（只读审计，定向重抓到期、缺权益与超过 7 天未核验的来源），任一步失败即停止并通知。

### 5.4 运行记录

监控主机的任务都经 `run-task` 运行。运行、输出、报告与监控记录（事件、证据、每个事件的计划与可见性结果、批次阶段）存入本地 SQLite 库 `state/costfinder.db`，不再写日志或报告文件。WSL1 上 SQLite 自带的锁会损坏库，所有读写经 `utils/state_db` 加 flock 排他锁并使用 `unix-none` VFS。

`run-task` 按任务限制运行时间，超时后结束整个进程组，退出码记为 124：

| 任务 | 时间 | 上限 |
| --- | --- | --- |
| `full_monitor` | 每周日太平洋时间 00:30 | 120 分钟 |
| `failure_retry` | 每小时 41 分 | 45 分钟 |
| `data_quality` | 每天 UTC 01:05 | 120 分钟 |
| `state_retention` | 每小时 20 分触发，每天完成一次 | 30 分钟 |
| `scheduled_discovery` | 每 5 分钟 | 2 小时 |
| `crawl_due` | 每天太平洋时间 03:30 | 30 分钟 |
| `services` | 登录时 | 20 分钟 |
| `ocr_service` | 常驻，每 5 分钟检查进程 | 无 |

历史文件由独立任务 `CostFinderStateRetention` 按 `docs/monitor_state_retention.md` 的规则清理。
