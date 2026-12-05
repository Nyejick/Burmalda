from __future__ import annotations

from pathlib import Path
import unittest

from perception_eval import load_dataset, score_dataset


FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "synthetic_partial_tracking.json"
)


class PartialTrackingEvaluationTests(unittest.TestCase):
    def test_partial_frame_tracks_present_objects_without_expiring_unseen_tracks(self) -> None:
        dataset = load_dataset(FIXTURE)
        self.assertTrue(dataset.synthetic)
        self.assertEqual(len(dataset.frames), 3)

        result = score_dataset(dataset, max_missed_frames=0)

        # The new object observed in the partial frame must receive a track ID.
        # The previously active but unobserved object must retain its ID through
        # that frame and match again on the next complete frame.
        self.assertEqual(result["objects"]["true_positive"], 7)
        self.assertEqual(result["objects"]["false_positive"], 0)
        self.assertEqual(result["objects"]["false_negative"], 0)
        self.assertEqual(result["tracking"]["ground_truth_tracks"], 3)
        self.assertEqual(result["tracking"]["ground_truth_track_observations"], 7)
        self.assertEqual(result["tracking"]["observations_with_assigned_track_id"], 7)
        self.assertEqual(result["tracking"]["track_id_assignment_coverage"], 1.0)
        self.assertEqual(result["tracking"]["identity_switches"], 0)
        self.assertEqual(result["tracking"]["track_id_splits"], 0)
        self.assertEqual(result["tracking"]["track_fragments"], 0)


if __name__ == "__main__":
    unittest.main()
