from __future__ import annotations

import io
import json
import unittest

from PIL import Image

from screenshot_mcp_server.perception import (
    AnalysisStatus,
    BoundingBox,
    ContractError,
    CropRegion,
    FrameAnalysis,
    FrameAnalysisRequest,
    ObjectObservation,
    Point,
    TextGeometry,
    TextObservation,
    Uncertainty,
    UncertaintyLevel,
)


def synthetic_jpeg(width: int = 64, height: int = 48) -> bytes:
    """Create a small in-memory fixture; tests never access a screen or API."""
    output = io.BytesIO()
    Image.new("RGB", (width, height), color=(32, 64, 96)).save(output, format="JPEG")
    return output.getvalue()


class FrameAnalysisContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.request = FrameAnalysisRequest(
            frame_id="synthetic-frame-1",
            width=64,
            height=48,
            image_bytes=synthetic_jpeg(),
        )

    def test_text_object_and_crop_geometry_serialize_as_json(self) -> None:
        text = TextObservation(
            observation_id="text-1",
            text="Save",
            geometry=TextGeometry(
                bounds=BoundingBox(8, 9, 24, 12),
                vertices=(Point(8, 9), Point(32, 9), Point(32, 21), Point(8, 21)),
            ),
            confidence=0.72,
            uncertainty=Uncertainty(
                level=UncertaintyLevel.MEDIUM,
                reasons=("small text in synthetic fixture",),
            ),
        )
        obj = ObjectObservation(
            observation_id="object-1",
            label="button-like region",
            bounds=BoundingBox(6, 6, 30, 20),
            confidence=None,
            uncertainty=Uncertainty(
                level=UncertaintyLevel.UNASSESSED,
                reasons=("provider did not report a score",),
            ),
        )
        crop = CropRegion(
            crop_id="crop-1",
            bounds=BoundingBox(4, 4, 36, 28),
            purpose="review candidate text and surrounding control",
            related_observation_ids=("text-1", "object-1"),
        )
        result = FrameAnalysis.from_request(
            self.request,
            analyzer="synthetic-test-adapter",
            status=AnalysisStatus.PARTIAL,
            text_observations=(text,),
            object_observations=(obj,),
            crops=(crop,),
            uncertainty=Uncertainty(
                level=UncertaintyLevel.MEDIUM,
                reasons=("synthetic fixture does not exercise a real detector",),
            ),
            notices=("This is a contract fixture, not a verified screen reading.",),
        )

        payload = result.to_dict()
        encoded = json.dumps(payload)
        self.assertIn('"schema_version": "1.0"', encoded)
        self.assertEqual(payload["frame"], {"frame_id": "synthetic-frame-1", "width": 64, "height": 48})
        self.assertEqual(payload["text_observations"][0]["geometry"]["bounds"], {
            "x": 8, "y": 9, "width": 24, "height": 12
        })
        self.assertEqual(payload["text_observations"][0]["verification_status"], "unverified")
        self.assertEqual(payload["object_observations"][0]["verification_status"], "unverified")
        self.assertEqual(payload["text_observations"][0]["uncertainty"]["level"], "medium")
        self.assertEqual(payload["object_observations"][0]["confidence"], None)
        self.assertEqual(payload["crops"][0]["related_observation_ids"], ["text-1", "object-1"])
        self.assertIn("not proof that nothing is present", payload["interpretation_note"])

    def test_completed_empty_analysis_does_not_claim_absence(self) -> None:
        result = FrameAnalysis.from_request(
            self.request,
            analyzer="synthetic-empty-adapter",
            status=AnalysisStatus.COMPLETED,
        ).to_dict()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["text_observations"], [])
        self.assertEqual(result["object_observations"], [])
        self.assertIn("not proof that nothing is present", result["interpretation_note"])
        self.assertNotIn("no_objects_present", result)

    def test_rejects_geometry_outside_frame(self) -> None:
        outside_object = ObjectObservation(
            observation_id="outside",
            label="unknown",
            bounds=BoundingBox(60, 44, 8, 8),
        )
        with self.assertRaisesRegex(ContractError, "outside"):
            FrameAnalysis.from_request(
                self.request,
                analyzer="fixture",
                status=AnalysisStatus.COMPLETED,
                object_observations=(outside_object,),
            )

        with self.assertRaisesRegex(ContractError, "outside the .* source frame"):
            TextGeometry(
                bounds=BoundingBox(0, 0, 65, 48),
                vertices=(Point(0, 0), Point(64, 0), Point(65, 30)),
            ).validate_within(64, 48)

    def test_rejects_polygon_outside_its_enclosing_box(self) -> None:
        with self.assertRaisesRegex(ContractError, "enclosing box"):
            TextGeometry(
                bounds=BoundingBox(10, 10, 12, 12),
                vertices=(Point(9, 10), Point(20, 10), Point(20, 22)),
            )

    def test_rejects_bad_confidence_duplicate_ids_and_dangling_crop_links(self) -> None:
        with self.assertRaisesRegex(ContractError, "confidence"):
            ObjectObservation(
                observation_id="bad-confidence",
                label="item",
                bounds=BoundingBox(0, 0, 1, 1),
                confidence=1.1,
            )

        first = ObjectObservation("same-id", "one", BoundingBox(0, 0, 2, 2))
        second = TextObservation(
            "same-id",
            "two",
            TextGeometry(BoundingBox(0, 0, 2, 2)),
        )
        with self.assertRaisesRegex(ContractError, "unique"):
            FrameAnalysis.from_request(
                self.request,
                analyzer="fixture",
                status=AnalysisStatus.COMPLETED,
                text_observations=(second,),
                object_observations=(first,),
            )

        dangling = CropRegion(
            "crop",
            BoundingBox(0, 0, 3, 3),
            "review",
            related_observation_ids=("missing",),
        )
        with self.assertRaisesRegex(ContractError, "unknown observation"):
            FrameAnalysis.from_request(
                self.request,
                analyzer="fixture",
                status=AnalysisStatus.COMPLETED,
                crops=(dangling,),
            )

    def test_request_requires_consistent_basic_frame_metadata(self) -> None:
        with self.assertRaisesRegex(ContractError, "positive integer"):
            FrameAnalysisRequest("frame", 0, 48, synthetic_jpeg())
        with self.assertRaisesRegex(ContractError, "non-empty bytes"):
            FrameAnalysisRequest("frame", 64, 48, b"")


if __name__ == "__main__":
    unittest.main()
