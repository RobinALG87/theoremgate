"""Stdio MCP adapter for local IDE clients: worker tools backed by the HTTP service.

Configuration comes from arguments or the environment. Arguments exist because some
clients (JetBrains AI Assistant, Junie) document only ``command``/``args`` for stdio
servers; the token is then read from a private file outside the repository.
"""

import argparse
import asyncio
import os
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from . import __version__
from .client import TheoremGateClient
from .mcp_tools import DEFINITIONS, SERVER_INSTRUCTIONS, dispatch, tool_result


def create_server(client):
    server = Server(
        "theoremgate",
        version=__version__,
        instructions=SERVER_INSTRUCTIONS,
    )

    @server.list_tools()
    async def list_tools():
        return [Tool(**item) for item in DEFINITIONS]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        normalized = {} if arguments is None else arguments
        body, is_error = await asyncio.to_thread(dispatch, client, name, normalized)
        result = tool_result(body, is_error)
        return CallToolResult(
            content=[TextContent(**result["content"][0])],
            structuredContent=body,
            isError=is_error,
        )

    return server


def parser():
    root = argparse.ArgumentParser(prog="theoremgate-mcp")
    root.add_argument("--url", help="TheoremGate base URL (default: THEOREMGATE_URL)")
    root.add_argument(
        "--token-file",
        type=Path,
        help="Private file holding the personal token (default: THEOREMGATE_TOKEN env)",
    )
    root.add_argument(
        "--team",
        help="Default team when a tool call omits it (default: your only team)",
    )
    return root


def resolve(args) -> tuple[str, str, str | None]:
    url = args.url or os.environ.get("THEOREMGATE_URL")
    token = os.environ.get("THEOREMGATE_TOKEN", "")
    if args.token_file:
        token_file = args.token_file.expanduser()
        if token_file.is_symlink():
            raise RuntimeError("Refusing a symlink token file")
        token = token_file.read_text(encoding="utf-8").strip()
    if not url or not token:
        raise RuntimeError(
            "Provide --url/--token-file or set THEOREMGATE_URL and THEOREMGATE_TOKEN"
        )
    return url, token, args.team


async def serve(argv=None):
    url, token, team = resolve(parser().parse_args(argv))
    with TheoremGateClient(url, token, team=team) as client:
        server = create_server(client)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())


def main(argv=None):
    asyncio.run(serve(argv))


if __name__ == "__main__":
    main()
