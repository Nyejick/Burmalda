from __future__ import annotations

import asyncio
import io
import unittest

import httpx
from PIL import Image

from screenshot_mcp_server.gateway import create_gateway_app
from screenshot_mcp_server.observation import ObservationManager


BASE_URL = "http://127.0.0.1:8765"


def jpeg_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (96, 54), color="darkgreen").save(buffer, format="JPEG")
    return buffer.getvalue()


class GatewayFrameTransferTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_consent_then_one_requested_frame(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            started = await manager.start()
            self.assertEqual(started["status"], "awaiting_consent")

            consent = await client.post("/api/consent", headers={"Origin": BASE_URL})
            self.assertEqual(consent.status_code, 200)
            self.assertEqual(consent.json()["status"], "active")

            frame_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            for _ in range(20):
                pending = await client.get("/api/pending-frame")
                request_id = pending.json().get("request_id")
                if request_id:
                    break
                await asyncio.sleep(0)
            self.assertTrue(request_id)

            upload = await client.post(
                f"/api/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(upload.status_code, 200, upload.text)
            self.assertEqual(upload.json(), {"accepted": True, "width": 96, "height": 54})

            frame = await frame_waiter
            self.assertEqual((frame.width, frame.height), (96, 54))
            self.assertEqual((await manager.status())["frame_size"], {"width": 96, "height": 54})

            replay = await client.post(
                f"/api/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(replay.status_code, 409)

            await manager.stop()
            self.assertIsNone((await manager.status())["last_frame_received_at"])


if __name__ == "__main__":
    unittest.main()
