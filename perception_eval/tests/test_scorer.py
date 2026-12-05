from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from perception_eval import analysis_from_dict, load_dataset, score_dataset

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_smoke.json"


class PerceptionEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dataset = load_dataset(FIXTURE)
        cls.result = score_dataset(cls.dataset)

    def test_fixture_is_synthetic_and_uses_contract_shape(self) -> None:
        self.assertTrue(self.dataset.synthetic)
        self.assertEqual(len(self.dataset.frames), 4)
        self.assertEqual(self.dataset.frames[0].reference.frame_width, 100)
        self.assertEqual(self.dataset.frames[0].prediction.text_observations[0].text, "Save")

    def test_ocr_box_and_text_metrics_find_the_synthetic_omission(self) -> None:
        ocr = self.result["ocr"]
        self.assertEqual((ocr["reference_observations"], ocr["prediction_observations"], ocr["matched_boxes"]), (3, 3, 3))
        self.assertEqual(ocr["exact_text_accuracy_on_matched_boxes"], round(2 / 3, 6))
        self.assertEqual(ocr["normalized_character_error_rate_on_matched_boxes"], round(1 / 14, 6))
        self.assertEqual(ocr["f1"], 1.0)

    def test_detection_metrics_count_spurious_and_missed_objects(self) -> None:
        objects = self.result["objects"]
        self.assertEqual((objects["true_positive"], objects["false_positive"], objects["false_negative"]), (3, 1, 1))
        self.assertEqual(objects["precision"], 0.75)
        self.assertEqual(objects["recall"], 0.75)
        self.assertEqual(objects["f1"], 0.75)

    def test_tracking_runs_real_object_tracker_on_predictions(self) -> None:
        tracking = self.result["tracking"]
        self.assertEqual(tracking["ground_truth_tracks"], 2)
        self.assertEqual(tracking["ground_truth_track_observations"], 4)
        self.assertEqual(tracking["observations_with_assigned_track_id"], 3)
        self.assertEqual(tracking["track_id_assignment_coverage"], 0.75)
        self.assertEqual(tracking["identity_switches"], 0)
        self.assertEqual(tracking["identity_consistency_on_consecutive_matched_appearances"], 1.0)

    def test_uncertainty_keeps_unassessed_distinct_and_scores_coverage(self) -> None:
        uncertainty = self.result["uncertainty"]
        self.assertEqual(uncertainty["matched_annotations_scored"], 10)
        self.assertEqual(uncertainty["level_accuracy"], 0.6)
        self.assertEqual(uncertainty["prediction_assessed_annotations"], 9)
        self.assertEqual(uncertainty["prediction_annotations_including_frame_level"], 11)
        self.assertEqual(uncertainty["prediction_assessment_coverage"], round(9 / 11, 6))

    def test_frame_status_and_error_text_are_separate_metrics(self) -> None:
        errors = self.result["frame_errors"]
        self.assertEqual(errors["status_accuracy"], 1.0)
        self.assertEqual(errors["failed_status_recall"], 1.0)
        self.assertEqual(errors["error_message_presence_recall_on_expected_failures"], 0.0)
        self.assertEqual(errors["error_message_exact_rate"], 0.0)

    def test_contract_parser_rejects_unknown_schema_and_out_of_frame_boxes(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))["frames"][0]["reference"]
        bad_version = dict(payload, schema_version="999")
        with self.assertRaisesRegex(ValueError, "schema_version"):
            analysis_from_dict(bad_version)

        bad_box = json.loads(json.dumps(payload))
        bad_box["object_observations"][0]["bounds"]["x"] = 99
        with self.assertRaisesRegex(ValueError, "outside"):
            analysis_from_dict(bad_box)

    def test_cli_prints_machine_readable_json(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "perception_eval"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        result = json.loads(completed.stdout)
        self.assertEqual(result["fixture_id"], "screen-perception-synthetic-smoke-v1")
        self.assertIn("tracking", result)


if __name__ == "__main__":
    unittest.main()
