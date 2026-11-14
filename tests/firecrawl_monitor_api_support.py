"""测试用的本机 HTTP 服务，实现 utils/firecrawl_monitor 用到的 /v2/monitor 接口（形状取自监控主机上的自托管 Firecrawl）。"""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


class MonitorApi:
    def __init__(self) -> None:
        self.monitors: dict[str, dict] = {}
        self.checks: dict[str, list[dict]] = {}
        self.pages: dict[str, list[dict]] = {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def add_check(self, monitor_id: str, finished_at: str, pages: list[dict]) -> str:
        """为监控加一次已完成的检查；pages 为 {url, status, judgment?}。"""
        check_id = uuid4().hex
        self.checks.setdefault(monitor_id, []).insert(0, {"id": check_id, "status": "completed",
                                                         "finishedAt": finished_at})
        self.pages[check_id] = pages
        return check_id

    def _route(self, method: str, path: str, query: dict, body: dict | None) -> tuple[int, dict]:
        if path == "/v2/monitor" and method == "GET":
            return 200, {"success": True, "data": list(self.monitors.values())}
        if path == "/v2/monitor" and method == "POST":
            monitor = {"id": uuid4().hex, **body}
            self.monitors[monitor["id"]] = monitor
            return 200, {"success": True, "data": monitor}
        if match := re.fullmatch(r"/v2/monitor/([^/]+)", path):
            monitor_id = match[1]
            if method == "PATCH":
                self.monitors[monitor_id].update(body)
                return 200, {"success": True, "data": self.monitors[monitor_id]}
            if method == "DELETE":
                del self.monitors[monitor_id]
                return 200, {"success": True}
        if match := re.fullmatch(r"/v2/monitor/([^/]+)/checks", path):
            return 200, {"success": True, "data": self.checks.get(match[1], [])}
        if match := re.fullmatch(r"/v2/monitor/([^/]+)/checks/([^/]+)", path):
            pages = [page for page in self.pages[match[2]] if page["status"] == query["status"][0]]
            return 200, {"success": True, "data": {"id": match[2], "pages": pages}}
        return 404, {"success": False, "error": f"no route {method} {path}"}

    def _handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self):
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                status, payload = api._route(self.command, parts.path, parse_qs(parts.query), body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = _respond

            def log_message(self, *args):
                pass

        return Handler
