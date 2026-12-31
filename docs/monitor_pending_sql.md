# 监控待执行 SQL、Variant 对账与批次闸门

监控整体说明见 [`monitor_price_sync.md`](monitor_price_sync.md)。

## 待执行 SQL

监控生成的文件在本机执行前不做人工审阅：内容核对全部在写库事务内完成（写前检查与证据时长，见下文）。
定时发现批次的文件按“本机无人值守执行”一节审阅后执行。

服务器把每个通过门禁（图片证据、证据不超过 24 小时）的冻结计划渲染为一个
DO 块，写入 `state/pending_sql/<UTC 时间戳>_<事件ID>.sql`（连锁分店每家一个文件，名称以 `-b<序号>` 结尾），事件状态为
`pending_sql`。文件头的 `plan sha256` 是 SQL 正文哈希（`pipeline_db.body_digest`：只覆盖声明与业务语句，不含证据时长语句、
注释和时间戳）。生成时的拦截：人工审查类别使事件进入审查；证据问题使事件重新抓取；其余拦截（代码错误）保持 `retryable`，
结果行记录类别与代码位置，并请求一次失败分派。DO 块是一条语句，执行失败整体回滚，不存在部分写入：

1. 先锁定相关行（插入促销时锁表），核对来源完整集合与计划 before 的每一行全部列和
   `updated_at`、保护项（存在性、直接操作、父子级联）；不一致即 raise。
2. 写入：新 Promotion 使用当前最大 ID + 1，Offer/Item 使用默认序列；Offer 先以 inactive 插入，
   子行写完后再按计划激活；每条 DML 核对影响行数恰为 1。
3. 写后核对：请求字段与实际值一致、派生优惠与公式一致、受保护行未变化、来源成员集合与所有权
   未变化、active Offer 的结构与价格不变量（有子项、数量大于 0、套餐无单价、单价乘数量等于折后价、
   Blanket 不链接服务、服务不跨业务、父促销 active 且未过期），最后对本批 Offer 执行 blanket 关联检查（`utils/promo_offer_items_db.py` 的 `BLANKET_CHECK_SQL`）；
   同一事务内的 batch-gate 检查 C 与数据库触发器 `trg_guard_blanket_offer_item` 也会核对这一项。

价格总额遵循现有触发器：Master 折后总价按 `coalesce(delivered_units,1)` 除到 Item，
固定数量不能再次除法；套餐只给总价时 Item 单位价为 NULL。

### 执行时的证据时长

依据页面内容的写入在 DO 块第一条语句核对证据时长（`pipeline_db.do_block(evidence_at=...)`）：执行时 `now()` 距页面抓取时间
超过 24 小时即 raise `evidence_expired`，整体回滚，文件移入 `rejected/`。服务器断连期间积压的文件因此不会按过期证据写入。

| 写入 | 证据时间 | 被拒后 |
| --- | --- | --- |
| monitor 价格同步 | 计划的 `prepared_at`（页面渲染后立即规划） | 事件回到 retryable 并重新规划 |
| extract-pages（定时发现 pages 阶段） | 计划内最早的抓取记录 `updated_at`（`plan["evidence_at"]`） | 批次回到 crawl 阶段重新抓取，再规划 |
| quality 修复 | 依据页面复查的补丁（`CAPTURE_REPAIRS`）中最早的复查时间 | 下次复查按新证据重新生成 |

extract-offers、link-services、activate、deactivate-expired 与商家注册只依据数据库内容或日期，before 快照核对已保证计划仍然成立，
不核对证据时长。

### 本机无人值守执行

写入只在本机（Mac）执行，监控主机不持有写权限。`python scripts/promo_pipeline.py pending-sql --apply`
（`utils/pending_sql_apply.py`）。定时发现批次的文件（`<批次名>_registration|pages|offers|link|activate_*.sql`）
不在 `--apply` 之列：由 `discovery-review` 启动 Claude 会话逐个审阅，再执行它的决定，审阅标准与过程见
[`discovery_review.md`](discovery_review.md)。手工审阅时先对照批次的 plan.json（页面证据、商家类别、活动日期、数量），通过后用
`pending-sql --apply-reviewed <文件名>…` 执行，执行步骤与下面相同；`--apply` 让它们保持待执行。审阅不通过的文件用
`pending-sql --reject-reviewed <文件名>… --reason <原因>` 移入 `rejected/`（错误原文为 `review_rejected: <原因>`），批次重新规划该阶段。

按固定规则分类用 `pending-sql --auto-review`：只分类、打印，默认不执行、不拉取。同时满足以下条件才标为
`auto_apply`（见 `utils/discovery_sql_review.py`）：

