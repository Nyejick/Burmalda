"""Small stdio MCP client for local smoke tests and manual frame export."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import click
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def invoke(action: str, output_path: Path | None) -> None:
    params = StdioServerParameters(
        command="screenshot_mcp_server-server",
        args=[],
        env=None,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(action)
            if output_path is not None:
                image = next((item for item in result.content if getattr(item, "type", None) == "image"), None)
                if image is None or not isinstance(getattr(image, "data", None), str):
                    raise click.ClickException("MCP did not return an image block.")
                output_path.write_bytes(base64.b64decode(image.data))
                click.echo(f"Saved one requested frame to {output_path}")
                return
            if result.structuredContent:
                click.echo(result.structuredContent)
            else:
                for item in result.content or []:
                    if getattr(item, "type", None) == "text":
                        click.echo(item.text)


@click.command()
@click.argument(
    "action",
    type=click.Choice(
        [
            "start_observation",
            "get_observation_status",
            "pause_observation",
            "resume_observation",
            "stop_observation",
            "get_current_frame",
        ]
    ),
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(dir_okay=False, writable=True, path_type=Path),
    help="Save the image returned by get_current_frame to this path.",
)
def main(action: str, output_path: Path | None) -> None:
    """Call one MCP tool; the frame is fetched only for get_current_frame."""
    if output_path is not None and action != "get_current_frame":
        raise click.UsageError("--output is only valid with get_current_frame.")
    try:
        asyncio.run(invoke(action, output_path))
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
