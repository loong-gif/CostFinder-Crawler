import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from utils import egress_proxy

# TEST-NET-1（RFC 5737）：不可路由，TCP 握手超时，与网站在网络层丢弃连接时的表现相同
UNROUTABLE = "192.0.2.1"


@pytest.fixture
def controller(monkeypatch):
    """记录 mihomo 控制接口收到的重新加载请求（本机没有 mihomo 进程）。"""
    reloads = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):  # noqa: N802
            reloads.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(egress_proxy, "CONTROLLER", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(egress_proxy, "CONNECT_TIMEOUT", 2)
    yield reloads
    server.shutdown()


def test_config_routes_listed_domains_through_the_residential_proxy_and_keeps_the_password_private(tmp_path):
    path = egress_proxy.write_config(tmp_path, "secret")
    config = json.loads(path.read_text())
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert config["bind-address"] == "127.0.0.1" and config["mixed-port"] == 7891
    assert config["rules"] == ["RULE-SET,blocked,apify-residential", "MATCH,DIRECT"]
    assert config["proxies"][0]["password"] == "secret" and config["proxies"][0]["server"] == "proxy.apify.com"
    assert config["rule-providers"]["blocked"]["path"] == str(egress_proxy.blocked_file(tmp_path).resolve())
    assert egress_proxy.blocked_domains(tmp_path) == []


def test_a_site_that_drops_the_connection_is_routed_once_and_a_reachable_one_is_not(tmp_path, controller, monkeypatch):
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    real_getaddrinfo = socket.getaddrinfo

    def resolve(host, service, *args, **kwargs):
        # dropped.example 解析到不可路由地址；reachable.example 解析到本机监听的端口；其余照常解析
        if host.endswith("dropped.example"):
            return real_getaddrinfo(UNROUTABLE, 443, *args, **kwargs)
        if host.endswith("reachable.example"):
            return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)
        return real_getaddrinfo(host, service, *args, **kwargs)

    monkeypatch.setattr(egress_proxy.socket, "getaddrinfo", resolve)
    assert egress_proxy.route_if_blocked(tmp_path, "https://www.dropped.example/specials") is True
    assert egress_proxy.blocked_domains(tmp_path) == ["dropped.example"]
    assert controller == ["/providers/rules/blocked"]
    # 已在名单里的域名不再检测；能连上的网站不进名单
    assert egress_proxy.route_if_blocked(tmp_path, "https://dropped.example/other") is False
    assert egress_proxy.route_if_blocked(tmp_path, "https://reachable.example/specials") is False
    assert egress_proxy.blocked_domains(tmp_path) == ["dropped.example"] and len(controller) == 1
    listener.close()


def test_model_apis_bypass_mihomo_and_clinic_sites_do_not():
    # mihomo 在监控主机上转发约 250KB 以上的请求体会挂起：模型接口按 NO_PROXY 直连
    from requests.utils import should_bypass_proxies
    model_urls = ["https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-lite:generateContent",
                  "https://api.bamboonode.dev/v1/decisions"]
    assert all(should_bypass_proxies(url, no_proxy=egress_proxy.NO_PROXY) for url in model_urls)
    assert not should_bypass_proxies("https://clinic.example/specials", no_proxy=egress_proxy.NO_PROXY)
