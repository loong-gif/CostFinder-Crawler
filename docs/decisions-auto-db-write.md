# 自动写库稳定性决策记录

追问强度：深挖。

## 结论

1. 稳定性要防住三类失败：传输中断（文件延后执行，不丢失、不阻塞后续文件）、内容错误（未经审阅的内容不写库）、计划过期（证据过旧的文件不执行）。重复与部分执行已由 `admin_audit_log` 登记行和单个 DO 块事务保证。
   理由：传输延迟会让文件里的证据变旧，DO 块只核对数据库行，不核对证据时间；本机拉回文件后直接执行，没有写前审阅。
2. 传输通道：监控主机加入 Tailscale，`utils/monitor_host.py` 的 ssh 改连 Tailscale 地址；pull、`applied/`、`rejected/` 的移动流程保持不变。
   理由：超时的根源是公网可达性和只放行本机公网 IP 的防火墙规则；Tailscale 同时修复 Firecrawl、OCR、scraper 的直连，不需要重写状态回传。
3. 写库前审阅全自动：本机执行前由代码检查，不通过的文件移入 `rejected/` 并重新规划，只有代码无法判定的情况交给人。
   理由：用户规定「AI 能确认的不要交给人类」。

4. Tailscale 安装：用户恢复主机在线后，在 Windows 上安装 Tailscale（WSL1 共用 Windows 网络），用不过期的 auth key 登录，提供 100.x 地址，其余配置由 agent 经 ssh 完成。
   理由：主机当前从本机不可达，agent 无法远程安装。
5. 写前检查在写库事务内执行：发往 MCP 的内容在文件 SQL 之后追加 batch-gate 检查 B–J（`utils/batch_gate_checks.CHECKS`）与 AGENTS.md Blanket 检查，范围限定为本事务改动的 offer（`created_at` 或 `updated_at` 等于事务时间 `now()` 的 offer 与 item），排除 `gate_retained.json` 登记的行；有违规即抛出异常，整个事务回滚，文件移入 `rejected/` 并由服务器重新规划。检查 A（public 下的临时表）与事务改动无关，不在写前检查中。
   理由：检查跑在真实触发器之后，结果与实际写入一致；B–J 在全库现有数据上没有违规，判定准确。
6. `quality` 的 Python 规则（`data_quality_audit.audit_snapshot`）不参与写前阻断，写入后照常生成复查队列；服务映射缺失不阻断写入，service_id 写 NULL，由 link-services 补上。
   理由：这些规则在现有数据上误报多（unsupported_quantity 247 条、independent_options 159 条，包括单次 PRF 的 delivered_units=1、「20% off products and procedures.」），参与阻断会让正确数据反复被拒；AGENTS.md 规定未知服务映射不阻断写入。
7. 证据时长：依据页面内容的写入（monitor、extract-pages、quality 中依据页面复查的补丁）在 DO 块第一条语句核对，执行时距页面抓取超过 24 小时即 raise `evidence_expired` 并回滚；被拒后按新抓取重新规划（定时发现回到 crawl 阶段）。只依据数据库内容的写入（extract-offers、link-services、activate、deactivate-expired、商家注册）不核对证据时长。
   理由：Tailscale 接通后正常延迟只有几分钟；旧证据意味着页面可能已经变化。数据库派生的写入由 before 快照核对保证计划仍然成立；沿用旧抓取重新规划只会再次过期，所以被拒后必须重新抓取。

## 待定问题

（无。实现细节，例如各类 SQL 文件里证据抓取时间的来源，由 agent 在实现时查清。）
