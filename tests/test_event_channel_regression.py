from __future__ import annotations

import asyncio
import io
import unittest
from pathlib import Path

import httpx
from PIL import Image

from screenshot_mcp_server.gateway import create_gateway_app
from screenshot_mcp_server.observation import EventWaiterLimit, ObservationError, ObservationManager


BASE_URL = "http://127.0.0.1:8765"


def jpeg_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (96, 54), color="darkgreen").save(buffer, format="JPEG")
    return buffer.getvalue()


async def wait_until(predicate, *, attempts: int = 50) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("Condition was not reached in time.")


class EventChannelRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def start_active(self, manager: ObservationManager) -> None:
        await manager.start()
        await manager.authorize_client()

    async def capture_one(self, manager: ObservationManager) -> None:
        waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        await wait_until(lambda: manager._session is not None and manager._session.pending is not None)
        pending = await manager.pending_request()
        self.assertIsNotNone(pending)
        await manager.submit_frame(pending["request_id"], jpeg_bytes())
        await waiter

    async def test_pause_wakes_revision_waiter_and_revokes_cached_and_waiting_frame(self) -> None:
        manager = ObservationManager()
        await self.start_active(manager)
        await self.capture_one(manager)

        frame_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        await wait_until(lambda: manager._session is not None and manager._session.pending is not None)
        pending = await manager.pending_request()
        before = await manager.status()
        event_waiter = asyncio.create_task(manager.wait_for_change(before["revision"], timeout_seconds=1))
        await wait_until(lambda: manager._event_waiters == 1)

        paused = await manager.pause()
        signalled_revision = await event_waiter
        state = await manager.status()

        self.assertGreater(signalled_revision, before["revision"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(state["status"], "paused")
        self.assertIsNone(state["last_frame_received_at"])
        self.assertFalse(state["frame_pending"])
        with self.assertRaises(ObservationError):
            await frame_waiter
        with self.assertRaises(ObservationError):
            await manager.submit_frame(pending["request_id"], jpeg_bytes())

    async def test_event_endpoint_returns_only_revision_after_state_change(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            initial = (await client.get("/api/state")).json()
            event_task = asyncio.create_task(
                client.get(
                    f"/api/events?since={initial['revision']}",
                    headers={"Sec-Fetch-Site": "same-origin"},
                )
            )
            await wait_until(lambda: manager._event_waiters == 1)

            await manager.start()
            response = await event_task
            authoritative_state = (await client.get("/api/state")).json()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"revision": authoritative_state["revision"]})
            self.assertEqual(set(response.json()), {"revision"})
            self.assertEqual(authoritative_state["status"], "awaiting_consent")

    async def test_event_endpoint_releases_waiter_when_asgi_client_disconnects(self) -> None:
        manager = ObservationManager(max_event_waiters=1)
        app = create_gateway_app(manager, BASE_URL)
        request_sent = False
        disconnected = asyncio.Event()
        messages = []

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events",
            "raw_path": b"/api/events",
            "query_string": b"since=0",
            "root_path": "",
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"sec-fetch-site", b"same-origin"),
            ],
            "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 12345),
        }
        request_task = asyncio.create_task(app(scope, receive, send))
        await wait_until(lambda: manager._event_waiters == 1)
        disconnected.set()
        await asyncio.wait_for(request_task, timeout=1)

        self.assertEqual(manager._event_waiters, 0)
        self.assertEqual(messages[0]["status"], 204)

    async def test_gateway_lifespan_stops_active_manager_and_clears_pending_frame(self) -> None:
        manager = ObservationManager()
        await self.start_active(manager)
        app = create_gateway_app(manager, BASE_URL)
        frame_waiter = None

        async with app.router.lifespan_context(app):
            frame_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=30))
            await wait_until(lambda: manager._session is not None and manager._session.pending is not None)
            active = await manager.status()
            self.assertEqual(active["status"], "active")
            self.assertTrue(active["frame_pending"])

        state = await manager.status()
        self.assertEqual(state["status"], "stopped")
        self.assertFalse(state["frame_pending"])
        self.assertIsNone(state["last_frame_received_at"])
        with self.assertRaises(ObservationError):
            await frame_waiter

    async def test_event_endpoint_rejects_cross_site_before_reserving_waiter(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            response = await client.get(
                "/api/events?since=0",
                headers={
                    "Origin": "https://attacker.example",
                    "Sec-Fetch-Site": "cross-site",
                },
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(manager._event_waiters, 0)

    async def test_event_endpoint_rejects_requests_without_origin_signals(self) -> None:
        manager = ObservationManager()
        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            response = await client.get("/api/events?since=0")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(manager._event_waiters, 0)

    async def test_waiting_subscribers_are_bounded(self) -> None:
        manager = ObservationManager(max_event_waiters=1)
        current = await manager.status()
        first = asyncio.create_task(manager.wait_for_change(current["revision"], timeout_seconds=1))
        await wait_until(lambda: manager._event_waiters == 1)

        with self.assertRaises(EventWaiterLimit):
            await manager.wait_for_change(current["revision"], timeout_seconds=1)

        started = await manager.start()
        self.assertEqual(await first, started["revision"])
        self.assertEqual(manager._event_waiters, 0)

    async def test_stop_during_in_flight_upload_rejects_frame_and_clears_waiter(self) -> None:
        manager = ObservationManager()
        await self.start_active(manager)
        frame_waiter = asyncio.create_task(manager.request_current_frame(timeout_seconds=1))
        await wait_until(lambda: manager._session is not None and manager._session.pending is not None)
        pending = await manager.pending_request()
        frame = jpeg_bytes()
        body_paused = asyncio.Event()
        release_body = asyncio.Event()

        async def slow_body():
            midpoint = len(frame) // 2
            yield frame[:midpoint]
            body_paused.set()
            await release_body.wait()
            yield frame[midpoint:]

        app = create_gateway_app(manager, BASE_URL)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            upload_task = asyncio.create_task(
                client.post(
                    f"/api/frames/{pending['request_id']}",
                    content=slow_body(),
                    headers={"Origin": BASE_URL, "Content-Type": "image/jpeg"},
                )
            )
            await asyncio.wait_for(body_paused.wait(), timeout=1)
            stopped = await manager.stop("Regression test stop.")
            release_body.set()
            upload = await upload_task

        state = await manager.status()
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(upload.status_code, 409, upload.text)
        self.assertIsNone(state["last_frame_received_at"])
        self.assertFalse(state["frame_pending"])
        with self.assertRaises(ObservationError):
            await frame_waiter


class BrowserPageEventRegressionTests(unittest.TestCase):
    def test_local_stop_precedes_network_and_page_uses_long_poll(self) -> None:
        app_js = (Path(__file__).resolve().parents[1] / "screenshot_mcp_server" / "web" / "app.js").read_text()
        stop_handler = app_js.split("async function stopFromPage()", 1)[1].split(
            "async function captureRequestedFrame()", 1
        )[0]

        self.assertLess(stop_handler.index("stopLocalStream();"), stop_handler.index('await postJson("/api/stop")'))
        self.assertIn("/api/events?since=", app_js)
        self.assertNotIn("setTimeout(poll, 200)", app_js)


if __name__ == "__main__":
    unittest.main()
