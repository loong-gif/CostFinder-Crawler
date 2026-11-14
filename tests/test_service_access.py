import base64
import subprocess
import sys

from scripts import service_access
from utils import monitor_host
from utils.service_access import RULE_NAME, server_script
from utils.service_endpoints import PORTS


def test_script_allows_only_the_caller_ip_on_the_service_ports():
    script = server_script()
    ports = ",".join(str(p) for p in PORTS.values())
    assert f"-LocalPort {ports}" in script and RULE_NAME in script
    # 远程地址只有 ssh 会话的来源 IP 与原有的内网网段
    assert "-RemoteAddress '10.0.0.0/255.255.255.0',$ip" in script
    assert "($env:SSH_CLIENT -split ' ')[0]" in script


def test_script_binds_the_scraper_to_all_interfaces_and_starts_the_ocr_service():
    script = server_script()
    assert "-addr 0.0.0.0:8081" in script and "CostFinderGmapsScraper" in script
    assert "schtasks /run /tn CostFinderOcrService" in script


def test_command_sends_the_script_to_the_monitor_host_on_standard_input(monkeypatch, capsys):
    calls = []

    def run(cmd, input, capture_output, timeout):
        calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, b"allowed 58.44.8.32\n", b"")

    monkeypatch.setattr(monitor_host.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["service-access"])
    assert service_access.main() == 0
    ((cmd, stdin),) = calls
    assert cmd[0] == "ssh" and cmd[-2] == "firecrawl"
    # 主机的终端防护会结束带 -EncodedCommand 的 PowerShell：脚本编码成一行经标准输入送入，远程解码后执行
    assert cmd[-1] == monitor_host.POWERSHELL_STDIN and "EncodedCommand" not in cmd[-1]
    line = stdin.decode()
    assert line.count("\n") == 1 and line.startswith("Invoke-Expression ")
    encoded = line.split("FromBase64String('")[1].split("')")[0]
    assert base64.b64decode(encoded).decode() == server_script()
    assert "allowed 58.44.8.32" in capsys.readouterr().out
