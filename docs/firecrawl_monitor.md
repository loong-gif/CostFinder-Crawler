# 自托管 Firecrawl 的 /v2/monitor

监控主机（`72.52.161.65`，WSL1）上的自托管 Firecrawl 打开了 `/v2/monitor`，页面是否变化、变化是否与促销有关由它判定。
官方自托管版本不支持这一功能（`SELF_HOST.md`：依赖数据库的功能不能在自托管实例上配置），这里在官方镜像的编译结果上打补丁。
文件都在 `infra/firecrawl/`，部署命令：

```bash
python scripts/promo_pipeline.py deploy-firecrawl-monitor
```

它把 `infra/firecrawl/` 经 SSH 传到 `/home/loong/firecrawl_monitor_build/`，以 root 运行 `deploy.sh`：构建镜像、启动依赖服务、
建表、换用新镜像，再检查 `/v2/monitor`、`/v1/scrape`、`/v2/scrape`、`/v1/map`；任一失败即把 api 换回官方镜像（`docker-compose.override.yaml`
改名为 `.failed`）并以非零退出码结束。重启后前两次抓取会在引擎预热完成前超时（官方镜像同样如此），检查每项最多试 8 次。
Firecrawl api 重启约 1 分钟，期间发现任务与监控调用 Firecrawl 失败，之后自动重试。

## 镜像（`build.sh`、`patches/`）

基础镜像固定为 `ghcr.io/firecrawl/firecrawl@sha256:1b223ef1…`。WSL1 的 docker 不能执行 `docker build` 的 RUN（容器必须
`--privileged` 且使用 host 网络才能启动），所以在特权容器里打补丁，再 `docker commit` 成 `costfinder/firecrawl-monitor:current`。
任一补丁打不上即构建失败；换上游版本时按新版本重新生成补丁。

| 补丁 | 作用 |
| --- | --- |
| `dist/db_connection.patch` | 配置了 `DATABASE_URL` 就创建数据库连接（上游只在 `USE_DB_AUTHENTICATION` 打开时创建）。API key 认证与计费保持关闭 |
| `dist/services_queue-worker.patch` | 有数据库就启动监控的调度与检查队列 |
| `dist/services_monitoring_judgeChange.patch` | 判定模型可经 `MONITOR_JUDGE_BASE_URL` / `MONITOR_JUDGE_API_KEY` / `MONITOR_JUDGE_MODEL` 指向 OpenAI 兼容接口（上游写死 Gemini）。这里用本机 CPA 的 `claude-haiku-5-5` |
| `dist/lib_gcs-jobs.patch` | 保存抓取结果时自定义元数据的值转成字符串（GCS 本来就按字符串保存；fake-gcs-server 收到数字会报错） |
| `node_modules/google-cloud-storage.patch` | 使用模拟服务时读取接口也加上 `/storage/v1` 路径（库对上传与读取拼路径的方式不一致，fake-gcs-server 只认带前缀的读取路径） |

## 依赖服务（`docker-compose.override.yaml`）

docker compose 自动合并 `/home/loong/firecrawl/` 下的 override 文件。两个服务都只监听本机，数据在 `/home/loong/firecrawl_monitor_data/`：

- `monitor-postgres`（postgres 17.10，`127.0.0.1:5434`，库 `firecrawl_monitor`，用户 `monitor`，密码 `MONITOR_PG_PASSWORD`
  在 `/home/loong/firecrawl/.env`，部署时只在缺少时生成）。表与函数见 `monitor_schema.sql`：上游只有 drizzle 定义没有建表脚本，
  `team_id` 改为 text（关闭认证时团队是 `"bypass"`），按查询补了主键、唯一约束与索引，`monitoring_claim_due_monitors`
  按调度代码的用法实现（取到期、未被占用的活跃监控并加租约，不改 `next_run_at`）。
- `fake-gcs`（fake-gcs-server 1.52.2，`127.0.0.1:4443`，bucket `firecrawl-monitor`）：比较差异时按 scrape id 读取上一次的抓取结果，
  Firecrawl 只支持 GCS。打开后所有抓取结果都经它保存与读取。
- 与 `nuq-postgres` 相同，`monitor-postgres` 以 postgres 用户运行并把 `/var/run/postgresql` 设为 tmpfs（WSL1 下容器里不能创建
  `/var/run`）；WSL1 也不能把目录挂载到镜像里已存在的路径，数据目录挂到新路径。

## 检查结果（实测 2026-11-14）

- 18 个监控（853 页）首次检查：824 页 `new`、29 页 `error`（反爬拦截 14、全部引擎失败 14、功能开关 1）。
- 测试页：页脚、社交链接的改动不算变化（只取正文）；`Botox $11 → $10 per unit` 判为有意义；新增「Call us today… Free parking」
  判为变化但无意义；带倒计时的促销页每次都是 `same`（倒计时不在正文里）。
