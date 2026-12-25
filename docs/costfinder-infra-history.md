# CostFinder 系统文档：基础设施与变更记录

接 [CostFinders.md](../CostFinders.md)。

## 6. 基础设施与使用的技术

### 6.1 运行环境

| 位置 | 内容 |
| --- | --- |
| 本机 Mac | 会话操作、Supabase MCP 写入、launchd 每 5 分钟执行待执行 SQL |
| 监控主机（72.52.161.65，Windows + WSL1） | 自托管 Firecrawl 及其 monitor 补丁、google-maps-scraper、PaddleOCR 服务、Windows 版 ego-lite、mihomo 出网代理、全部定时任务（部署目录 `/home/loong/costfinder_monitor`） |
| Supabase | 生产数据库 `kdlpkjzcnbkjcvwsvlwn` |
| Vercel | 前端部署 |

本机经服务器的 Tailscale 地址访问 Firecrawl、抓取服务与 OCR，服务器的 Tailscale-In 规则放行 tailnet 内的全部端口，与本机公网 IP 无关；监控主机上的任务用 127.0.0.1（`utils/service_endpoints.py`）。监控主机的计划任务 CostFinderPortWatch 每分钟检查动态端口，超过 8000 时记录占用最多的进程。

监控主机与本机的同步由两个本机 launchd 任务完成，日志在 `output/launchd/`，结果有变化时发飞书：

- **密钥**（`com.costfinder.sync-host-env`，每 5 分钟）：主机 `.env` 的 `LLM_API_KEY` 与 `GEMINI_API_KEY` 以本机 `.env` 为准，其余变量不改动。有变化的密钥先按主机的模型设置各请求一次，不可用就不写入；旧文件保存为主机上的 `.env.previous`。
- **代码**（`com.costfinder.sync-host-code`，每 10 分钟）：把本机 `main` 上已提交的版本检出到 `output/host_release/` 后部署，不读写工作区里未提交的内容。完整测试没有全部通过，或主机上有没有提交到 `main` 的改动时不部署。写入代码后，部署脚本在主机上持锁运行 `utils/host_model_check.py`（Gemini 抽取、决策、读图与 CPA 读图回退），通过才更新 `DEPLOYED_AT` 并放行定时任务，不通过就恢复部署前的文件，等 `main` 有新提交再试。部署中断时每一轮先恢复主机，确认恢复之前不再部署。人工停用的计划任务保持停用。

主机上直接替换过的文件必须提交到 `main`，否则代码同步一直停在“没有部署”。`main` 里是改写后的版本、与主机内容不同时，核对后运行 `sync-host-code --supersede <文件...>` 允许覆盖；主机上的文件之后再被改动会重新拦下。

### 6.2 使用的技术

| 技术 | 用途 |
| --- | --- |
| Python 3.11 | 数据管线全部命令 |
| 自托管 Firecrawl | 抓取、站点地图、搜索、`/v2/monitor` 页面变化判定 |
| google-maps-scraper | 商家发现 |
| ego-lite（Chromium） | 渲染核验、拦截站点的兜底抓取 |
| PaddleOCR（PP-OCRv6） | 图片中的促销与会员权益识别 |
| mihomo + Apify 住宅代理 | 被屏蔽站点的出网分流 |
| StartLux Decision 27B / Gemini Decision 1 | 含义判断 |
| Gemini、CPA 备用模型 | 卡片切分与服务匹配 |
| Supabase + PostgreSQL | 生产数据，触发器与唯一索引强制执行数据规则 |
| SQLite | 监控主机的运行与监控记录 |
| 飞书机器人 | 运行通知 |
| Next.js 16、React 19、TypeScript、Tailwind CSS 4 | 网页前端 |
| Vercel、@vercel/analytics、@vercel/speed-insights | 前端部署与监测 |
| jj（Jujutsu） | 版本管理，提交前手动运行 `sh .githooks/pre-commit` |

---

## 7. 近期重要优化（2026-10 至 2026-11）

### 7.1 写入安全

