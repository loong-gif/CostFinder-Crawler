# 促销和会员抽取模块

统一入口为 `python scripts/promo_pipeline.py <command> [...]`。命令清单、用途和写库方式见
`scripts/promo_pipeline.py` 中的 `COMMANDS`。参数和 `--apply` 要求与各脚本一致。

脚本通过 `utils/` 共享代码，脚本之间不互相导入。

- `utils/promo_page_discovery.py` 筛选候选页面。入选后仍需抽取内容并校验价格证据。
- `utils/promo_extraction.py` 负责模型抽取、校验 payload 和证据、合并条目。
- `utils/promo_paths.py` 提供 `normalized_host` 和 `sanitized_output_path`。
- `utils/decision_model.py` 提供 StartLux 客户端和回答缓存。`utils/page_decisions.py` 定义 URL 和页面类型问题。其他语义问题见[决策模型](decision_model.md)。
