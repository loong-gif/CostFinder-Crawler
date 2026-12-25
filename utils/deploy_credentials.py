# 部署写入监控主机的 .env 内容；由 scripts/deploy_monitor_price_sync.py 使用，凭据只经 SSH stdin 传输
from __future__ import annotations

import json

from utils.monitor_host import remote_python

# 主机 .env 由部署整体替换：只读令牌必须存在，其余凭据存在才写入
# BAMBOO_API_KEY：语义判断交给决策模型（utils/decision_model.py）；GEMINI_API_KEY：StartLux 失败时的 Gemini Decision 1
# APIFY_PROXY_PASSWORD：被网站屏蔽的域名经 Apify 住宅代理出网（utils/egress_proxy.py）
REQUIRED_KEYS = ("SUPABASE_READONLY_TOKEN", "BAMBOO_API_KEY", "GEMINI_API_KEY", "APIFY_PROXY_PASSWORD")
OPTIONAL_KEYS = ("FIRECRAWL_SELF_HOSTED_API_KEY",
                 "LLM_API_KEY", "LLM_API_URL", "LLM_API_BASE", "LLM_MODEL", "LLM_BACKEND", "CPA_API_KEY",
                 "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_NOTIFY_OPEN_ID")


def host_env(values) -> bytes:
    lines = [key+"="+json.dumps(values[key]) for key in REQUIRED_KEYS]
    lines += [key+"="+json.dumps(values[key]) for key in OPTIONAL_KEYS if values.get(key)]
    return ("\n".join(lines)+"\n").encode()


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
