# 部署后按生产调用验证抽取、决策和读图，每项都要取得正确回答。额外探测只报告通道状态。
# 只核对返回内容不够：读图请求缺少提示词时接口仍返回 200 和合法 JSON，所以要求回答提示词里才有的数字。
# 由 utils/host_code.py 在主机部署目录的 venv 中以 python -m utils.host_model_check 运行，不通过时退出码为 1。
from __future__ import annotations

import json
import struct
import zlib

import requests
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter

from utils import decision_model
from utils.llm_quota_fallback import QuotaFallbackClient, answering_model
from utils.monitor_upstream_results import collect_results
from utils.offer_extraction_llm import build_client_from_env

_IMAGE_SCHEMA = {"type": "object", "properties": {"code": {"type": "integer"}, "color": {"type": "string"}},
                 "required": ["code", "color"], "additionalProperties": False}


def solid_png(rgb: tuple[int, int, int], size: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


# Aura PDX 原文，两轮读图曾把同一金额分别识别为成交价和减免额。
_QUOTE = "$1,000 off Emsculpt Neo"


def extraction(client) -> bool:
    schema = {"type": "object", "properties": {"discount_amount": {"type": "number"}}, "required": ["discount_amount"],
              "additionalProperties": False}
    answer = client.create_json_response(
        [{"role": "user", "content": f"Extract the dollar discount amount as JSON: {_QUOTE}"}], json_schema=schema)
    return answer == {"discount_amount": 1000}


def decision(post) -> bool:
    questions = {"q0": {"type": "noul", "instructions": "Does this text state a discount?"},
                 "q1": {"type": "choice", "instructions": "What does the dollar amount represent?",
                        "criteria": {"discount": "Amount saved", "price": "Price paid"}}}
    response = post(_QUOTE, questions)
    answers = response[1] if isinstance(response, tuple) else response
    return answers["q0"]["noul"] >= 0.5 and answers["q1"]["choice"] == "discount"


def image_read(client) -> bool:
    prompt = 'Return the JSON object {"code": 5521, "color": <main color of the image, one English word>}.'
    answer, metadata = client.create_json_response_with_images(
        prompt, images=[(solid_png((255, 0, 0)), "image/png")], json_schema=_IMAGE_SCHEMA, return_metadata=True, timeout=60)
    return answer["code"] == 5521 and answer["color"].strip().lower() == "red" and metadata["model"] == answering_model(client)


def _check(check, production, routes):
    results = {}
    for name, target in {"production": production, **routes}.items():
        if name in results:
            continue
        with collect_results() as calls:
            try:
                status = "ok" if check(target) else "wrong_answer"
            except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
                status = type(exc).__name__
        results[name] = status
        for call in calls:
            if call.get("http_status"):
                results[call["upstream"]] = f'HTTP {call["http_status"]}'
            else:
                results[call["upstream"]] = call.get("reason", status)
    return results


def _client_check(check, primary_name):
    client = build_client_from_env()
    routes = {}
    if isinstance(client, QuotaFallbackClient):
        routes = {primary_name: client.primary, "cpa": client.fallback}
    # 部署占用监控锁，每个通道只发一次请求，保持生产客户端的错误分类和回退条件。
    for channel in routes.values() or [client]:
        if channel is not None:
            channel.timeout = 60
            for prefix in ("https://", "http://"):
                channel.session.mount(prefix, HTTPAdapter(max_retries=0))
    return _check(check, client, routes)


def main() -> int:
    load_dotenv(".env", override=True)
    results = {
        "extraction": _client_check(extraction, "gemini-text"),
        "decision": _check(decision, decision_model._post, {"startlux": decision_model._post_startlux,
                             "gemini-decision": decision_model._post_gemini, "cpa": decision_model._post_cpa}),
        "image": _client_check(image_read, "gemini-image"),
    }
    print(json.dumps(results, ensure_ascii=False))
    return 0 if all(result["production"] == "ok" for result in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
