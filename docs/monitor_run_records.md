# 监控主机的运行记录（`state/costfinder.db`）

每个定时任务的启动脚本（`utils/monitor_launchers.py` 生成）经 `promo_pipeline.py run-task --task <名称>` 运行命令，
不再写 `logs/*.log`。SQLite 库 `state/costfinder.db` 保存：

| 表 | 内容 |
| --- | --- |
| `runs` | 每次运行的任务名（`full_monitor`、`failure_retry`、`data_quality`、`state_retention`、`scheduled_discovery`、`crawl_due`、`ocr_service`、`qa_dashboard`、`services`）、命令、起止时间、退出码，永久保留 |
| `run_output` | 运行输出逐行（标准输出与标准错误合并），保留 90 天 |
| `records` | 结构化输出，`kind` 区分：`monitor_report`（`subject` 为运行类型）、`review_queue`、`capture_report`、`firecrawl_change`（`subject` 为页面地址，Firecrawl 判定的有意义变化）、`data_quality_snapshot`、`data_quality_plan`、`data_quality_report`、`data_quality_promotion_recheck`、`pending_sql_status`（`subject` 为文件名，含状态、错误与 SQL 全文）、`remediation`（自动处理的每个动作）、`state_retention`、`failure_dispatch`（`subject` 为任务名，失败运行与分派请求交给 Claude 处理的记录，见 [`monitor_failure_dispatch.md`](monitor_failure_dispatch.md)）、`dispatch_request`（`subject` 为请求键，同一键只写一条，等待本机失败分派处理的请求）、`pending_sql_rejection`（`subject` 为归一化页面地址，监控事件的 SQL 被数据库按内容拒绝的累积条目，当前部署版本的条目生效）、`discovery_page_rejection`（发现批次中正文与当前部署版本内被拒文件相同、没有入队的页面 SQL）、`discovery_place_rejection`（`subject` 为批次名，登记阶段逐个拒绝的地点与原因）、`qa_recheck_request`（monitor 处理过的 QA 看板复查请求，见 [`qa_dashboard.md`](qa_dashboard.md)） |
| `documents` | 监控的记录，键为相对状态目录的路径（`utils/state_docs.locate`）：`events/<ID>.json`（事件与状态）、`evidence/<ID>.json`（每次抓取的原始响应、原文与可见性证据）、`failed_evidence/<ID>.json`、`sync/<事件ID>/*.json`（冻结计划、提取、OCR、可见性门禁、图片双读，`browser.json` 除外）、`data_quality/captures/<目录>/*.json`、`scheduled_discovery/<批次>/state.json` |

命令自己的 `--state-dir` 不同时，`runs`、`run_output` 与 `records` 仍写入启动它的那次运行所在的库
并带上运行 ID（`COSTFINDER_RUN_ID`、`COSTFINDER_RUN_STATE`）；不经 `run-task` 运行时写入 `<state-dir>/costfinder.db`。
`documents` 总在记录所属状态目录的库里。代码照旧用
`monitor_price_store.read_json` / `atomic_json` 读写这些路径，由它们转到库里；列出与判断存在用 `state_docs.items` / `exists`。
磁盘上出现这类路径的文件即报 `document_file_on_disk`（有写入方绕过了 `atomic_json`）。部署前已有的文件用
`promo_pipeline.py state-docs-import --state-dir <状态目录>` 一次性导入（保留文件修改时间作为 `updated_at`）。
渲染产物（`rendered/`、`sync/<事件ID>/browser.json`、截图与区域图）由 ego-lite 按路径写入、OCR 按路径读取，仍是文件；
`pending_sql/*.sql` 是交给本机执行的队列，仍是文件，执行或被拒时 SQL 全文记入 `pending_sql_status`。

监控主机是 WSL1：WAL 跨进程报 `locking protocol`，SQLite 默认的字节范围锁并发写入会损坏库。所有读写都经
`utils/state_db.transaction`：每个事务先对 `costfinder.db.lock` 加 flock 排他锁，SQLite 用 `unix-none` VFS；
`tests/test_hard_rules_static.py` 禁止其他模块 `import sqlite3`。查询示例：

```bash
cd /home/loong/costfinder_monitor && .venv/bin/python -c "
from pathlib import Path; from utils.state_db import transaction
with transaction(Path('state')) as db:
    for row in db.execute(\"select id, task, started_at, exit_code from runs where exit_code <> 0 order by id desc limit 20\"):
        print(dict(row))"
```

## 运行上限

定时任务最长运行 2 小时，一个任务停住不会拖住其他任务。时间限制分三层：

1. **整个任务**：`run-task` 按 `utils/run_deadline.py` 的 `TASK_TIMEOUT_MINUTES` 限制运行时间，上限不超过 120 分钟；
   表里没有的一次性命令必须带 `--timeout-minutes`（不超过 120），否则不运行。命令在独立会话中运行，超时后写入一行
   `run_task_timeout: ...`，会话里的全部进程（包括各单项自己的进程组）先收 SIGTERM，60 秒后 SIGKILL，退出码记为 124。
   超时一律发飞书通知，不带 `--notify` 的任务也发；本机的失败分派把它与其他异常退出交给 Claude 处理
   （[`monitor_failure_dispatch.md`](monitor_failure_dispatch.md)）。命令正常结束后，会话里留下的进程同样被结束，释放它们持有的锁、端口与浏览器空间。
