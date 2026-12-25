# 城市发现积压处理决策

## 已确定

- 2026-12-15 优先处理当前到期城市。北京时间 14:52，服务器仍有 99 个城市到期，Leesburg 已进入登记阶段，尚未生成 places.json。
- 采用常规追问并在本文记录决策和理由，便于区分本次处理措施与长期调度规则。

- 固定以下 99 个城市，后续到期城市沿用日常调度，便于逐城核实本次完成情况。
- 每个城市完成 Google Maps 搜索、符合条件的商家登记和数据库回读，核实下次发现时间并列出被拒记录。网站、优惠和服务关联继续走原流程，避免后续阶段延误商家发现验收。

## 2026-12-15 14:52 北京时间的到期顺序

1. Leesburg|VA, Sterling|VA, West Lake Hills|TX, Campbell|CA, Carlsbad|CA, Charlotte|NC, Chatsworth|CA, Cottonwood|AZ, Denver|CO, Draper|UT
11. Fort Lauderdale|FL, Fort Worth|TX, Franklin|TN, Green Cove Springs|FL, Hollywood|FL, Houston|TX, La Jolla|CA, Lancaster|OH, Mesa|AZ, Miami|FL
21. Mill Creek|WA, Nashville|TN, Oak Creek|WI, Phoenix|AZ, Raleigh|NC, Redlands|CA, Redondo Beach|CA, Reno|NV, Riverside|CA, Riverton|UT
31. Royal Oak|MI, Salt Lake City|UT, San Juan Capistrano|CA, Seattle|WA, Temecula|CA, Toluca Lake|CA, Tulsa|OK, Washington|DC, Wayne|NJ, Northfield|IL
41. Wilmette|IL, Duluth|GA, Powell|TN, Sunset Beach|CA, Suwanee|GA, Aliso Viejo|CA, Forest Lake|MN, Highland Park|IL, Laguna Niguel|CA, Lake Bluff|IL
51. Lincolnshire|IL, Northbrook|IL, Skokie|IL, Vernon Hills|IL, Boise|ID, Broomfield|CO, Erie|CO, Ladera Ranch|CA, Lafayette|CO, Maineville|OH
61. West Chester Township|OH, Elkhorn|NE, Clackamas|OR, Lake Oswego|OR, Leawood|KS, Lenexa|KS, Mars|PA, Moon Township|PA, North Huntingdon|PA, La Mesa|CA
71. North Bethesda|MD, Potomac|MD, Thatcher|AZ, Golden|CO, Thornton|CO, Fargo|ND, Agoura Hills|CA, Granada Hills|CA, Malibu|CA, Mission Hills|CA
81. Northridge|CA, Porter Ranch|CA, Reseda|CA, Simi Valley|CA, South Pasadena|CA, Van Nuys|CA, Cedar Knolls|NJ, Florham Park|NJ, Madison|NJ, Irvine|CA
91. Newport Beach|CA, Oklahoma City|OK, Tucson|AZ, Woodland Hills|CA, Henderson|NV, Boulder|CO, Calabasas|CA, Costa Mesa|CA, Edmond|OK

## 失败处理

- 单个城市抓取失败时，记录城市和失败原因，继续处理其他城市，首轮结束后集中重试。这样可以避免单城故障阻塞其余城市。重试成功并完成登记核验后才计入完成数量。

## 调度与审核

- 仅本次名单临时取消每日 5 城上限，逐城连续处理，完成后恢复日常排期。串行登记避免并发改动商家表导致快照失效。
- 用户授权逐批审核，符合现有规则的登记 SQL 经 MCP 执行并回读核验，身份有歧义的商家单独保留。这样可避免等待逐批确认阻塞后续城市。

## 2026-12-16 验收结果

北京时间 13:07，固定名单中的 99 个城市均已完成商家登记。逐城核对了 99 条独立生产回执、登记后商家快照和下次发现时间，未发现登记不一致。按商家 ID 去重后确认 1,552 家，其中新增 1,084 家。另有 12 条身份存在歧义的地点记录保留在对应批次的 `ambiguous.json` 中。

本机核验明细保存在 `output/discovery_backlog_20261215/verified.json`，生产回执快照为同目录的 `snapshot.json`。临时处理入口已移除，日常调度仍为每天最多 5 城。
