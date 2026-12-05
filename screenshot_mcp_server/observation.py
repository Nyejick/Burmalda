"""In-memory, consent-gated screen observation state for the local MVP."""

from __future__ import annotations

import asyncio
import io
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from PIL import Image as PILImage, UnidentifiedImageError

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_FRAME_PIXELS = 16_777_216
MAX_FRAME_SIDE = 7_680
MAX_SOURCE_LABEL = 120
EVENT_LONG_POLL_SECONDS = 25.0
MAX_EVENT_WAITERS = 32


class ObservationError(RuntimeError):
    """A safe, user-actionable observation lifecycle or frame error."""


class NativeCaptureUnauthorized(ObservationError):
    """A request did not present the active session's native-helper credential."""


class EventWaiterLimit(ObservationError):
    """The bounded local event channel has reached its waiter limit."""


@dataclass(frozen=True)
class Frame:
    data: bytes
    width: int
    height: int
    received_at: str
    request_id: str


@dataclass
class _PendingFrame:
    request_id: str
    future: asyncio.Future[Frame | None]
    deadline: float
    claimed: bool = False
    read_authorized: bool = False
    expired: bool = False


@dataclass
class _Session:
    session_id: str
    status: str
    created_at: str
    source_label: str | None = None
    capture_backend: str | None = None
    native_token: str | None = None
    last_frame: Frame | None = None
    pending: _PendingFrame | None = None
    capture_generation: int = 0
    wgc_frame_request_consumed: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _clean_label(value: str) -> str:
    # Avoid forwarding arbitrary control characters or unbounded page metadata.
    label = "".join(ch for ch in value if ch.isprintable()).strip()
    return label[:MAX_SOURCE_LABEL] or "Browser-selected window/display"


def _is_valid_request_id(request_id: str) -> bool:
    return bool(request_id) and request_id.isascii() and all(
        character.isalnum() or character in "_-" for character in request_id
    )


def _decode_and_normalize_jpeg(raw: bytes) -> tuple[bytes, int, int]:
    if not raw:
        raise ObservationError("The capture client sent an empty frame.")
    if len(raw) > MAX_FRAME_BYTES:
        raise ObservationError("Frame exceeds the 8 MiB MVP limit.")

    try:
        with PILImage.open(io.BytesIO(raw)) as image:
            if image.format != "JPEG":
                raise ObservationError("Only JPEG frames are accepted by the local gateway.")
            width, height = image.size
            if width < 1 or height < 1 or width > MAX_FRAME_SIDE or height > MAX_FRAME_SIDE:
                raise ObservationError("Frame dimensions are outside the supported range.")
            if width * height > MAX_FRAME_PIXELS:
                raise ObservationError("Frame is too large to process safely.")
            image.verify()
        with PILImage.open(io.BytesIO(raw)) as image:
            clean = image.convert("RGB")
            buffer = io.BytesIO()
            # Re-encoding drops metadata such as EXIF and keeps the frame in memory.
            clean.save(buffer, format="JPEG", quality=90, optimize=True)
            return buffer.getvalue(), width, height
    except ObservationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, PILImage.DecompressionBombError) as exc:
        raise ObservationError("The capture client sent an invalid or unsafe image.") from exc


