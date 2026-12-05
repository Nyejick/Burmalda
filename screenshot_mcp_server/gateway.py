"""Loopback-only gateway for browser fallback and native WGC capture clients."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

from screenshot_mcp_server.observation import (
    EVENT_LONG_POLL_SECONDS,
    EventWaiterLimit,
    MAX_FRAME_BYTES,
    NativeCaptureUnauthorized,
    ObservationError,
    ObservationManager,
)

_PACKAGE_DIR = Path(__file__).resolve().parent
_WEB_DIR = _PACKAGE_DIR / "web"
_PROJECT_ROOT = _PACKAGE_DIR.parent


def _build_helper_environment(parent_environment: Mapping[str, str]) -> dict[str, str]:
    """Copy the parent environment and supply WPF's WINDIR alias if needed."""
    environment = dict(parent_environment)
    system_root = next(
        (value for key, value in environment.items() if key.casefold() == "systemroot" and value),
        None,
    )
    windir = next(
        (value for key, value in environment.items() if key.casefold() == "windir" and value),
        None,
    )
    if not windir and system_root:
        environment["WINDIR"] = system_root
    return environment


def _find_wgc_helper() -> Path | None:
    configured = os.environ.get("SCREEN_OBSERVATION_WGC_HELPER")
    candidates = [Path(configured)] if configured else []
    candidates.extend(
        (
            _PACKAGE_DIR / "_native" / "WgcHelper" / "WgcHelper.exe",
            _PROJECT_ROOT / "native" / "WgcHelper" / "bin" / "Release" / "net8.0-windows10.0.18362.0" / "WgcHelper.exe",
            _PROJECT_ROOT / "native" / "WgcHelper" / "bin" / "Debug" / "net8.0-windows10.0.18362.0" / "WgcHelper.exe",
        )
    )
    return next((path.resolve() for path in candidates if path.is_file()), None)


