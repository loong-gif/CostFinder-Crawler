import asyncio

from mcp import Client

from utils.agent_bridge import server


def test_bridge_exposes_both_agents_and_rejects_empty_tasks():
    async def check():
        async with Client(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert {"ask_codex", "ask_claude"} <= names
            for name in ("ask_codex", "ask_claude"):
                result = await client.call_tool(name, {"prompt": " ", "working_directory": "."})
                assert result.is_error
                assert "任务内容不能为空" in result.content[0].text

    asyncio.run(check())
