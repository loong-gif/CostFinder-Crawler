# 监控主机的运行记录（`state/costfinder.db`）

每个定时任务的启动脚本（`utils/monitor_launchers.py` 生成）经 `promo_pipeline.py run-task --task <名称>` 运行命令，
不再写 `logs/*.log`。SQLite 库 `state/costfinder.db` 保存：

| 表 | 内容 |
| --- | --- |
| `runs` | 每次运行：任务名（`full_monitor`、`failure_retry`、`data_quality`、`scheduled_discovery`、`crawl_due`、`ocr_service`、`services`）、命令、起止时间、退出码；永久保留 |
| `run_output` | 运行输出逐行（标准输出与标准错误合并），保留 90 天 |
| `records` | 结构化输出，`kind` 区分：`monitor_report`（`subject` 为运行类型）、`review_queue`、`capture_report`、`firecrawl_change`（`subject` 为页面地址，Firecrawl 判定的有意义变化）、`data_quality_snapshot`、`data_quality_plan`、`data_quality_report`、`data_quality_promotion_recheck`、`pending_sql_status`（`subject` 为文件名，含状态、错误与 SQL 全文）、`remediation`（自动处理的每个动作）、`state_retention` |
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

历史文件的保留规则见 [`monitor_state_retention.md`](monitor_state_retention.md)。