1. 文件与它自己的生成分片逐字节相同：入队名 `<批次>_<阶段>_<轮次>_<尝试>_<分片>.sql` 对应
   `plans/<轮次>/<阶段>/<尝试>/apply/<分片>.sql`（`utils/discovery_sql.py` 的 `collect_sql`），批次 `state.json`
   的 `pending` 记有该文件时须指向同一分片；同目录其他分片、计划目录旁的 `apply.sql` 或可见性清单哈希都不能代替；
2. 整个文件经 pglast 解析恰好是一条 DO 语句，且与生成器为零条业务语句渲染的结果逐字节相同
   （`do_block([], declare=…)`，文件头 plan sha256 为 `body_digest([], declare)`）。目前只有 pages 有这种零写入形态，
   且 `writes` 为空（或只有 rejected/unchanged）；offers / activate / link 的生成器总会写入语句，一律不自动放行；
3. pages 必须有 `evidence_at`，且距分类时不超过 24 小时（缺失为 `human`，过期为 `reject_and_replan`）；
4. 不是重复文件：`applied/` 里有同内容文件（无论是否同名）一律挡住；待执行的同内容文件按 (文件名, 路径) 排序只放行第一份；
   `rejected/` 里不同名的同内容文件参与排序，同名的不算重复；
5. 登记 SQL 默认不自动放行；含 insert / promote 的一律 `human`。

`--apply-auto` 只执行第一个 `--dir`（执行目录）里被放行的路径，并带上审阅那一次读取的 sql_sha256；执行时
`guarded_sql` 对送去执行的同一次读取核对哈希，内容已变的文件不会提交给 `execute_sql`，打印为 `skipped … (changed_since_review)`
并留在待执行，下次审阅重新分类。

必须继续人工的包括：`master_business_info` 的 insert/promote、`clinic_promotions` / `clinic_memberships` 写入、
offers 写入、link 新建 `clinic_services`、unlink 超过 2 条、源 URL 像过期季节页或价目表、未解析占比很高、
以及重复文件的第二份。`pending-sql --apply-auto` 只执行分类为 `auto_apply` 的文件，事务闸门与
`--apply-reviewed` 相同。launchd 的 `--apply` 仍然跳过发现批次，不会因为自动审阅而直接执行它们。


1. 从 macOS 钥匙串读取可写访问令牌（服务名 `costfinder-supabase-write`）；缺少时立即终止并给出创建方法，不拉取、不执行。
2. 经 ssh（主机别名 `firecrawl`，目录 `$BASE`，见 `utils/monitor_host.py`）把服务器 `$BASE/state/pending_sql/`
   里待执行的文件拉到 `output/self_hosted_monitor_state/pending_sql/`；本地已有或已登记执行的文件不再拉回，
   自托管 Firecrawl 故障期间生成的文件不执行（`utils.pending_sql.FIRECRAWL_OUTAGES`）。SSH ControlPath 按 Python 进程隔离，
   同一进程内复用连接，连接每 10 秒探活、连续两次无响应即判失活，空闲 60 秒后关闭，避免后续进程复用失效的 master。
3. 用官方 `mcp` 客户端（streamable HTTP，`Authorization: Bearer <令牌>`）连接托管 Supabase MCP
   `https://mcp.supabase.com/mcp?project_ref=kdlpkjzcnbkjcvwsvlwn&features=database`，按相对路径的文件名顺序
   对每个文件调用一次 `execute_sql`。一次调用的全部语句在同一个事务里提交，发送内容为：
   - 已执行检查：`admin_audit_log` 中已有同一文件（`target_id` 为相对路径）、同一内容（`details.sql_sha256`）的
     `pending_sql_applied` 记录时 raise `pending_sql_already_applied`，文件内容不再执行；
   - 文件本身：DO 块自行核对 before 快照、保护项与写后不变量，任一不符整体回滚；
   - 写前检查（`utils.batch_gate_checks.write_gate_sql`）：对本事务改动的 offer（offer 或其 item 的 `created_at` /
     `updated_at` 等于事务时间 `now()`）执行批次闸门 B–J，排除 `output/data_quality_state/data_quality/gate_retained.json`
     登记的行；有违规即 raise `batch_gate_failed` 并附违规行，整个事务回滚。检查跑在真实触发器之后，结果与实际写入一致；
     批次闸门 A（public 下的临时表）与一次写入无关，不在其中。`quality` 的 Python 规则不阻断写入，写入后照常生成复查队列；
   - 登记行：`admin_audit_log`（`admin_id` 为 `automated_data_repair`，`action` 为 `pending_sql_applied`）。
   文件含事务控制语句（`begin`/`commit`）时终止，因为登记行与写入必须在同一事务提交。
