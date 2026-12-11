# 抓取调度（新城市 / 老商户刷新 / 老城市增量发现）

状态全部在文件中（`state/crawl_schedule/`，可用 `COSTFINDER_CRAWL_STATE_DIR` 覆盖，已 gitignore），
**不新增任何数据库表、列或 migration**。原始抓取响应同样落在本地 `state/raw/`（`utils/raw_file_store.py`），
因为生产库没有 `firecrawl_scrape_raw` / `firecrawl_search_raw`。

| 文件 | 内容 |
| --- | --- |
| `schedule.json` | 以 `business_id` 为键：`tier`、`interval_days`、`last_crawled_at`、`next_crawl_at`、`consecutive_failures`、`pinned` 等 |
| `cities.json` | 以 `城市\|州` 为键：`status`(candidate/onboarding/active)、发现间隔、`parked_until` |
| `candidates.json` | 以 `google_place_id` 为键：低于过滤线的候选，用于识别越线 |
| `due.json` | `crawl_scheduler.py plan --apply` 生成的到期商户、URL 与上次抓取时间 |

## 命令

```bash
python scripts/promo_pipeline.py crawl-schedule plan [--cap N] [--apply]   # 补种新商家与城市，列出今天到期的商户与 URL、到期城市
python scripts/promo_pipeline.py crawl-schedule record --results r.json [--apply]  # 回写抓取结果并调整 tier
python scripts/promo_pipeline.py discover-businesses --due [--max-cities N]  # 到期城市重新发现并登记
python scripts/promo_pipeline.py discover-businesses --city C --state S --out places.json
python scripts/promo_pipeline.py register-businesses --input places.json [--city C --state S]
python scripts/promo_pipeline.py select-city add|pick|pilot ...  # 新城市队列
python scripts/crawl_report.py                                  # 汇总
```

读库一律走 read-sql + read-snapshot：命令把只读查询写入 `output/pipeline/<命令>/<UTC 时间戳>/read.sql`，
用 Supabase CLI（`--linked`）执行得到 `snapshot.json`；也可用 `--snapshot` 指定已有快照。

- `crawl-schedule plan` 每次运行先把 `schedule.json` / `cities.json` 里还没有的商家和城市补种进去
  （`utils/crawl_schedule_seed.py`），新登记的商家在 apply.sql 执行后的下一次运行自动进入调度。
- `discover-businesses --due` 按 `cities.json` 选出到期的 active 城市（从未发现过的优先，每次最多 `--max-cities`），
  逐城抓取并立即登记；没有 `GMAPS_SCRAPER_URL` 时命令自己建立到抓取服务的 SSH 隧道。
- `register-businesses` 的动作（insert / promote / link / refresh）由过滤线判定、全部渲染；apply.sql 每条语句按
  `google_place_id` 判重，重复执行同一批地点不会重复登记。同一网站对应多家既有商家时按街道地址匹配；
  仍无法判定的地点写入运行目录的 `ambiguous.json`，候选标 `match_status=ambiguous`，下一轮发现时重新判定。
  apply.sql 经 Supabase MCP 执行；不删除、不降级已有商户。
- `select-city pick` 直接把选中的城市标为 onboarding；`select-city pilot CITY STATE` 从 `candidates.json`
  统计该城市通过过滤线且有网站的地点数，决定转 active 或搁置。

## 规则

- Tier：A 15 天（有活跃促销或会员）、B 30 天、C 90 天、D 连续失败 3 次后指数退避（上限 180 天）。
  变化升一档，连续 3 次无变化降一档；`pinned` 不调整；促销临近结束时不降档。下次抓取加 ±3 天抖动。
- 城市重新发现：商户 ≥25 家 14 天，≤4 家 60 天，其余 30 天。
- 过滤线在 `config/discovery_filters.py`（`review_count >= 50`、`score >= 4.0`、需有 website；已于 2026-10-15 由用户确认。现有低于线的商户只标记不删除）。
  首次发现即达标的新商户直接插入；低于线后上升的需连续 2 次达标才晋升。
- 新城市：每周一个，最多 2 个同时 onboarding；评分 = 3×同州活跃城市数(上限 5) + 2×注册用户数 + 预期供给/10 − 5×失败试点；
  试点达标商户 ≥15 才转 active，否则搁置 90 天。
