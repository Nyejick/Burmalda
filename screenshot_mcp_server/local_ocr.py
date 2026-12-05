"""Optional local OCR adapter for provider-neutral frame analysis.

The built-in backend invokes the Tesseract executable on the same machine,
passes encoded frame bytes through stdin, and reads TSV from stdout. It performs
no network requests and does not require an OCR Python package. Tesseract and
its language data are optional system dependencies; failures are represented as
an unsuccessful ``FrameAnalysis`` so callers can continue without OCR.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import math
import re
import shutil
import subprocess
from typing import Protocol, Sequence

from .perception import (
    AnalysisStatus,
    BoundingBox,
    ContractError,
    FrameAnalysis,
    FrameAnalysisRequest,
    TextGeometry,
    TextObservation,
    Uncertainty,
)


_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_.+-]+$")


class OcrBackendError(RuntimeError):
    """Raised by an OCR backend when recognition cannot be completed."""


class OcrEngineUnavailable(OcrBackendError):
    """Raised when the optional local OCR executable is not installed."""


@dataclass(frozen=True)
class OcrToken:
    """One recognized text region in source-frame pixel coordinates.

    Confidence, when supplied, is a backend-reported score normalized to the
    contract's 0–1 range. It is not assumed to be a calibrated probability.
    """

    text: str
    x: int
    y: int
    width: int
    height: int
    confidence: float | None = None


class OcrBackend(Protocol):
    """Injection seam for local or test OCR implementations."""

    def recognize(
        self,
        image_bytes: bytes,
        *,
        language: str,
        timeout: float,
    ) -> Sequence[OcrToken]:
        """Recognize text from the supplied encoded image."""
        ...


class TesseractBackend:
    """Run the optional Tesseract CLI locally and parse word-level TSV output."""

    def __init__(self, executable: str = "tesseract") -> None:
        if not isinstance(executable, str) or not executable.strip():
            raise ValueError("executable must be a non-empty command or path")
        self.executable = executable.strip()

    @property
    def available(self) -> bool:
        """Whether the configured executable can be found on PATH or by path."""
        return shutil.which(self.executable) is not None

    def recognize(
        self,
        image_bytes: bytes,
        *,
        language: str,
        timeout: float,
    ) -> Sequence[OcrToken]:
        executable = shutil.which(self.executable)
        if executable is None:
            raise OcrEngineUnavailable(
                f"Tesseract executable '{self.executable}' was not found; install Tesseract "
                "and its language data to enable local OCR."
            )

        try:
            completed = subprocess.run(
                [executable, "stdin", "stdout", "-l", language, "tsv"],
                input=image_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OcrBackendError("Tesseract exceeded the configured OCR timeout.") from exc
        except OSError as exc:
            raise OcrEngineUnavailable("Tesseract could not be started.") from exc

        if completed.returncode != 0:
            raise OcrBackendError(
                f"Tesseract exited with code {completed.returncode}; verify that the "
                f"'{language}' language data is installed and readable."
            )
        try:
            tsv = completed.stdout.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise OcrBackendError("Tesseract returned non-UTF-8 TSV output.") from exc
        return self._parse_tsv(tsv)

    @staticmethod
    def _parse_tsv(tsv: str) -> tuple[OcrToken, ...]:
        reader = csv.DictReader(io.StringIO(tsv), delimiter="\t")
        required = {"level", "left", "top", "width", "height", "conf", "text"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise OcrBackendError("Tesseract returned TSV without the expected word columns.")

        tokens: list[OcrToken] = []
        for row in reader:
            if row.get("level") != "5":
                continue
            text = (row.get("text") or "").strip()
            if not text:
                continue
            try:
                x = int(row["left"])
                y = int(row["top"])
                width = int(row["width"])
                height = int(row["height"])
            except (KeyError, TypeError, ValueError) as exc:
                raise OcrBackendError("Tesseract returned invalid word coordinates.") from exc

            confidence: float | None = None
            try:
                provider_score = float(row.get("conf", ""))
                if math.isfinite(provider_score) and 0 <= provider_score <= 100:
                    confidence = provider_score / 100.0
            except (TypeError, ValueError):
                pass
            tokens.append(OcrToken(text, x, y, width, height, confidence))
        return tuple(tokens)


class LocalOcrAnalyzer:
    """Implement ``FrameAnalyzer`` with an optional, injectable OCR backend.

    By default it uses Tesseract if installed. Missing executables, models, or
    runtime failures produce a failed analysis object rather than propagating an
    exception. This adapter is independent of screen capture and MCP lifecycle.
    """

    analyzer_name = "local-ocr"

    def __init__(
        self,
        backend: OcrBackend | None = None,
        *,
        language: str = "eng",
        timeout: float = 10.0,
    ) -> None:
        if not isinstance(language, str) or not _LANGUAGE_RE.fullmatch(language) or language.startswith("-"):
            raise ValueError("language must be a Tesseract language code such as 'eng' or 'eng+rus'")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite positive number of seconds")
        self.backend = backend if backend is not None else TesseractBackend()
        self.language = language
        self.timeout = float(timeout)

    def analyze(self, request: FrameAnalysisRequest) -> FrameAnalysis:
        """Return OCR text and geometry for one already-captured frame."""
        if not isinstance(request, FrameAnalysisRequest):
            raise TypeError("request must be a FrameAnalysisRequest")

        try:
            tokens = self.backend.recognize(
                request.image_bytes,
                language=self.language,
                timeout=self.timeout,
            )
        except OcrBackendError as exc:
            return self._failed(request, str(exc))
        except Exception as exc:
            # Treat optional backend failures as analysis failures, not capture
            # failures. Do not expose backend exception details in the result.
            return self._failed(
                request,
                f"Local OCR backend failed ({type(exc).__name__}); capture can continue without OCR.",
            )

        observations: list[TextObservation] = []
        skipped = 0
        for token in tokens:
            try:
                if not isinstance(token, OcrToken) or not isinstance(token.text, str):
                    skipped += 1
                    continue
                text = token.text.strip()
                if not text:
                    skipped += 1
                    continue
                bounds = BoundingBox(token.x, token.y, token.width, token.height)
                bounds.validate_within(request.width, request.height)
                confidence = self._valid_confidence(token.confidence)
            except (ContractError, TypeError, ValueError):
                skipped += 1
                continue

            observations.append(
                TextObservation(
                    observation_id=f"ocr-{len(observations) + 1:06d}",
                    text=text,
                    geometry=TextGeometry(bounds=bounds),
                    confidence=confidence,
                    uncertainty=Uncertainty(),
                )
            )

        if skipped:
            status = AnalysisStatus.PARTIAL
            notices = (f"Skipped {skipped} invalid OCR token(s) from the local backend.",)
        else:
            status = AnalysisStatus.COMPLETED
            notices = ()
        return FrameAnalysis.from_request(
            request,
            analyzer=self.analyzer_name,
            status=status,
            text_observations=tuple(observations),
            notices=notices,
        )

    @staticmethod
    def _valid_confidence(value: float | None) -> float | None:
        if (
            value is None
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 <= value <= 1
        ):
            return None
        return float(value)

    @classmethod
    def _failed(cls, request: FrameAnalysisRequest, reason: str) -> FrameAnalysis:
        return FrameAnalysis.from_request(
            request,
            analyzer=cls.analyzer_name,
            status=AnalysisStatus.FAILED,
            notices=("Capture can continue; this frame has no OCR observations.",),
            error=reason,
        )