4. 执行成功或已执行检查命中时登记已执行：先在服务器上把同一文件移入 `applied/`（已在 `applied/` 时不变），
   再移动本地文件；下次 monitor 运行时事件变为 `completed`。
5. 文件自身的 SQL 报错（服务返回 `Failed to run sql query: ERROR:  <SQLSTATE>: ...`，例如 DO 块的 `stale_before:`、
   `stale_plan:`、`write_not_one_row`、`blanket_check_failed:` 等核对，DO 块整体回滚，没有写入）：先在服务器上、再在本地
   把文件移入 `pending_sql/rejected/`，错误原文存为同目录的 `<文件>.error.txt`，继续执行下一个文件。
   监控事件的结算见下文「被拒写入的记录与单条排除」。
6. 与文件无关的失败停止本批，命令退出码为 1，该文件与其后的文件在两侧都保持待执行，错误写入本地 `<文件>.error.txt`
   （下一次执行成功或被拒时删除）：
   - SQLSTATE 25006（只读事务）：钥匙串中的令牌只有只读权限，提示换成可写令牌；
   - 不是 SQL 报错的工具错误；连接失败、401/403 与 MCP 协议错误直接抛出异常终止。
7. 输出逐个列出 applied、rejected（附核对名，非核对类 SQL 报错附 SQLSTATE）与 stopped 的文件，最后一行为
   `summary: applied N, rejected M, stopped 0|1`。

任何一步在中途终止后再次运行，结果与一次完整运行相同：已提交的文件由登记行识别为已执行，只补做文件移动；
服务器与本地的 `applied/`、`rejected/` 移动在文件已移入时不再移动。远程移动调用监控主机部署的
`utils/pending_sql.py`（`mark_applied`、`mark_rejected`）。

定时：`pending-sql --install-schedule` 把仓库中的 `config/launchd/com.costfinder.pending-sql-apply.plist` 复制到
`~/Library/LaunchAgents/` 并加载，每 5 分钟运行 `pending-sql --apply`，输出写入
`output/launchd/pending_sql_apply.log`。

会话中仍可手动执行：`pending-sql` 拉取并列出每个文件的头部摘要，经 Supabase MCP `execute_sql` 执行后用
`pending-sql --mark-applied <文件>` 登记。执行后运行批次闸门（`batch-gate`）。

小时入口 `run_monitor_retry.sh` 运行 `promo_pipeline.py monitor --retry-transient-only`：
只回抓最近失败的页面，并且只处理每个 URL 最新的 retryable 事件。审查事件每次完整运行都会重新选入，
缓存计划超过 24 小时或渲染过期即重算。

## 被拒写入的记录与单条排除

监控每次运行先结算带 SQL 回执的未完成事件（`utils/monitor_sql_rejections.py`）。回执里仍有文件在 `pending_sql/` 队列时
不结算，事件本轮不重新处理。文件都离开队列后：

- 全部在 `applied/` 且没有被阻止的分店：`pending_sql` 事件为 `completed`，处理失败计数清零。
- 内容类拒绝（`db_rejection.is_content_rejection`：约束与触发器、权限、审阅拒绝、DO 块的内容核对）：事件回到
  `retryable`（`retry_reason: pending_sql_rejected`、`db_rejected`），删除回执，计一次处理失败。`db_rejected` 的事件
  生成新 SQL 不清零计数，执行成功才清零。
- 证据过期、数据已变化、序列落后与丢失的文件：事件回到 `retryable`（`retry_reason: pending_sql_missing`），重新规划。
- 已被取代的事件只记录拒绝，状态与计数不变。

内容类拒绝累积写入 `costfinder.db` 的 `pending_sql_rejection` 记录（subject 为归一化来源 URL），条目为
`{deployed_at, business_id, sql_sha256, guard, scope, offer_key, offer_id}`；只有 `deployed_at` 等于当前部署时间
（`utils/deployed_version.py`）的条目生效，部署新版本后重新尝试。错误原文与事件计划决定 `scope`：

| `scope` | 下一次规划与生成 SQL |
| --- | --- |
| `offer` | 按归一化原文 `offer_key` 或已有 `offer_id` 排除这一条（`database_rejected`），同页其他 offer 照常写入，旧 offer 不停用。抽取结构/文案类拒绝在首次重抽完成前先不排除，见下文 |
| `promotion` | 已有促销只写启用状态，新促销不写 |
| `file` | 规划不排除内容，只按正文哈希阻止 |

