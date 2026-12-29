# 99 城商家身份复核

2026-12-16 核对 12 个批次中各 1 条身份歧义记录。12 个 Google Place ID 均未出现在当日 3,010 条生产商家快照中。逐项比较同城同名、同城同门牌号、同网站和相同街道地址记录后，**没有一条可以关联到原候选商家 ID**。其中 11 条属于同品牌不同门店，1 条因共用 Facebook 域名进入候选名单。

按本轮 Google Maps 评分、评论数、网站和类别筛选，9 条达标，3 条评论不足 50 条。按现有跨城市共用网站的保护规则，12 条均继续保留在候选记录中。达标的 9 家可作为独立门店审核，不能将 Place ID 回填给异地商家。此次仅复核身份，未执行商家新增、合并或修改。

## 逐项证据

按原批次顺序排列。官网路径用于定位来源，完整网址和 Place ID 见核验明细。VIO Med Spa 与 Restore Hyper Wellness 的 9 个门店页均显示与 Google Maps 相符的地址和电话。评分与评论数采用本轮抓取值。

| 搜索城市与实际门店 | Google Maps 门店地址 | 评分 / 评论数 | 原候选 ID | 身份依据与处置 |
|---|---|---|---|---|
| Sterling · Lau Skincare & Day Spa | 107 Free Ct Ste 100, Sterling, VA | 4.4 / 15 | 1908 | Facebook 账户为 `lauskincarespa`，原商家为 `ednasalonspa`。Yahoo Local 列出同名商家及门牌号，未核实独立官网与房号。评论不足，保留候选。 |
| Campbell · Skin Laundry at The Pruneyard | 1875 S Bascom Ave Ste 360, Campbell, CA | 4.3 / 119 | 2185 | Skin Laundry 的 `/locations/campbell` 标题确认城市，The Pruneyard 的 `/leasing/` 列出该品牌及商场地址。独立门店达标，房号仅见于本轮地图。 |
| Charlotte · VIO Med Spa Rea Farms | 9905 Sandy Rock Pl Ste G, Charlotte, NC | 4.9 / 209 | 1720 | `/charlotte/`，980-470-4846。独立门店达标。 |
| Fort Lauderdale · VIO Med Spa | 921 SE 17th St Unit B-2, Fort Lauderdale, FL | 4.9 / 345 | 1720 | `/fort-lauderdale/`，954-687-1846。独立门店达标。 |
| Houston · VIO Med Spa West U | 3849 Bellaire Blvd, Houston, TX | 4.9 / 115 | 1720 | `/west-u/`，346-771-6630。独立门店达标。 |
| Raleigh · VIO Med Spa Brier Creek | 8211 Brier Creek Pkwy Ste 101, Raleigh, NC | 4.8 / 44 | 1720 | `/raleigh-brier-creek/`，984-316-9890。评论不足，保留候选。 |
| Redondo Beach · Restore Hyper Wellness | 403 N Pacific Coast Hwy Ste 104, Redondo Beach, CA | 4.9 / 284 | 1008、1347 | `/locations/ca-redondo-beach-ca113`，424-222-7311。独立门店达标。 |
| Highland Park 搜索结果 · VIO Med Spa Deerfield | 740 Waukegan Rd Ste 112, Deerfield, IL | 4.6 / 25 | 1720 | `/deerfield/`，224-533-1100。门店位于 Deerfield。评论不足，保留候选。 |
| Laguna Niguel · Restore Hyper Wellness | 32411 Golden Lantern Ste A, Laguna Niguel, CA | 4.9 / 366 | 1008、1347 | `/locations/ca-laguna-niguel-ca001`，949-312-2626。独立门店达标。 |
| Northbrook · Restore Hyper Wellness | 936 Willow Rd, Northbrook, IL | 5.0 / 204 | 1008、1347 | `/locations/il-northbrook-il002`，224-261-8168。独立门店达标。 |
| Erie · Restore Hyper Wellness | 2934 Arapahoe Rd Unit 140, Erie, CO | 4.9 / 293 | 1008、1347 | `/locations/co-erie-co050`，720-370-3330。独立门店达标。 |
| Northridge · California Dermatology Institute | 18433 Roscoe Blvd Ste 104, Northridge, CA | 4.6 / 449 | 2304 | NPPES 登记号 `1316650047` 的主要执业地址和电话 888-367-1850 相符。独立门店达标，官网 `/dermatologist-northridge/` 未能独立读取。 |

## 生产商家对照

以下记录在生产快照中均缺少 Google Place ID。网站域名相同无法证明两个地址属于同一门店。

| 商家 ID | 名称 | 生产地址 |
|---|---|---|
| 1908 | Edna Salon Spa | 4011 NW 23rd St, Oklahoma City, OK |
| 2185 | Skin Laundry – Village at Topanga | 6320 CA-27 #1617, Woodland Hills, CA |
| 1720 | VIO Med Spa | 2100 28th St, Boulder, CO |
| 1008 | Restore Hyper Wellness | 5840 N Classen Blvd, Oklahoma City, OK |
| 1347 | Restore Hyper Wellness | 2835 Pearl St Ste D, Boulder, CO |
| 2304 | California Dermatology Institute | 1211 N Broadway, Santa Ana, CA |

## 复查依据

- 本机 `output/discovery_quality_20261216/identity_review.json` 保存逐项地图资料、原候选 ID、批次、回执和生产对照记录。同目录的 `snapshot.json` 为只读生产快照。
- 服务器 `state/scheduled_discovery/<批次>/` 保存 `places.json`、`ambiguous.json` 和 `registration.json`。按 `output/discovery_backlog_20261215/verified.json` 的登记回执核对了全部 12 条。
- 身份匹配规则见 `utils/discovery_logic.py` 的 `match_master`，筛选条件见 `config/discovery_filters.py` 的 `passes_filter`。三条未达标记录后续须满足连续两次达标要求。
