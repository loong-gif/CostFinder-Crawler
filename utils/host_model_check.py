# 部署后用主机磁盘上的代码各跑一次：Gemini 抽取、Gemini 决策、Gemini 读图、Gemini 连接失败后改用 CPA 读图。
# 只核对返回内容不够：读图请求缺少提示词时接口仍返回 200 和合法 JSON，所以要求回答提示词里才有的数字。
# 由 utils/host_code.py 在主机部署目录的 venv 中以 python -m utils.host_model_check 运行，不通过时退出码为 1。
from __future__ import annotations

import json
import struct
import zlib

import requests
from dotenv import load_dotenv

from utils import decision_model
from utils.offer_extraction_llm import build_client_from_env

_IMAGE_SCHEMA = {"type": "object", "properties": {"code": {"type": "integer"}, "color": {"type": "string"}},
                 "required": ["code", "color"], "additionalProperties": False}


def solid_png(rgb: tuple[int, int, int], size: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def extraction() -> bool:
    client = build_client_from_env()
    schema = {"type": "object", "properties": {"price": {"type": "number"}}, "required": ["price"],
              "additionalProperties": False}
    answer = client.create_json_response(
        [{"role": "user", "content": "Extract the price as JSON: Botox $10 per unit"}], json_schema=schema)
    return answer == {"price": 10} and client.answered_model == client.primary.model


def decision() -> bool:
    question = {"q0": {"type": "noul", "instructions": 'Does this text state a price? Text: "Botox $10 per unit"'}}
    return decision_model._post_gemini("Text from a clinic website.", question)["q0"]["noul"] >= 0.5


def image_read(code: int, rgb: tuple[int, int, int], color: str, *, gemini_down: bool) -> bool:
    client = build_client_from_env()
    client._gemini_image_backed_off = lambda: False
    if gemini_down:
        client.primary.base_url = "http://127.0.0.1:9"  # 真实的连接失败，走线上同一条回退路径
    prompt = f'Return the JSON object {{"code": {code}, "color": <main color of the image, one English word>}}.'
    answer, metadata = client.create_json_response_with_images(
        prompt, images=[(solid_png(rgb), "image/png")], json_schema=_IMAGE_SCHEMA, return_metadata=True, timeout=60)
    expected = client.fallback.model if gemini_down else client.primary.model
    return answer["code"] == code and color in answer["color"].lower() and metadata["model"] == expected


CHECKS = {
    "gemini_extraction": extraction,
    "gemini_decision": decision,
    "gemini_image": lambda: image_read(5521, (255, 0, 0), "red", gemini_down=False),
    "cpa_image_fallback": lambda: image_read(7319, (0, 0, 255), "blue", gemini_down=True),
}


def main() -> int:
    load_dotenv(".env", override=True)
    results = {}
    for name, check in CHECKS.items():
        try:
            results[name] = "ok" if check() else "wrong_answer"
        except (requests.RequestException, RuntimeError, ValueError, KeyError, AttributeError) as exc:
            results[name] = f"{type(exc).__name__}: {str(exc)[:200]}"
    print(json.dumps(results, ensure_ascii=False))
    return 0 if set(results.values()) == {"ok"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