- 主监控的页面队列由 `clinic_promotions` / `clinic_memberships` 的 source_url 动态生成，见 `docs/monitor_price_sync.md`「监控队列」；
  页面每天由 Firecrawl 监控检查，判定有意义变化的页面才抓取处理（同一文档「页面变化由 Firecrawl 监控判定」）。

## 服务器部署（2026-10-15）

代码更新统一用 `deploy_monitor_price_sync.py`，部署不改动 `state/` 里的控制文件。`crawl-schedule plan` 读库走
read-snapshot，服务器上需要已登录并 `supabase link` 到生产项目的 Supabase CLI（`supabase/.temp/project-ref`）。

## 到期抓取闭环

```bash
python scripts/promo_pipeline.py crawl-schedule plan --apply --monitor-state-dir state   # 生成 due.json，同步 crawl 监控
python scripts/promo_pipeline.py crawl-record --due state/crawl_schedule/due.json --monitor-state-dir state \
    --out state/crawl_schedule/results.json
python scripts/promo_pipeline.py crawl-schedule record --results state/crawl_schedule/results.json --apply
```

- 页面不再由本任务抓取。全部排期商户中不在监控队列里的页面（官网、服务页）放进 Firecrawl 监控 `costfinder:crawl_NN`
  （每桶 50 页，桶的划分与监控队列一样保持稳定，`utils/monitor_queue.assign_buckets`），与监控队列的监控一起每天
  UTC 06:00 检查；页面因此在商户到期之前就有基线。
- `crawl-record` 与主监控共用 `state/firecrawl_monitors.json`，通过 `utils/monitor_changes.collect` 读取新增检查。
  到期商户有页面最新检查成功即 `ok`，全部失败为 `ok=false`；上次抓取后 Firecrawl 判定有意义的变化即 `changed`。
  尚无检查记录的商户留到下次。
- `record` 之后 `next_crawl_at` 才会推进。

## 服务器上的运行（2026-10-15 起）

- 主机 `72.52.161.65`（SSH 别名 `firecrawl`，WSL Ubuntu），目录 `/home/loong/costfinder_monitor`。
- Windows 任务 `CostFinderCrawlDue`：每天 03:30（服务器太平洋时间）运行部署目录的 `run_crawl_due.sh`，它经 `run-task --task crawl_due`
  执行 `scripts/run_crawl_due.sh`，运行与输出记入 `state/costfinder.db`（见 `docs/monitor_run_records.md`）。
  流程：`crawl-schedule plan --apply --cap 30`（同步 crawl 监控）→ `crawl-record` → `crawl-schedule record --apply`。
  单次上限用环境变量 `CRAWL_DUE_CAP` 调整。
- 该任务只更新 `state/crawl_schedule/` 与 Firecrawl 的 crawl 监控，不会写数据库。
- 停用：`schtasks /delete /tn CostFinderCrawlDue /f`。
- 抓取服务（google-maps-scraper v1.18.1）在 Firecrawl 服务器 `72.52.161.65` 上，监听 `0.0.0.0:8081`（本机经 Tailscale 访问），
  Windows 任务 `CostFinderGmapsScraper`（登录时启动，程序与日志在 `C:\Users\loong\gmaps-scraper\`）。服务器直连谷歌，
  不需要代理。`discover-businesses` 与 `topic-search` 直接调用 `utils.service_endpoints` 中的地址（`http://100.66.84.101:8081`，服务器的 Tailscale 地址）。

### 城市发现和处理

