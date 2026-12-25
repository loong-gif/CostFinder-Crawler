# 部署写入监控主机的 .env 内容；由 scripts/deploy_monitor_price_sync.py 使用，凭据只经 SSH stdin 传输
from __future__ import annotations

import inspect
import io
import json

from dotenv import dotenv_values

from utils.monitor_host import remote_python

# 主机 .env 由部署整体替换：只读令牌必须存在，其余凭据存在才写入
# BAMBOO_API_KEY：语义判断交给决策模型（utils/decision_model.py）；GEMINI_API_KEY：StartLux 失败时的 Gemini Decision 1
# APIFY_PROXY_PASSWORD：被网站屏蔽的域名经 Apify 住宅代理出网（utils/egress_proxy.py）
REQUIRED_KEYS = ("SUPABASE_READONLY_TOKEN", "BAMBOO_API_KEY", "GEMINI_API_KEY", "APIFY_PROXY_PASSWORD")
OPTIONAL_KEYS = ("FIRECRAWL_SELF_HOSTED_API_KEY",
                 "LLM_API_KEY", "LLM_API_URL", "LLM_API_BASE", "LLM_MODEL", "LLM_BACKEND", "CPA_API_KEY",
                 "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_NOTIFY_OPEN_ID",
                 "COSTFINDER_WEBHOOK_URL", "COSTFINDER_WEBHOOK_SECRET")

# 本地 .env 未配置这些 key 时，部署保留监控机原有 .env 中的值，避免整体替换清掉 Webhook 配置
HOST_PRESERVED_KEYS = ("COSTFINDER_WEBHOOK_URL", "COSTFINDER_WEBHOOK_SECRET")


def host_env(values) -> bytes:
    lines = [key+"="+json.dumps(values[key]) for key in REQUIRED_KEYS]
    lines += [key+"="+json.dumps(values[key]) for key in OPTIONAL_KEYS if values.get(key)]
    return ("\n".join(lines)+"\n").encode()


def keep_host_env(new: bytes, old: bytes) -> bytes:
    """部署整体替换监控机 .env 时：本地未配置的 HOST_PRESERVED_KEYS 沿用监控机原有 .env 中的值。"""
    incoming = dotenv_values(stream=io.StringIO(new.decode()))
    existing = dotenv_values(stream=io.StringIO(old.decode()))
    kept = [key + "=" + json.dumps(existing[key]) for key in HOST_PRESERVED_KEYS
            if not incoming.get(key) and existing.get(key)]
    if not kept:
        return new
    text = new.decode()
    if text and not text.endswith("\n"):
        text += "\n"
    return (text + "\n".join(kept) + "\n").encode()


# 由主机部署目录的 .venv 执行（系统 Python 没有 dotenv）：参数是主机原有的 .env，新内容从标准输入读取，合并结果写到标准输出
KEEP_HOST_ENV_SCRIPT = (f"import io,json,sys\nfrom dotenv import dotenv_values\nHOST_PRESERVED_KEYS={HOST_PRESERVED_KEYS!r}\n"
                        + inspect.getsource(keep_host_env)
                        + "sys.stdout.buffer.write(keep_host_env(sys.stdin.buffer.read(),open(sys.argv[1],'rb').read()))\n")


def sync_cpa_key(host: str, key: str | None) -> None:
    if not key:
        raise RuntimeError("CPA_API_KEY is missing from the local .env")
    child = ("import sys\nfrom dotenv import dotenv_values,set_key\n"
             "path='/home/loong/costfinder_monitor/.env'\nkey=sys.stdin.read()\n"
             "existing=dotenv_values(path).get('CPA_API_KEY')\n"
             "if existing and existing != key: raise RuntimeError('CPA_API_KEY differs on server')\n"
             "set_key(path,'CPA_API_KEY',key)\nprint('CPA key configured')")
    code = ("import os,subprocess,sys\n"
            "os.environ['TMPDIR']='/home/loong/costfinder_monitor/state/tmp'\n"
            "os.makedirs(os.environ['TMPDIR'],exist_ok=True)\n"
            f"subprocess.run(['/home/loong/costfinder_monitor/.venv/bin/python','-c',{child!r}], "
            "input=sys.stdin.buffer.read(),check=True)\n")
    print(remote_python(code, stdin=key.encode(), host=host))