2. **剩余时间**：`run-task` 把截止时间放进环境变量 `COSTFINDER_RUN_DEADLINE`，比强制结束早上限的 10%（最多 5 分钟），
   留给任务写报告与生成 SQL。任务内部的循环在每项开始前比较剩余时间与这一项的预估用时，不够就不再开始新项：
   - monitor 的事件：预估为该页面上一次实际处理的用时，没有记录时取 120 秒；没开始的事件记为 retryable，
     原因 `run_budget_exhausted`，不计失败，由每小时重试接着处理。
   - `scheduled_discovery` 的批次：剩余不足 40 分钟时不再开始批次。
   - `data_quality` 把自己的截止时间再提前 10 分钟（`STATE_RETENTION_RESERVE_SECONDS`），在这个时间前 30 分钟停止开始抓取新页面，
     把这 30 分钟留给随后处理这些页面事件的 monitor 子进程。
   - `state-retention`：剩余不足 60 秒时停止删除并跳过 vacuum。
3. **单项**：需要渲染的 monitor 事件、`scheduled_discovery` 的批次在独立进程组中运行，到上限整组结束。
   - 事件上限为该页面上一次处理用时的 2 倍，限制在 10–40 分钟（没有记录时 10 分钟），且不超过剩余时间。
     超时的事件记为 retryable，原因 `event_timeout`，计一次失败，连续 3 次后按现有规则暂停小时重试；
     被运行截止时间截短的记为 `run_budget_exhausted`，不计失败。缓存命中的事件在父进程完成，不启动子进程。
   - 批次上限 40 分钟，超时记为本次失败，下次从批次所在的阶段继续。

每个事件准备完成即生成它的 pending SQL，运行被中途结束时已完成的事件不受影响。渲染槽位与 ego-lite 任务空间用
`<状态目录>/render_locks/` 下的 flock 跨进程互斥，进程被结束时由内核释放。

等锁也计入运行时间。`full_monitor`、`data_quality` 与手动清理在 `.monitor.lock` 被占用时等到截止时间，仍取不到即以
`lock_wait_timeout:monitor` 失败；不经 `run-task` 运行时立即以 `lock_busy:monitor` 失败。每小时重试在锁被占用时直接以 0 退出。
`scheduled_discovery` 发现上一轮仍在运行时打印 `scheduled_discovery_already_running` 并以 0 退出。抓取调度锁与
手动清理对 discovery 锁的等待同样以截止时间为限。
独立定时清理最多等待 discovery 锁 5 分钟，随后立即尝试获取监控锁。锁冲突或资源不足时，
在 `records` 中以 `retention_schedule` 记录推迟原因、首次推迟时间和告警状态。成功后记录上海日期，当天跳过后续运行。
手动与定时清理等 discovery 锁期间都持有 `state/scheduled_discovery/.retention_waiting.lock`：进行中的 discovery 不再开始新批次
（`discovery_yielded_to_state_retention`），批次结束即释放锁；等待期间新触发的一轮打印 `scheduled_discovery_yields_to_state_retention`
并以 0 退出。批次反复超时时 discovery 一轮接近 2 小时、两轮之间只隔几十秒，没有这一步清理很难取到锁。

Windows 任务计划（`utils/monitor_host_tasks.py`，部署时注册）的时间上限是 `run-task` 上限加 10 分钟。Windows 的上限只结束
`wsl.exe`，不能可靠结束 WSL1 里的进程，所以主要限制在 `run-task`；它兜底 `run-task` 之外的环节停住的情形：任务都设为
IgnoreNew，没有这个上限时停住的任务在 Windows 默认的 72 小时内不会再启动。

上限依据 2026-11-25 读取的最近 14 天运行记录，当时主监控每日运行。下表列当前触发周期。

| 任务 | 实测 | 上限 |
| --- | --- | --- |
| `full_monitor`（每周日 00:30 太平洋时间） | 31–121 分钟；每个事件中位数 2 秒、95% 107 秒、99% 381 秒，最长 54 分钟（`/collections/` 页面逐个渲染商品链接） | 120 分钟 |
| `failure_retry`（每小时 41 分） | 多数不到 3 分钟，单个停住的页面曾使一次运行达到 55 分钟 | 45 分钟（周六 23:41 的重试在周日主监控启动前结束） |
| `data_quality`（每天 UTC 01:05） | 26–100 分钟 | 120 分钟 |
| `state_retention`（每小时 20 分，每天成功一次） | 拆分前清理耗时 2.5–3.9 分钟 | 30 分钟 |
| `scheduled_discovery`（每 5 分钟） | 无事可做时 0 分钟，正常推进 54 分钟以内 | 120 分钟；单个批次 40 分钟 |
| `crawl_due`（每天 03:30 太平洋时间） | 12.5 分钟以内 | 30 分钟 |
| `services`（登录时） | 等待 dockerd 最多 3 分钟，再启动容器 | 20 分钟 |
| `ocr_service` | 常驻服务 | 无 |
| `qa_dashboard` | 常驻服务 | 无 |

历史文件的保留规则见 [`monitor_state_retention.md`](monitor_state_retention.md)。
