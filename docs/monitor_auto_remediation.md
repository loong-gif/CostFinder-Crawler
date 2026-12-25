# 监控自动处理

每日主任务和小时重试任务在处理完事件后由 `utils/monitor_remediation.py` 处理本轮结果，判定规则是
`utils/monitor_remediation_policy.py` 中的纯函数。监控运行是这些文件的唯一写入方，数据库行不因此改动。

- 抓取和处理分别累计连续失败，达到 3 轮后暂停该阶段的常规小时重试。事件保持 `retryable`，不进入审查清单。
  同一轮的两个 HTTP 尝试只计一次，重启程序或新事件不会重置计数。成功抓取只清除抓取计数。
  处理阶段按生成 SQL 后的结果计数，实际处理失败才累计。数据库拒绝过的事件等 SQL 执行成功后清除处理计数。
- 小时重试接手有有效证据的 `pending` 事件。预算延期保留原有证据要求，下一轮优先处理。
  暂停来源取得晚于上次失败的有效证据后可跨轮续跑。同一来源仍有 SQL 等待回执时，后续事件等待结算。
  上游退避且无可用备用通道时延期，不累计来源失败。
- 失败分类：抓取阶段的 `ego_scrape_failed`、`firecrawl_http_error`、`firecrawl_empty_markdown`、
  `ego_output_incomplete` 与处理阶段的 `page_not_accessible` 是站点一侧的失败；其余原因（图片截取不完整、
  需要新抓取、网络异常、限流等）是流水线自身的问题，从不移出监控。小时重试优先复用最近处理失败之后、24 小时内的证据。
  缺少合格证据时，处理暂停来源距上次处理失败和抓取尝试均满 12 小时后补抓，最久未尝试的优先。
  每轮默认最多补抓 24 个暂停来源（`--paused-retry-limit`），其余等待新证据的事件每轮最多补抓 24 个。
  Firecrawl 判定页面有意义的变化时也由每日任务抓取。抓取阶段暂停的来源每天抓取（站点失败按天计数）。
- 终结状态：同一页面内容（正文 markdown 与视觉摘要相同）上，两次处理得到相同的、全部属于
  `utils/monitor_review_policy.CONTENT_REJECTIONS` 的拒绝原因时，事件记为 `excluded`，移出流水线问题清单、
  停止每日重试，页面变化时重新处理；通知单列「页面信息不足、已终结」。
- 不在监控配置里的来源：重试记录里它们的处理与抓取条目被清除，未完成事件记为 `superseded`
  （`superseded_reason=source_not_monitored`）。
- 处理异常记录出错的步骤（`step`）、服务地址（`service`，只有协议、主机与路径）、异常消息与代码位置（`location`）。
- 代码未预料的异常（结果行里没有 `blocking` 标记、不是网络异常、也不属临时故障、审查或排除类别的项，含生成 SQL 时的拦截
  和处理子进程异常退出）：事件保持 `retryable` 原样重试，按处理失败计数；同一原因与代码位置只登记一条
  `dispatch_request` 记录（`task="monitor"`），由失败分派处理一次（[`monitor_failure_dispatch.md`](monitor_failure_dispatch.md)）。
  处理子进程没有写下异常报告时，原因为 `event_process_failed`、位置为 `exit <退出码>`。
- 基础设施故障：抓取前检查 ego-lite（能打开任务空间）、OCR 服务（`/health`）与 Firecrawl
  （`/v0/health/liveness`，`utils/monitor_health.py`），任一失败则本轮全部失败记为基础设施故障。
  本轮抓取的页面中、上一次抓取成功的那部分有 30% 以上因同一原因失败时，该原因的失败记为基础设施故障。
  已在失败的来源（正在计数站点失败天数、抓取前已暂停小时重试、移出监控后复查）不进入分子和分母：
  服务中断让原本正常的来源失败，而长期无法访问的来源每天都被重新抓取，计入后会被永久当作基础设施故障，
  排除后它们照常累计天数。`extraction_credentials_rejected` 总是基础设施故障。基础设施故障不计入任何来源的天数。
- 站点失败天数（`state/site_failure_days.json`）：一个来源因站点原因失败的不同 UTC 日期，抓取成功或处理阶段拿到页面即清零。
  满 14 天时移出监控，写入 `state/monitor_removals.json` 的 `entries`：`{url, reason, removed_at, next_recheck_at}`，
  复查时间为 30 天后。
- 移出监控的来源不进入每日抓取和小时重试，到复查时间时加入每日抓取：成功即删除该项、恢复监控；
  站点原因失败则复查时间再推后 30 天；流水线原因或基础设施故障的失败不改变名单，下一次运行再复查。
- 人工审查只收三类：Source/Offer 身份、跨域跳到第三方、人工保护（含显式关闭的图片写入）
  （`utils/monitor_review_policy.REVIEW`）；不属这三类的存量审查事件在选择事件时改为 `retryable`。审查状态的事件在来源
  下一次抓取成功后，用这次抓取的证据重新处理（不额外抓取）。重新处理后仍属三类人工审查的存档为「等待人工决定」，
  同一来源同一结论只存档一次，结论变化时再存档；不再需要人工审查时存档为「已解决」。
- 存档是 `state/costfinder.db` 中 `kind = 'remediation'` 的记录，只追加，每个动作一条：`time`、`url`、`stage`（scrape / processing / review / run）、
  `reason`、`classification`（site / infra / human_review）、`action`（removed / restored / recheck_failed /
  awaiting_human / resolved / infra_fault）与 `evidence`（失败日期、复查时间、计划文件或故障计数）。
- 运行报告的 `remediation` 汇总本轮动作。飞书通知列出移出、恢复、复查未恢复、等待人工决定（最多列 2 个地址）、
  已解决的数量，基础设施故障单独一行，以及正在计数的站点失败来源和按原因分组的流水线问题（数量、最早一个持续的天数与最近一次失败的日期，太平洋时间），
  以及本轮终结的来源按原因的计数。
- ego-lite 脚本（抓取、标题、监控渲染桥接）在打开网站之前经 `utils/ego_browser.DENY_PERMISSIONS_JS` 拒绝定位、通知、
  摄像头等浏览器权限：网站的权限提示会把 ego-lite 任务空间交给用户，该空间之后的渲染全部失败。
- 每次渲染只截一次整页图：OCR 的 a、b 两轮图块都从这张截图裁切（`utils/monitor_screenshot_tiles.screenshot_tiles`），
  商品选项每个选项只截一次，a、b 两轮读取同一张图。
- `retry_limits.json` 只保存 `scrape` 与 `processing` 阶段；读取时丢弃没有代码写入的 `recovery` 阶段（`utils/monitor_price_retry.py`）。
