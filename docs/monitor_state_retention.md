# 监控主机的历史文件保留

`promo_pipeline.py state-retention --base /home/loong/costfinder_monitor` 列出可删除的路径与字节数；加 `--apply`
在持有 `.monitor.lock` 与 `state/scheduled_discovery/.lock` 时删除（等待 discovery 锁的做法见
[`monitor_run_records.md`](monitor_run_records.md)「运行上限」），删除清单存为 `costfinder.db` 的 `state_retention`
记录。独立任务 `CostFinderStateRetention` 每小时 20 分运行 `state-retention --apply --scheduled`，按上海日期每天完成一次。
当天已完成则直接退出。CPU 达到 80% 或可用内存低于 8192 MB 时延后。等待发现批次释放锁最多 5 分钟，等待期间不占用监控锁。
锁冲突或主机负载过高时将原因与首次推迟时间记入 `retention_schedule`，下小时补跑，连续推迟满 24 小时告警一次。其余异常立即报告。规则在
`utils/state_retention.py`，测试在 `tests/test_state_retention.py`。

## 规则

各路径的读写方见下表。保留期按文件或目录的修改时间计算；`events`、`evidence`、`failed_evidence`、`sync/<事件ID>/*.json`、
批次 `state.json` 是 `costfinder.db` 的记录（`documents` 表），按记录的 `updated_at` 计算，删除目录时其下的记录一并删除。
删除之后对 `state/costfinder.db` 执行 `VACUUM` 归还磁盘空间。

| 路径 | 谁在读 | 保留 |
| --- | --- | --- |
| `logs/`、`state/runs/`、`sync_report.json`、`review_queue.json`、`sync_progress.json`、`monitor_run_report.json`、`data_quality/runs/`、`data_quality/report.json` | 已迁入 `costfinder.db` | 删除 |
| `state/journals/`、`visual_archive/`、`discovery_validation/`、`data_quality.json`、`nullable_policy_*`、`sync_report_before_*.json`、`due_monitor/{sync,runs,control.json}` | 没有代码读写 | 删除 |
| `state/due_monitor/`、`poll_schedule.json`、`daily_NN.json`、`membership_NN.json`、`crawl_schedule/due_monitor.json` | 页面变化改由 Firecrawl 监控判定后不再使用 | 删除 |
| `state/sync/<事件ID>/` | 处理中的事件；带 SQL 回执的事件结算时读 `plan.json`；数据质量审计取每个 URL 最新的抓取；图片读取缓存 `visual_cache` 引用的区域图 | 未结束或带回执事件的、每个 URL 最新的、缓存引用的、7 天内的保留 |
| `state/data_quality/captures/*/` | 数据质量审计取每个 URL 最新的复查 | 每个 URL 最新的、7 天内的保留 |
| `state/rendered/<hex>/` | 保留的事件目录、证据与缓存里的截图和区域图路径 | 被引用的与 3 天内的保留 |
| `state/evidence/*.json` | 未结束事件的 `artifact_path`；重试上限按最近成功抓取计算 | 被引用的、每个 URL 最新的与 30 天内的保留 |
| `state/events/*.json` | 未结束的事件每次运行都处理；带 SQL 回执的事件（含已被取代的）按回执结算 | 已结束（completed、superseded、excluded）、不带回执且超过 30 天的删除 |
| `state/failed_evidence/`、`state/visibility_ocr_images/` | 重试历史、OCR 缓存 | 30 天 |
| `state/pending_sql/{applied,rejected}/` | 带 SQL 回执的事件按文件名核对；未完成批次按批次名前缀核对 | 被引用的与 30 天内的保留 |
| `state/scheduled_discovery/<批次>/` | 每 5 分钟读取每个批次的 `state.json` | 未完成的保留；完成且超过 30 天的删除 |
| `price_sync_backups/` | 部署前的旧文件 | 最近 5 次 |
| `output/pipeline/crawl_schedule/` | 当次 `crawl-schedule plan` 的快照 | 14 天 |

`state/data_quality/recheck_requests/` 里的 QA 看板复查请求由 monitor 处理后记为 `costfinder.db` 的
`qa_recheck_request` 记录并删除文件（[`qa_dashboard.md`](qa_dashboard.md)），不需要保留期。

路径引用按 JSON 内所有字符串值查找；相对路径按部署目录解析（任务在部署目录下运行，相对的 `--state-dir` 会原样记录）。`visual_verifications.json`、`retry_limits.json` 等未列入删除规则的工作状态文件一直保留。