- **标准流程与单一入口**（10-29，`4079a8d`）：全部处理并入 `promo_pipeline.py`；读取经快照并逐表核对行数，写入是经 MCP 执行的单个 DO 块；一次性脚本归档，钩子与测试阻止新增。起因是读取截断后清空重写丢失过数据，同一页面有 22 组重复促销。
- **数据库硬约束**（11-03、11-12）：促销身份唯一索引、hub 合并、标题、过期与价目页折扣证据触发器；blanket 优惠、内容链接、批量删除、新增表或列都由数据库拒绝。
- **`is_offer_extracted` 改由数据库派生**（11-09，`1bd3c57`）：流程不再写这个字段，派生结果始终与 Offer 是否存在一致。
- **监控写入无人值守执行**（11-10，`322d411`）：监控主机生成待执行 SQL，本机 launchd 每 5 分钟经 MCP 执行；每个文件在同一事务内运行批次闸门 B–J 并核对证据时长，违规整体回滚、移入 `rejected/` 后重新规划。

### 7.2 抽取准确性与稳定性

- **确定性字段**（11-05 至 11-07）：条件、新客标志、单价、百分比、数量、日期改由代码从卡片与条款原文提取，清空缓存连续三次结果一致。
- **条款证据与横幅优惠**（11-07）：顺着卡片的条款链接取得条件；全站横幅优惠只在促销中心页写入一条；页面级日期只在全部 Offer 同属一个活动时填写，避免长期 Offer 被过期停用。
- **含义判断交给决策模型**（11-14、11-15，`9529155`、`1fca9db`、`8e4990b`）：Offer 范围、项目名、条件、页面类型、分店、服务类别、价格角色与促销信号由 StartLux 决策模型判断，删除对应的关键词正则；回答缓存保证重复处理结果不变。
- **决策模型备用与回答校验**（11-19，`551c94a`、`e7d6811`）：StartLux 失败时改用 Gemini Decision 1，缺少必需字段的回答按失败处理。
- **抽取输入与输出完整性**（11-15、11-17）：页面文字原样发给抽取模型，被截断的回答报错；只有价格的 Offer 原文结合卡片判断后拒绝。
- **服务关联**（11-08、11-09）：Facial Balancing 等易混项目单独处理，页面未写品牌时保留通用服务，未确认的关联交给 `link-services`。

### 7.3 可见性证据与渲染效率

- **爬虫 CSS 可见性**（11-10、11-11，`846be92`、`6c51933`）：按 1440px 宽度解析页面样式表判定可见性，能完全判定的页面直接用爬虫内容作证据，不再渲染。起因是只看行内样式会把外部样式表隐藏的旧促销当成可见。
- **一次截图**（11-11，`680f5a2`）：每次渲染只截一张整页图，OCR 图块从中裁切。
- **只渲染需要处理的页面**（11-14，`a0abead`）：抓取时不渲染，只有入队处理的事件才渲染；只重新处理有变化的页面。
- **ego-lite 稳定性**（11-10）：打开网站前拒绝浏览器权限，监控自动收回自己的任务空间；页面结果分段编号传回，避免输出截断。

### 7.4 监控与运维

- **Firecrawl `/v2/monitor` 判定页面变化**（11-14，`f741319`）：自托管 Firecrawl 打补丁开启监控功能，每日任务只处理判定为有意义变化的页面；此前每天抓取约 240 页、处理 300 至 500 个事件，用时 5 至 10 小时。
- **监控自动处理**（11-10，`ea74e8d`）：失败自动分类，站点失败满 14 天移出、30 天复查，基础设施故障单独统计，人工审查只剩三类。
- **SQLite 运行记录**（11-14，`514bd2e`、`441c6d2`）：运行、输出、报告与监控记录存入 `state/costfinder.db`，历史文件按规则清理（首次清理释放 112 GB）。
- **任务运行上限与阶段计时**（11-14、11-15，`7926f6b`、`b43cae4`）：超时任务整体结束并通知；记录每个监控阶段与事件步骤的耗时。
- **出网分流**（11-15、11-16，`901d26b`、`69eaca4`）：屏蔽监控主机的网站自动改走住宅代理，ego-lite 经 PAC 策略使用同一名单。
- **服务自恢复**（11-16）：OCR 服务停止后 5 分钟内重启；慢速 LLM 生成延长等待时间并取消重试；端口耗尽时记录占用进程。
- **定时发现**（11-11，`7527ea4`）：城市发现与主题搜索批次在监控主机上每 5 分钟推进，月度配额用尽后改用备用模型继续运行，部署不中断监控。
- **直连服务**（11-09，`d28e28e`）：Firecrawl、抓取服务与 OCR 改为直连端口，删除频繁断开的 SSH 隧道。

