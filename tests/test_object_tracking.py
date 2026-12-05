from __future__ import annotations

import unittest

from screenshot_mcp_server.object_tracking import ObjectTracker, intersection_over_union
from screenshot_mcp_server.perception import (
    AnalysisStatus,
    BoundingBox,
    FrameAnalysis,
    ObjectObservation,
)


def observation(
    observation_id: str,
    label: str = "target",
    x: int = 0,
    y: int = 0,
    width: int = 10,
    height: int = 10,
) -> ObjectObservation:
    return ObjectObservation(
        observation_id=observation_id,
        label=label,
        bounds=BoundingBox(x, y, width, height),
    )


def analysis(
    frame_id: str,
    *observations: ObjectObservation,
    status: AnalysisStatus = AnalysisStatus.COMPLETED,
) -> FrameAnalysis:
    return FrameAnalysis(
        frame_id=frame_id,
        frame_width=100,
        frame_height=80,
        analyzer="synthetic-test",
        status=status,
        object_observations=tuple(observations),
    )


class ObjectTrackerTests(unittest.TestCase):
    def test_associates_moving_same_label_observation(self) -> None:
        tracker = ObjectTracker(iou_threshold=0.3)
        first = tracker.update(analysis("frame-1", observation("object-1", x=0)))
        second = tracker.update(analysis("frame-2", observation("object-2", x=2)))

        self.assertEqual(first.assignments[0].track_id, "track-000001")
        self.assertTrue(first.assignments[0].is_new)
        self.assertFalse(second.assignments[0].is_new)
        self.assertEqual(second.assignments[0].track_id, first.assignments[0].track_id)
        self.assertEqual(second.assignments[0].age, 2)
        self.assertEqual((second.frame_id, second.frame_index), ("frame-2", 1))

    def test_greedy_matching_keeps_tracks_one_to_one(self) -> None:
        tracker = ObjectTracker(iou_threshold=0.2)
        initial = tracker.update(
            analysis("frame-1", observation("left", x=0), observation("right", x=8))
        )
        original_ids = {
            item.observation.observation_id: item.track_id for item in initial.assignments
        }
        next_frame = tracker.update(
            analysis("frame-2", observation("near-left", x=1), observation("near-right", x=9))
        )

        self.assertEqual(len({item.track_id for item in next_frame.assignments}), 2)
        self.assertEqual(
            {item.observation.observation_id: item.track_id for item in next_frame.assignments},
            {"near-left": original_ids["left"], "near-right": original_ids["right"]},
        )

    def test_same_label_and_iou_gate_are_required(self) -> None:
        tracker = ObjectTracker(iou_threshold=0.5)
        original = tracker.update(analysis("frame-1", observation("one"))).assignments[0]
        result = tracker.update(
            analysis(
                "frame-2",
                observation("wrong-label", label="other"),
                observation("far-away", x=40),
            )
        )

        self.assertEqual(len({item.track_id for item in result.assignments}), 2)
        self.assertNotIn(original.track_id, {item.track_id for item in result.assignments})
        self.assertEqual(len(tracker.active_track_ids), 3)

    def test_brief_gap_can_be_recovered_then_track_expires(self) -> None:
        tracker = ObjectTracker(max_missed_frames=1)
        first_id = tracker.update(analysis("frame-1", observation("one"))).assignments[0].track_id
        empty = analysis("frame-2")
        self.assertEqual(tracker.update(empty).expired_track_ids, ())

        recovered = tracker.update(analysis("frame-3", observation("two", x=1)))
        self.assertEqual(recovered.assignments[0].track_id, first_id)
        self.assertFalse(recovered.assignments[0].is_new)
        self.assertEqual(recovered.assignments[0].age, 2)

        tracker.update(analysis("frame-4"))
        expired = tracker.update(analysis("frame-5"))
        self.assertEqual(expired.expired_track_ids, (first_id,))
        self.assertEqual(tracker.active_track_ids, ())
        restarted = tracker.update(analysis("frame-6", observation("three")))
        self.assertNotEqual(restarted.assignments[0].track_id, first_id)

    def test_failed_analyses_do_not_miss_or_expire_tracks(self) -> None:
        tracker = ObjectTracker(max_missed_frames=0)
        first = tracker.update(analysis("frame-1", observation("one")))
        track_id = first.assignments[0].track_id

        failed = tracker.update(analysis("frame-2", status=AnalysisStatus.FAILED))
        self.assertEqual(failed.assignments, ())
        self.assertEqual(failed.expired_track_ids, ())
        self.assertEqual(tracker.active_track_ids, (track_id,))
        self.assertEqual(
            tracker.update(analysis("frame-2", status=AnalysisStatus.FAILED)), failed
        )

        failed_with_untrusted_detection = tracker.update(
            analysis(
                "frame-3",
                observation("untrusted", x=60),
                status=AnalysisStatus.FAILED,
            )
        )
        self.assertEqual(failed_with_untrusted_detection.assignments, ())
        self.assertEqual(failed_with_untrusted_detection.expired_track_ids, ())
        self.assertEqual(tracker.active_track_ids, (track_id,))

        recovered = tracker.update(analysis("frame-4", observation("two", x=1)))
        self.assertEqual(recovered.frame_index, 3)
        self.assertEqual(recovered.assignments[0].track_id, track_id)
        self.assertEqual(recovered.assignments[0].age, 2)

    def test_repeating_identical_frame_id_is_idempotent(self) -> None:
        tracker = ObjectTracker()
        first = tracker.update(analysis("frame-1", observation("one")))
        self.assertEqual(tracker.update(analysis("frame-1", observation("one"))), first)

        second_analysis = analysis("frame-2", observation("two", x=1))
        second = tracker.update(second_analysis)
        self.assertEqual(tracker.update(analysis("frame-2", observation("two", x=1))), second)
        self.assertEqual(second.assignments[0].age, 2)

        third = tracker.update(analysis("frame-3", observation("three", x=2)))
        self.assertEqual(third.frame_index, 2)
        self.assertEqual(third.assignments[0].age, 3)
        self.assertEqual(third.assignments[0].track_id, first.assignments[0].track_id)

    def test_repeating_empty_frame_does_not_increment_missed_count_twice(self) -> None:
        tracker = ObjectTracker(max_missed_frames=1)
        first = tracker.update(analysis("frame-1", observation("one")))
        track_id = first.assignments[0].track_id
        empty = analysis("frame-2")

        empty_update = tracker.update(empty)
        self.assertEqual(tracker.update(analysis("frame-2")), empty_update)

        recovered = tracker.update(analysis("frame-3", observation("two", x=1)))
        self.assertEqual(recovered.frame_index, 2)
        self.assertEqual(recovered.assignments[0].track_id, track_id)
        self.assertEqual(recovered.assignments[0].age, 2)

    def test_reusing_frame_id_with_different_content_is_rejected_safely(self) -> None:
        tracker = ObjectTracker()
        first = tracker.update(analysis("frame-1", observation("one")))

        with self.assertRaisesRegex(ValueError, "different content"):
            tracker.update(analysis("frame-1", observation("different", x=50)))

        next_frame = tracker.update(analysis("frame-2", observation("two", x=1)))
        self.assertEqual(next_frame.frame_index, 1)
        self.assertEqual(next_frame.assignments[0].track_id, first.assignments[0].track_id)
        self.assertEqual(next_frame.assignments[0].age, 2)

    def test_processed_frame_cache_retains_only_configured_capacity(self) -> None:
        tracker = ObjectTracker(processed_frame_cache_size=2)
        for frame_number in range(3):
            tracker.update(analysis(f"frame-{frame_number}"))

        self.assertEqual(len(tracker._processed_frames), 2)
        self.assertEqual(len(tracker._seen_frame_id_digests), 3)
        self.assertTrue(
            all(
                isinstance(digest, bytes) and len(digest) == 32
                for digest in tracker._seen_frame_id_digests
            )
        )

    def test_evicted_frame_id_is_rejected_without_changing_tracking_state(self) -> None:
        tracker = ObjectTracker(
            max_missed_frames=1,
            processed_frame_cache_size=1,
        )
        first = tracker.update(analysis("frame-1", observation("one")))
        tracker.update(analysis("frame-2"))
        track_id = first.assignments[0].track_id

        with self.assertRaisesRegex(ValueError, "cached result was evicted"):
            tracker.update(analysis("frame-1", observation("one")))

        self.assertEqual(tracker._next_frame_index, 2)
        self.assertEqual(tracker._tracks[track_id].age, 1)
        self.assertEqual(tracker._tracks[track_id].missed_frames, 1)
        recovered = tracker.update(analysis("frame-3", observation("two", x=1)))
        self.assertEqual(recovered.frame_index, 2)
        self.assertEqual(recovered.expired_track_ids, ())
        self.assertEqual(recovered.assignments[0].track_id, track_id)
        self.assertEqual(recovered.assignments[0].age, 2)

    def test_zero_sized_processed_frame_cache_rejects_retries_explicitly(self) -> None:
        tracker = ObjectTracker(processed_frame_cache_size=0)
        first = tracker.update(analysis("frame-1"))

        self.assertEqual(len(tracker._processed_frames), 0)
        with self.assertRaisesRegex(ValueError, "cached result was evicted"):
            tracker.update(analysis("frame-1"))
        self.assertEqual(tracker._next_frame_index, 1)
        self.assertEqual(tracker.update(analysis("frame-2")).frame_index, 1)

    def test_seen_frame_id_limit_rejects_new_ids_without_mutating_state(self) -> None:
        tracker = ObjectTracker(processed_frame_cache_size=1, max_seen_frame_ids=2)
        first = tracker.update(analysis("frame-1", observation("one")))
        second_analysis = analysis("frame-2", observation("two", x=1))
        second = tracker.update(second_analysis)

        # Exact retry is still idempotent at capacity; an evicted ID remains
        # explicitly rejected rather than being treated as new.
        self.assertEqual(tracker.update(second_analysis), second)
        with self.assertRaisesRegex(ValueError, "cached result was evicted"):
            tracker.update(analysis("frame-1", observation("one")))

        track_id = first.assignments[0].track_id
        before = (
            tracker._next_frame_index,
            tracker._next_track_number,
            tuple(
                (key, state.observation, state.age, state.missed_frames)
                for key, state in tracker._tracks.items()
            ),
            tuple(tracker._processed_frames.items()),
            frozenset(tracker._seen_frame_id_digests),
        )
        with self.assertRaisesRegex(ValueError, r"limit of 2.*clear\(\) or reset\(\)"):
            tracker.update(analysis("frame-3", observation("three", x=2)))

        after = (
            tracker._next_frame_index,
            tracker._next_track_number,
            tuple(
                (key, state.observation, state.age, state.missed_frames)
                for key, state in tracker._tracks.items()
            ),
            tuple(tracker._processed_frames.items()),
            frozenset(tracker._seen_frame_id_digests),
        )
        self.assertEqual(after, before)
        self.assertEqual(tracker._tracks[track_id].age, 2)
        self.assertEqual(len(tracker._seen_frame_id_digests), 2)

    def test_reset_and_clear_start_new_frame_id_limit_cycles(self) -> None:
        tracker = ObjectTracker(max_seen_frame_ids=1)
        tracker.update(analysis("frame-1"))
        with self.assertRaisesRegex(ValueError, "limit of 1"):
            tracker.update(analysis("frame-2"))

        tracker.reset()
        reset_update = tracker.update(analysis("frame-2"))
        self.assertEqual(reset_update.frame_index, 0)
        with self.assertRaisesRegex(ValueError, "limit of 1"):
            tracker.update(analysis("frame-3"))

        tracker.clear()
        clear_update = tracker.update(analysis("frame-3"))
        self.assertEqual(clear_update.frame_index, 0)
        self.assertEqual(len(tracker._seen_frame_id_digests), 1)

    def test_zero_seen_frame_id_limit_rejects_without_mutation(self) -> None:
        tracker = ObjectTracker(max_seen_frame_ids=0)
        with self.assertRaisesRegex(ValueError, "limit of 0"):
            tracker.update(analysis("frame-1"))

        self.assertEqual(tracker._next_frame_index, 0)
        self.assertEqual(tracker._next_track_number, 1)
        self.assertEqual(tracker.active_track_ids, ())
        self.assertEqual(len(tracker._processed_frames), 0)
        self.assertEqual(len(tracker._seen_frame_id_digests), 0)

    def test_equal_iou_ties_are_stable_across_input_order(self) -> None:
        def run(second_frame_order: tuple[str, str]) -> dict[str, str]:
            tracker = ObjectTracker(iou_threshold=0.9)
            tracker.update(analysis("frame-1", observation("z"), observation("a")))
            detections = {name: observation(name) for name in second_frame_order}
            update = tracker.update(
                analysis("frame-2", *(detections[name] for name in second_frame_order))
            )
            return {
                item.observation.observation_id: item.track_id
                for item in update.assignments
            }

        self.assertEqual(run(("b", "y")), {"b": "track-000001", "y": "track-000002"})
        self.assertEqual(run(("y", "b")), {"b": "track-000001", "y": "track-000002"})

    def test_iou_uses_half_open_box_area(self) -> None:
        self.assertEqual(
            intersection_over_union(BoundingBox(0, 0, 10, 10), BoundingBox(5, 0, 10, 10)),
            1 / 3,
        )
        self.assertEqual(
            intersection_over_union(BoundingBox(0, 0, 10, 10), BoundingBox(10, 0, 5, 5)),
            0.0,
        )

    def test_reset_restarts_frame_and_track_ids(self) -> None:
        tracker = ObjectTracker(track_prefix="local")
        first = tracker.update(analysis("frame-1", observation("one")))
        tracker.update(analysis("frame-2"))
        tracker.reset()
        self.assertEqual(len(tracker._processed_frames), 0)
        self.assertEqual(len(tracker._seen_frame_id_digests), 0)
        after_reset = tracker.update(analysis("frame-1", observation("one")))

        self.assertEqual(first.assignments[0].track_id, "local-000001")
        self.assertEqual(after_reset.assignments[0].track_id, "local-000001")
        self.assertEqual(after_reset.frame_index, 0)

    def test_clear_releases_state_for_stop_and_tracker_can_be_reused(self) -> None:
        tracker = ObjectTracker(processed_frame_cache_size=2)
        tracker.update(analysis("frame-1", observation("one")))
        tracker.update(analysis("frame-2"))

        tracker.clear()

        self.assertEqual(tracker.active_track_ids, ())
        self.assertEqual(len(tracker._processed_frames), 0)
        self.assertEqual(len(tracker._seen_frame_id_digests), 0)
        fresh = tracker.update(analysis("frame-1", observation("one")))
        self.assertEqual(fresh.frame_index, 0)
        self.assertEqual(fresh.assignments[0].track_id, "track-000001")

    def test_rejects_invalid_configuration_and_wrong_input_type(self) -> None:
        for value in (-0.1, 1.1, float("nan"), True):
            with self.subTest(iou_threshold=value), self.assertRaises(ValueError):
                ObjectTracker(iou_threshold=value)
        for value in (-1, True, 1.5):
            with self.subTest(max_missed_frames=value), self.assertRaises(ValueError):
                ObjectTracker(max_missed_frames=value)
        for value in (-1, True, 1.5):
            with self.subTest(processed_frame_cache_size=value), self.assertRaises(ValueError):
                ObjectTracker(processed_frame_cache_size=value)
        for value in (-1, True, 1.5):
            with self.subTest(max_seen_frame_ids=value), self.assertRaises(ValueError):
                ObjectTracker(max_seen_frame_ids=value)
        with self.assertRaises(TypeError):
            ObjectTracker().update(object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