生成 SQL 时正文哈希与记录相同的分店不写文件，回执的 `blocked_branches` 记下这些分店；其余分店执行完后事件仍为
`retryable` 并计一次失败。全部分店被阻止时事件为 `retryable`（`retry_reason: rejected_plan_repeated`）并计一次失败。
连续 3 次失败即暂停小时重试（[`monitor_price_sync.md`](monitor_price_sync.md)）。

### 抽取报错送回模型再抽

抽取刚结束时，校验没过的 offer 会把失败原因送回模型再抽一次（`utils/monitor_offer_second_chance.py`）。同一服务拆成两行
（包括买赠拆成付费项与赠送项）视为抽错，原因是 `duplicate_offer_service`：必须合并成一条 `promo_offer_items`。

执行 SQL 时，若拒绝由抽取结构或文案引起，结算会把**报错原文**记在条目的 `error` 上（不只是原因码）。该来源下次处理时，
把原文送回同一轮二次抽取，再重新规划；每种优惠身份只重抽一次，避免死循环。用尽次数后，仍按上表排除该 offer。

会送回重抽的核对：

- `item_rejected:`*（如 `too_long`、`price_or_discount_words`）
- `offer_rejected:`*
- `blanket_offer_rejected:`*
- `batch_gate_failed`
- `idx_offer_items_unique_offer_service`（同一优惠下同一服务两行明细）

不会送回重抽的核对（即使文件被移入 `rejected/`）：

- `evidence_expired`、`stale_before`、`stale_plan`、`sequence_lag`（时机问题，应重新规划或重抓，不是抽错）
- `promotion_rejected:expired_campaign` 及其他 `promotion_rejected:`*（过期活动不得激活、促销身份规则）
- `review_rejected`（人工或自动审阅拒绝）
- 只读令牌（SQLSTATE 25006）、请求过大、非 SQL 报错

相同 SQL 正文哈希仍会被阻止，不会把同一份失败文件反复提交。

## Variant 对账与批次闸门 F–I

Shopify 商品页抓取在 `browser.json` 中写入 `variant_expected`、`variant_skipped`、
`variant_captures` 与（集合页）`product_variant_reconciliation`。规划器在
`variant_reconciliation_mismatch` 时不写入该条并重新抓取；`from` 起价仅在页面有 variant 对账记录且集合
未抓全时不写入（`starting_price_variant_set_incomplete`），无 variant 的普通起价页仍按非阻断提示写入下限。

`promo_offer_items.delivered_units` 是 `smallint`，计划中必须写整数。
集合页汇总时按 `(business_id, variant_id)` 去重，避免同一商品在多个 collection 重复建 offer。

会员价与普通价：**非会员档写入会员 offer 的 `regular_price`**，不单独建非会员 offer。
`visible_variant_offers` 会配对同规格 Member / Non-Member 变体，只输出会员 offer 并带上
非会员售价作为 `regular_price`。文本 offer 同理：`merge_member_tiers` 在 item 与 `price_model`
相同、非会员价更高且唯一配对时并入会员 offer；配对按 `/products/<handle>` 比较，不受 collection
与商品页 URL 差异影响。

每次经 MCP 执行写入 SQL 后运行批次闸门 A–J（`promo_pipeline.py batch-gate`）：

| 检查 | 含义 |
| --- | --- |
| F | 文案含 `from $` 但 `price_model` 不是 `from` |
| G | `total` offer 的文案/conditions 写明固定数量 N（≥2 units/sessions/syringes/treatments），但没有任何 item 交付 N；门槛表述（minimum、at least、N+、or more、up to、max）不算 |
| H | 会员 offer 在来源中声明 non-member 价，但 `regular_price` 缺失、≤ 折扣价或与声明不符 |
| I | 无 item 的 offer（上架一律报；未上架超过 24h 的空壳报出） |

只读审计 `run_data_quality_audit.py` 使用同名规则前缀（F/G/H/I）。

## 验证边界

本地针对规划、证据队列和 SQL 渲染的测试不连接生产数据库。渲染出的每个 DO 块都经
PostgreSQL 解析器（pglast）校验语法，测试对 SQL 文本断言前置核对、写入顺序与写后核对。
语法校验与文本断言不能替代真实触发器下的执行验收：首次上线时先在会话中经 MCP 执行少量
待执行 SQL，并回读核对结果。`pending-sql --apply` 的执行顺序、出错停止与中断后重跑由
`tests/test_pending_sql_apply.py` 在本机 PostgreSQL（`pgserver`）上的 MCP 服务验证。