### 7.5 数据维护

- **Offer 停用持续运行**（11-18，`4c5c2dd`）：监控部分失败时，已消失 Offer 的停用照常执行。
- **只有金额的 Offer 保留**（11-18，`128141d`）：监控激活时保留只有优惠金额的 Offer；全部 Item 被移除的单价 Offer 不再激活（`655882f`）。
- **未关联服务的单价 Offer 可以激活**（11-08）：激活条件不再要求每个 Item 都关联服务。

---

## 8. Schema 变更记录

| 日期 | 迁移 | 变更 |
| --- | --- | --- |
| 2026-09-12 | `enforce_active_offer_items`、`conditions_text_array`、`offer_quality_activation_guards` | 有效 Offer 必须有 Item；`conditions` 改为 `text[]`；激活检查 |
| 2026-09-14 | `sync_offer_promotion_active` | 促销停用时级联停用下属 Offer |
| 2026-09-15 | `add_promo_offer_master_is_package` | 新增 `is_package`，由 Item 数量自动维护 |
| 2026-09-15 | `convert_clinic_service_name_category_to_enums` | `service_name` 改为枚举，`service_category` 改为由服务名生成的枚举列 |
| 2026-09-15 | `normalize_offer_prices`、`enforce_offer_price_invariants` | 价格规范化与单项价格不变量 |
| 2026-09-15 | `rename_promo_offer_items_quantity_to_delivered_units` | `quantity` 更名为 `delivered_units` |
| 2026-09-18 | `promo_offer_terms_p0_columns` | `promo_offer_terms` 新增兑换频率、需咨询、不可叠加、每人限一次 |
| 2026-09-19 | `add_clinic_service_enum_values`、`rebuild_clinic_service_category_for_name` | 扩充服务枚举（Versa、Evolysse、EZ Gel 等），新增 Skin Tightening 类别并重建映射 |
| 2026-09-22 | `preserve_promo_offer_item_titles` | 保留来源的 Item 名称 |
| 2026-11-03 | `promotion_identity_guards` | 来源 URL 规范化函数、促销与会员身份唯一索引、hub 合并、标题、过期与折扣证据触发器、过期停用函数、服务名只读函数 |
| 2026-11-06 | `sync_is_offer_extracted` | Offer 变化时重算 `is_offer_extracted` |
| 2026-11-08 | `allow_unmapped_per_unit_offer_activation` | 未关联服务的 Item 不阻止激活；`per_unit` Offer 的单价必须等于优惠价 |
| 2026-11-09 | `derive_is_offer_extracted_on_source_write` | 促销与会员写入时由数据库派生 `is_offer_extracted` |
| 2026-11-12 | `hard_constraints` | blanket 优惠、内容链接、禁止清空与批量删除、禁止新增表和列 |
| 2026-11-20 | `quality_write_guards` | 激活过期判定改用洛杉矶日期；active Offer 原文结构（括号、删除线标记、估价标记、`from $X`）；Item 名称结构与同商家服务；active Offer 保留 Item；active 行只停用不删除；会员名称与费用、隐藏权益存 NULL；标题不是 URL；active 促销有内容；目录价为正 |
| 2026-11-20 | `schema_growth_nested_ddl` | 禁止新增表和列的检查沿用外层语句开始前的记录，Supabase `ensure_rls` 建表后执行的嵌套 `ALTER TABLE` 不再覆盖记录 |

---

## 9. 提交记录

