# 发现批次 SQL 的自动审阅

定时发现批次的文件（`<批次>_registration|pages|offers|link|activate_*.sql`）不在 `pending-sql --apply` 的无人值守执行之列
（[`monitor_pending_sql.md`](monitor_pending_sql.md)）。本机 launchd 每 5 分钟运行 `promo_pipeline.py discovery-review`
（`scripts/discovery_review.py`，规则在 `utils/discovery_review.py`），有待审文件时启动一次 Claude 会话按本文审阅，再执行它的决定。

## 审阅标准

每个文件给出一个决定：

| 决定 | 用在 |
| --- | --- |
| `apply` | 内容有页面证据、没有过期、不重复 |
| `replace` | 只有一部分有问题：去掉或改正这一部分，其余照写 |
| `reject` | 整个文件都不该写入；批次重新规划该阶段 |
| `hold` | 只限三类：身份无法确认、跳转到第三方域名、人工保护 |

证据足够时自己决定，不留给用户。`hold` 的文件会让批次停在当前阶段，能去掉有问题的部分就用 `replace`。

### 日期

- 只看优惠自身的日期，不看抓取日期。写明的截止日期已过、只限某一天或某个月且已经过去的，算过期。
- 以节日命名的活动（黑色星期五、母亲节、劳动节）在节日结束后算过期；页面写明延长的除外。「November Special」到了 12 月算过期。
- 只写月日没写年份的，先从页面其他内容、标题、网址判断年份。往年的归档页、博客文章算过期。
- 没有写日期、页面仍在展示的优惠有效。

### 页面（pages）

- 更新或停用之前，先看旧内容是否还在页面上（材料里标了抓取与渲染两边的结果）。还在展示的内容被去掉时退回。
- 抓取有、渲染没有时，先查是什么隐藏了它：诊所用 `display:none` 长期隐藏的不算可见；弹窗和滚动后才出现的算可见。
- 库里已经有的卡片换个说法再写一遍、同一方案在同一商家另一页已经入库，算重复，退回。
- 不写入：设备销售、只有分期付款、只有礼品卡、瑜伽等健身次卡、零售商品的自动补货价。礼品卡只是套餐赠品时不影响。
- 会员方案要有名称和费用；疗程套餐、次卡、粉丝会不算会员方案。
- 正文可以改写，金额、百分比、数量和条件必须能在页面上找到。不写中文，不写推断。

### 优惠（offers、activate）

- 价格、原价、折扣、次数与单位数同原文一致；「reduced from $X」是原价，不能写成 `price_model = 'from'`，固定价格也不能写成起价。
- 会员价写 `is_membership_required = true`，非会员价放 `regular_price`；限新客户的写 `is_new_customer_required = true`。
- 套餐写 `is_package = true` 并列出各个项目。项目名里的 `Free` 等价格词会被去掉，去掉后名称不通顺时改成页面列出的内容。
- 建议次数、使用上限不是交付数量。
- 按单位计价的优惠在关联服务之前以停用状态写入，这是正常的。

### 服务关联（link）

项目与服务必须是同一种治疗。出现过的错误关联：

| 项目 | 不要关联到 | 应当关联到 |
| --- | --- | --- |
| VI Peel、VI Chemical Peel | Chemical Peel | VI Peel |
| Filler Reversal | Dermal Filler | Filler Dissolving |
| 眉部提升（神经毒素） | Thread Lift、Skin Tightening、Facial | Neurotoxin |
| 注射剂统称（injectables） | Neurotoxin | 不关联 |
| B12 等维生素注射 | IV Therapy | Vitamin Injection |
| 红蓝光治疗 | Facial | LED Light Therapy |
| Glo2Facial | Dermaplaning | Glo2 Facial |
| RF Microneedling | Microneedling | RF Microneedling |
| 其他品牌的超声紧肤 | Ultherapy (HIFU) | 不关联 |
| 护肤零售商品 | Facial | 不关联 |
| Aspire 积分奖励 | Dysport | 不关联 |

文件里只有个别条目错误时用 `replace` 去掉这几条。

### 商家登记（registration）

- 登记做医疗美容、皮肤护理、激光、注射、整形、纹绣的商家，以及提供面部护理的日间水疗。
- 去掉急诊、脊椎按摩、心理健康、妇产科等无关机构，已登记诊所的医生个人页面，以及没有面部护理或医疗美容项目的头皮、按摩店。
- 同一品牌的不同门店分别登记。登记的网址属于另一家店时去掉这一家：写入后会挂上别家的优惠。
- 用 `replace` 去掉个别商家时，删掉它的 `if exists … stale_place` 与 `insert` 两行。去掉的商家和原因会写进下次同一城市的材料。

### 以前的结果

材料里列出同一页面或商家以前的结果。内容相同且上次的退回原因仍然成立时，直接用同样的原因退回。

## 一轮的过程

1. 选文件：最近一个待审文件到达满 10 分钟，或最早的等满 1 小时，开始一轮，最多 40 个文件。
2. 备材料到 `output/discovery_review/<UTC 时间>/`：`sql/` 是待审文件副本，`pages/` 是页面的渲染文字与抓取文字，`packet.md` 每个文件一节，
   含计划内容、数据库现状、页面上的日期、旧内容是否还在、以前的结果。计划与页面文字经 ssh 由主机上的
   `utils/discovery_review_evidence.py` 读取。
3. 启动 `claude -p`，不加载任何 MCP 服务，最长 2 小时。会话把决定写到 `decision.json`，改正后的 SQL 写到 `corrections/`，
   用 `discovery-review --check <目录>` 核对。
4. 会话结束后由程序核对并执行。决定缺少文件、理由，或改正后的 SQL 有原文件没有的写入（表或动作）时，整轮不执行。
   - `apply` 与 `pending-sql --apply-reviewed` 相同，另外核对内容哈希：审阅之后内容有变化的文件不执行，下一轮重新审阅。
   - `replace` 执行改正后的 SQL，成功后把原文件登记为已执行，批次进入下一阶段。
   - `reject` 与 `pending-sql --reject-reviewed` 相同。
   - 每个文件仍是单独的事务，带数据检查与执行登记；执行后回读执行登记。
5. 发飞书通知：各种决定的数量、数据库拒绝的文件、需要用户决定的文件、会话的说明与恢复会话的命令。

开始与结果记录在本机 `output/self_hosted_monitor_state/costfinder.db` 的 `records`：`discovery_review_round`（文件与内容哈希、
会话 ID、目录）和 `discovery_review_result`（决定、数据库拒绝、去掉的商家）。没有结果记录的一轮由下一次运行接着执行。
会话没有给出完整决定时，同样内容的文件最多再审一次。

`hold` 的文件留在待执行目录，不再自动审阅。用户决定后用 `pending-sql --apply-reviewed <文件名>` 或
`pending-sql --reject-reviewed <文件名> --reason <原因>` 处理。

## 命令

```bash
.venv/bin/python scripts/promo_pipeline.py discovery-review --dry-run          # 只列出现在会审阅的文件
.venv/bin/python scripts/promo_pipeline.py discovery-review                    # 运行一轮
.venv/bin/python scripts/promo_pipeline.py discovery-review --page-text <网址>  # 打印访客看得到的文字
.venv/bin/python scripts/promo_pipeline.py discovery-review --install-schedule # 安装并加载 launchd 定时任务
```

launchd 配置在 `config/launchd/com.costfinder.discovery-review.plist`，输出写入 `output/launchd/discovery_review.log`。
