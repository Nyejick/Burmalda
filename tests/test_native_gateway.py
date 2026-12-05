from __future__ import annotations

import asyncio
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import HTTPException
from PIL import Image
from starlette.requests import Request

import screenshot_mcp_server.observation as observation_module
from screenshot_mcp_server.gateway import _build_helper_environment, create_gateway_app
from screenshot_mcp_server.observation import ObservationError, ObservationManager


BASE_URL = "http://127.0.0.1:8765"


def jpeg_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (80, 45), color="navy").save(buffer, format="JPEG")
    return buffer.getvalue()


async def invoke_disconnected_native_upload(app, request_id: str, token: str) -> HTTPException:
    path = f"/api/native/frames/{request_id}"
    headers = [
        (b"host", b"127.0.0.1:8765"),
        (b"content-type", b"image/jpeg"),
        (b"x-capture-token", token.encode()),
    ]
    receive_count = 0

    async def receive():
        nonlocal receive_count
        receive_count += 1
        if receive_count == 1:
            return {"type": "http.request", "body": b"partial-jpeg", "more_body": True}
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 12345),
    }
    route = next(
        route for route in app.routes
        if getattr(route, "path", None) == "/api/native/frames/{request_id}"
    )
    try:
        await route.endpoint(request_id, Request(scope, receive))
    except HTTPException as exc:
        return exc
    raise AssertionError("A partial native frame upload unexpectedly succeeded.")


class FakeProcess:
    def __init__(self) -> None:
        self.alive = True
        self.terminated = False

    def poll(self):
        return None if self.alive else 0

    def terminate(self) -> None:
        self.terminated = True
        self.alive = False

    def kill(self) -> None:
        self.alive = False

    def wait(self) -> int:
        return 0


class HelperEnvironmentTests(unittest.TestCase):
    def test_helper_environment_fills_windir_in_child_copy_only(self) -> None:
        parent_environment = {"SYSTEMROOT": r"C:\Windows"}
        child_environment = _build_helper_environment(parent_environment)

        self.assertEqual(child_environment["WINDIR"], r"C:\Windows")
        self.assertEqual(parent_environment, {"SYSTEMROOT": r"C:\Windows"})
        self.assertNotIn("WINDIR", parent_environment)

        explicit_parent_environment = {
            "SystemRoot": r"C:\Windows",
            "WINDIR": r"D:\CustomWindows",
        }
        explicit_child_environment = _build_helper_environment(explicit_parent_environment)
        self.assertEqual(explicit_child_environment["WINDIR"], r"D:\CustomWindows")
        self.assertEqual(explicit_parent_environment["WINDIR"], r"D:\CustomWindows")


class NativeGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_tokenized_wgc_consent_one_frame_pause_resume_and_stop(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()

            denied = await client.post("/api/native/consent")
            self.assertEqual(denied.status_code, 403)
            wrong = await client.post("/api/native/consent", headers={"X-Capture-Token": "wrong-token"})
            self.assertEqual(wrong.status_code, 403)

            consent = await client.post("/api/native/consent", headers={"X-Capture-Token": token})
            self.assertEqual(consent.status_code, 200, consent.text)
            self.assertEqual(consent.json()["capture_backend"], "wgc")

            frame_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            request_id = None
            for _ in range(30):
                pending = await client.get(
                    "/api/native/pending-frame",
                    headers={"X-Capture-Token": token},
                )
                self.assertEqual(pending.status_code, 200)
                request_id = pending.json().get("request_id")
                if request_id:
                    break
                await asyncio.sleep(0)
            self.assertTrue(request_id)

            unclaimed = await client.post(
                f"/api/native/frames/{request_id}",
                content=b"not a jpeg",
                headers={"X-Capture-Token": token, "Content-Type": "text/plain"},
            )
            self.assertEqual(unclaimed.status_code, 409, unclaimed.text)
            self.assertEqual(await manager.native_pending_request(token), {"request_id": request_id})
            wrong_claim = await client.post(
                f"/api/native/pending-frame/{request_id}-stale/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(wrong_claim.status_code, 409)
            invalid_token_invalid_id = await client.post(
                "/api/native/pending-frame/%C3%A9/claim",
                headers={"X-Capture-Token": "wrong-token"},
            )
            self.assertEqual(invalid_token_invalid_id.status_code, 403)
            claim = await client.post(
                f"/api/native/pending-frame/{request_id}/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(claim.status_code, 200, claim.text)
            self.assertEqual(claim.json(), {"claimed": True, "request_id": request_id})
            duplicate_claim = await client.post(
                f"/api/native/pending-frame/{request_id}/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(duplicate_claim.status_code, 409)

            body_reads = 0

            async def watched_stream(_request):
                nonlocal body_reads
                body_reads += 1
                yield b""

            with patch("starlette.requests.Request.stream", new=watched_stream):
                unread_upload = await client.post(
                    f"/api/native/frames/{request_id}",
                    content=jpeg_bytes(),
                    headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
                )
            self.assertEqual(unread_upload.status_code, 409, unread_upload.text)
            self.assertEqual(body_reads, 0)
            self.assertFalse(manager._session.pending.read_authorized)
            wrong_read = await client.post(
                f"/api/native/pending-frame/{request_id}-stale/authorize-read",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(wrong_read.status_code, 409)
            authorize_read = await client.post(
                f"/api/native/pending-frame/{request_id}/authorize-read",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(authorize_read.status_code, 200, authorize_read.text)
            self.assertEqual(authorize_read.content, b"")
            duplicate_read = await client.post(
                f"/api/native/pending-frame/{request_id}/authorize-read",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(duplicate_read.status_code, 409)

            upload = await client.post(
                f"/api/native/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(upload.status_code, 200, upload.text)
            self.assertEqual(upload.json(), {"accepted": True, "width": 80, "height": 45})
            self.assertEqual((await frame_waiter).width, 80)

            replay = await client.post(
                f"/api/native/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(replay.status_code, 409)

            paused = await client.post("/api/native/pause", headers={"X-Capture-Token": token})
            self.assertEqual(paused.status_code, 200, paused.text)
            self.assertEqual(paused.json()["status"], "paused")
            self.assertIsNone(paused.json()["last_frame_received_at"])

            await manager.resume()
            reconsent = await client.post("/api/native/consent", headers={"X-Capture-Token": token})
            self.assertEqual(reconsent.status_code, 200, reconsent.text)
            self.assertEqual(reconsent.json()["capture_backend"], "wgc")

            stopped = await client.post("/api/native/stop", headers={"X-Capture-Token": token})
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertEqual(stopped.json()["status"], "stopped")
            expired = await client.get("/api/native/pending-frame", headers={"X-Capture-Token": token})
            self.assertEqual(expired.status_code, 403)

    async def test_authorize_read_is_rejected_after_pause_and_stop(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            await manager.authorize_native_client(token)

            paused_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
            paused_pending = None
            for _ in range(30):
                paused_pending = await manager.native_pending_request(token)
                if paused_pending:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(paused_pending)
            paused_id = paused_pending["request_id"]
            claimed = await client.post(
                f"/api/native/pending-frame/{paused_id}/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(claimed.status_code, 200)
            paused = await client.post("/api/native/pause", headers={"X-Capture-Token": token})
            self.assertEqual(paused.status_code, 200)
            denied_after_pause = await client.post(
                f"/api/native/pending-frame/{paused_id}/authorize-read",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(denied_after_pause.status_code, 409)
            with self.assertRaisesRegex(ObservationError, "session ended before a frame arrived"):
                await paused_waiter

            await manager.resume()
            reconsent = await client.post("/api/native/consent", headers={"X-Capture-Token": token})
            self.assertEqual(reconsent.status_code, 200)
            stopped_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
            stopped_pending = None
            for _ in range(30):
                stopped_pending = await manager.native_pending_request(token)
                if stopped_pending:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(stopped_pending)
            stopped_id = stopped_pending["request_id"]
            claimed = await client.post(
                f"/api/native/pending-frame/{stopped_id}/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(claimed.status_code, 200)
            stopped = await client.post("/api/native/stop", headers={"X-Capture-Token": token})
            self.assertEqual(stopped.status_code, 200)
            denied_after_stop = await client.post(
                f"/api/native/pending-frame/{stopped_id}/authorize-read",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(denied_after_stop.status_code, 403)
            with self.assertRaisesRegex(ObservationError, "session ended before a frame arrived"):
                await stopped_waiter
            self.assertIsNone((await manager.status())["last_frame_received_at"])

    async def test_native_fail_endpoint_is_tokenized_exact_and_settles_before_or_after_claim(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            await manager.authorize_native_client(token)

            before_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
            before = None
            for _ in range(30):
                before = await manager.native_pending_request(token)
                if before:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(before)
            request_id = before["request_id"]
            wrong_id = await client.post(
                f"/api/native/pending-frame/{request_id}-stale/fail",
                content=b'{"code":"capture_failed"}',
                headers={"X-Capture-Token": token, "Content-Type": "application/json"},
            )
            self.assertEqual(wrong_id.status_code, 409)
            self.assertEqual(await manager.native_pending_request(token), before)
            invalid_token_invalid_id = await client.post(
                "/api/native/pending-frame/%C3%A9/fail",
                content=b'{"code":"capture_failed"}',
                headers={"X-Capture-Token": "wrong-token", "Content-Type": "application/json"},
            )
            self.assertEqual(invalid_token_invalid_id.status_code, 403)
            invalid_code = await client.post(
                f"/api/native/pending-frame/{request_id}/fail",
                content=b'{"code":"unknown"}',
                headers={"X-Capture-Token": token, "Content-Type": "application/json"},
            )
            self.assertEqual(invalid_code.status_code, 400)
            self.assertEqual(await manager.native_pending_request(token), before)
            failed_before_claim = await client.post(
                f"/api/native/pending-frame/{request_id}/fail",
                content=b'{"code":"capture_failed"}',
                headers={"X-Capture-Token": token, "Content-Type": "application/json"},
            )
            self.assertEqual(failed_before_claim.status_code, 200, failed_before_claim.text)
            with self.assertRaisesRegex(ObservationError, "native WGC capture failed"):
                await before_waiter
            duplicate_fail = await client.post(
                f"/api/native/pending-frame/{request_id}/fail",
                content=b'{"code":"capture_failed"}',
                headers={"X-Capture-Token": token, "Content-Type": "application/json"},
            )
            self.assertEqual(duplicate_fail.status_code, 409)
            self.assertTrue(manager._session.wgc_frame_request_consumed)

            await manager.pause_native(token)
            await manager.resume()
            reconsent = await client.post("/api/native/consent", headers={"X-Capture-Token": token})
            self.assertEqual(reconsent.status_code, 200, reconsent.text)
            after_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
            after = None
            for _ in range(30):
                after = await manager.native_pending_request(token)
                if after:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(after)
            claimed = await client.post(
                f"/api/native/pending-frame/{after['request_id']}/claim",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(claimed.status_code, 200, claimed.text)
            failed_after_claim = await client.post(
                f"/api/native/pending-frame/{after['request_id']}/fail",
                content=b'{"code":"encode_failed"}',
                headers={"X-Capture-Token": token, "Content-Type": "application/json"},
            )
            self.assertEqual(failed_after_claim.status_code, 200, failed_after_claim.text)
            with self.assertRaisesRegex(ObservationError, "could not be encoded"):
                await after_waiter
            self.assertFalse(manager._session.pending)

    async def test_native_upload_disconnect_fails_exact_claimed_waiter(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        await manager.start()
        token = await manager.issue_native_token()
        await manager.authorize_native_client(token)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
        pending = None
        for _ in range(30):
            pending = await manager.native_pending_request(token)
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        claim = await manager.claim_native_frame_request(token, pending["request_id"])
        self.assertTrue(claim["claimed"])
        await manager.authorize_native_frame_read(token, pending["request_id"])

        response = await invoke_disconnected_native_upload(app, pending["request_id"], token)
        self.assertEqual(response.status_code, 400)
        with self.assertRaisesRegex(ObservationError, "upload failed"):
            await waiter
        self.assertIsNone(await manager.native_pending_request(token))
        self.assertTrue(manager._session.wgc_frame_request_consumed)
        with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
            await manager.submit_native_frame(token, pending["request_id"], b"not a jpeg")

    async def test_invalid_native_jpeg_fails_exact_claimed_waiter(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        await manager.start()
        token = await manager.issue_native_token()
        await manager.authorize_native_client(token)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
        pending = None
        for _ in range(30):
            pending = await manager.native_pending_request(token)
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        await manager.claim_native_frame_request(token, pending["request_id"])
        await manager.authorize_native_frame_read(token, pending["request_id"])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            response = await client.post(
                f"/api/native/frames/{pending['request_id']}",
                content=b"not a jpeg",
                headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
            )
        self.assertEqual(response.status_code, 409)
        with self.assertRaisesRegex(ObservationError, "upload failed"):
            await waiter
        self.assertIsNone(await manager.native_pending_request(token))
        self.assertTrue(manager._session.wgc_frame_request_consumed)

    async def test_rejected_native_upload_content_type_fails_exact_claimed_waiter(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        await manager.start()
        token = await manager.issue_native_token()
        await manager.authorize_native_client(token)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
        pending = None
        for _ in range(30):
            pending = await manager.native_pending_request(token)
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        await manager.claim_native_frame_request(token, pending["request_id"])
        await manager.authorize_native_frame_read(token, pending["request_id"])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            response = await client.post(
                f"/api/native/frames/{pending['request_id']}",
                content=b"not a jpeg",
                headers={"X-Capture-Token": token, "Content-Type": "text/plain"},
            )
        self.assertEqual(response.status_code, 415)
        with self.assertRaisesRegex(ObservationError, "upload failed"):
            await waiter
        self.assertIsNone(await manager.native_pending_request(token))
        self.assertTrue(manager._session.wgc_frame_request_consumed)

    async def test_accepted_native_upload_survives_pending_null_before_delayed_http_200(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        await manager.start()
        token = await manager.issue_native_token()
        await manager.authorize_native_client(token)
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=5))
        pending = None
        for _ in range(30):
            pending = await manager.native_pending_request(token)
            if pending:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(pending)
        await manager.claim_native_frame_request(token, pending["request_id"])
        await manager.authorize_native_frame_read(token, pending["request_id"])

        response_started = asyncio.Event()
        release_response = asyncio.Event()

        async def delayed_response_app(scope, receive, send):
            async def delayed_send(message):
                if (
                    scope.get("path") == f"/api/native/frames/{pending['request_id']}"
                    and message.get("type") == "http.response.start"
                ):
                    response_started.set()
                    await release_response.wait()
                await send(message)

            await app(scope, receive, delayed_send)

        transport = httpx.ASGITransport(app=delayed_response_app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            upload_task = asyncio.create_task(
                client.post(
                    f"/api/native/frames/{pending['request_id']}",
                    content=jpeg_bytes(),
                    headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
                )
            )
            try:
                await asyncio.wait_for(response_started.wait(), timeout=1)
                self.assertTrue(waiter.done())
                accepted = await waiter
                self.assertIsNone(await manager.native_pending_request(token))
                status = await manager.status()
                self.assertFalse(status["frame_pending"])
                self.assertEqual(status["frame_size"], {"width": accepted.width, "height": accepted.height})
                self.assertFalse(
                    await manager.fail_native_frame_request(token, pending["request_id"], "upload_failed")
                )
                self.assertEqual((await manager.status())["frame_size"], status["frame_size"])
            finally:
                release_response.set()
            response = await upload_task

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"accepted": True, "width": accepted.width, "height": accepted.height})

    async def test_native_start_is_unavailable_off_windows_and_browser_fallback_remains(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="linux")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            state = await client.get("/api/state")
            self.assertFalse(state.json()["native_capture_available"])

            await manager.start()
            native_start = await client.post("/api/native/start", headers={"Origin": BASE_URL})
            self.assertEqual(native_start.status_code, 501)

            browser_consent = await client.post("/api/consent", headers={"Origin": BASE_URL})
            self.assertEqual(browser_consent.status_code, 200, browser_consent.text)
            self.assertEqual(browser_consent.json()["capture_backend"], "browser")

    async def test_helper_launch_is_session_bound_and_replaced_after_restart(self) -> None:
        manager = ObservationManager()
        with tempfile.TemporaryDirectory() as directory:
            helper_path = Path(directory) / "WgcHelper.exe"
            helper_path.write_bytes(b"test stub")
            first_process, second_process = FakeProcess(), FakeProcess()
            popen = Mock(side_effect=[first_process, second_process])
            app = create_gateway_app(
                manager,
                BASE_URL,
                wgc_helper_path=helper_path,
                platform_name="win32",
                popen=popen,
            )
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
                self.assertTrue((await client.get("/api/state")).json()["native_capture_available"])
                first_session = await manager.start()
                first_launch = await client.post("/api/native/start", headers={"Origin": BASE_URL})
                self.assertEqual(first_launch.status_code, 200, first_launch.text)
                first_env = popen.call_args_list[0].kwargs["env"]
                self.assertEqual(first_env["SCREEN_OBSERVATION_SESSION_ID"], first_session["session_id"])
                self.assertTrue(first_env["SCREEN_OBSERVATION_CAPTURE_TOKEN"])

                await manager.stop()
                second_session = await manager.start()
                second_launch = await client.post("/api/native/start", headers={"Origin": BASE_URL})
                self.assertEqual(second_launch.status_code, 200, second_launch.text)
                self.assertTrue(first_process.terminated)
                self.assertEqual(popen.call_count, 2)
                second_env = popen.call_args_list[1].kwargs["env"]
                self.assertEqual(second_env["SCREEN_OBSERVATION_SESSION_ID"], second_session["session_id"])
                self.assertNotEqual(
                    first_env["SCREEN_OBSERVATION_CAPTURE_TOKEN"],
                    second_env["SCREEN_OBSERVATION_CAPTURE_TOKEN"],
                )

    async def test_helper_with_revoked_token_does_not_block_relaunch(self) -> None:
        manager = ObservationManager()
        with tempfile.TemporaryDirectory() as directory:
            helper_path = Path(directory) / "WgcHelper.exe"
            helper_path.write_bytes(b"test stub")
            first_process, second_process = FakeProcess(), FakeProcess()
            popen = Mock(side_effect=[first_process, second_process])
            app = create_gateway_app(
                manager,
                BASE_URL,
                wgc_helper_path=helper_path,
                platform_name="win32",
                popen=popen,
            )
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
                await manager.start()
                first_launch = await client.post("/api/native/start", headers={"Origin": BASE_URL})
                self.assertEqual(first_launch.status_code, 200, first_launch.text)
                first_token = popen.call_args_list[0].kwargs["env"]["SCREEN_OBSERVATION_CAPTURE_TOKEN"]
                await manager.native_client_ended(first_token)

                second_launch = await client.post("/api/native/start", headers={"Origin": BASE_URL})
                self.assertEqual(second_launch.status_code, 200, second_launch.text)
                self.assertTrue(first_process.terminated)
                self.assertEqual(popen.call_count, 2)
                second_token = popen.call_args_list[1].kwargs["env"]["SCREEN_OBSERVATION_CAPTURE_TOKEN"]
                self.assertNotEqual(first_token, second_token)

    async def test_native_frame_endpoint_does_not_accept_browser_or_missing_credentials(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            await manager.authorize_native_client(token)
            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            for _ in range(30):
                pending = await manager.native_pending_request(token)
                if pending:
                    break
                await asyncio.sleep(0)
            request_id = pending["request_id"]

            browser_route = await client.post(
                f"/api/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(browser_route.status_code, 409, browser_route.text)
            self.assertEqual(await manager.pending_request(), {"request_id": request_id})

            missing = await client.post(
                f"/api/native/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"Content-Type": "image/jpeg"},
            )
            self.assertEqual(missing.status_code, 403)
            wrong = await client.post(
                f"/api/native/frames/{request_id}",
                content=jpeg_bytes(),
                headers={"X-Capture-Token": "wrong-token", "Content-Type": "text/plain"},
            )
            self.assertEqual(wrong.status_code, 403)
            await manager.stop()
            with self.assertRaises(ObservationError):
                await waiter

    async def test_browser_consent_wins_race_and_native_helper_cannot_stop_it(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            browser = await client.post("/api/consent", headers={"Origin": BASE_URL})
            self.assertEqual(browser.status_code, 200)
            self.assertEqual(browser.json()["capture_backend"], "browser")

            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
            for _ in range(30):
                pending = await manager.pending_request()
                if pending:
                    break
                await asyncio.sleep(0)
            native_pending = await client.get(
                "/api/native/pending-frame",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(native_pending.json(), {"request_id": None})
            native_upload = await client.post(
                f"/api/native/frames/{pending['request_id']}",
                content=jpeg_bytes(),
                headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
            )
            self.assertEqual(native_upload.status_code, 409, native_upload.text)

            native_ended = await client.post(
                "/api/native/client-ended",
                headers={"X-Capture-Token": token},
            )
            self.assertEqual(native_ended.status_code, 200, native_ended.text)
            self.assertEqual(native_ended.json()["status"], "active")
            self.assertEqual(native_ended.json()["capture_backend"], "browser")
            with self.assertRaises(ObservationError):
                await manager.native_pending_request(token)
            await manager.stop()
            with self.assertRaises(ObservationError):
                await waiter


    async def test_expired_claim_is_rejected_before_gateway_reads_upload_body(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            await manager.authorize_native_client(token)
            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=30))
            pending = None
            for _ in range(30):
                pending = await manager.native_pending_request(token)
                if pending:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(pending)
            await manager.claim_native_frame_request(token, pending["request_id"])
            async with manager._lock:
                manager._session.pending.deadline = asyncio.get_running_loop().time() - 1

            body_reads = 0

            async def watched_stream(_request):
                nonlocal body_reads
                body_reads += 1
                yield b""

            with patch("starlette.requests.Request.stream", new=watched_stream):
                response = await client.post(
                    f"/api/native/frames/{pending['request_id']}",
                    content=jpeg_bytes(),
                    headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
                )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(body_reads, 0)
            with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
                await waiter
            self.assertIsNone((await manager.status())["last_frame_received_at"])
            self.assertTrue(manager._session.wgc_frame_request_consumed)

    async def test_claimed_upload_expiring_during_decode_is_rejected_before_commit(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL, platform_name="win32")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await manager.start()
            token = await manager.issue_native_token()
            await manager.authorize_native_client(token)
            waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=30))
            pending = None
            for _ in range(30):
                pending = await manager.native_pending_request(token)
                if pending:
                    break
                await asyncio.sleep(0)
            self.assertIsNotNone(pending)
            await manager.claim_native_frame_request(token, pending["request_id"])
            await manager.authorize_native_frame_read(token, pending["request_id"])
            original_decode = observation_module._decode_and_normalize_jpeg

            def expire_after_decode(raw: bytes):
                normalized = original_decode(raw)
                manager._session.pending.deadline = asyncio.get_running_loop().time() - 1
                return normalized

            with patch(
                "screenshot_mcp_server.observation._decode_and_normalize_jpeg",
                side_effect=expire_after_decode,
            ):
                response = await client.post(
                    f"/api/native/frames/{pending['request_id']}",
                    content=jpeg_bytes(),
                    headers={"X-Capture-Token": token, "Content-Type": "image/jpeg"},
                )
            self.assertEqual(response.status_code, 409, response.text)
            with self.assertRaisesRegex(ObservationError, "Timed out waiting for a fresh frame"):
                await waiter
            with self.assertRaisesRegex(ObservationError, "no longer active or claimed"):
                await manager.validate_native_frame_upload(token, pending["request_id"])
            status = await manager.status()
            self.assertFalse(status["frame_pending"])
            self.assertIsNone(status["last_frame_received_at"])
            self.assertTrue(manager._session.wgc_frame_request_consumed)


if __name__ == "__main__":
    unittest.main()