def create_gateway_app(
    manager: ObservationManager,
    base_url: str = "http://127.0.0.1:8765",
    *,
    wgc_helper_path: str | Path | None = None,
    platform_name: str | None = None,
    popen=None,
) -> FastAPI:
    """Build the local UI and a loopback-only API.

    Mutating requests require an exact same-origin header. The server must still
    be bound to 127.0.0.1; this is a local prototype, not an Internet-facing API.
    """
    if wgc_helper_path:
        configured_helper = Path(wgc_helper_path).expanduser()
        detected_helper = configured_helper.resolve() if configured_helper.is_file() else None
    else:
        detected_helper = _find_wgc_helper()
    runtime_platform = platform_name or sys.platform
    launch_helper = popen or subprocess.Popen
    helper_process: subprocess.Popen | None = None
    helper_session_id: str | None = None
    helper_token: str | None = None
    helper_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            try:
                if helper_process is not None and helper_process.poll() is None:
                    helper_process.terminate()
                    try:
                        await asyncio.wait_for(asyncio.to_thread(helper_process.wait), timeout=2.0)
                    except asyncio.TimeoutError:
                        helper_process.kill()
                        await asyncio.to_thread(helper_process.wait)
            finally:
                await manager.stop("The local observation gateway shut down.")

    app = FastAPI(
        title="Screen Observation Local Gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.native_capture_available = runtime_platform == "win32" and detected_helper is not None

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "display-capture=(self)"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    def require_same_origin(request: Request) -> None:
        if request.headers.get("origin") != base_url:
            raise HTTPException(status_code=403, detail="Same-origin local capture requests only.")

    def require_same_origin_event_request(request: Request) -> None:
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        if (origin is not None and origin != base_url) or (
            fetch_site is not None and fetch_site != "same-origin"
        ) or (origin is None and fetch_site is None):
            raise HTTPException(status_code=403, detail="Same-origin local event requests only.")

    @app.get("/")
    async def home():
        return FileResponse(_WEB_DIR / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/app.js")
    async def javascript():
        return FileResponse(_WEB_DIR / "app.js", media_type="text/javascript; charset=utf-8")

    @app.get("/style.css")
    async def stylesheet():
        return FileResponse(_WEB_DIR / "style.css", media_type="text/css; charset=utf-8")

    @app.get("/api/state")
    async def state():
        return {**(await manager.status()), "native_capture_available": app.state.native_capture_available}

    @app.get("/api/events")
    async def events(request: Request, since: int = Query(0, ge=0)):
        require_same_origin_event_request(request)

        async def wait_for_disconnect() -> None:
            while (await request.receive())["type"] != "http.disconnect":
                pass

        waiter = asyncio.create_task(
            manager.wait_for_change(since, timeout_seconds=EVENT_LONG_POLL_SECONDS)
        )
        disconnect_watcher = asyncio.create_task(wait_for_disconnect())
        try:
            done, _ = await asyncio.wait(
                {waiter, disconnect_watcher},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if waiter in done:
                revision = await waiter
            else:
                return Response(status_code=204)
        except EventWaiterLimit as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "1"}) from exc
        finally:
            for task in (waiter, disconnect_watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiter, disconnect_watcher, return_exceptions=True)
        return {"revision": revision}

    @app.post("/api/consent")
    async def consent(request: Request):
        require_same_origin(request)
        try:
            return await manager.authorize_client("Browser-selected window/display")
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/pause")
    async def pause_from_page(request: Request):
        require_same_origin(request)
        try:
            return await manager.pause()
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/stop")
    async def stop_from_page(request: Request):
        require_same_origin(request)
        return await manager.stop("Stopped from the local capture page.")

    @app.post("/api/client-ended")
    async def client_ended(request: Request):
        require_same_origin(request)
        try:
            return await manager.client_ended()
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/pending-frame")
    async def pending_frame():
        pending = await manager.pending_request()
        return pending or {"request_id": None}

    @app.post("/api/frames/{request_id}")
    async def submit_frame(request_id: str, request: Request):
        require_same_origin(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
            raise HTTPException(status_code=415, detail="Send a JPEG frame.")
        declared_length = request.headers.get("content-length")
        if declared_length:
            try:
                if int(declared_length) > MAX_FRAME_BYTES:
                    raise HTTPException(status_code=413, detail="Frame exceeds the 8 MiB limit.")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length.") from exc
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > MAX_FRAME_BYTES:
                raise HTTPException(status_code=413, detail="Frame exceeds the 8 MiB limit.")
            chunks.extend(chunk)
        try:
            frame = await manager.submit_frame(request_id, bytes(chunks))
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse({"accepted": True, "width": frame.width, "height": frame.height})

    def require_native_token(request: Request) -> str:
        token = request.headers.get("x-capture-token", "")
        if not token:
            raise HTTPException(status_code=403, detail="Native capture credential required.")
        return token

    async def read_jpeg_body(request: Request) -> bytes:
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
            raise HTTPException(status_code=415, detail="Send a JPEG frame.")
        declared_length = request.headers.get("content-length")
        if declared_length:
            try:
                if int(declared_length) > MAX_FRAME_BYTES:
                    raise HTTPException(status_code=413, detail="Frame exceeds the 8 MiB limit.")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length.") from exc
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > MAX_FRAME_BYTES:
                raise HTTPException(status_code=413, detail="Frame exceeds the 8 MiB limit.")
            chunks.extend(chunk)
        return bytes(chunks)

    @app.post("/api/native/start")
    async def start_native_helper(request: Request):
        nonlocal helper_process
        nonlocal helper_session_id
        nonlocal helper_token
        require_same_origin(request)
        if runtime_platform != "win32":
            raise HTTPException(status_code=501, detail="Windows Graphics Capture is available only on Windows.")
        if detected_helper is None:
            raise HTTPException(
                status_code=503,
                detail="The native WGC helper is not built or configured. Use the browser capture fallback instead.",
            )
        async with helper_lock:
            current_status = await manager.status()
            if helper_process is not None and helper_process.poll() is None:
                token_is_current = False
                if helper_session_id == current_status.get("session_id") and helper_token:
                    try:
                        await manager.validate_native_token(helper_token)
                        token_is_current = True
                    except NativeCaptureUnauthorized:
                        pass
                if token_is_current and not (
                    current_status.get("status") == "active"
                    and current_status.get("capture_backend") != "wgc"
                ):
                    return {"launched": True, "already_running": True}
                helper_process.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(helper_process.wait), timeout=1.0)
                except asyncio.TimeoutError:
                    helper_process.kill()
                    await asyncio.to_thread(helper_process.wait)
            try:
                token = await manager.issue_native_token()
                current_status = await manager.status()
            except ObservationError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Some stdio MCP hosts omit WINDIR while retaining SystemRoot.
            # Add the alias only to the helper's copied environment.
            env = _build_helper_environment(os.environ)
            env["SCREEN_OBSERVATION_GATEWAY_URL"] = base_url
            env["SCREEN_OBSERVATION_CAPTURE_TOKEN"] = token
            env["SCREEN_OBSERVATION_SESSION_ID"] = str(current_status["session_id"])
            try:
                helper_process = launch_helper(
                    [str(detected_helper)],
                    cwd=str(detected_helper.parent),
                    env=env,
                    close_fds=True,
                )
            except OSError as exc:
                raise HTTPException(status_code=503, detail=f"Could not start the native WGC helper: {exc}") from exc
            helper_session_id = current_status["session_id"]
            helper_token = token
            return {"launched": True, "already_running": False}

    @app.post("/api/native/consent")
    async def native_consent(request: Request):
        try:
            return await manager.authorize_native_client(require_native_token(request))
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/native/pending-frame")
    async def native_pending_frame(request: Request):
        try:
            pending = await manager.native_pending_request(require_native_token(request))
        except ObservationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return pending or {"request_id": None}

    @app.post("/api/native/pending-frame/{request_id}/claim")
    async def claim_native_pending_frame(request_id: str, request: Request):
        try:
            claimed = await manager.claim_native_frame_request(
                require_native_token(request), request_id
            )
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return claimed

    @app.post("/api/native/pending-frame/{request_id}/authorize-read")
    async def authorize_native_pending_frame_read(request_id: str, request: Request):
        try:
            await manager.authorize_native_frame_read(
                require_native_token(request), request_id
            )
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(status_code=200)

    @app.post("/api/native/pending-frame/{request_id}/fail")
    async def fail_native_pending_frame(request_id: str, request: Request):
        token = require_native_token(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(status_code=415, detail="Send a JSON failure code.")
        raw = bytearray()
        try:
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 128:
                    raise HTTPException(status_code=413, detail="Failure code body is too large.")
                raw.extend(chunk)
        except ClientDisconnect as exc:
            raise HTTPException(status_code=400, detail="Failure code body ended before completion.") from exc
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid failure code JSON.") from exc
        if not isinstance(payload, dict) or set(payload) != {"code"} or not isinstance(payload["code"], str):
            raise HTTPException(status_code=400, detail="Provide only a supported failure code.")
        try:
            failed = await manager.fail_native_frame_request(token, request_id, payload["code"])
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not failed:
            raise HTTPException(status_code=409, detail="This native frame request is no longer active.")
        return {"failed": True, "request_id": request_id}

    @app.post("/api/native/frames/{request_id}")
    async def submit_native_frame(request_id: str, request: Request):
        token = require_native_token(request)
        try:
            await manager.validate_native_frame_upload(token, request_id)
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            raw = await asyncio.wait_for(read_jpeg_body(request), timeout=15.0)
        except asyncio.CancelledError:
            await manager.fail_native_frame_request(token, request_id, "upload_failed")
            raise
        except asyncio.TimeoutError as exc:
            await manager.fail_native_frame_request(token, request_id, "upload_failed")
            raise HTTPException(status_code=408, detail="Native frame upload timed out.") from exc
        except HTTPException:
            await manager.fail_native_frame_request(token, request_id, "upload_failed")
            raise
        except ClientDisconnect as exc:
            await manager.fail_native_frame_request(token, request_id, "upload_failed")
            raise HTTPException(status_code=400, detail="The frame upload ended before completion.") from exc
        try:
            frame = await manager.submit_native_frame(token, request_id, raw)
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            await manager.fail_native_frame_request(token, request_id, "upload_failed")
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse({"accepted": True, "width": frame.width, "height": frame.height})

    @app.post("/api/native/pause")
    async def pause_native(request: Request):
        try:
            return await manager.pause_native(require_native_token(request))
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/native/stop")
    async def stop_native(request: Request):
        try:
            return await manager.stop_native(require_native_token(request), "Stopped from the native WGC helper.")
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/native/client-ended")
    async def native_client_ended(request: Request):
        try:
            return await manager.native_client_ended(require_native_token(request))
        except NativeCaptureUnauthorized as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ObservationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app
