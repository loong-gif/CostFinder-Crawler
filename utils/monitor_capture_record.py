"""监控抓取结果的落盘：每次抓取的证据记录，以及 Firecrawl 判定有变化的页面的待处理事件。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from utils import state_docs
from utils.monitor_price_store import atomic_json, digest, now


def record_page(name: str, page, rendered: dict | None, state_dir: Path,
                change: Mapping[str, Any] | None) -> bool:
    """保存抓取证据；change（utils/monitor_changes 的变化说明）不为空时入队处理，返回是否入队。
    rendered 为 None 表示这个监控组不核验可见性。"""
    artifact_id, artifact_path = save_artifact(page, rendered or {}, state_dir)
    if change is None:
        return False
    # 同一次 Firecrawl 判定只入队一次；Firecrawl 抓不到、按周期处理的页面每次抓取各自入队
    event_id = digest([name, page.url, change.get("check_id") or artifact_id])
    enqueue(state_dir, {"monitor_name": name, "url": page.url, "firecrawl": dict(change)},
            change["change_type"], event_id, artifact_id, artifact_path)
    return True


def save_artifact(page, rendered: dict, state_dir: Path) -> tuple[str, Path]:
    """保存每次抓取的原始响应与可见性证据。"""
    artifact_id = uuid4().hex
    artifact_path = state_dir / "evidence" / (artifact_id + ".json")
    accessible = (rendered.get("browser") or {}).get("accessible")
    atomic_json(artifact_path, {"url": page.url, "captured_at": now(),
                "markdown": page.markdown, "raw_response": page.response,
                "failed_attempts": list(page.failed_attempts), "rendered": rendered, "browser_fallback": bool(page.failed_attempts and accessible)})
    return artifact_id, artifact_path


def enqueue(state_dir: Path, event: dict[str, Any], change_type: str, event_id: str, artifact_id: str,
            artifact_path: Path) -> None:
    event_path = state_dir / "events" / (event_id + ".json")
    if not state_docs.exists(event_path):
        atomic_json(event_path, {**event, "event_id": event_id, "status": "pending",
                    "change_type": change_type, "created_at": now(),
                    "artifact_id": artifact_id, "artifact_path": str(artifact_path)})
