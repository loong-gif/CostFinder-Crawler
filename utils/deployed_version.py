from __future__ import annotations

from utils.pipeline_run import PROJECT_ROOT

# 部署脚本在导入检查通过后写入本次部署的 UTC 时间
DEPLOYED_AT_PATH = PROJECT_ROOT / "DEPLOYED_AT"


def deployed_at() -> str:
    """当前代码的部署时间；文件不存在时抛出 FileNotFoundError。"""
    return DEPLOYED_AT_PATH.read_text().strip()
