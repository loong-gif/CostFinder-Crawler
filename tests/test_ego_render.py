from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from pathlib import Path

from utils.ego_render import RENDER_SCRIPT, render_failure, render_pages, shard_command

CHROME = ["Our board-certified injectors have served the community for over ten years with natural results. " * 4]


class _Ego:
    """ego-lite 渲染脚本的替身：按 render_review_deep.js 的输出格式把分片写成 out 文件。
    outcomes[url] 依次给出每次渲染的结果（"ok"、"blocked" 或错误文本）。"""

    def __init__(self, outcomes):
        self.outcomes, self.runs = outcomes, []

    def __call__(self, shard_path: Path, out_path: Path, timeout_ms: int) -> None:
        shard = json.loads(shard_path.read_text())
        self.runs.append((shard["name"], [item["url"] for item in shard["items"]]))
        results = []
        for item in shard["items"]:
            outcome = self.outcomes[item["url"]].pop(0)
            record = {"url": item["url"], "checked_at": f"run{len(self.runs)}"}
            if outcome == "ok":
                record["result"] = {"texts": [*CHROME, "Botox $10 per unit"], "images": [], "controls": 0, "clicked": 0}
            elif outcome == "blocked":
                record["result"] = {"texts": ["Access denied"], "images": [], "controls": 0, "clicked": 0}
            else:
                record["error"] = outcome
            results.append(record)
        out_path.write_text(json.dumps({"shard": shard["name"], "results": results}))


def _items(*urls):
    return [{"id": str(i), "url": url, "claims": []} for i, url in enumerate(urls)]


def test_every_shard_is_rendered_and_the_results_are_merged_by_url(tmp_path):
    ego = _Ego({"https://a.com/x": ["ok"], "https://b.com/x": ["ok"], "https://c.com/x": ["ok"]})
    records = render_pages(_items("https://a.com/x", "https://b.com/x", "https://c.com/x"), tmp_path, name="batch",
                           shards=2, run=ego)
    assert sorted(records) == ["https://a.com/x", "https://b.com/x", "https://c.com/x"]
    assert sorted(urls for _, urls in ego.runs) == [["https://a.com/x", "https://c.com/x"], ["https://b.com/x"]]
    assert (tmp_path / "attempt1" / "shard1.json").exists() and (tmp_path / "attempt1" / "out1.json").exists()


def test_unavailable_or_blocked_pages_are_rendered_again_in_a_new_task_space(tmp_path):
    ego = _Ego({"https://a.com/x": ["ok"],
                "https://b.com/x": ["page.goto failed: net::ERR_BLOCKED_BY_CLIENT", "ok"],
                "https://c.com/x": ["blocked", "blocked", "blocked"]})
    records = render_pages(_items("https://a.com/x", "https://b.com/x", "https://c.com/x"), tmp_path, name="batch",
                           shards=1, attempts=3, run=ego)
    prefix = ego.runs[0][0].removesuffix("-1-1")
    assert [names for names, _ in ego.runs] == [f"{prefix}-1-1", f"{prefix}-2-1", f"{prefix}-3-1"]
    assert [urls for _, urls in ego.runs] == [["https://a.com/x", "https://b.com/x", "https://c.com/x"],
                                              ["https://b.com/x", "https://c.com/x"], ["https://c.com/x"]]
    assert render_failure(records["https://a.com/x"]) is None and records["https://a.com/x"]["checked_at"] == "run1"
    assert render_failure(records["https://b.com/x"]) is None and records["https://b.com/x"]["checked_at"] == "run2"
    assert render_failure(records["https://c.com/x"]) == "blank_or_blocked_render"


def test_renders_with_the_same_name_use_different_task_spaces(tmp_path):
    # 并行的发现批次都以 visibility-0 渲染：分片名称（任务空间名称）相同时，先结束的批次关闭共用的任务空间，
    # 另一个批次报 Task space 2402 does not exist（run 7158）
    ego = _Ego({"https://a.com/x": ["ok", "ok"]})
    render_pages(_items("https://a.com/x"), tmp_path / "first", name="visibility-0", shards=1, run=ego)
    render_pages(_items("https://a.com/x"), tmp_path / "second", name="visibility-0", shards=1, run=ego)
    first, second = (names for names, _ in ego.runs)
    assert first.startswith("visibility-0-") and second.startswith("visibility-0-") and first != second


def test_the_shard_runs_the_deep_render_script_in_ego_lite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    argv, script = shard_command(Path("render/shard1.json"), Path("render/out1.json"), 90000)
    assert argv[1:] == ["nodejs"] and argv[0].endswith("ego-browser")
    config = json.loads(script.split("\n", 1)[0].removeprefix("globalThis.RR = ").rstrip(";"))
    # 相对路径转为绝对路径：ego 的 Node 进程不在本命令的工作目录中运行
    assert config == {"shard": str(Path.cwd() / "render/shard1.json"), "out": str(Path.cwd() / "render/out1.json"),
                      "timeout": 90000}
    assert script.split("\n", 1)[1] == RENDER_SCRIPT.read_text()


