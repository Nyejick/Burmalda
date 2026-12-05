from __future__ import annotations

import asyncio
import base64
import io
import unittest

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ImageContent
from PIL import Image as PillowImage

from screenshot_mcp_server.observation import ObservationManager
from screenshot_mcp_server.server.app import create_mcp_server


def jpeg_bytes(width: int = 19, height: int = 13) -> bytes:
    buffer = io.BytesIO()
    PillowImage.new("RGB", (width, height), color=(45, 130, 205)).save(buffer, format="JPEG")
    return buffer.getvalue()


class MCPProtocolImageContentTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_and_crop_are_image_content_over_mcp_session(self) -> None:
        manager = ObservationManager()
        await manager.start()
        await manager.authorize_client("Synthetic MCP protocol test")
        server = create_mcp_server(manager)

        try:
            async with create_connected_server_and_client_session(server) as session:
                await session.initialize()

                frame_call = asyncio.create_task(session.call_tool("get_current_frame", {}))
                pending = None
                for _ in range(100):
                    pending = await manager.pending_request()
                    if pending:
                        break
                    await asyncio.sleep(0)
                self.assertIsNotNone(pending, "the MCP call should register a fresh-frame request")

                submitted_frame = await manager.submit_frame(pending["request_id"], jpeg_bytes())
                frame_result = await frame_call
                self.assertFalse(frame_result.isError)
                self.assertEqual(len(frame_result.content), 1)
                frame_content = frame_result.content[0]
                self.assertIsInstance(frame_content, ImageContent)
                self.assertEqual(frame_content.type, "image")
                self.assertEqual(frame_content.mimeType, "image/jpeg")
                frame_data = base64.b64decode(frame_content.data, validate=True)
                self.assertEqual(frame_data, submitted_frame.data)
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
            await manager.stop()


if __name__ == "__main__":
    unittest.main()
