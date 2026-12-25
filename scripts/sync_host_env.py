# 让监控主机 .env 的两个 Gemini 密钥与本机一致（utils/host_env.py）。launchd 每 5 分钟执行一次 --apply。
# 有变化的密钥先按主机的模型设置各请求一次，不可用就都不写入，主机继续用原来的密钥。
from __future__ import annotations

import argparse
import os
from typing import Mapping

import requests
from dotenv import dotenv_values, load_dotenv

from utils import decision_model
from utils.host_env import MODEL_SETTINGS, SYNCED_KEYS, sync
from utils.launchd_agents import install_plist, load_agent
from utils.monitor_host import HOST
from utils.monitor_price_store import atomic_json, read_json
from utils.offer_extraction_llm import build_client_from_env
from utils.pipeline_run import PROJECT_ROOT
from utils.run_notification import send_text

LAUNCHD_LABEL = "com.costfinder.sync-host-env"
ENV_PATH = PROJECT_ROOT / ".env"
# 已就哪一次保存的 .env 发过通知：同一份有问题的 .env 每 5 分钟检查一次，只通知一次
NOTIFIED_PATH = PROJECT_ROOT / "state" / "host_env_notified.json"

_QUESTION = {"q0": {"type": "noul", "instructions": 'Does this text state a price? Text: "Botox $10 per unit"'}}
_SCHEMA = {"type": "object", "properties": {"price": {"type": "number"}}, "required": ["price"],
           "additionalProperties": False}


def _ask_gemini(key: str) -> None:
    os.environ["GEMINI_API_KEY"] = key
    decision_model._post_gemini("Text from a clinic website.", _QUESTION)


def _decision(values: Mapping[str, str], settings: Mapping[str, str]) -> None:
    _ask_gemini(values["GEMINI_API_KEY"])


def _extraction(values: Mapping[str, str], settings: Mapping[str, str]) -> None:
    if settings["LLM_BACKEND"].strip().lower() == "cpa":
        # 主机的抽取直接用 CPA，LLM_MODEL 不是 Gemini 模型：改用 Gemini 决策接口确认这把密钥可用
        return _ask_gemini(values["LLM_API_KEY"])
    # 与主机抽取入口相同的客户端选择；不带 CPA_API_KEY，主模型不可用时不会被备用模型掩盖
    os.environ.update({name: settings[name] for name in MODEL_SETTINGS}, LLM_API_KEY=values["LLM_API_KEY"], CPA_API_KEY="")
    client = build_client_from_env()
    if client is None:
        raise ValueError("主机的 LLM_MODEL 没有配置")
    client.create_json_response([{"role": "user", "content": "Extract the price as JSON: Botox $10 per unit"}],
                                json_schema=_SCHEMA)


def unusable(values: Mapping[str, str], changed: list[str], settings: Mapping[str, str]) -> list[str]:
    """有变化的密钥中不可用的，返回变量名与原因。"""
    checks = {"LLM_API_KEY": ("抽取", _extraction), "GEMINI_API_KEY": ("决策", _decision)}
    problems = []
    for name in changed:
        purpose, check = checks[name]
        try:
            check(values, settings)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            problems.append(f"{name}（{purpose}）不可用：{type(exc).__name__} {str(exc)[:200]}")
    return problems


def refuse(problem: str) -> int:
    print(f"host env not synced: {problem}", flush=True)
    version = ENV_PATH.stat().st_mtime_ns
    if read_json(NOTIFIED_PATH, {}).get("env_saved_at") != version:
        load_dotenv(ENV_PATH, override=True)
        send_text(f"【CostFinder 主机密钥未同步】{problem}\n监控主机继续使用原来的密钥；修正本机 .env 后会自动重试。")
        atomic_json(NOTIFIED_PATH, {"env_saved_at": version})
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Keep the two Gemini keys of the monitor host's .env the same as this machine's (prints the names of differing keys without --apply)")
    parser.add_argument("--apply", action="store_true", help="write the differing keys to the monitor host")
    parser.add_argument("--install-schedule", action="store_true", help="install and load the launchd agent")
    parser.add_argument("--host", default=HOST)
    args = parser.parse_args()
    if args.install_schedule:
        path = install_plist(LAUNCHD_LABEL)
        load_agent(LAUNCHD_LABEL, path)
        print(f"loaded {path}")
        return 0
    local = dotenv_values(ENV_PATH)
    if missing := [name for name in SYNCED_KEYS if not local.get(name)]:
        return refuse("本机 .env 缺少 " + "、".join(missing))
    values = {name: local[name] for name in SYNCED_KEYS}
    current = sync(values, host=args.host)
    changed = current["changed"]
    if not changed:
        print("host env in sync", flush=True)
        return 0
    if not args.apply:
        print("differs: " + ", ".join(changed))
        return 0
    if problems := unusable(values, changed, current["settings"]):
        return refuse("；".join(problems))
    print("synced: " + ", ".join(sync(values, checked=current, host=args.host)["changed"]), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
