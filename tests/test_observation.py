from __future__ import annotations

import asyncio
import io
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import screenshot_mcp_server.observation as observation_module
from screenshot_mcp_server.gateway import create_gateway_app
from screenshot_mcp_server.observation import NativeCaptureUnauthorized, ObservationError, ObservationManager


BASE_URL = "http://127.0.0.1:8765"


def jpeg_bytes(width: int = 64, height: int = 48, color: str = "navy") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buffer, format="JPEG")
    return buffer.getvalue()


class ObservationManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.manager = ObservationManager()

    async def start_active(self) -> None:
        await self.manager.start()
        status = await self.manager.status()
        self.assertEqual(status["status"], "awaiting_consent")
        self.assertFalse(status["capture_enabled"])
        await self.manager.authorize_client()

    async def start_wgc_active(self) -> str:
        await self.manager.start()
        token = await self.manager.issue_native_token()
        await self.manager.authorize_native_client(token)
        return token

    async def next_wgc_pending(self, token: str) -> dict[str, str]:
        pending = None
        for _ in range(20):
            pending = await self.manager.native_pending_request(token)
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        return pending

    async def capture_one(self, width: int = 64, height: int = 48):
        task = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=1))
        for _ in range(10):
            pending = await self.manager.pending_request()
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        await self.manager.submit_frame(pending["request_id"], jpeg_bytes(width, height))
        return await task

    async def test_idle_then_explicit_consent(self) -> None:
        status = await self.manager.status()
        self.assertEqual(status["status"], "idle")
        self.assertFalse(status["capture_enabled"])

        await self.manager.start()
        with self.assertRaises(ObservationError):
            await self.manager.request_current_frame(timeout_seconds=0.01)
        self.assertEqual((await self.manager.status())["status"], "awaiting_consent")

        await self.manager.authorize_client()
        self.assertTrue((await self.manager.status())["capture_enabled"])

    async def test_exactly_one_requested_frame_is_accepted(self) -> None:
        await self.start_active()
        frame = await self.capture_one(80, 60)
        self.assertEqual((frame.width, frame.height), (80, 60))
        self.assertEqual(frame.data[:2], b"\xff\xd8")
        self.assertIsNotNone(frame.received_at)
        with self.assertRaises(ObservationError):
            await self.manager.submit_frame(frame.request_id, jpeg_bytes())

    async def test_browser_source_can_request_multiple_sequential_frames(self) -> None:
        await self.start_active()
        first = await self.capture_one()
        second = await self.capture_one()
        self.assertNotEqual(first.request_id, second.request_id)

    async def test_wgc_one_shot_resets_only_after_pause_resume_and_new_consent(self) -> None:
        token = await self.start_wgc_active()
        first_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=1))
        first_pending = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, first_pending["request_id"])
        await self.manager.authorize_native_frame_read(token, first_pending["request_id"])
        first_frame = await self.manager.submit_native_frame(
            token, first_pending["request_id"], jpeg_bytes()
        )
        self.assertEqual((await first_waiter).request_id, first_frame.request_id)
        with self.assertRaisesRegex(ObservationError, "permits only one frame request"):
            await self.manager.request_current_frame(timeout_seconds=0.01)

        await self.manager.pause_native(token)
        await self.manager.resume()
        with self.assertRaises(ObservationError):
            await self.manager.request_current_frame(timeout_seconds=0.01)
        await self.manager.authorize_native_client(token)
        second_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=1))
        second_pending = await self.next_wgc_pending(token)
        self.assertNotEqual(first_pending["request_id"], second_pending["request_id"])
        await self.manager.claim_native_frame_request(token, second_pending["request_id"])
        await self.manager.authorize_native_frame_read(token, second_pending["request_id"])
        second_frame = await self.manager.submit_native_frame(
            token, second_pending["request_id"], jpeg_bytes()
        )
        self.assertEqual((await second_waiter).request_id, second_frame.request_id)

    async def test_timeout_before_and_after_claim_clear_exact_pending_without_reopening_selection(self) -> None:
        token = await self.start_wgc_active()
        before_claim_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=0.05))
        before_claim = await self.next_wgc_pending(token)
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await before_claim_waiter
        self.assertIsNone(await self.manager.native_pending_request(token))
        self.assertTrue(self.manager._session.wgc_frame_request_consumed)
        with self.assertRaisesRegex(ObservationError, "no longer available to claim"):
            await self.manager.claim_native_frame_request(token, before_claim["request_id"])
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.submit_native_frame(token, before_claim["request_id"], b"not a jpeg")
        self.assertFalse(
            await self.manager.fail_native_frame_request(token, before_claim["request_id"], "upload_failed")
        )
        with self.assertRaisesRegex(ObservationError, "permits only one frame request"):
            await self.manager.request_current_frame(timeout_seconds=0.01)

        await self.manager.pause_native(token)
        await self.manager.resume()
        await self.manager.authorize_native_client(token)
        after_claim_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=0.05))
        after_claim = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, after_claim["request_id"])
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await after_claim_waiter
        self.assertIsNone(await self.manager.native_pending_request(token))
        self.assertTrue(self.manager._session.wgc_frame_request_consumed)
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.submit_native_frame(token, after_claim["request_id"], b"not a jpeg")
        with self.assertRaisesRegex(ObservationError, "permits only one frame request"):
            await self.manager.request_current_frame(timeout_seconds=0.01)

    async def test_expired_deadline_rejects_claim_before_pending_cleanup(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)

        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            pending_state = session.pending
            self.assertIsNotNone(pending_state)
            self.assertEqual(pending_state.request_id, pending["request_id"])
            self.assertFalse(pending_state.future.done())
            pending_state.deadline = asyncio.get_running_loop().time() - 1.0

        with self.assertRaisesRegex(ObservationError, "expired before it could be claimed"):
            await self.manager.claim_native_frame_request(token, pending["request_id"])
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await waiter
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.validate_native_frame_upload(token, pending["request_id"])

        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            self.assertIsNone(session.pending)
            self.assertTrue(pending_state.expired)
            self.assertTrue(pending_state.future.done())
            self.assertIsNone(pending_state.future.result())
            self.assertTrue(session.wgc_frame_request_consumed)
        self.assertIsNone(await self.manager.native_pending_request(token))

    async def test_expired_deadline_is_not_returned_to_native_helper_before_cleanup(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)

        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            pending_state = session.pending
            self.assertIsNotNone(pending_state)
            self.assertEqual(pending_state.request_id, pending["request_id"])
            self.assertFalse(pending_state.future.done())
            pending_state.deadline = asyncio.get_running_loop().time() - 1.0

        self.assertIsNone(await self.manager.native_pending_request(token))
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await waiter

        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            self.assertIsNone(session.pending)
            self.assertTrue(pending_state.expired)
            self.assertTrue(pending_state.future.done())
            self.assertIsNone(pending_state.future.result())
            self.assertTrue(session.wgc_frame_request_consumed)
        self.assertIsNone(await self.manager.native_pending_request(token))

    async def test_claim_and_fail_are_exact_token_first_and_fail_unclaimed_waiter_immediately(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=5))
        pending = await self.next_wgc_pending(token)
        request_id = pending["request_id"]

        with self.assertRaises(NativeCaptureUnauthorized):
            await self.manager.claim_native_frame_request("wrong-token", "invalid/id")
        with self.assertRaises(NativeCaptureUnauthorized):
            await self.manager.validate_native_frame_upload("wrong-token", "invalid/id")
        with self.assertRaises(NativeCaptureUnauthorized):
            await self.manager.fail_native_frame_request("wrong-token", "invalid/id", "capture_failed")
        with self.assertRaises(ObservationError):
            await self.manager.submit_native_frame(token, request_id, b"not a jpeg")
        with self.assertRaisesRegex(ObservationError, "Invalid frame request ID"):
            await self.manager.claim_native_frame_request(token, "invalid/id")
        with self.assertRaisesRegex(ObservationError, "Invalid frame request ID"):
            await self.manager.validate_native_frame_upload(token, "invalid/id")
        self.assertFalse(await self.manager.fail_native_frame_request(token, request_id + "stale", "capture_failed"))
        with self.assertRaisesRegex(ObservationError, "Invalid native frame failure code"):
            await self.manager.fail_native_frame_request(token, request_id, "unknown")
        self.assertTrue(await self.manager.fail_native_frame_request(token, request_id, "capture_failed"))
        with self.assertRaisesRegex(ObservationError, "native WGC capture failed"):
            await waiter
        self.assertFalse(await self.manager.fail_native_frame_request(token, request_id, "capture_failed"))
        self.assertIsNone(await self.manager.native_pending_request(token))
        self.assertTrue(self.manager._session.wgc_frame_request_consumed)

    async def test_read_authorization_is_exact_single_use_and_required_for_upload(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=5))
        pending = await self.next_wgc_pending(token)
        request_id = pending["request_id"]

        with self.assertRaises(NativeCaptureUnauthorized):
            await self.manager.authorize_native_frame_read("wrong-token", "invalid/id")
        await self.manager.claim_native_frame_request(token, request_id)
        with self.assertRaisesRegex(ObservationError, "no longer available for reading"):
            await self.manager.authorize_native_frame_read(token, request_id + "stale")
        with self.assertRaisesRegex(ObservationError, "no longer authorized for upload"):
            await self.manager.validate_native_frame_upload(token, request_id)
        with self.assertRaisesRegex(ObservationError, "no longer authorized for upload"):
            await self.manager.submit_native_frame(token, request_id, jpeg_bytes())
        self.assertFalse(self.manager._session.pending.read_authorized)

        authorized = await self.manager.authorize_native_frame_read(token, request_id)
        self.assertEqual(authorized, {"authorized": True, "request_id": request_id})
        with self.assertRaisesRegex(ObservationError, "no longer available for reading"):
            await self.manager.authorize_native_frame_read(token, request_id)
        frame = await self.manager.submit_native_frame(token, request_id, jpeg_bytes())
        self.assertEqual((await waiter).request_id, frame.request_id)

    async def test_expired_claim_cannot_be_authorized_for_read(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, pending["request_id"])
        async with self.manager._lock:
            pending_state = self.manager._session.pending
            self.assertIsNotNone(pending_state)
            pending_state.deadline = asyncio.get_running_loop().time() - 1.0

        with self.assertRaisesRegex(ObservationError, "expired before read authorization"):
            await self.manager.authorize_native_frame_read(token, pending["request_id"])
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await waiter
        self.assertTrue(pending_state.expired)
        self.assertFalse(pending_state.read_authorized)
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.submit_native_frame(token, pending["request_id"], b"not a jpeg")

    async def test_read_authorization_is_rechecked_at_upload_commit(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)
        request_id = pending["request_id"]
        await self.manager.claim_native_frame_request(token, request_id)
        await self.manager.authorize_native_frame_read(token, request_id)
        async with self.manager._lock:
            pending_state = self.manager._session.pending
            self.assertIsNotNone(pending_state)
            self.assertTrue(pending_state.read_authorized)

        original_decode = observation_module._decode_and_normalize_jpeg

        def revoke_during_decode(raw: bytes):
            pending_state.read_authorized = False
            return original_decode(raw)

        with patch.object(
            observation_module,
            "_decode_and_normalize_jpeg",
            side_effect=revoke_during_decode,
        ):
            with self.assertRaisesRegex(ObservationError, "no longer authorized for upload"):
                await self.manager.submit_native_frame(token, request_id, jpeg_bytes())

        self.assertIsNone((await self.manager.status())["last_frame_received_at"])
        self.assertTrue(await self.manager.fail_native_frame_request(token, request_id, "upload_failed"))
        with self.assertRaisesRegex(ObservationError, "upload failed"):
            await waiter

    async def test_deadline_expiring_during_decode_rejects_upload_commit(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, pending["request_id"])
        await self.manager.authorize_native_frame_read(token, pending["request_id"])

        async with self.manager._lock:
            pending_state = self.manager._session.pending
            self.assertIsNotNone(pending_state)
            self.assertTrue(pending_state.claimed)
            self.assertGreater(pending_state.deadline, asyncio.get_running_loop().time())

        original_decode = observation_module._decode_and_normalize_jpeg

        def expire_during_decode(raw: bytes):
            pending_state.deadline = asyncio.get_running_loop().time() - 1.0
            return original_decode(raw)

        with patch.object(
            observation_module,
            "_decode_and_normalize_jpeg",
            side_effect=expire_during_decode,
        ):
            with self.assertRaisesRegex(ObservationError, "expired before upload commit"):
                await self.manager.submit_native_frame(token, pending["request_id"], jpeg_bytes())
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await waiter
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.submit_native_frame(token, pending["request_id"], jpeg_bytes())

        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            self.assertIsNone(session.pending)
            self.assertIsNone(session.last_frame)
            self.assertTrue(pending_state.expired)
            self.assertTrue(pending_state.future.done())
            self.assertIsNone(pending_state.future.result())
            self.assertTrue(session.wgc_frame_request_consumed)
        self.assertIsNone(await self.manager.native_pending_request(token))

    async def test_expired_pending_wins_race_with_exact_fail(self) -> None:
        token = await self.start_wgc_active()
        waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=3600))
        pending = await self.next_wgc_pending(token)
        async with self.manager._lock:
            pending_state = self.manager._session.pending
            self.assertIsNotNone(pending_state)
            pending_state.deadline = asyncio.get_running_loop().time() - 1.0

        self.assertFalse(
            await self.manager.fail_native_frame_request(token, pending["request_id"], "capture_failed")
        )
        with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
            await waiter
        async with self.manager._lock:
            session = self.manager._session
            self.assertIsNotNone(session)
            self.assertIsNone(session.pending)
            self.assertTrue(pending_state.expired)
            self.assertTrue(pending_state.future.done())
            self.assertIsNone(pending_state.future.result())
            self.assertTrue(session.wgc_frame_request_consumed)

    async def test_claimed_fail_and_pause_cancel_settle_waiter_without_stale_upload(self) -> None:
        token = await self.start_wgc_active()
        failed_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=5))
        failed = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, failed["request_id"])
        self.assertFalse(await self.manager.fail_native_frame_request(token, failed["request_id"] + "stale", "encode_failed"))
        self.assertTrue(await self.manager.fail_native_frame_request(token, failed["request_id"], "encode_failed"))
        with self.assertRaisesRegex(ObservationError, "could not be encoded"):
            await failed_waiter
        self.assertIsNone(await self.manager.native_pending_request(token))
        self.assertTrue(self.manager._session.wgc_frame_request_consumed)

        await self.manager.pause_native(token)
        await self.manager.resume()
        await self.manager.authorize_native_client(token)
        cancelled_waiter = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=5))
        cancelled = await self.next_wgc_pending(token)
        await self.manager.claim_native_frame_request(token, cancelled["request_id"])
        await self.manager.pause_native(token)
        with self.assertRaisesRegex(ObservationError, "session ended before a frame arrived"):
            await cancelled_waiter
        self.assertFalse((await self.manager.status())["frame_pending"])
        self.assertTrue(self.manager._session.wgc_frame_request_consumed)
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await self.manager.submit_native_frame(token, cancelled["request_id"], b"not a jpeg")

    async def test_pause_cancels_pending_frame_and_clears_cache(self) -> None:
        await self.start_active()
        await self.capture_one()
        waiting = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=1))
        for _ in range(10):
            if await self.manager.pending_request():
                break
            await asyncio.sleep(0)
        status = await self.manager.pause()
        self.assertEqual(status["status"], "paused")
        self.assertIsNone(status["last_frame_received_at"])
        with self.assertRaises(ObservationError):
            await waiting
        with self.assertRaises(ObservationError):
            await self.manager.crop_latest(0, 0, 2, 2)

    async def test_resume_requires_fresh_user_consent(self) -> None:
        await self.start_active()
        await self.manager.pause()
        status = await self.manager.resume()
        self.assertEqual(status["status"], "awaiting_consent")
        self.assertFalse(status["capture_enabled"])
        with self.assertRaises(ObservationError):
            await self.manager.request_current_frame(timeout_seconds=0.01)
        await self.manager.authorize_client()
        self.assertEqual((await self.manager.status())["status"], "active")

    async def test_stop_revokes_frame_and_old_request(self) -> None:
        await self.start_active()
        await self.capture_one()
        stopped = await self.manager.stop()
        self.assertEqual(stopped["status"], "stopped")
        self.assertIsNone(stopped["last_frame_received_at"])
        with self.assertRaises(ObservationError):
            await self.manager.request_current_frame(timeout_seconds=0.01)
        new_session = await self.manager.start()
        self.assertNotEqual(new_session["session_id"], stopped["session_id"])
        self.assertEqual(new_session["status"], "awaiting_consent")

    async def test_crop_is_bounded_to_latest_frame(self) -> None:
        await self.start_active()
        await self.capture_one(80, 60)
        crop = await self.manager.crop_latest(10, 12, 30, 20)
        self.assertEqual((crop.width, crop.height), (30, 20))
        with self.assertRaises(ObservationError):
            await self.manager.crop_latest(70, 0, 20, 20)
        with self.assertRaises(ObservationError):
            await self.manager.crop_latest(True, 0, 1, 1)

    async def test_invalid_image_and_stale_request_are_rejected(self) -> None:
        await self.start_active()
        with self.assertRaises(ObservationError):
            await self.manager.submit_frame("not-the-pending-request", jpeg_bytes())
        task = asyncio.create_task(self.manager.request_current_frame(timeout_seconds=1))
        for _ in range(10):
            pending = await self.manager.pending_request()
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        with self.assertRaises(ObservationError):
            await self.manager.submit_frame(pending["request_id"], b"not a jpeg")
        await self.manager.stop()
        with self.assertRaises(ObservationError):
            await task


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = ObservationManager()
        self.client = TestClient(create_gateway_app(self.manager, BASE_URL))

    def test_page_and_status_are_local_and_nocache(self) -> None:
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Выбрать источник в Windows", page.text)
        self.assertIn("Выбрать через браузер", page.text)
        self.assertEqual(page.headers["cache-control"], "no-store, max-age=0")
        self.assertIn("display-capture", page.headers["permissions-policy"])
        self.assertEqual(self.client.get("/api/state").json()["status"], "idle")

    def test_mutations_reject_cross_origin(self) -> None:
        response = self.client.post("/api/consent", headers={"Origin": "https://example.com"})
        self.assertEqual(response.status_code, 403)

    def test_consent_endpoint_does_not_start_without_mcp_session(self) -> None:
        response = self.client.post("/api/consent", headers={"Origin": BASE_URL})
        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()