| 日期 | 提交 | 内容 |
| --- | --- | --- |
| 2026-11-19 | `e7d6811`、`551c94a` | 决策模型回答校验；StartLux 失败时改用 Gemini Decision 1；小时重试跳过暂停事件 |
| 2026-11-18 | `4c5c2dd`、`128141d`、`655882f` | 监控失败时 Offer 停用照常运行；保留只有金额的 Offer；阻止 Item 全部移除的单价 Offer 激活 |
| 2026-11-17 | `a9d77cc` | 页面文字原样发给抽取模型，截断的回答报错 |
| 2026-11-16 | `69eaca4`、`3e65fce`、`d899ec9`、`0503e38`、`9a7c80d` | ego-lite 经 PAC 使用出网代理；记录端口耗尽进程；OCR 服务自动重启；慢速生成不重试；部署时检查 fastMode 抓取 |
| 2026-11-15 | `901d26b`、`8e4990b`、`1fca9db`、`b43cae4`、`f0596b3` | 住宅代理分流；价格角色、页面类型、分店与服务类别交给决策模型；记录阶段耗时；删除废弃逻辑 |
| 2026-11-14 | `9529155`、`f741319`、`a0abead`、`441c6d2`、`514bd2e`、`7926f6b` | Offer 范围、项目名与条件交给决策模型；Firecrawl 监控判定页面变化；只渲染需要处理的页面；运行与监控记录存入 SQLite；任务运行上限 |
| 2026-11-11 | `7527ea4`、`6c51933`、`680f5a2`、`afccee2` | 服务器定时发现；可完全判定的爬虫内容作为可见性证据；每次渲染一张截图；排除其他城市的页面 |
| 2026-11-10 | `846be92`、`ea74e8d`、`322d411`、`a497f6d` | 爬虫可见性解析页面 CSS；监控自动处理失败；本机无人值守执行待执行 SQL；监控主机经只读端点读取数据库 |
| 2026-11-09 | `d28e28e`、`1bd3c57`、`fee1853`、`c6180c0`、`11eda81`、`721fb91`、`f28cde6` | 直连服务、删除 SSH 隧道；`is_offer_extracted` 由数据库派生；阶段一自动化；数据质量读快照并自动处理发现；批次闸门读一次快照；extract-offers 自行处理重复与第二轮；主题搜索 |
| 2026-11-06 | `5abb949`、`1540d38`、`350147c` | 先 fastMode 后浏览器抓取；清理项目、加入文件大小钩子、拆分超大文件 |
| 2026-11-05 | `73001cf`、`a88eedf`、`142008f` | 促销内容与会员权益的语义硬性检查；按标题与价格事实绑定促销卡片；会员权益完整性 |
| 2026-10-29 | `4079a8d` | 标准促销流程、只经 MCP 写入、数据库保护 |
| 2026-10-15 | `be2f3d8` | Supabase 客户端统一经 `load_supabase_client` 创建 |
| 2026-10-14 | `f8932f4` | 持久化数据质量规则、每日审计与批次闸门 |
| 2026-09-22 | `5b09afd` | 保留来源的 Item 名称 |
| 2026-09-20 | `141f94f` | 工作区检查点：Offer 质量与促销同步技能、可见性 QA、会员与促销修复工具 |
| 2026-09-12 | `034a04d` | Offer 条件回填、条件 schema 与证据校验 |
| 2026-09-09 | `cdb8500` | 删除一次性产物与废弃代码，加入 Firecrawl 监控迁移与 Offer 质量语义 |
| 2026-09-08 | `fc9819a` | 上游 Offer 修复、来源链接与指纹回填、自托管 Firecrawl 监控 |
| 2026-09-05 | `001da33`、`b8f7a6d` | 缺少促销的商家审计；允许没有日期的促销 |
| 2026-08-23 | `85d2798` | staging 重抓改用统一的 Supabase 客户端 |
| 2026-08-18 | `4ec6a3b`、`3f00cf7` | PaddleOCR 2.x 与 3.x 兼容；Item 写入格式统一与失败隔离 |
| 2026-08-08 | `f6a70de` | Gemini 图片抽取与 Firecrawl 云端客户端 |
| 2026-08-01 | `134474a` | 开启公开数据的 realtime |
| 2026-07-24 | `868e887` 等 | CF 5.4 Botox 与填充剂 CSV 导入 |