- `CostFinderScheduledDiscovery` 从服务器当地时间 04:30 起每 5 分钟运行；每天处理最多 5 个到期活跃城市，其余运行恢复未完成的批次。
- 批次保存在 `/home/loong/costfinder_monitor/state/scheduled_discovery/<UTC时间戳>/`，包括发现结果、页面决策、原始抓取、快照及处理计划；批次阶段（`state.json`）是 `state/costfinder.db` 的记录（`documents` 表），
每次运行与输出记入同一个库（任务 `scheduled_discovery`）。
- 登记、页面抽取、offer 抽取和服务关联生成的 SQL 经 `state/pending_sql/` 交给本机，审阅计划后执行（`docs/monitor_pending_sql.md`）。待核验页面留在批次中继续处理。
- 页面标题与路径共同明确指向其他城市时，审核和抽取都会排除该页面；每次重新抓取使用新的原始数据目录，抽取只读取本次抓取结果。
- 任务使用 `state/scheduled_discovery/.lock` 避免重复运行（上一轮仍在运行时以 0 退出），城市调度状态与到期抓取共用 `state/crawl_schedule/.lock`。一轮运行最多同时推进 3 个批次（`MAX_PARALLEL_BATCHES`），各在独立进程组中运行，输出每行带 `[批次名]` 前缀；登记阶段的批次改动商家主表，同一时间只推进一个，登记完成后批次交回调度，此后只与改动同一家商家的批次互相等待（`run_parallel`）。每个批次一次推进最多 40 分钟，超时的批次记为本次失败，下次从它所在的阶段继续；剩余时间不足 40 分钟时本轮不再开始批次（`docs/monitor_run_records.md`「运行上限」）。调度器完整运行即以 0 退出，批次失败见「批次暂停」。中断后重新启动同一任务即可恢复；不得手动移动待执行 SQL 充当执行确认。
- 主题搜索批次：本机运行一条命令，在服务器上建立批次并立即启动 `CostFinderScheduledDiscovery`，之后与城市批次一样由定时任务推进到完成：

  ```bash
  python scripts/promo_pipeline.py scheduled-discovery topic --city Irvine --state CA     # --city/--query 可重复
  ```

  默认查询不带地区（`botox price`、`botox specials`、`botox promotion`），每条取搜索允许的上限 100 条结果；查询模板含 `{area}` 时必须给 `--area`。
  登记阶段先在 Google Maps 发现每个 `--city` 的地点，再运行主题搜索（结果与缓存在批次的 `topic/`），只登记对上搜索命中网站的诊所，不设评论数门槛（评分与网站门槛不变）；`discover-pages` 带 `--seeds topic/seeds.json`。主题批次不占每天 5 个城市的名额，也不改变城市的下次发现时间。
  搜索服务不可用时自托管 Firecrawl 只返回空结果：主题搜索遇到空结果用探测查询区分，探测查询也为空即报错终止该批次，下一次定时运行重试。
  命令每 5 分钟打印批次阶段与已生成的 SQL 文件（文件名以批次名开头，状态为 waiting / applied / rejected），批次有失败记录时同时打印 `failure` 与 `paused`；批次完成或暂停时退出；`--no-follow` 建立批次后即退出，`scheduled-discovery status <批次> [--follow]` 随时查看。
  给 `--center LAT,LON --radius-miles R --lookup-city <区域名>` 时（不带 `--city`），目标区域按坐标发现、按距离匹配，见下一条。
- 坐标区域批次：按中心坐标与半径发现区域内的诊所，与主题批次一样由命令建立、由定时任务推进到完成：

  ```bash
  python scripts/promo_pipeline.py scheduled-discovery area --name "Woodland Hills" --state CA \
      --center 34.1683,-118.6059 --radius-miles 10
  ```

  抓取服务普通模式下坐标只决定地图中心（`/@lat,lon,zoomz`），结果按相关度向外排列，不按距离截断；每个关键词的列表也有上限。
  因此区域内按 `--spacing-km`（默认 5）铺方格中心点，只保留半径以内的点；每个中心点以 `--zoom`（默认 14）搜索
  `med spa`、`aesthetic clinic`、`botox`（`--keyword` 可重复替换），结果存入批次的 `area_places/`，一次推进超时后从下一个中心点继续。
  合并去重后按地点坐标与区域中心的距离（haversine）截掉半径以外的地点，按过滤线登记（与城市批次相同），之后的页面发现到服务关联与城市批次相同。
  区域批次不占每天 5 个城市的名额，也不改变任何城市的下次发现时间；区域里第一次出现商家的城市由 `crawl-schedule plan` 补种为活跃城市，按各自的周期重新发现。
- 主模型达到月度支出上限，或返回 HTTP 402 预付费耗尽后，本次进程使用 CPA 备用模型（`gpt-6-luna`）；服务器缺少 `CPA_API_KEY` 时，可运行 `python scripts/deploy_monitor_price_sync.py --sync-cpa-key`，从本机 `.env` 经 SSH 标准输入同步该项，服务器已有不同值时终止。

### 分页面 SQL

