from __future__ import annotations

import asyncio
import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image

from screenshot_mcp_server.gateway import create_gateway_app
from screenshot_mcp_server.observation import (
    MAX_FRAME_BYTES,
    ObservationError,
    ObservationManager,
)
from screenshot_mcp_server.server import stdio


BASE_URL = "http://127.0.0.1:8765"


def jpeg_bytes(width: int = 64, height: int = 48, color: str = "navy", *, exif: bytes | None = None) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buffer, format="JPEG", exif=exif or b"")
    return buffer.getvalue()


def png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color="red").save(buffer, format="PNG")
    return buffer.getvalue()


async def wait_for_pending(manager: ObservationManager) -> dict[str, str]:
    for _ in range(100):
        pending = await manager.pending_request()
        if pending:
            return pending
        await asyncio.sleep(0)
    raise AssertionError("Frame request did not become pending")


async def start_active(manager: ObservationManager) -> None:
    started = await manager.start()
    if started["status"] != "awaiting_consent" or started["capture_enabled"]:
        raise AssertionError(f"Capture was not off after start: {started}")
    await manager.authorize_client()


class ObservationPrivacyBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_stays_off_until_session_and_consent_and_accepts_one_frame(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            self.assertEqual((await manager.status())["status"], "idle")
            self.assertFalse((await manager.status())["capture_enabled"])
            self.assertIsNone((await client.get("/api/pending-frame")).json()["request_id"])

            headers = {"Origin": BASE_URL, "Content-Type": "image/jpeg"}
            no_session = await client.post("/api/frames/not-pending", content=jpeg_bytes(), headers=headers)
            self.assertEqual(no_session.status_code, 409)

            waiting = await manager.start()
            self.assertEqual(waiting["status"], "awaiting_consent")
            self.assertFalse(waiting["capture_enabled"])
            self.assertIsNone((await client.get("/api/pending-frame")).json()["request_id"])
            pre_consent = await client.post("/api/frames/not-pending", content=jpeg_bytes(), headers=headers)
            self.assertEqual(pre_consent.status_code, 409)

            missing_origin = await client.post("/api/consent")
            self.assertEqual(missing_origin.status_code, 403)
            granted = await client.post("/api/consent", headers={"Origin": BASE_URL})
            self.assertEqual(granted.status_code, 200)
            self.assertEqual(granted.json()["status"], "active")

            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            pending = await wait_for_pending(manager)
            self.assertEqual(
                (await client.get("/api/pending-frame")).json(),
                pending,
            )
            accepted = await client.post(
                f"/api/frames/{pending['request_id']}",
                content=jpeg_bytes(),
                headers=headers,
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual((await waiter).width, 64)

            replay = await client.post(
                f"/api/frames/{pending['request_id']}",
                content=jpeg_bytes(),
                headers=headers,
            )
            self.assertEqual(replay.status_code, 409)

    async def test_every_mutating_route_rejects_missing_or_nonmatching_origin(self) -> None:
        manager = ObservationManager()
        await start_active(manager)
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        bad_origins: tuple[str | None, ...] = (
            None,
            "null",
            "https://example.com",
            "http://localhost:8765",
            "http://127.0.0.1:8766",
        )
        paths = (
            "/api/consent",
            "/api/pause",
            "/api/stop",
            "/api/client-ended",
            "/api/frames/not-pending",
        )
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            for origin in bad_origins:
                headers = {"Content-Type": "image/jpeg"}
                if origin is not None:
                    headers["Origin"] = origin
                for path in paths:
                    with self.subTest(origin=origin, path=path):
                        response = await client.post(path, content=jpeg_bytes(), headers=headers)
                        self.assertEqual(response.status_code, 403, response.text)
            status = await manager.status()
            self.assertEqual(status["status"], "active")
            self.assertTrue(status["capture_enabled"])
            self.assertIsNone(status["last_frame_received_at"])

    async def test_pause_stop_and_client_end_clear_cache_and_revoke_pending_upload(self) -> None:
        for terminal_action, expected_status in (
            ("pause", "paused"),
            ("stop", "stopped"),
            ("client_ended", "stopped"),
        ):
            with self.subTest(action=terminal_action):
                manager = ObservationManager()
                await start_active(manager)

                first_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
                first_pending = await wait_for_pending(manager)
                await manager.submit_frame(first_pending["request_id"], jpeg_bytes())
                await first_waiter
                self.assertEqual((await manager.status())["frame_size"], {"width": 64, "height": 48})

                pending_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
                pending = await wait_for_pending(manager)
                result = await getattr(manager, terminal_action)()
                self.assertEqual(result["status"], expected_status)
                self.assertFalse(result["capture_enabled"])
                self.assertIsNone(result["source"])
                self.assertIsNone(result["last_frame_received_at"])
                self.assertIsNone(result["frame_size"])
                self.assertFalse(result["frame_pending"])
                with self.assertRaises(ObservationError):
                    await pending_waiter
                with self.assertRaises(ObservationError):
                    await manager.submit_frame(pending["request_id"], jpeg_bytes())
                with self.assertRaises(ObservationError):
                    await manager.crop_latest(0, 0, 1, 1)

    async def test_pause_during_streaming_upload_prevents_frame_commit(self) -> None:
        manager = ObservationManager()
        await start_active(manager)
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=2))
        pending = await wait_for_pending(manager)
        body_blocked = asyncio.Event()
        allow_body_to_finish = asyncio.Event()

        class PausingBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"partial frame bytes"
                body_blocked.set()
                await allow_body_to_finish.wait()
                yield jpeg_bytes()

            async def aclose(self) -> None:
                return None

        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            upload_task = asyncio.create_task(
                client.post(
                    f"/api/frames/{pending['request_id']}",
                    content=PausingBody(),
                    headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
                )
            )
            await asyncio.wait_for(body_blocked.wait(), timeout=1)
            paused = await manager.pause()
            self.assertEqual(paused["status"], "paused")
            allow_body_to_finish.set()
            response = await upload_task

        self.assertEqual(response.status_code, 409)
        status = await manager.status()
        self.assertIsNone(status["last_frame_received_at"])
        self.assertIsNone(status["frame_size"])
        with self.assertRaises(ObservationError):
            await waiter

    async def test_invalid_or_oversized_jpeg_inputs_do_not_consume_pending_request(self) -> None:
        manager = ObservationManager()
        await start_active(manager)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=2))
        pending = await wait_for_pending(manager)
        too_wide = jpeg_bytes(width=7681, height=1)
        too_many_pixels = jpeg_bytes(width=4097, height=4097)
        invalid_payloads = (
            b"",
            b"not a JPEG",
            png_bytes(),
            jpeg_bytes()[:20],
            too_wide,
            too_many_pixels,
            b"x" * (MAX_FRAME_BYTES + 1),
        )
        for payload in invalid_payloads:
            with self.subTest(payload_bytes=len(payload)):
                with self.assertRaises(ObservationError):
                    await manager.submit_frame(pending["request_id"], payload)
                self.assertEqual(await manager.pending_request(), pending)
                status = await manager.status()
                self.assertIsNone(status["last_frame_received_at"])
                self.assertIsNone(status["frame_size"])

        accepted = await manager.submit_frame(pending["request_id"], jpeg_bytes(32, 24))
        self.assertEqual((accepted.width, accepted.height), (32, 24))
        self.assertEqual((await waiter).request_id, pending["request_id"])

    async def test_gateway_rejects_wrong_media_type_and_oversized_body_before_acceptance(self) -> None:
        manager = ObservationManager()
        await start_active(manager)
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=2))
        pending = await wait_for_pending(manager)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            wrong_type = await client.post(
                f"/api/frames/{pending['request_id']}",
                content=jpeg_bytes(),
                headers={"Origin": BASE_URL, "Content-Type": "application/octet-stream"},
            )
            self.assertEqual(wrong_type.status_code, 415)
            too_large = await client.post(
                f"/api/frames/{pending['request_id']}",
                content=b"x" * (MAX_FRAME_BYTES + 1),
                headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(too_large.status_code, 413)
            self.assertEqual(await manager.pending_request(), pending)
            valid = await client.post(
                f"/api/frames/{pending['request_id']}",
                content=jpeg_bytes(),
                headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
            )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual((await waiter).width, 64)

    async def test_normalization_drops_exif_metadata(self) -> None:
        exif = Image.Exif()
        exif[Image.ExifTags.Base.Make] = "private-camera-label"
        manager = ObservationManager()
        await start_active(manager)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        pending = await wait_for_pending(manager)
        frame = await manager.submit_frame(pending["request_id"], jpeg_bytes(exif=exif.tobytes()))
        await waiter
        with Image.open(io.BytesIO(frame.data)) as normalized:
            self.assertEqual(normalized.format, "JPEG")
            self.assertEqual(len(normalized.getexif()), 0)

    async def test_native_server_routes_require_and_revoke_capture_token(self) -> None:
        manager = ObservationManager()
        await manager.start()
        token = await manager.issue_native_token()
        app = create_gateway_app(manager, BASE_URL, platform_name="linux")
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            missing = await client.get("/api/native/pending-frame")
            self.assertEqual(missing.status_code, 403)
            wrong = await client.get(
                "/api/native/pending-frame",
                headers={"x-capture-token": "not-the-session-token"},
            )
            self.assertEqual(wrong.status_code, 403)
            wrong_consent = await client.post(
                "/api/native/consent",
                headers={"x-capture-token": "not-the-session-token"},
            )
            self.assertEqual(wrong_consent.status_code, 403)
            self.assertEqual((await manager.status())["status"], "awaiting_consent")

            consent = await client.post(
                "/api/native/consent",
                headers={"x-capture-token": token},
            )
            self.assertEqual(consent.status_code, 200, consent.text)
            self.assertEqual(consent.json()["capture_backend"], "wgc")

            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            pending = await wait_for_pending(manager)
            pending_response = await client.get(
                "/api/native/pending-frame",
                headers={"x-capture-token": token},
            )
            self.assertEqual(pending_response.json(), pending)
            stopped = await manager.stop_native(token)
            self.assertEqual(stopped["status"], "stopped")
            self.assertIsNone(stopped["last_frame_received_at"])
            with self.assertRaises(ObservationError):
                await waiter
            expired = await client.get(
                "/api/native/pending-frame",
                headers={"x-capture-token": token},
            )
            self.assertEqual(expired.status_code, 403)

    async def test_stop_revokes_frame_accepted_but_not_yet_returned_to_waiter(self) -> None:
        """Stopping after upload acceptance suppresses a frame not yet returned to its waiter."""
        manager = ObservationManager()
        await start_active(manager)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        pending = await wait_for_pending(manager)
        await manager.submit_frame(pending["request_id"], jpeg_bytes())
        await manager.stop()
        with self.assertRaises(ObservationError):
            await waiter

    async def test_pause_and_fast_resume_do_not_deliver_pre_pause_frame(self) -> None:
        manager = ObservationManager()
        await start_active(manager)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        pending = await wait_for_pending(manager)
        await manager.submit_frame(pending["request_id"], jpeg_bytes())
        await manager.pause()
        await manager.resume()
        await manager.authorize_client()
        with self.assertRaises(ObservationError):
            await waiter


class GatewayBindingPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_launcher_binds_gateway_only_to_ipv4_loopback(self) -> None:
        captured: dict[str, object] = {}

        class FakeServer:
            def __init__(self, config: object) -> None:
                self.config = config
                self.started = False
                self.should_exit = False
                captured["server"] = self

            async def serve(self) -> None:
                self.started = True

        class FakeMcpServer:
            async def run_stdio_async(self) -> None:
                return None

        def make_config(app: object, **kwargs: object) -> SimpleNamespace:
            captured["config"] = kwargs
            return SimpleNamespace(app=app, **kwargs)

        with (
            patch.object(stdio.uvicorn, "Config", side_effect=make_config),
            patch.object(stdio.uvicorn, "Server", side_effect=FakeServer),
            patch.object(stdio, "create_mcp_server", return_value=FakeMcpServer()),
        ):
            await stdio._run(18765)

        self.assertEqual(captured["config"]["host"], "127.0.0.1")
        self.assertEqual(captured["config"]["port"], 18765)
        self.assertTrue(captured["server"].should_exit)


if __name__ == "__main__":
    unittest.main()
