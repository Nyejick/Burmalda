from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from screenshot_mcp_server.local_ocr import (
    LocalOcrAnalyzer,
    OcrBackendError,
    OcrEngineUnavailable,
    OcrToken,
    TesseractBackend,
)
from screenshot_mcp_server.perception import AnalysisStatus, FrameAnalysisRequest


class FakeBackend:
    def __init__(self, tokens: tuple[OcrToken, ...] = ()) -> None:
        self.tokens = tokens
        self.calls: list[tuple[bytes, str, float]] = []

    def recognize(
        self,
        image_bytes: bytes,
        *,
        language: str,
        timeout: float,
    ) -> tuple[OcrToken, ...]:
        self.calls.append((image_bytes, language, timeout))
        return self.tokens


class LocalOcrAnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.request = FrameAnalysisRequest(
            frame_id="frame-ocr-test",
            width=100,
            height=60,
            image_bytes=b"synthetic-frame-bytes",
            media_type="image/jpeg",
        )

    def test_injected_backend_returns_text_geometry_without_external_service(self) -> None:
        backend = FakeBackend(
            (
                OcrToken("  Привет ", 10, 12, 34, 14, confidence=0.91),
                OcrToken("Cue", 52, 12, 18, 14),
            )
        )
        result = LocalOcrAnalyzer(backend, language="rus+eng", timeout=2.5).analyze(self.request)

        self.assertEqual(result.status, AnalysisStatus.COMPLETED)
        self.assertEqual([item.text for item in result.text_observations], ["Привет", "Cue"])
        self.assertEqual(
            result.text_observations[0].geometry.bounds.to_dict(),
            {"x": 10, "y": 12, "width": 34, "height": 14},
        )
        self.assertEqual(result.text_observations[0].confidence, 0.91)
        self.assertEqual(result.text_observations[1].confidence, None)
        self.assertEqual(backend.calls, [(self.request.image_bytes, "rus+eng", 2.5)])
        self.assertEqual(result.to_dict()["frame"]["frame_id"], self.request.frame_id)

    def test_invalid_backend_regions_are_skipped_as_partial_analysis(self) -> None:
        backend = FakeBackend(
            (
                OcrToken("inside", 2, 3, 10, 8, confidence=1.5),
                OcrToken("outside", 95, 58, 10, 5),
            )
        )
        result = LocalOcrAnalyzer(backend).analyze(self.request)

        self.assertEqual(result.status, AnalysisStatus.PARTIAL)
        self.assertEqual(len(result.text_observations), 1)
        self.assertEqual(result.text_observations[0].confidence, None)
        self.assertIn("Skipped 1", result.notices[0])

    def test_missing_tesseract_is_a_result_not_an_exception(self) -> None:
        with patch("screenshot_mcp_server.local_ocr.shutil.which", return_value=None):
            result = LocalOcrAnalyzer(TesseractBackend()).analyze(self.request)

        self.assertEqual(result.status, AnalysisStatus.FAILED)
        self.assertIn("not found", result.error or "")
        self.assertIn("Capture can continue", result.notices[0])
        self.assertEqual(result.text_observations, ())

    def test_backend_runtime_error_does_not_escape_analyze(self) -> None:
        class FailingBackend:
            def recognize(self, image_bytes: bytes, *, language: str, timeout: float) -> tuple[OcrToken, ...]:
                raise RuntimeError("test failure")

        result = LocalOcrAnalyzer(FailingBackend()).analyze(self.request)  # type: ignore[arg-type]

        self.assertEqual(result.status, AnalysisStatus.FAILED)
        self.assertIn("RuntimeError", result.error or "")
        self.assertNotIn("test failure", result.error or "")

    def test_tesseract_tsv_parser_emits_word_text_boxes_and_normalized_scores(self) -> None:
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "4\t1\t1\t1\t1\t0\t8\t9\t40\t14\t-1\t\n"
            "5\t1\t1\t1\t1\t1\t8\t9\t22\t14\t87.50\tHello\n"
            "5\t1\t1\t1\t1\t2\t34\t9\t18\t14\t-1\tworld\n"
            "5\t1\t1\t1\t1\t3\t54\t9\t0\t14\t92\t\n"
        )
        tokens = TesseractBackend._parse_tsv(tsv)

        self.assertEqual(tokens, (OcrToken("Hello", 8, 9, 22, 14, 0.875), OcrToken("world", 34, 9, 18, 14, None)))

    def test_tesseract_invocation_uses_stdin_and_no_shell(self) -> None:
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t1\t2\t3\t4\t99\tLocal\n"
        )
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=tsv.encode(), stderr=b"")
        with (
            patch("screenshot_mcp_server.local_ocr.shutil.which", return_value="/usr/bin/tesseract"),
            patch("screenshot_mcp_server.local_ocr.subprocess.run", return_value=completed) as run,
        ):
            tokens = TesseractBackend().recognize(
                self.request.image_bytes,
                language="eng",
                timeout=3.0,
            )

        args, kwargs = run.call_args
        self.assertEqual(args[0], ["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng", "tsv"])
        self.assertEqual(kwargs["input"], self.request.image_bytes)
        self.assertEqual(kwargs["timeout"], 3.0)
        self.assertFalse(kwargs["shell"])
        self.assertEqual(tokens, (OcrToken("Local", 1, 2, 3, 4, 0.99),))

    def test_tesseract_nonzero_exit_reports_missing_language_data(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"", stderr=b"missing traineddata")
        with (
            patch("screenshot_mcp_server.local_ocr.shutil.which", return_value="/usr/bin/tesseract"),
            patch("screenshot_mcp_server.local_ocr.subprocess.run", return_value=completed),
        ):
            with self.assertRaisesRegex(OcrBackendError, "eng.*language data"):
                TesseractBackend().recognize(self.request.image_bytes, language="eng", timeout=1.0)

    def test_invalid_configuration_is_rejected(self) -> None:
        for language in ("", "--list-langs", "eng; touch /tmp/x"):
            with self.subTest(language=language), self.assertRaises(ValueError):
                LocalOcrAnalyzer(language=language)
        for timeout in (0, -1, float("inf"), True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                LocalOcrAnalyzer(timeout=timeout)
        with self.assertRaises(ValueError):
            TesseractBackend(executable=" ")

    def test_invalid_tsv_header_is_reported(self) -> None:
        with self.assertRaisesRegex(OcrEngineUnavailable, "not found"):
            with patch("screenshot_mcp_server.local_ocr.shutil.which", return_value=None):
                TesseractBackend().recognize(self.request.image_bytes, language="eng", timeout=1.0)

        with self.assertRaisesRegex(OcrBackendError, "expected word columns"):
            TesseractBackend._parse_tsv("unexpected\theader\n")


if __name__ == "__main__":
    unittest.main()
