"""Run the MCP stdio server and loopback-only capture page in one process."""

from __future__ import annotations

import asyncio

import click
import uvicorn

from screenshot_mcp_server.gateway import create_gateway_app
from screenshot_mcp_server.observation import ObservationManager
from screenshot_mcp_server.server.app import create_mcp_server


GATEWAY_STARTUP_TIMEOUT_SECONDS = 15.0
GATEWAY_SHUTDOWN_TIMEOUT_SECONDS = 5.0
GATEWAY_START_POLL_INTERVAL_SECONDS = 0.05


async def _wait_for_gateway_start(
    gateway_server: uvicorn.Server, gateway_task: asyncio.Task
) -> None:
    while not gateway_server.started:
        if gateway_task.done():
            await gateway_task
            raise RuntimeError("The local capture gateway did not start.")
        await asyncio.sleep(GATEWAY_START_POLL_INTERVAL_SECONDS)


async def _stop_gateway(
    gateway_server: uvicorn.Server, gateway_task: asyncio.Task
) -> None:
    gateway_server.should_exit = True
    if gateway_task.done():
        await gateway_task
        return

    try:
        await asyncio.wait_for(
            asyncio.shield(gateway_task),
            timeout=GATEWAY_SHUTDOWN_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        gateway_task.cancel()
        await asyncio.gather(gateway_task, return_exceptions=True)


async def _run(gateway_port: int) -> None:
    base_url = f"http://127.0.0.1:{gateway_port}"
    manager = ObservationManager()
    mcp_server = create_mcp_server(manager, base_url)
    app = create_gateway_app(manager, base_url)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=gateway_port,
        log_level="warning",
        access_log=False,
    )
    gateway_server = uvicorn.Server(config)
    gateway_task = asyncio.create_task(gateway_server.serve())
    try:
        try:
            await asyncio.wait_for(
                _wait_for_gateway_start(gateway_server, gateway_task),
                timeout=GATEWAY_STARTUP_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                "The local capture gateway did not become ready within "
                f"{GATEWAY_STARTUP_TIMEOUT_SECONDS:g} seconds."
            ) from None
        await mcp_server.run_stdio_async()
    finally:
        await _stop_gateway(gateway_server, gateway_task)


@click.command()
@click.option(
    "--gateway-port",
    default=8765,
    show_default=True,
    type=click.IntRange(1024, 65535),
    help="Local-only browser capture page port.",
)
def main(gateway_port: int) -> None:
    """Run the MCP server; the capture page is bound only to loopback."""
    asyncio.run(_run(gateway_port))


if __name__ == "__main__":
    main()
