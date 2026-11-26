# 定时任务失败与分派请求交给 Claude 处理

本机 launchd 每 5 分钟运行 `promo_pipeline.py failure-dispatch`（`scripts/failure_dispatch.py`，判定规则在
`utils/run_failure_dispatch.py`）。它经 ssh 读取监控主机 `state/costfinder.db`，把两种来源交给本机的
Claude Code 处理：`runs` 表里异常退出的定时任务，以及 `records` 表里的分派请求。

## 什么算失败运行

- 只看 `utils/run_deadline.TASK_TIMEOUT_MINUTES` 里的定时任务，一次性命令由启动它的人查看结果。
- 退出码不在正常范围：`full_monitor`、`failure_retry` 的 0 与 2（2 表示有抓取失败或待重试来源，运行完整结束，
  见飞书运行通知），其他任务只有 0。超时（124）、被信号结束（-15）都算失败。
- 没有结束记录、开始后超过任务上限 + Windows 余量（10 分钟）+ 5 分钟的运行：`run-task` 自身被结束。
- 只看最近 24 小时内开始的运行；安装前的历史失败不分派。

## 分派请求

定时任务正常运行、其中有需要修改代码或查明原因的情况时，监控主机经
`utils/dispatch_requests.request_dispatch` 写一条请求（`kind = 'dispatch_request'`，`subject` 为请求键，同一键只写一条）。
正文为 `task`、`reason`、`location`、`context`、`run_id`。

| 来源 | `task` | 请求键 | `context` |
| --- | --- | --- | --- |
| 监控事件遇到代码未预料的异常 | `monitor` | `event_exception <原因> <位置>` | 事件 ID、页面地址、计划路径与整个异常项 |
| 发现批次连续失败而暂停 | `scheduled_discovery` | `batch_paused <原因> <位置> <部署时间>` | 批次、阶段、次数、是否外部故障、Traceback、运行 ID |

分派记录列出请求之前，请求一直待处理，不限时间。修复部署之后，事件由每小时重试接着处理，暂停的批次自动恢复。

## 分组与去重

- 失败特征：超时为 `run_task_timeout`，未结束为 `run_unfinished`；其他失败取退出码加输出末尾最后一个 traceback 的
  完整异常行（失败的命令与阶段各成一类），没有 traceback 时取最后一行第一个冒号前的部分（随批次个数变化的汇总详情不计）；
  数字替换为 N。
- 失败运行每轮每个任务最多开一次 Claude 会话，带上该任务全部新失败运行，每种失败特征附最近一次运行的输出末尾 60 行。
- 同一任务的同一失败特征 24 小时内只交给 Claude 一次；之后的同类失败记为重复，不开会话。
- 分派请求每轮每个任务开一次会话，带上该任务全部待处理请求，逐条列出原因、位置、`context`、Traceback 与运行 ID。
- 分派记录写回监控主机 `records`（`kind = 'failure_dispatch'`，`subject` 为任务名）：`task`、`signatures`（请求组为请求键）、
  `runs`、`requests`（请求记录 id），开会话的带 `workspace`、`bookmark`、`session_id`，重复的带 `repeat_of`
  （那次会话的记录 id）。每个运行与请求只分派一次。

## 一次会话

会话名称 `<名称>` 取组内最新的运行或请求：`run-<运行 id>`、`request-<请求记录 id>`。

1. 在主仓库的 main 上建立 jj 工作区 `output/failure_dispatch/<名称>`（工作区名 `failure-<名称>`）；
   上一次分派在写记录之前中断、同名工作区已存在时沿用它。
2. 发飞书「已交给 Claude 处理」，带工作区与 `claude --resume <会话 id>`。请求组的飞书通知只列原因与位置，不带异常消息。
3. 在工作区启动 `claude -p --permission-mode bypassPermissions --output-format json --session-id <id>`，最长 2 小时。
   说明里要求：找根本原因；代码原因就修改、补测试、跑测试，用 jj 提交并把书签 `failure/<名称>` 指到提交；
   外部原因给出证据不改代码；main 上已有未部署的修复就指出提交。不推送、不部署、不写生产数据库，交给用户审阅。
   请求组另外要求不手工修改事件状态或 `state.json`。
4. 会话启动之后写分派记录；写入失败即结束会话。通知、启动或写记录失败时这组运行或请求没有记录，下一轮重试。
   记录写入之后会话中途本机关机或进程被结束，这组运行或请求不再分派，用开始通知里的命令恢复会话。
5. 会话的最后一条回复（原因、处理、测试、书签、需要用户决定）原样发到飞书；会话报错、异常退出或超过 2 小时时
   发送对应说明。

同一时间只有一个分派在运行（`output/failure_dispatch/.lock`），会话进行中的轮次直接退出，下一轮再看。

## 命令

```bash
.venv/bin/python scripts/promo_pipeline.py failure-dispatch --dry-run          # 只打印分组与交给 Claude 的说明
.venv/bin/python scripts/promo_pipeline.py failure-dispatch --show-run 1539    # 打印一次运行与它的全部输出
.venv/bin/python scripts/promo_pipeline.py failure-dispatch --install-schedule # 安装并加载 launchd 定时任务
```

launchd 配置在 `config/launchd/com.costfinder.failure-dispatch.plist`，输出写入 `output/launchd/failure_dispatch.log`。
