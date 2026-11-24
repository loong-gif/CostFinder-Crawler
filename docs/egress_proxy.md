# 监控主机的出网分流

一些诊所网站在网络层丢弃监控主机（72.52.161.65）的连接，443 端口的 TCP 握手会超时。2026-11-15 核实时，
skinmaison、clarebellaokc、h-md、smileyaesthetics、exelusmedspa 都是这样，涉及三家托管商：从别的地址访问正常，
同一 CDN 上的其他网站监控主机也能访问。Firecrawl、ego-lite 与本机请求从同一个 IP 出去，所以都抓不到这些网站。

## 组成

- `infra/egress_proxy/install.sh` 在 WSL 中安装固定版本的 mihomo（v1.19.27，校验 sha256）到 `/home/loong/egress_proxy/`。
- `utils/egress_proxy.py` 生成 mihomo 配置 `state/egress/config.yaml`（权限 600），只监听 `127.0.0.1:7891`，
  控制接口在 `127.0.0.1:9091`。规则只有两条：名单 `state/egress/blocked_domains.txt` 里的域名走 Apify 住宅代理
  （`proxy.apify.com:8000`，`groups-RESIDENTIAL,country-US`），其余直连。代理密码是 `.env` 的 `APIFY_PROXY_PASSWORD`，
  部署时作为必需凭据写入主机 `.env`。
- 服务启动脚本（`utils/monitor_launchers.services_launcher`，登录时以 root 运行）先安装 mihomo、生成配置并启动 mihomo，
  再启动 Firecrawl 等容器。
- Firecrawl api 的 `PROXY_SERVER` 指向 mihomo（`infra/firecrawl/docker-compose.override.yaml`），所以抓取与 Firecrawl
  监控的检查都经它出网。
- 所有任务默认直连：启动脚本不设 `HTTP(S)_PROXY`。mihomo 在监控主机上转发约 250KB 以上的请求体会挂起直到超时
  （图片双读上传的截图每轮中位数约 2.5MB），同样的请求直连 2 秒内返回。
- Python 直接抓诊所页面的请求（1440px 爬虫 HTML 可见性证据 `crawler_visibility_fetch`、`direct_public_scrape`、
  `render_review` 的图片下载、`discovery_retry`）用 `utils/egress_proxy.clinic_proxies`：名单里的域名经 mihomo，其余直连。
- 抓取前的健康检查包括 mihomo 的控制接口（`utils/monitor_health.py`）：mihomo 停了时本轮失败记为基础设施故障。

## 名单如何维护

`scripts/firecrawl_self_hosted_monitor.SelfHostedMonitor.scrape_document` 在 Firecrawl fastMode 拿不到正文时，
先检测本机能否直连该主机的 443 端口（10 秒）。连不上，就把它的主域名加入名单、让 mihomo 立即重新加载规则，
再抓一次。DNS 解析失败不算屏蔽。查看名单：`promo_pipeline.py egress-proxy blocked --state-dir state`。

## ego-lite

ego-lite 是 Windows 上的 Chromium，不读 HTTP(S)_PROXY。部署时 `utils/monitor_host_tasks.ensure_ego_proxy_policy`
在 `HKLM\SOFTWARE\Policies\Chromium` 写入 `ProxyMode=pac_script` 与 data: 形式的 `ProxyPacUrl`：全部请求交给 mihomo，
由同一份名单决定直连还是走住宅代理；mihomo 不在时 PAC 的 `DIRECT` 照常直连，本机与 tailnet 地址直连。
该键下已有的其他策略保留。
