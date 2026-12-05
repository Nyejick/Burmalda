from __future__ import annotations

import asyncio
import base64
import io
import unittest

from mcp.types import ImageContent
from PIL import Image as PillowImage

from screenshot_mcp_server.observation import ObservationManager
from screenshot_mcp_server.server.app import create_mcp_server


def jpeg_bytes(width: int = 17, height: int = 11) -> bytes:
    buffer = io.BytesIO()
    PillowImage.new("RGB", (width, height), color=(40, 120, 200)).save(buffer, format="JPEG")
    return buffer.getvalue()


class MCPImageContentTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_frame_and_crop_return_mcp_image_content(self) -> None:
        manager = ObservationManager()
        await manager.start()
        await manager.authorize_client("Synthetic test share")
        server = create_mcp_server(manager)

        frame_call = asyncio.create_task(server.call_tool("get_current_frame", {}))
        pending = None
        for _ in range(20):
            pending = await manager.pending_request()
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending, "get_current_frame should register a pending frame request")

        submitted_frame = await manager.submit_frame(pending["request_id"], jpeg_bytes())
        frame_result = await frame_call
        self.assertEqual(len(frame_result), 1)
        frame_content = frame_result[0]
        self.assertIsInstance(frame_content, ImageContent)
        self.assertEqual(frame_content.mimeType, "image/jpeg")
        frame_data = base64.b64decode(frame_content.data, validate=True)
        self.assertEqual(frame_data, submitted_frame.data)
        with PillowImage.open(io.BytesIO(frame_data)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (17, 11))

        crop_result = await server.call_tool(
            "request_region_crop",
            {"x": 2, "y": 1, "width": 7, "height": 5},
        )
        self.assertEqual(len(crop_result), 1)
        crop_content = crop_result[0]
        self.assertIsInstance(crop_content, ImageContent)
        self.assertEqual(crop_content.mimeType, "image/jpeg")
        crop_data = base64.b64decode(crop_content.data, validate=True)
        with PillowImage.open(io.BytesIO(crop_data)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (7, 5))

        await manager.stop()


if __name__ == "__main__":
    unittest.main()
