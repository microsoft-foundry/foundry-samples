import os
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.mark.asyncio
async def test_stdio_server_discovers_hermes_tools():
    mcp_dir = Path(__file__).parents[1]
    example = yaml.safe_load((mcp_dir / "hermes-config.example.yaml").read_text())
    config = example["mcp_servers"]["foundry_release_readiness"]
    args = list(config["args"])
    args[args.index("--directory") + 1] = str(mcp_dir)
    env = os.environ.copy()
    env.update(config["env"])
    params = StdioServerParameters(
        command=config["command"],
        args=args,
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.list_tools()
    assert {tool.name for tool in result.tools} == {
        "submit_release_review",
        "get_release_review",
    }