class ObservationManager:
    """Single-session state machine; frame bytes are never written to disk."""

    def __init__(self, *, max_event_waiters: int = MAX_EVENT_WAITERS) -> None:
        if isinstance(max_event_waiters, bool) or not isinstance(max_event_waiters, int) or max_event_waiters < 1:
            raise ValueError("max_event_waiters must be a positive integer")
        self._lock = asyncio.Lock()
        self._condition = asyncio.Condition(self._lock)
        self._revision = 0
        self._event_waiters = 0
        self._max_event_waiters = max_event_waiters
        self._session: _Session | None = None

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            current = self._session
            if current and current.status in {"awaiting_consent", "active", "paused"}:
                raise ObservationError(
                    f"An observation session is already {current.status}; stop it before starting another."
                )
            session = _Session(
                session_id=secrets.token_urlsafe(18),
                status="awaiting_consent",
                created_at=_utc_now(),
            )
            self._session = session
            self._changed_locked()
            return self._status_locked(session)

    async def authorize_client(self, source_label: str = "Browser-selected window/display") -> dict[str, Any]:
        """Mark capture active only after the browser picker returned a granted stream."""
        async with self._lock:
            session = self._require_session_locked()
            if session.status != "awaiting_consent":
                raise ObservationError("Start or resume observation in the MCP client before sharing a screen.")
            session.status = "active"
            session.source_label = _clean_label(source_label)
            session.capture_backend = "browser"
            self._changed_locked()
            return self._status_locked(session)

    async def issue_native_token(self) -> str:
        """Issue an in-memory credential for one launched native capture helper."""
        async with self._lock:
            session = self._require_session_locked()
            if session.status != "awaiting_consent":
                raise ObservationError("The native capture helper can only start while consent is pending.")
            token = secrets.token_urlsafe(32)
            session.native_token = token
            return token

    async def authorize_native_client(self, token: str) -> dict[str, Any]:
        """Authorize WGC only after its native system picker returned an item."""
        async with self._lock:
            session = self._require_native_locked(token)
            if session.status != "awaiting_consent":
                raise ObservationError("Start or resume observation before choosing a native capture source.")
            session.wgc_frame_request_consumed = False
            session.status = "active"
            session.source_label = "Windows Graphics Capture"
            session.capture_backend = "wgc"
            self._changed_locked()
            return self._status_locked(session)

    async def native_pending_request(self, token: str) -> dict[str, str] | None:
        async with self._lock:
            session = self._require_native_locked(token)
            pending = session.pending
            if session.status != "active" or session.capture_backend != "wgc" or pending is None:
                return None
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                return None
            return {"request_id": pending.request_id}

    async def claim_native_frame_request(self, token: str, request_id: str) -> dict[str, Any]:
        """Claim the exact live WGC frame request before the helper reads a frame."""
        async with self._lock:
            session = self._require_native_locked(token)
            if not _is_valid_request_id(request_id):
                raise ObservationError("Invalid frame request ID.")
            pending = session.pending
            if (
                session.status != "active"
                or session.capture_backend != "wgc"
                or pending is None
                or pending.future.done()
                or not secrets.compare_digest(pending.request_id, request_id)
                or pending.claimed
            ):
                raise ObservationError("This WGC frame request is no longer available to claim.")
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                raise ObservationError("This WGC frame request expired before it could be claimed.")
            pending.claimed = True
            self._changed_locked()
            return {"claimed": True, "request_id": pending.request_id}

    async def authorize_native_frame_read(self, token: str, request_id: str) -> dict[str, Any]:
        """Authorize exactly one WGC read immediately before TryGetNextFrame."""
        async with self._lock:
            session = self._require_native_locked(token)
            if not _is_valid_request_id(request_id):
                raise ObservationError("Invalid frame request ID.")
            pending = session.pending
            if (
                session.status != "active"
                or session.capture_backend != "wgc"
                or pending is None
                or pending.future.done()
                or not pending.claimed
                or not secrets.compare_digest(pending.request_id, request_id)
                or pending.read_authorized
            ):
                raise ObservationError("This WGC frame request is no longer available for reading.")
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                raise ObservationError("This WGC frame request expired before read authorization.")
            pending.read_authorized = True
            self._changed_locked()
            return {"authorized": True, "request_id": pending.request_id}

    async def validate_native_frame_upload(self, token: str, request_id: str) -> None:
        """Require the exact live, unexpired WGC claim before accepting an upload body."""
        async with self._lock:
            session = self._require_native_locked(token)
            if not _is_valid_request_id(request_id):
                raise ObservationError("Invalid frame request ID.")
            pending = session.pending
            if (
                session.status != "active"
                or session.capture_backend != "wgc"
                or pending is None
                or pending.future.done()
                or not pending.claimed
                or not secrets.compare_digest(pending.request_id, request_id)
            ):
                raise ObservationError("This WGC frame request is no longer active or claimed.")
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                raise ObservationError("This WGC frame request expired before upload.")
            if not pending.read_authorized:
                raise ObservationError("This WGC frame request is no longer authorized for upload.")

    async def validate_native_token(self, token: str) -> None:
        async with self._lock:
            self._require_native_locked(token)

    async def submit_native_frame(self, token: str, request_id: str, raw: bytes) -> Frame:
        await self.validate_native_frame_upload(token, request_id)
        normalized, width, height = _decode_and_normalize_jpeg(raw)
        async with self._lock:
            session = self._require_native_locked(token)
            pending = session.pending
            if (
                session.status != "active"
                or session.capture_backend != "wgc"
                or pending is None
                or pending.future.done()
                or not pending.claimed
                or not secrets.compare_digest(pending.request_id, request_id)
            ):
                raise ObservationError("This WGC frame request is no longer active or claimed.")
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                raise ObservationError("This WGC frame request expired before upload commit.")
            if not pending.read_authorized:
                raise ObservationError("This WGC frame request is no longer authorized for upload.")
            return self._submit_frame_locked(session, request_id, normalized, width, height)

    async def pause_native(self, token: str) -> dict[str, Any]:
        async with self._lock:
            session = self._require_native_locked(token)
            if session.capture_backend not in {None, "wgc"}:
                raise ObservationError("The native capture helper does not own the active source.")
            if session.status not in {"active", "awaiting_consent"}:
                raise ObservationError("Only an active or awaiting-consent session can be paused.")
            self._clear_capture_locked(session)
            session.status = "paused"
            self._changed_locked()
            return self._status_locked(session)

    async def stop_native(self, token: str, reason: str | None = None) -> dict[str, Any]:
        async with self._lock:
            session = self._require_native_locked(token)
            if session.capture_backend not in {None, "wgc"}:
                raise ObservationError("The native capture helper does not own the active source.")
            return self._stop_locked(session, reason)

    async def native_client_ended(self, token: str) -> dict[str, Any]:
        async with self._lock:
            session = self._require_native_locked(token)
            session.native_token = None
            if session.source_label == "Windows Graphics Capture" and session.status == "active":
                self._clear_capture_locked(session)
                session.status = "stopped"
                self._changed_locked()
            return self._status_locked(session)

    async def pause(self) -> dict[str, Any]:
        async with self._lock:
            session = self._require_session_locked()
            if session.status not in {"active", "awaiting_consent"}:
                raise ObservationError("Only an active or awaiting-consent session can be paused.")
            self._clear_capture_locked(session)
            session.status = "paused"
            self._changed_locked()
            return self._status_locked(session)

    async def resume(self) -> dict[str, Any]:
        async with self._lock:
            session = self._require_session_locked()
            if session.status != "paused":
                raise ObservationError("Only a paused session can be resumed.")
            self._clear_capture_locked(session)
            session.status = "awaiting_consent"
            self._changed_locked()
            return self._status_locked(session)

    async def stop(self, reason: str | None = None) -> dict[str, Any]:
        async with self._lock:
            session = self._session
            if session is None:
                return {
                    "status": "idle",
                    "session_id": None,
                    "revision": self._revision,
                    "message": "No observation session is running.",
                }
            return self._stop_locked(session, reason)

    async def client_ended(self) -> dict[str, Any]:
        async with self._lock:
            session = self._require_session_locked()
            self._clear_capture_locked(session)
            session.native_token = None
            session.status = "stopped"
            self._changed_locked()
            return self._status_locked(session)

    async def status(self) -> dict[str, Any]:
        async with self._lock:
            if self._session is None:
                return {
                    "status": "idle",
                    "session_id": None,
                    "capture_enabled": False,
                    "revision": self._revision,
                }
            return self._status_locked(self._session)

    async def wait_for_change(
        self,
        revision: int,
        timeout_seconds: float = EVENT_LONG_POLL_SECONDS,
    ) -> int:
        """Wait for a state revision change; return only the current revision."""
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("revision must be a non-negative integer")
        async with self._condition:
            if revision != self._revision:
                return self._revision
            if self._event_waiters >= self._max_event_waiters:
                raise EventWaiterLimit("The local event channel is at capacity; retry after the current wait completes.")
            self._event_waiters += 1
            try:
                try:
                    await asyncio.wait_for(
                        self._condition.wait_for(lambda: self._revision != revision),
                        timeout=timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    pass
                return self._revision
            finally:
                self._event_waiters -= 1

    async def pending_request(self) -> dict[str, str] | None:
        async with self._lock:
            session = self._session
            if not session or session.status != "active" or not session.pending:
                return None
            return {"request_id": session.pending.request_id}

    async def fail_native_frame_request(self, token: str, request_id: str, code: str) -> bool:
        """Fail only the exact live WGC waiter, before or after its claim."""
        messages = {
            "capture_failed": "The native WGC capture failed before the requested frame was received.",
            "encode_failed": "The native WGC frame could not be encoded.",
            "upload_failed": "The native WGC frame upload failed.",
        }
        async with self._lock:
            session = self._require_native_locked(token)
            if not _is_valid_request_id(request_id):
                return False
            message = messages.get(code)
            if message is None:
                raise ObservationError("Invalid native frame failure code.")
            pending = session.pending
            if (
                session.status != "active"
                or session.capture_backend != "wgc"
                or pending is None
                or pending.future.done()
                or not secrets.compare_digest(pending.request_id, request_id)
            ):
                return False
            if asyncio.get_running_loop().time() >= pending.deadline:
                self._expire_pending_frame_locked(session, pending)
                return False
            return self._fail_pending_frame_locked(session, pending, message)

    def _fail_pending_frame_locked(self, session: _Session, pending: _PendingFrame, message: str) -> bool:
        if session.pending is not pending or pending.future.done():
            return False
        session.pending = None
        pending.future.set_exception(ObservationError(message))
        self._changed_locked()
        return True

    def _expire_pending_frame_locked(self, session: _Session, pending: _PendingFrame) -> bool:
        if session.pending is not pending:
            return False
        session.pending = None
        pending.expired = True
        if not pending.future.done():
            pending.future.set_result(None)
        self._changed_locked()
        return True

    async def request_current_frame(self, timeout_seconds: float = 15.0) -> Frame:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        async with self._lock:
            session = self._require_session_locked()
            if session.status != "active":
                raise ObservationError("No active screen share. Start observation and approve a source in the local capture page first.")
            if session.pending:
                raise ObservationError("A frame request is already in progress; wait for it to finish.")
            if session.capture_backend == "wgc":
                if session.wgc_frame_request_consumed:
                    raise ObservationError(
                        "A WGC source selection permits only one frame request; pause and resume, then select a source again."
                    )
                session.wgc_frame_request_consumed = True
            request_id = secrets.token_urlsafe(18)
            future: asyncio.Future[Frame | None] = loop.create_future()
            pending = _PendingFrame(request_id=request_id, future=future, deadline=deadline)
            session.pending = pending
            session_id = session.session_id
            capture_generation = session.capture_generation
            self._changed_locked()

        try:
            frame = await asyncio.wait_for(asyncio.shield(future), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise ObservationError("Timed out waiting for a fresh frame. Check that the local capture page is open and sharing.") from exc
        finally:
            async with self._lock:
                session = self._session
                if session and session.session_id == session_id and session.pending and session.pending.request_id == request_id:
                    pending = session.pending
                    session.pending = None
                    if not pending.future.done():
                        pending.future.cancel()
                    self._changed_locked()

        if frame is None and pending.expired:
            raise ObservationError("Timed out waiting for a fresh frame. Check that the local capture page is open and sharing.")
        if frame is None:
            raise ObservationError("The observation session ended before a frame arrived.")
        async with self._lock:
            session = self._session
            if (
                session is None
                or session.session_id != session_id
                or session.status != "active"
                or session.capture_generation != capture_generation
            ):
                raise ObservationError("The observation session ended before the frame could be returned.")
        return frame

    async def submit_frame(self, request_id: str, raw: bytes) -> Frame:
        if not _is_valid_request_id(request_id):
            raise ObservationError("Invalid frame request ID.")
        normalized, width, height = _decode_and_normalize_jpeg(raw)
        async with self._lock:
            session = self._require_session_locked()
            if session.capture_backend != "browser":
                raise ObservationError("Browser frame uploads require a browser-selected capture source.")
            return self._submit_frame_locked(session, request_id, normalized, width, height)

    async def crop_latest(self, x: int, y: int, width: int, height: int) -> Frame:
        async with self._lock:
            session = self._require_session_locked()
            frame = session.last_frame
            if session.status != "active" or frame is None:
                raise ObservationError("No current frame is available. Request a fresh frame first.")
            if any(isinstance(value, bool) or not isinstance(value, int) for value in (x, y, width, height)):
                raise ObservationError("Crop coordinates must be integers.")
            if x < 0 or y < 0 or width < 1 or height < 1 or x + width > frame.width or y + height > frame.height:
                raise ObservationError(f"Crop must fit within the latest frame ({frame.width}×{frame.height}).")
            source_data = frame.data
            parent_request_id = frame.request_id

        with PILImage.open(io.BytesIO(source_data)) as image:
            cropped = image.crop((x, y, x + width, y + height))
            buffer = io.BytesIO()
            cropped.save(buffer, format="JPEG", quality=92, optimize=True)
        return Frame(
            data=buffer.getvalue(),
            width=width,
            height=height,
            received_at=frame.received_at,
            request_id=parent_request_id,
        )

    def _require_session_locked(self) -> _Session:
        session = self._session
        if session is None:
            raise ObservationError("No observation session. Call start_observation first.")
        return session

    def _require_native_locked(self, token: str) -> _Session:
        session = self._require_session_locked()
        if not token or not session.native_token or not secrets.compare_digest(session.native_token, token):
            raise NativeCaptureUnauthorized("The native capture credential is invalid or expired.")
        return session

    def _submit_frame_locked(self, session: _Session, request_id: str, normalized: bytes, width: int, height: int) -> Frame:
        pending = session.pending
        if session.status != "active" or pending is None or not secrets.compare_digest(pending.request_id, request_id):
            raise ObservationError("This frame request is no longer active; request a fresh frame.")
        frame = Frame(
            data=normalized,
            width=width,
            height=height,
            received_at=_utc_now(),
            request_id=request_id,
        )
        session.last_frame = frame
        if not pending.future.done():
            pending.future.set_result(frame)
        session.pending = None
        self._changed_locked()
        return frame

    def _stop_locked(self, session: _Session, reason: str | None = None) -> dict[str, Any]:
        self._clear_capture_locked(session)
        session.native_token = None
        session.status = "stopped"
        self._changed_locked()
        result = self._status_locked(session)
        if reason:
            result["message"] = reason[:200]
        return result

    def _clear_capture_locked(self, session: _Session) -> None:
        session.capture_generation += 1
        session.source_label = None
        session.last_frame = None
        pending = session.pending
        session.pending = None
        if pending and not pending.future.done():
            pending.future.set_result(None)

    def _changed_locked(self) -> None:
        """Advance the shared revision and wake bounded waiters while holding the lock."""
        self._revision += 1
        self._condition.notify_all()

    def _status_locked(self, session: _Session) -> dict[str, Any]:
        frame = session.last_frame
        return {
            "status": session.status,
            "session_id": session.session_id,
            "revision": self._revision,
            "created_at": session.created_at,
            "source": session.source_label,
            "capture_backend": session.capture_backend,
            "capture_enabled": session.status == "active",
            "last_frame_received_at": frame.received_at if frame else None,
            "frame_size": {"width": frame.width, "height": frame.height} if frame else None,
            "frame_pending": session.pending is not None,
        }
