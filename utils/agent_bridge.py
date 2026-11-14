import asyncio
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError


server = MCPServer("agent_bridge")


async def delegate(agent: str, prompt: str, working_directory: str) -> str:
    if os.environ.get("AGENT_BRIDGE_ACTIVE"):
        raise ToolError("委派任务不能再次调用 agent_bridge")
    if not prompt.strip():
        raise ToolError("任务内容不能为空")
    directory = Path(working_directory).expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise ToolError("工作目录必须是目录")
    environment = os.environ.copy()
    environment["AGENT_BRIDGE_ACTIVE"] = "1"
    environment.pop("CLAUDECODE", None)
    command = (
        ["codex", "exec", "--skip-git-repo-check", "-"]
        if agent == "codex"
        else ["claude", "--print", "--permission-prompts", "none"]
    )
    process = await asyncio.create_subprocess_exec(
        *command, cwd=directory, env=environment,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await process.communicate(prompt.encode())
    except asyncio.CancelledError:
        process.terminate()
        await process.wait()
        raise
    if process.returncode:
        raise ToolError(f"{agent} 退出码 {process.returncode}: {stderr.decode(errors='replace')}\n{stdout.decode(errors='replace')}")
    return stdout.decode(errors="replace")


@server.tool()
async def ask_codex(prompt: str, working_directory: str) -> str:
    """在指定工作目录启动 Codex 执行任务，返回最终答复。"""
    return await delegate("codex", prompt, working_directory)


@server.tool()
async def ask_claude(prompt: str, working_directory: str) -> str:
    """在指定工作目录启动 Claude Code 执行任务，返回最终答复。"""
    return await delegate("claude", prompt, working_directory)


if __name__ == "__main__":
    server.run()
