# 决策模型

需要按含义下的判断交给 StartLux Decision 27B AutoThink，不写关键词正则。例如：这段文字是什么 offer、这个名称是不是服务名、这个页面是促销页还是文章、这个价格是不是促销价。
模型经 Bamboo Relay 调用：`POST https://api.bamboonode.dev/v1/decisions`，密钥是 `.env` 中的 `BAMBOO_API_KEY`。
StartLux 请求失败（网络异常、HTTP 错误、回答不完整）时，同一进程之后的请求改由 Gemini Decision 1 回答：
`POST https://generativelanguage.googleapis.com/v1beta/decisions`，模型 `gemini-decision-1`，密钥 `GEMINI_API_KEY`。
两个接口都无法回答且配置了 `CPA_API_KEY` 时，通过监控主机的 CPA 调用 `gpt-6-luna`。每次切换都记录 `decision_model_fallback`。所有路径均不可用或最终结果缺少问题、选项无效、概率超出范围时，当前请求失败。各渠道使用相同的业务问题和写入检查。
监控主机部署时必须带上这两个密钥，见 `utils/deploy_credentials.py` 的 `REQUIRED_KEYS`。

## 用法

- `utils/decision_model.py` 中的 `ask(状态文本, {问题名: 问题})` 将同一状态文本的问题合并，每次请求最多 40 个问题。回答按实际模型、状态文本和问题缓存在状态库的 `decisions` 表。按 StartLux、Gemini、CPA 的顺序读取缓存。测试缓存放在已忽略的 `outputs/test_decision_cache`，跨运行保留（`tests/conftest.py`）。
- 问题有两种：`choice` 在给定选项中选一个，每个选项写明含义；`noul` 回答"是"的概率，判断阈值为 0.5。模型只返回概率，不返回理由。
- 问题只在下列模块定义，调用方不自己写问题：

| 模块 | 判断 |
| --- | --- |
| `utils/decision_questions.py` | offer 是什么（咨询、会员费、会员预付、零售产品、礼品卡、会员或活动对象、片段、只有赠送）、条款段落、常规批量价格、item 名称（泛称、句子片段、会员/活动/礼品卡）、卡片条件句、新客与会员限制、单个价格是否为优惠价 |
| `utils/page_decisions.py` | URL 页面类型（促销、会员、价格表、服务、文章、其他）、价格行是否指向服务、页面 offer 类型、费用科普文章、其他城市或分店的页面、只在其他城市提供的会员、内容片段是否为模板文字或识别乱码、搜索结果是否为本诊所的优惠 |
| `utils/service_decisions.py` | 服务关联时 item 是服务枚举里的哪一个（选项为全部枚举值加"多个服务""无法确定"，通用名称只在原文没写出同族具体名称时成立）、精确词典之外的服务类别、非服务名称、未写品牌的注射类项目、枚举之外的设备、按数量区分 tox 与填充剂、Botox 套餐总价、会员承诺期 |
| `utils/price_decisions.py` | 价格的角色（常规、促销、会员、起价或套餐总价、市场均价、不是价格）、价目行是否为具名小治疗、页面是否以某服务为主、图片种类（促销、会员、站点小图、其他）、页面文字是否写明促销或随购买赠送、不带货币符号的数字是否为价格、网站模板文字与小标题、条款链接 |

- 同一页面或同一批数据的问题先一次问完（各模块的 `prefetch_*`、`answers`），逐条判断时读缓存。
- 以下仍是确定性检查：价格、百分比、单位、日期的格式解析，括号配对、长度、标点等结构检查，精确词典与枚举。可见性与可追溯性检查不交给模型，渲染结果与 HTML 才是可见性证据（AGENTS.md）。blanket 模式与 `promotion_rules.DISCOUNT_EVIDENCE_PATTERN` 与数据库触发器一致，同样保留正则。

## 改问题的措辞

判断与项目规则不一致时，先用 `outputs/` 下的探测脚本查看各选项的概率，再在选项说明里写明项目规则。例如会员权益列表里的价格是会员价；条款段落即使重述了折扣也属于条款。不要把测试用例的原文抄进选项。
两个含义相近、都可能成立的判断不放在同一个 `choice` 里，例如"条款段落"与"促销"。这种情况改成单独的 `noul`：两个选项会分摊概率，`noul` 不会。
