# CostFinder 系统文档

更新日期：2026-11-19。字段、约束与数据规模取自生产库（Supabase 项目 `kdlpkjzcnbkjcvwsvlwn`）当日的只读查询。

字段名与外键以生产库为准，[`schema/live_schema_snapshot.json`](schema/live_schema_snapshot.json) 是仓库内保存的字段清单；`config/sql/archive/` 是历史脚本，不代表当前结构，不要执行。

## 文档目录

| 文件 | 章节 |
| --- | --- |
| [CostFinders.md](CostFinders.md) | [1. 项目概述](#1-项目概述)、[2. 数据模型](#2-数据模型) |
| [docs/costfinder-pipeline.md](docs/costfinder-pipeline.md) | [3. 数据管线](docs/costfinder-pipeline.md#3-数据管线)、[4. 写入与数据库保护](docs/costfinder-pipeline.md#4-写入与数据库保护)、[5. 监控与自动维护](docs/costfinder-pipeline.md#5-监控与自动维护) |
| [docs/costfinder-infra-history.md](docs/costfinder-infra-history.md) | [6. 基础设施与使用的技术](docs/costfinder-infra-history.md#6-基础设施与使用的技术)、[7. 近期重要优化（2026-10 至 2026-11）](docs/costfinder-infra-history.md#7-近期重要优化2026-10-至-2026-11)、[8. Schema 变更记录](docs/costfinder-infra-history.md#8-schema-变更记录)、[9. 提交记录](docs/costfinder-infra-history.md#9-提交记录) |

---

## 1. 项目概述

CostFinder 收集美国医美诊所公开网页上的服务价格、会员计划与促销优惠，整理成可追溯、可比较的结构化数据，供网页前端展示与比价。数据分为四类问题：

- 诊所是谁：`master_business_info`
- 诊所提供什么服务、常规价是多少：`clinic_services`
- 诊所有哪些会员计划与促销活动：`clinic_memberships`、`clinic_promotions`
- 一个优惠具体花多少钱、省多少钱：`promo_offer_master`、`promo_offer_items`、`promo_offer_terms`

### 1.1 端到端流程

```mermaid
flowchart LR
  A[Google Maps 抓取服务<br/>发现商家] --> B[登记<br/>master_business_info]
  B --> C[页面发现<br/>Firecrawl Map + 价格证据]
  C --> D[页面审核与渲染核验<br/>ego-lite]
  D --> E[抓取<br/>自托管 Firecrawl]
  E --> F[抽取促销与会员<br/>extract-pages]
  F --> G[抽取 Offer 与 Item<br/>extract-offers]
  G --> H[关联服务<br/>link-services]
  H --> I[(Supabase<br/>PostgreSQL)]
  I --> J[Next.js 前端<br/>Vercel]
  K[Firecrawl /v2/monitor<br/>每日变化判定] --> L[监控同步<br/>monitor]
  L --> I
```

### 1.2 数据规模（2026-11-19）

| 指标 | 数量 |
| --- | --- |
| 商家（`master_business_info`） | 1,626（126 个城市） |
| 常规服务（`clinic_services`） | 2,118 |
| 会员计划（`clinic_memberships`） | 1,080 |
| 促销活动（`clinic_promotions`） | 551，其中有效 399 |
| Offer（`promo_offer_master`） | 4,889，其中有效 3,335 |
| Offer Item（`promo_offer_items`） | 5,376 |

---

## 2. 数据模型

### 2.1 表与职责

| 层次 | 表 | 职责 |
| --- | --- | --- |
| 商家 | `master_business_info` | 诊所身份、地址、官网、社交链接、Google 评分，是全部数据的根 |
| 常规服务 | `clinic_services` | 非促销的标准服务目录与常规单价 |
| 会员计划 | `clinic_memberships` | 会员档位、费用、收费周期、权益列表 |
| 促销活动 | `clinic_promotions` | 一个促销页面的活动级证据：标题、内容、起止日期、有效状态 |
| 优惠 | `promo_offer_master` | 一个独立、可比较的价格优惠 |
| 优惠项目 | `promo_offer_items` | 优惠包含的服务、数量与单价 |
| 优惠条款 | `promo_offer_terms` | 最低购买量、优惠码、兑换频率、是否需咨询、能否叠加等条款 |
| 写入登记 | `admin_audit_log` | 每个已执行的待执行 SQL 文件的登记行 |

原始抓取结果保存在本地文件存储（`state/raw/`，`utils/raw_file_store.py`），生产库中没有原始抓取表。

### 2.2 表关系

```mermaid
erDiagram
  master_business_info ||--o{ clinic_services : business_id
  master_business_info ||--o{ clinic_memberships : business_id
  master_business_info ||--o{ clinic_promotions : business_id
  master_business_info ||--o{ promo_offer_master : business_id
  clinic_promotions ||--o{ promo_offer_master : promotion_id
  clinic_memberships ||--o{ promo_offer_master : membership_plan_id
  promo_offer_master ||--o{ promo_offer_items : offer_id
  promo_offer_master ||--o| promo_offer_terms : offer_id
  clinic_services ||--o{ promo_offer_items : service_id
```

一个 Offer 的来源恰好是一个促销活动或一个会员计划（`promotion_id` 与 `membership_plan_id` 至多一个非空，有效 Offer 必须恰好一个）。

### 2.3 通用语义

布尔字段允许 `NULL` 时统一按三值理解：

- `true`：来源明确确认是
- `false`：来源明确确认不是
- `NULL`：来源没有说明、尚未判断或历史数据未知

### 2.4 `master_business_info`（商家）

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `business_id` | bigint PK | 商家主键 |
| `name`、`address`、`city` | text | 名称、地址、城市 |
| `category` | text | 业态，例如 Medical spa |
| `website` | text | 官网，页面发现的入口 |
| `facebook_url`、`instagram_url` | text | 社交链接 |
| `google_place_id` | text | Google 地点 ID，登记时的判重键 |
| `review_count`、`score` | bigint / float | 评论数与评分 |
| `logo`、`phone`、`phone_source` | text | 标志图片、电话及其来源 |
| `created_at`、`updated_at` | timestamptz | 审计时间 |

商家只由 `register-businesses` 登记或刷新，抽取流程只读取这张表。

### 2.5 `clinic_services`（常规服务）

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `service_id` | bigint PK identity | 自动生成 |
| `business_id` | bigint NOT NULL FK | 所属商家，商家删除时级联删除 |
| `service_name` | `clinic_service_name_enum` | 标准化服务名，只能取枚举值 |
| `regular_price` | numeric(10,2) | 一个 `unit_type` 的日常价格；来源没有常规价时为 `NULL` |
| `unit_type` | text | 计价单位：`unit`、`treatment`、`syringe`、`session`、`package`、`vial`；未知时为 `NULL`，不填占位值 |
| `service_area` | text | 价格对应的治疗部位（face、underarms 等），无区分时为 `NULL` |
| `source_url` | text | 常规价的来源页面 |
| `service_category` | enum，生成列 | 由 `clinic_service_category_for_name(service_name)` 自动生成，不能手写 |

`regular_price` 始终是单位价格。来源写 `Botox $14/unit`，促销写 `100 units Botox for $1,000` 时，`regular_price` 仍是 `14.00`；整个 Offer 的常规总价 `14 × 100 = 1400` 记在 `promo_offer_master.regular_price`。促销页、博客、市场价区间与套餐总价不能写入 `regular_price`（`utils/service_price_guard.py`）。

`link-services` 识别出商家目录中没有的服务时，新建一行 `clinic_services`：`service_name` 取枚举值，`regular_price` 为 `NULL`，Offer 价格不当作常规价。

### 2.6 服务分类（`service_name` → `service_category`）

| Category | service_name |
| --- | --- |
| Neurotoxin | Botox, Dysport, Xeomin, Jeuveau, Daxxify, Letybo, Myobloc, Neurotoxin |
| Dermal Filler | Dermal Filler, Juvéderm, Restylane, Radiesse, Belotero, RHA Filler, Skinvive, Filler Dissolving, Sculptra, Thread Lift, Versa, Evolysse |
| Microneedling | Morpheus8, RF Microneedling, SkinPen Microneedling, Sylfirm X, Microchanneling, Microneedling |
| Facial | Hydrafacial, DiamondGlow, Dermaplaning, Glo2 Facial, Facial, Chemical Peel, Customized Facial, Lunchtime Peel, PRX Skin Perfecting, Perfect Derma Peel, VI Peel, Microdermabrasion |
| Laser & Light | IPL Photofacial, BBL Photofacial, LED Light Therapy, CO2 Laser, CoolPeel, Halo Laser, Moxi Laser, Picoway, Vbeam, ClearSilk, Laser Genesis, Laser Treatment, Pearl Fractional, Tattoo Removal, Fraxel, Clear + Brilliant |
| Skin Tightening | Skin Tightening, Sofwave, Tixel, Ultherapy, Thermage, HIFU, Forma, Emface |
| Laser Hair Removal | Laser Hair Removal |
| Wellness | NAD Therapy, IV Therapy, Vitamin Injection, Weight Loss, Hormone Therapy, Peptide Therapy, Wellness, Massage, Hair Restoration |
| Regenerative Injectable | Regenerative Injectable, PRP, PRF, Exosome Therapy, EZ Gel, PDRN, PRFM |
| Body Contouring | Body Contouring, CoolSculpting, Kybella, Lipo Dissolve, Emsculpt |

Offer 抽取 schema 的服务枚举在运行时从数据库读取（`fn_clinic_service_names()`），与线上枚举始终一致。

### 2.7 `clinic_memberships`（会员计划）

例：`Glow Membership — $99/month — 12 month commitment`。

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `plan_id` | bigint PK | 会员计划主键 |
| `business_id` | bigint FK | 所属商家 |
| `membership_name` | text | 计划正式名称 |
| `membership_price` | numeric(12,2) | 一个收费周期的费用，`$99/month` → `99.00` |
| `billing_period` | text | `monthly`、`annual`、`quarterly`、`one_time`；不明确时为 `NULL` |
| `minimum_commitment_months` | bigint | 最低承诺月数，没有说明时为 `NULL` |
| `benefits` | jsonb | 权益列表，字符串数组 |
| `source_url` | text | 会员页地址 |
| `is_ocr_required` | boolean | 主要信息是否在图片里 |
| `need_browser` | boolean | 页面是否需要浏览器渲染才能取得内容 |
| `is_offer_extracted` | boolean | 是否存在关联 Offer，由数据库触发器派生，流程不写 |

写入规则：

- 身份键 `(business_id, 规范化 source_url, membership_name)` 由唯一索引约束。
- 类型判定为 `membership` 的页面只写会员计划。名称与费用都可见才写入；看不到的权益设为 `NULL`。
- 会员权益中的具体折扣进一步形成 `promo_offer_master`，自动带上 `membership_plan_id`，`is_membership_required` 不能为 `false`。

### 2.8 `clinic_promotions`（促销活动）

一个促销页面一行，后续可拆出多个 Offer。

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `promotion_id` | bigint PK | 促销主键 |
| `business_id` | bigint FK | 所属商家 |
| `promotion_title` | text | 来源页面的 `<title>` 原文，由代码取得，不经过 LLM；通用标题依次退到 `og:title`、第一个一级标题 |
| `source_url` | text | 促销页地址 |
| `campaign_start_date`、`campaign_end_date` | date | 页面上全部 Offer 属于同一活动且截止日期相同时才填写，否则为 `NULL`；要求 `end >= start` |
| `is_active` | boolean | 设为 `false` 时，触发器把下属有效 Offer 一并停用；停用 Offer 不影响上游促销 |
| `promotion_content` | jsonb | 页面可见的促销内容，字符串数组，可以改写措辞，但每条都必须能追溯到页面 |
| `is_offer_extracted` | boolean | 是否存在关联 Offer，由数据库触发器派生 |
| `is_ocr_required` | boolean | 主要信息是否在图片里 |
| `screenshot` | text | 页面截图地址，用于交叉核验 |
| `requires_cf_verification` | boolean | 是否需要额外核验 |

写入规则（全部由触发器与唯一索引强制执行）：

- 身份键 `(business_id, 规范化 source_url)` 唯一。规范化由数据库函数 `fn_source_url_key` 完成：小写主机名（去掉 `www.` 与默认端口）、小写路径（去掉末尾斜杠）、排序后的非跟踪查询参数。Python 侧使用同一套规则（`utils/source_url.py`）。
- 子页面的上级路径含 specials、promotions、offers、deals 时合并到上级 hub 页面，Offer 挂在 hub 下。
- 路径不含促销关键词的价目页，内容必须有明确折扣证据（% off、$ off、save、BOGO、原价与优惠价对比），单纯标价不写入。
- 写入时已过期的活动丢弃；只有月日的日期取观察当年，读不出的日期为 `NULL`。每日 `deactivate-expired` 停用过期促销。
- 内容不得含链接、图片标记或 URL；全店通用（blanket）优惠的文字不得为绕过检查而改写。
- 页面消失、过期或不再有折扣时停用（`is_active = false`），不删除。

### 2.9 `promo_offer_master`（优惠）

一行是一个独立、可比较的价格优惠。

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `id` | bigint PK identity | Offer ID |
| `business_id` | bigint FK | 所属商家 |
| `promotion_id` / `membership_plan_id` | bigint FK | 来源，至多一个非空 |
| `offer_raw_text` | text | 来源对优惠的完整描述，取卡片上带折扣的标题行，条款段落作为条件 |
| `regular_price` | numeric(10,2) | 整个 Offer 的常规总价，`> 0` 或 `NULL` |
| `discount_price` | numeric(10,2) | 整个 Offer 的优惠价，`>= 0`，不高于 `regular_price` |
| `discount_amount` | numeric(10,2) | 优惠金额，`> 0` 或 `NULL`；两个价格都有时由数据库计算 |
| `discount_percent` | numeric(5,2) | 折扣百分比，范围 `(0, 100]`；两个价格都有时由数据库计算 |
| `price_model` | text NOT NULL | 来源的价格表达方式：`total` / `per_unit` / `from`，默认 `total` |
| `is_membership_required` | boolean | 是否必须是会员 |
| `is_new_customer_required` | boolean | 是否仅限新客；`false` 不代表仅限老客 |
| `conditions` | text[] | 其他条件，一条一个元素；`NULL` 为尚未处理，空数组为来源没有额外限制 |
| `is_package` | boolean NOT NULL | Item 多于一个时为 `true`，由数据库维护 |
| `offer_fingerprint` | text | 身份与去重指纹，由触发器根据来源、Item、原文与价格维护；有效 Offer 的指纹唯一 |
| `is_active` | boolean | 当前可用状态，受激活条件约束（见 2.12） |

Offer 必须是完整的陈述句。表格片段、括号不成对的文字、礼品卡、咨询费、零售产品、纯赠品不写入。

### 2.10 `promo_offer_items`（优惠项目）

| 字段 | 类型 | 定义 |
| --- | --- | --- |
| `offer_item_id` | bigint PK identity | 自动生成 |
| `offer_id` | bigint NOT NULL FK | 所属 Offer，Offer 删除时级联删除 |
| `item_name` | text | 项目的短名称（不超过 60 个字符），保留来源的商业名称，不替换为推断的服务枚举 |
| `service_id` | bigint FK | 同一商家的 `clinic_services`；无法可靠关联时为 `NULL` |
| `delivered_units` | smallint | 来源明确写出的交付数量，正整数；未说明时为 `NULL` |
| `unit_price` | numeric(12,4) | 单位优惠价，`>= 0` 或 `NULL` |

同一 Offer 内同一 `service_id` 只能出现一次。blanket 优惠（全部服务、全部产品等）只有一个 Item，`service_id` 为 `NULL`，因此出现在诊所与城市页面，不出现在具体服务页面；类别内的折扣（例如 all IV services）可以关联该类别的服务。`rename-items` 命令按定义重写有问题的 `item_name`。

### 2.11 价格语义

`price_model` 记录来源如何表达价格：

| price_model | 来源示例 | 存储 |
| --- | --- | --- |
| `total` | `100 units Botox for $1,000` | `discount_price = 1000`，`delivered_units = 100`，`unit_price = 10`，满足 `unit_price × delivered_units = discount_price` |
| `per_unit` | `Botox $10/unit` | `discount_price = 10`，`unit_price = 10`，两者必须相等 |
| `from` | `Laser treatment from $199` | `discount_price = 199`，表示起价 |

优惠金额与百分比：`regular_price = 500`、`discount_price = 400` 时，数据库自动得到 `discount_amount = 100.00`、`discount_percent = 20.00`。来源只写 `20% off` 时可以只填 `discount_percent`；只写 `$50 off` 时可以只填 `discount_amount`。有效 Offer 至少要有一个大于 0 的 `discount_price`、`discount_percent` 或 `discount_amount`（约束 `chk_promo_has_discount`）。

会员价与非会员价：同一规格同时标出 Member 与 Non-Member 价格时，只写一条会员 Offer，非会员价作为它的 `regular_price`。

套餐（`is_package = true`）：`Botox + Hydrafacial package for $499` 只记 `discount_price = 499`，各 Item 的 `unit_price` 为 `NULL`。没有来源证据时不拆分套餐价格。

所有金额与百分比必须能在页面上追溯；划线价保留标记（例如 `~~$135~~`）。

`extract-offers` 对每个 Offer（含套餐）用来源行的 `promotion_content` 或 `benefits` 核验原文、价格、数量、客户限制与条件，抽取模型返回的结果本身不能作为依据：原文或条件找不到依据时拒绝该 Offer，价格等字段找不到依据时清空（`utils/offer_evidence_validator.py`）。

### 2.12 Offer 激活条件

触发器 `prevent_incomplete_offer_activation` 在以下任一情况把 `is_active` 改回 `false`：

1. `promotion_id` 与 `membership_plan_id` 不是恰好一个非空。
2. 来源促销不属于同一商家、未激活或已过 `campaign_end_date`；来源会员计划不属于同一商家。
3. 没有任何 Item。
4. 有 Item 的 `item_name` 为空，或其 `service_id` 指向其他商家或不存在的服务。
5. `per_unit` Offer 的 `discount_price` 为空，或某个 Item 的 `unit_price` 与之不相等。
6. 非套餐 Offer 的 `unit_price × coalesce(delivered_units, 1)`（`per_unit` 时为 `unit_price`）不等于 `discount_price`。

未关联服务的 Item 不阻止激活。写入顺序固定为：先以未激活状态插入 Offer，再写 Item，核对价格与来源后激活。

### 2.13 `promo_offer_terms`（优惠条款）

| 字段 | 定义 |
| --- | --- |
| `offer_id`、`membership_plan_id` | 所属 Offer 或会员计划 |
| `min_quantity`、`min_unit` | 最低购买数量与单位 |
| `promo_code` | 优惠码 |
| `raw_terms` | 条款原文数组 |
| `is_new_customer_required`、`is_returning_customer_required`、`is_membership_required` | 客户资格 |
| `redemption_frequency` | 兑换频率 |
| `requires_consultation`、`is_not_combinable`、`is_one_per_patient` | 需咨询、不可叠加、每人限一次 |

### 2.14 消费者侧的表

这三张表属于消费者侧流程，抽取管线不写入。

| 表 | 职责 | 关键字段 |
| --- | --- | --- |
| `profiles` | 消费者账号资料；`select-city` 读取其中的城市统计需求 | `id`、`first_name`、`last_name`、`phone`、`phone_verified_at`、`verification_status`、`location_city`、`location_state`、`alerts_email`、`alerts_sms`、`status` |
| `claims` | 消费者对某个优惠的意向与诊所跟进过程 | `id`、`consumer_id`、`deal_id`、`business_id`、`status`、`preferred_date`、`preferred_time`、`booked_date`、`booked_time`、`expires_at`、`relayed_at`、`relay_method` |
| `business_reviews` | 商家的 Google Maps 评论 | `id`、`business_id`、`google_review_id`、`rating`、`review_text`、`images`、`published_at` |
