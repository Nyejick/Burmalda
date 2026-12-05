from __future__ import annotations

import asyncio
import base64
import io
import socket
import sys
import unittest

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent
from PIL import Image as PillowImage


GATEWAY_HOST = "127.0.0.1"


def jpeg_bytes(width: int = 19, height: int = 13) -> bytes:
    buffer = io.BytesIO()
    PillowImage.new("RGB", (width, height), color=(45, 130, 205)).save(
        buffer, format="JPEG"
    )
    return buffer.getvalue()


def unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((GATEWAY_HOST, 0))
        return int(sock.getsockname()[1])


class MCPStdioImageContentTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_and_crop_are_image_content_over_real_stdio_server(self) -> None:
        gateway_port = unused_loopback_port()
        gateway_url = f"http://{GATEWAY_HOST}:{gateway_port}"
        # Invoke the exact Click target configured by the console script, without
        # requiring the generated console-script wrapper to be on PATH.
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-c",
                "from screenshot_mcp_server.server.stdio import main; main()",
                "--gateway-port",
                str(gateway_port),
            ],
            env=None,
        )

        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                frame_call: asyncio.Task | None = None
                try:
                    start_result = await session.call_tool("start_observation", {})
                    self.assertFalse(start_result.isError)

                    async with httpx.AsyncClient(base_url=gateway_url, timeout=5.0) as gateway:
                        consent_response = await gateway.post(
                            "/api/consent", headers={"Origin": gateway_url}
                        )
                        self.assertEqual(consent_response.status_code, 200, consent_response.text)
                        self.assertEqual(consent_response.json()["status"], "active")

                        frame_call = asyncio.create_task(
                            session.call_tool("get_current_frame", {})
                        )
                        request_id = None
                        deadline = asyncio.get_running_loop().time() + 5.0
                        while asyncio.get_running_loop().time() < deadline:
                            pending_response = await gateway.get("/api/pending-frame")
                            self.assertEqual(pending_response.status_code, 200)
                            request_id = pending_response.json().get("request_id")
                            if request_id:
                                break
                            await asyncio.sleep(0.05)
                        self.assertIsNotNone(
                            request_id,
                            "get_current_frame should register a pending gateway request",
                        )

                        submitted_jpeg = jpeg_bytes()
                        upload_response = await gateway.post(
                            f"/api/frames/{request_id}",
                            content=submitted_jpeg,
                            headers={
                                "Origin": gateway_url,
                                "Content-Type": "image/jpeg",
                            },
                        )
                        self.assertEqual(upload_response.status_code, 200, upload_response.text)
                        self.assertEqual(
                            upload_response.json(),
                            {"accepted": True, "width": 19, "height": 13},
                        )

                        frame_result = await asyncio.wait_for(frame_call, timeout=5.0)
                        self.assertFalse(frame_result.isError)
                        self.assertEqual(len(frame_result.content), 1)
                        frame_content = frame_result.content[0]
                        self.assertIsInstance(frame_content, ImageContent)
                        self.assertEqual(frame_content.type, "image")
                        self.assertEqual(frame_content.mimeType, "image/jpeg")
                        frame_data = base64.b64decode(frame_content.data, validate=True)
                        with PillowImage.open(io.BytesIO(frame_data)) as image:
                            self.assertEqual(image.format, "JPEG")
                            self.assertEqual(image.size, (19, 13))

                        crop_result = await session.call_tool(
                            "request_region_crop",
                            {"x": 3, "y": 2, "width": 8, "height": 6},
                        )
                        self.assertFalse(crop_result.isError)
                        self.assertEqual(len(crop_result.content), 1)
                        crop_content = crop_result.content[0]
                        self.assertIsInstance(crop_content, ImageContent)
                        self.assertEqual(crop_content.type, "image")
                        self.assertEqual(crop_content.mimeType, "image/jpeg")
                        crop_data = base64.b64decode(crop_content.data, validate=True)
                        with PillowImage.open(io.BytesIO(crop_data)) as image:
                            self.assertEqual(image.format, "JPEG")
                            self.assertEqual(image.size, (8, 6))
                finally:
                    if frame_call is not None and not frame_call.done():
                        frame_call.cancel()
                        await asyncio.gather(frame_call, return_exceptions=True)
                    stop_result = await session.call_tool("stop_observation", {})
                    self.assertFalse(stop_result.isError)


if __name__ == "__main__":
    unittest.main()
