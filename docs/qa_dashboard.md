# Offer QA 看板

人工逐条核对 offer 与来源页面。服务常驻监控主机，FastAPI + Jinja2 + HTMX，入口
`promo_pipeline.py qa-dashboard`（`scripts/qa_dashboard.py`），模板在 `templates/qa_dashboard/`，静态文件在
`static/qa_dashboard/`。

## 访问

<http://100.66.84.101:8390>，仅 Tailscale 网络可达（现有 Tailscale-In 防火墙规则放行该地址的全部端口）。
操作人由 `tailscale whois` 按访问者地址识别。

## 数据与页面证据

- offer 数据来自 Supabase Management API 只读端点；列表缓存 60 秒，写操作后清空。
- 质量问题来自 `state/costfinder.db` 最新的 `data_quality_report` 记录。
- 页面证据取 `state/sync` 与 `state/data_quality/captures` 中该页面最新的 `browser.json` 与整页截图。

## 操作

看板不能手动修改 offer 字段。

| 操作 | QA 结论的 status | 产生的文件 |
| --- | --- | --- |
| 标记通过 | `retained` | `state/pending_sql/<时间戳>_qa_*.sql` |
| 标记有问题 | `pending` | `state/pending_sql/<时间戳>_qa_*.sql` |
| 停用 offer 或整个 promotion | `inactive` | `state/pending_sql/<时间戳>_qa_*.sql` |
| 加入复查 | 无 | `state/data_quality/recheck_requests/<时间戳>_<offer_id>.json` |

- 前三种操作的 SQL 由 Mac 的 `pending-sql --apply` 执行（最多 5 分钟后，见
  [`monitor_pending_sql.md`](monitor_pending_sql.md)）。QA 结论追加到 `admin_audit_log`：`action` 为 `manual_qa`，
  `target_type` 为 `promo_offer_master`，`target_id` 为 offer id，`admin_email` 为操作人，`details` 含
  `status`、`note` 与 `snapshot`（核对时的 offer 与 items）。每条 offer 以最新一条为准，历史全部保留；offer 或
  item 的 `updated_at` 变化后，看板显示需要重新核对；看板停用的 offer 被重新启用后同样需要重新核对。
- 每个 SQL 文件先核对 offer（与 items、promotion）的 `updated_at` 仍等于页面读取时的值，不一致即整体回滚并移入
  `rejected/`，看板显示被拒绝与错误原文。
- 复查请求由下一次完整 monitor，或数据质量任务之后的 `--recheck-data-quality-only` 运行处理：抓取页面并创建
  `data_quality_recheck` 事件，处理后记为 `costfinder.db` 的 `qa_recheck_request` 记录并删除请求文件。
- 有待执行的 SQL 文件或复查请求时，对应按钮禁用。

## 运行与部署

- Windows 任务 `CostFinderQaDashboard`（`ensure_qa_dashboard_task` 注册）：登录时启动，之后每 5 分钟检查一次，
  进程不在就重新启动，不设运行时长上限。
- 启动脚本 `run_qa_dashboard.sh` 经 `run-task`（任务名 `qa_dashboard`）运行，参数 `--state-dir`，`--host` 缺省
  `100.66.84.101`，`--port` 缺省 `8390`。不记访问日志，只输出警告与错误，见
  [`monitor_run_records.md`](monitor_run_records.md)。
- `scripts/deploy_monitor_price_sync.py` 部署代码、模板与静态文件后重启服务（`restart_qa_dashboard`：向服务进程发
  SIGINT，进程以 0 退出后启动任务），新代码与模板随即生效。
- 依赖列在 `requirements_monitor_price_sync.txt`，部署脚本不安装依赖：依赖变化时先在监控主机部署目录的 `.venv` 安装。