ADMIN_MESSAGE = ("ego lite closed the connection because ego-browser is running as administrator. "
                 "Run ego-browser from a terminal that is not elevated.\n")


def _fake_run(returncode, stdout="", stderr=""):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    return run


def test_administrator_rejection_is_reported_as_ego_browser_elevated(tmp_path, monkeypatch, capsys):
    # run 7088：ego-browser.exe nodejs 输出管理员拒绝并以退出码 9 结束
    import subprocess as sp
    from utils import ego_render
    monkeypatch.setattr(ego_render, "shard_command", lambda *args: (["ego-browser.exe", "nodejs"], "script"))
    monkeypatch.setattr(ego_render.subprocess, "run", _fake_run(9, stdout=ADMIN_MESSAGE))
    with pytest.raises(ego_render.EgoBrowserElevated) as caught:
        ego_render.run_shard(tmp_path / "shard1.json", tmp_path / "out1.json", 90000)
    assert caught.value.returncode == 9
    assert isinstance(caught.value, sp.CalledProcessError)
    assert "ego_browser_elevated" in caught.value.stderr
    captured = capsys.readouterr()
    assert "running as administrator" in captured.out
    assert "ego_browser_elevated" in captured.err


def test_exit_code_9_without_the_message_is_still_ego_browser_elevated(tmp_path, monkeypatch):
    from utils import ego_render
    monkeypatch.setattr(ego_render, "shard_command", lambda *args: (["ego-browser.exe", "nodejs"], "script"))
    monkeypatch.setattr(ego_render.subprocess, "run", _fake_run(9))
    with pytest.raises(ego_render.EgoBrowserElevated):
        ego_render.run_shard(tmp_path / "shard1.json", tmp_path / "out1.json", 90000)


def test_other_ego_browser_failures_keep_the_plain_called_process_error(tmp_path, monkeypatch):
    import subprocess as sp
    from utils import ego_render
    monkeypatch.setattr(ego_render, "shard_command", lambda *args: (["ego-browser.exe", "nodejs"], "script"))
    monkeypatch.setattr(ego_render.subprocess, "run", _fake_run(1, stderr="render failed\n"))
    with pytest.raises(sp.CalledProcessError) as caught:
        ego_render.run_shard(tmp_path / "shard1.json", tmp_path / "out1.json", 90000)
    assert not isinstance(caught.value, ego_render.EgoBrowserElevated)
    assert caught.value.returncode == 1


def test_successful_shard_forwards_ego_browser_output(tmp_path, monkeypatch, capsys):
    from utils import ego_render
    monkeypatch.setattr(ego_render, "shard_command", lambda *args: (["ego-browser.exe", "nodejs"], "script"))
    monkeypatch.setattr(ego_render.subprocess, "run", _fake_run(0, stdout="taskSpaceId 2339\nDONE 1\n"))
    ego_render.run_shard(tmp_path / "shard1.json", tmp_path / "out1.json", 90000)
    assert "taskSpaceId 2339" in capsys.readouterr().out


# ego-lite 的替身：页面弹出浏览器权限请求后，任务空间归用户控制，页面操作与 task.handOff() 都报同一个错误
# （run 8075 的原文，handOff 内部的 task.listTabs 报出）
PROMPTED_EGO = """
const PROMPT = "A browser permission prompt for location access has appeared.\\n"
  + "The user now controls this task space. Wait for the user to handle the prompt.\\n"
  + "Resume only after the user confirms, using takeOverTaskSpace(spaceId).";
globalThis.taskSpace = async () => ({
  spaceId: 5367,
  page: () => ({ cdp: async () => {}, goto: async () => { throw new Error("page.goto: " + PROMPT); } }),
  finish: async () => { throw new Error("finish must not run after a browser prompt"); },
  handOff: async () => { throw new Error("task.listTabs: " + PROMPT); },
});
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 运行渲染脚本")
def test_a_browser_prompt_that_already_handed_the_space_over_keeps_the_page_results(tmp_path):
    shard_path, out_path = tmp_path / "shard1.json", tmp_path / "out1.json"
    shard_path.write_text(json.dumps({"name": "visibility-3-1", "items": _items("https://a.com/x", "https://b.com/y")}))
    config = {"shard": str(shard_path), "out": str(out_path), "timeout": 1000}
    script = f"globalThis.RR = {json.dumps(config)};\n{PROMPTED_EGO}\n{RENDER_SCRIPT.read_text()}"
    result = subprocess.run(["node", "--input-type=module"], input=script, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert "HANDED_OFF browser prompt 5367" in result.stdout and "DONE 2" in result.stdout
    records = json.loads(out_path.read_text())["results"]
    assert [record["url"] for record in records] == ["https://a.com/x", "https://b.com/y"]
    assert all("permission prompt for location access" in record["error"] for record in records)
