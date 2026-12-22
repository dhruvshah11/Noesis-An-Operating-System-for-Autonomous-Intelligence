"""Use Noesis as an MCP server: the same tools an MCP-capable assistant would call.

    python mcp_tools.py "battery life during eclipse"
"""

import asyncio
import sys

from _env import settings
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client


async def main() -> None:
    url, key = settings()
    query = " ".join(sys.argv[1:]) or "project deadlines"
    async with (
        create_mcp_http_client(headers={"Authorization": f"Bearer {key}"}) as http,
        streamable_http_client(f"{url}/mcp", http_client=http) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        print("Tools:", ", ".join(tool.name for tool in tools.tools))

        found = await session.call_tool("search_documents", {"query": query, "k": 3})
        print(f"\nsearch_documents({query!r}):\n{found.content[0].text}")

        await session.call_tool("remember", {"content": "The examples were run from the command line.", "importance": 0.3})
        recalled = await session.call_tool("recall_memory", {"query": "how were the examples run"})
        print(f"\nrecall_memory:\n{recalled.content[0].text}")


asyncio.run(main())