`utils/discovery_sql.py`。pages、offers、link、activate 阶段的 `apply-sql` 写出 `<plan 目录>/apply/<页面键>.sql`，
每个文件是一个独立事务：pages、offers、activate 按来源页面分组，link 按商家分组。队列文件名为
`<批次名>_<阶段>_<轮次>_<尝试>_<页面键>.sql`，批次状态的 `pending` 记录 `{文件名: SQL 路径}`，缺失的文件重新入队。
文件全部执行或拒绝后结算：

| 结果 | 下一步 |
| --- | --- |
| 全部执行 | 进入下一阶段 |
| 任一文件 `evidence_expired` | 回到 crawl 阶段重新抓取，再规划 |
| 其他拒绝 | 本阶段按新快照重新规划；已执行的页面得到 unchanged 或不再被选中 |

pages 阶段规划之前核对本次抓取（`raw_dir`）中最早的成功抓取：已超过 24 小时证据时长时不再规划，直接回到 crawl 阶段
重新抓取（`discovery_sql.crawl_expired`）。以审阅理由 `review_rejected` 拒绝证据过期的页面文件后，批次由此重新抓取。

内容类拒绝（`db_rejection.is_content_rejection`，含审阅不通过 `review_rejected`）按文件头的 plan sha256（只覆盖
SQL 正文）连同部署版本与错误原文记入批次状态的 `blocked`。同一部署版本上重新规划出的相同正文不入队，写一条
`discovery_page_rejection` 记录；没有可入队的文件时进入下一阶段。部署新版本后相同正文重新入队。

### 批次暂停

`utils/discovery_failures.py`。批次进程与子命令把异常写入报告文件（`utils/failure_report`），批次进程结束后调度器更新
批次状态的 `failure`（原因、位置、阶段、次数、是否外部故障、部署版本等）；成功时删除。

- 原因与位置：超时为 `batch_timeout` 与阶段；否则取子命令的异常（只有 `CalledProcessError` 时位置后附阶段）；
  没有异常报告时为 `exit_<退出码>` 与阶段。
- 原因、位置、部署版本都与上次相同时次数加一，否则从 1 开始。
- 次数达到 2 即暂停：跳过该批次并打印 `discovery_batches_paused`（本轮失败的批次打印 `discovery_batches_failed`），
  写入失败分派请求（键 `batch_paused <原因> <位置> <部署版本>`，相同键只有一条）。部署新版本后自动恢复。
- 外部故障（网络异常、请求服务失败、`monitor_review_policy.TRANSIENT` 中的原因）暂停满 1 小时放行一次试探：
  成功即清除 `failure`，失败再暂停 1 小时。
- 有未暂停的登记阶段批次，或暂停中的城市登记批次时，不建立新城市批次；暂停的主题批次与坐标区域批次不阻止新城市。

## 用自部署 Firecrawl Map 发现新促销页 / 会员页

```bash
python scripts/promo_pipeline.py discover-pages --city "Newport Beach" --limit 15 --workers 3 \
    --batch-dir state/discovery/newport_beach     # 或 --business-id N（可重复）
```

流程（`utils/page_discovery_run.py` + `utils/promo_page_discovery.py`，经只读快照读取数据库，结果写入批次目录的 `discovered.json`）：

1. `POST {FIRECRAWL_SELF_HOSTED_API_URL}/v1/map` 取站点链接；只返回首页时用首页渲染后的链接兜底。
2. 路径按**整词**匹配（special/promo/offer/deal/discount/package/membership/vip/rewards/black-friday/
   pricing 等，`ideal` 不会命中 `deal`），同站、非博客/标签/资源文件，`/es/` 等语言重复页去重，
   并排除监控列表与库里已有证据 URL 的页面。
3. 抓取候选页（正文 markdown + rawHtml），每页问决策模型一次「页面是否写了促销」（整页 markdown 一个问题）；
   免费咨询不算。会员页（URL 种类）写了月费、价目页写了单价也算有效。证据行是金额在 5–20000 美元或带百分比的行。
4. 证据行的数字必须出现在按页面 HTML 与 CSS 计算出的可见文本里（`utils/crawler_visibility.py`）；
   样式表取不到、CSS 无法判定、文本过少或脚本过重的页面，以及写了促销却没有任何金额的页面（买赠）标 `needs_review`，不直接算有效。

