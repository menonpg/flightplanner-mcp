"""MCP server exposing the flight-planning tools to Claude Code (runs on your Claude Code login, no API key).

Claude Code starts this over stdio via the project's .mcp.json. Same tools as the web app (tools.py);
screenshots come back as images Claude can look at, and are also saved under data/shots/.
"""
from __future__ import annotations

import anyio
import base64

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import gfa
from .agent import SYSTEM_PROMPT
from .report import REPORTS_DIR
from .tools import PLANS_DIR, TOOLS, run_tool, to_json

MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif"}

INSTRUCTIONS = SYSTEM_PROMPT + f"""

Running inside Claude Code: screenshots are saved in {gfa.SHOTS_DIR}, Markdown briefings in {PLANS_DIR}, and HTML
reports (build_briefing_report) in {REPORTS_DIR}. Reports are saved on this computer and, if enabled in data/publish.json,
published to the pilot's GitHub Pages site (noindex) by the tool itself. Never publish them any other way (no claude.ai
Artifacts). Tool results give each file's full path and the Pages report_url; mention both."""


async def list_tools(ctx, params) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[
        types.Tool(name=t["name"], description=t["description"], input_schema=t["input_schema"]) for t in TOOLS])


async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
    try:
        res = await run_tool(params.name, dict(params.arguments or {}))
    except Exception as e:  # report failures to Claude so it can adapt
        return types.CallToolResult(content=[types.TextContent(type="text", text=f"{type(e).__name__}: {e}")],
                                    is_error=True)
    text = to_json(res.data)
    if res.images:
        text += "\nSaved: " + ", ".join(str(p) for p in res.images)
    content: list = [types.TextContent(type="text", text=text)]
    for p in res.images:
        content.append(types.ImageContent(type="image", mime_type=MIME[p.suffix.lower()],
                                          data=base64.standard_b64encode(p.read_bytes()).decode()))
    return types.CallToolResult(content=content)


server = Server("flightplanner", version="0.1", instructions=INSTRUCTIONS,
                on_list_tools=list_tools, on_call_tool=call_tool)


async def main() -> None:
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await gfa.shutdown()


if __name__ == "__main__":
    anyio.run(main)
