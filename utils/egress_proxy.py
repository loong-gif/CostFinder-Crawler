# 被网站在网络层屏蔽的域名经 Apify 住宅代理出网，其余直连。
# 一些诊所网站丢弃监控主机 IP 的连接（443 端口 TCP 握手超时），Firecrawl 与本机请求都抓不到。
# 本机运行 mihomo（infra/egress_proxy/，只监听 127.0.0.1:7891），规则：名单内的域名走 Apify 住宅代理，其余 DIRECT。
# Firecrawl 容器（PROXY_SERVER）与 ego-lite（PAC）经它出网。任务默认直连，不设 HTTP(S)_PROXY；
# Python 直接抓诊所页面的请求用 clinic_proxies 只让名单里的域名经 mihomo。
# 名单 <state>/egress/blocked_domains.txt 由抓取失败时的检测自动维护：直连 443 端口连不上的域名加入名单，
# mihomo 立即重新加载规则。代理密码是 .env 的 APIFY_PROXY_PASSWORD。
from __future__ import annotations

import fcntl
import json
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

import requests

from utils.promo_page_discovery import registrable_root

PROXY_URL = "http://127.0.0.1:7891"
CONTROLLER = "http://127.0.0.1:9091"
STATE_DIR = Path(__file__).resolve().parents[1] / "state"
PROVIDER = "blocked"
UPSTREAM = "apify-residential"
APIFY_PROXY = {"server": "proxy.apify.com", "port": 8000, "username": "groups-RESIDENTIAL,country-US"}
CONNECT_TIMEOUT = 10


def egress_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "egress"


def blocked_file(state_dir: Path) -> Path:
    return egress_dir(state_dir) / "blocked_domains.txt"


def mihomo_config(state_dir: Path, password: str) -> dict:
    """mihomo 的配置（JSON 是 YAML 的子集，mihomo 直接读取）。"""
    return {
        "mixed-port": 7891, "bind-address": "127.0.0.1", "allow-lan": False, "mode": "rule", "ipv6": False,
        "log-level": "warning", "external-controller": CONTROLLER.removeprefix("http://"),
        "proxies": [{"name": UPSTREAM, "type": "http", **APIFY_PROXY, "password": password}],
        "rule-providers": {PROVIDER: {"type": "file", "behavior": "domain", "format": "text",
                                     "path": str(blocked_file(state_dir).resolve())}},
        "rules": [f"RULE-SET,{PROVIDER},{UPSTREAM}", "MATCH,DIRECT"],
    }


def write_config(state_dir: Path, password: str) -> Path:
    """写出 mihomo 配置（含代理密码，权限 600）；名单文件不存在时建一个空名单。"""
    directory = egress_dir(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    blocked_file(state_dir).touch()
    if os.geteuid() == 0:
        # 服务任务以 root 运行：名单由监控任务（loong）追加，目录与名单保持状态目录所有者
        owner = Path(state_dir).stat()
        for created in (directory, blocked_file(state_dir)):
            os.chown(created, owner.st_uid, owner.st_gid)
    path = directory / "config.yaml"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(mihomo_config(state_dir, password), handle, ensure_ascii=False)
    return path


def blocked_domains(state_dir: Path) -> list[str]:
    path = blocked_file(state_dir)
    if not path.exists():
        return []
    return [line.strip().removeprefix("+.") for line in path.read_text().splitlines() if line.strip()]


def _reload() -> None:
    response = requests.put(f"{CONTROLLER}/providers/rules/{PROVIDER}", timeout=10, proxies={"http": None, "https": None})
    response.raise_for_status()


def direct_unreachable(host: str) -> bool:
    """直连 host:443 建立不了 TCP 连接（超时或被拒）。DNS 解析失败不算：那是域名本身的问题。"""
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for family, kind, proto, _, address in addresses:
        with socket.socket(family, kind, proto) as connection:
            connection.settimeout(CONNECT_TIMEOUT)
            if connection.connect_ex(address) == 0:
                return False
    return True


def clinic_proxies(url: str, state_dir: Path = STATE_DIR) -> dict[str, str] | None:
    """Python 直接抓诊所页面时用：名单里的域名经 mihomo（再转住宅代理），其余直连（返回 None）。"""
    domain = registrable_root(urlsplit(url).hostname or "")
    if domain and domain in blocked_domains(state_dir):
        return {"http": PROXY_URL, "https": PROXY_URL}
    return None


def route_if_blocked(state_dir: Path, url: str) -> bool:
    """直连连不上 url 的主机时把它的域名加入名单并让 mihomo 重新加载；返回是否新加入了名单。"""
    host = urlsplit(url).hostname or ""
    domain = registrable_root(host)
    if not host or domain in blocked_domains(state_dir):
        return False
    try:
        unreachable = direct_unreachable(host)
    except socket.gaierror:
        return False
    if not unreachable:
        return False
    path = blocked_file(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if domain not in blocked_domains(state_dir):
            handle.write(f"+.{domain}\n")
    _reload()
    return True