输出每页的 `status`：`valid` / `needs_review` / `rejected` / `scrape_failed`，
附 `kind`（promotion / membership / pricing）和证据行。不会自动写入监控列表或数据库。

### 促销中心页的下一跳（`--hops 1`，默认开启）

候选页被拒绝的原因是"页面本身没有折扣或价格"，且路径属于促销或会员类时，视为中心页。此时只取该页
**正文区域**（排除 header、nav、footer、aside、form）里的同站链接，再往下抓一跳并用同样的校验：

- 只跟路径里带促销或会员词的链接（special/promo/offer/deal/package/reward/membership/black-friday 等；
  `specialty`、`specialist` 不算）；泛化的 `/collections/*`、`/treatments/*`、博客、语言重复页、
  已监控或已入库的页面都不跟。
- `--max-hop-links`（默认 8）限制每个中心页跟几个链接，`--max-pages`（默认 24）限制每家商户总抓取页数。
- 结果里每页带 `hop`（0 或 1）和 `via`（来自哪个中心页）；汇总里有 `hub_pages`、`hop_pages`、`hop_valid`。
- `--hops 0` 关闭。

实测（Newport Beach 15 家、Oklahoma City 25 家）：共识别 41 个中心页，但没有一个中心页的正文里带
促销词链接，下一跳抓取为 0 页、新增有效页 0 个。原因：这些中心页要么是积分计划、活动报名、条款这类不含价格的
说明页，要么站点 Map 已经把子页面直接列出（作为顶层候选被校验），所以下一跳是冗余的；它主要对"Map 只返回首页、
靠首页链接兜底"的站点有意义。服务端内容里本来没有价格的页面（如 BioRevive 的 `/pages/deals`，等待渲染后
内容不变）下一跳也取不到价格。

已知限制：JS 渲染或屏蔽爬虫的站点 map 只返回首页，靠首页链接兜底，仍可能漏。

## 主题搜索、发现与抽取规则

- Google Maps scraper 的响应头不带 charset，结果按 UTF-8 解码（按 ISO-8859-1 解码会把 Aère 变成乱码，`utils/gmaps_scraper_client.py`）。
- 按网站链接已有商家时，城市也必须一致；同一网站、不同城市的是连锁品牌的另一家分店。
- 路径含 `terms` 的条款页（例如 `offer-terms`）不作为促销来源（`utils/promo_page_discovery.py`）。
- 抓取结果里没有可用标题时，由 ego-lite 渲染页面取 `<title>` → og:title → 第一个 `<h1>`（`utils/page_title.py`、`utils.ego_browser.fetch_page_title`）。
- 可见性核验（`scripts/render_review_deep.js`）只按 PC 屏幕宽度 1440 渲染，与监控相同。
- 会员方案的来源清单写明只在某个地点提供（「Offered in Denver only」），且该地点不是本商家所在城市时，不写给本商家
  （理由 `membership_offered_only_elsewhere`，`utils/page_extraction_memberships.py`）。
- 单价 offer 在服务关联确定之前以未激活状态写入（触发器 `prevent_incomplete_offer_activation` 不允许激活），
  `link-services` 关联服务后由 `extract-offers` 重新激活。
- batch-gate 检查 C 把类别内折扣（「all IV services」「all laser services」）关联到名称含该类别词的服务视为正确（`utils/batch_gate_checks.py`）。

## 促销 / 会员抽取代码的结构（重构后）

统一入口 `python scripts/promo_pipeline.py <command> [...]`，只做分发；命令清单、各命令的用途与写库方式以
`scripts/promo_pipeline.py` 中的 `COMMANDS` 为准，参数和 `--apply` 门槛与各脚本一致。

共享代码在 `utils/`，脚本之间不互相 import：

- `utils/promo_extraction.py`：LLM 抽取、payload 与证据校验、条目合并。
- `utils/promo_paths.py`：`normalized_host`、`sanitized_output_path`。
- `utils/decision_model.py`：StartLux 客户端与回答缓存；URL 和页面类型问题由 `utils/page_decisions.py` 定义，其余语义问题见 `docs/decision_model.md` 列出的模块。

`utils/promo_page_discovery.py` 是候选页启发式，通过后仍需价格证据校验和上面的抽取。
