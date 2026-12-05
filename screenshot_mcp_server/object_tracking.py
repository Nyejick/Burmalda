"""Deterministic, local tracking for provider-neutral object observations.

This module associates observations already present in ``FrameAnalysis``. It
never captures, decodes, or transmits images and makes no claims about whether
an observation is correct. Matching is based on exact label equality and
intersection-over-union (IoU) of source-frame bounding boxes.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import math

from .perception import AnalysisStatus, BoundingBox, FrameAnalysis, ObjectObservation


@dataclass(frozen=True)
class TrackedObservation:
    """One current-frame observation with its tracker-assigned identity."""

    track_id: str
    observation: ObjectObservation
    frame_id: str
    frame_index: int
    age: int
    is_new: bool


@dataclass(frozen=True)
class TrackingUpdate:
    """Assignments produced for one input frame and tracks expired by it."""

    frame_id: str
    frame_index: int
    assignments: tuple[TrackedObservation, ...]
    expired_track_ids: tuple[str, ...]


@dataclass
class _TrackState:
    observation: ObjectObservation
    age: int
    missed_frames: int = 0


def intersection_over_union(first: BoundingBox, second: BoundingBox) -> float:
    """Return box IoU using the contract's half-open pixel geometry."""
    left = max(first.x, second.x)
    top = max(first.y, second.y)
    right = min(first.right, second.right)
    bottom = min(first.bottom, second.bottom)
    intersection = max(0, right - left) * max(0, bottom - top)
    union = first.width * first.height + second.width * second.height - intersection
    return intersection / union


class ObjectTracker:
    """Associate object observations across successive analysis results.

    Each distinct ``frame_id`` occupies one frame index, including analyses
    with ``FAILED`` status. Repeating a frame ID with identical analysis
    content returns its original result without changing tracker state; reusing
    it with different content raises ``ValueError``. A failed analysis emits
    no assignments and does not age, miss, or expire tracks.

    Complete analyses and updates are retained only for the most recent
    ``processed_frame_cache_size`` distinct frame IDs. A fixed-size digest is
    kept for every seen ID so a retry after eviction is rejected explicitly
    without retaining its analysis or OCR content. To bound that digest set,
    at most ``max_seen_frame_ids`` distinct IDs are accepted per tracking cycle
    (default 4096). Once the limit is reached, new IDs raise ``ValueError``
    without changing state until :meth:`clear` or :meth:`reset` starts a new
    cycle. Exact retries still return their cached result, and retries whose
    result was evicted are still rejected. A zero limit accepts no frame IDs.

    Track ``age`` counts successful matched observations over the track's
    lifetime (starting at one), not elapsed frame indices; a missed or failed
    analysis does not increase it.

    Candidate track/observation pairs must have exactly matching labels and IoU at least
    ``iou_threshold``. Pairs are greedily assigned in descending IoU order,
    with stable ID tie-breaks, so neither hash iteration nor wall-clock timing
    affects the result. Tracks may remain unmatched for
    ``max_missed_frames`` non-failed updates and can be matched again during
    that grace period.

    This lightweight tracker is suitable for local CPU-only use. It does not
    infer motion, appearance, or game-specific semantics.
    """

    def __init__(
        self,
        *,
        iou_threshold: float = 0.3,
        max_missed_frames: int = 1,
        track_prefix: str = "track",
        processed_frame_cache_size: int = 128,
        max_seen_frame_ids: int = 4096,
    ) -> None:
        if (
            isinstance(iou_threshold, bool)
            or not isinstance(iou_threshold, (int, float))
            or not math.isfinite(iou_threshold)
            or not 0 <= iou_threshold <= 1
        ):
            raise ValueError("iou_threshold must be a finite number from 0 to 1")
        if (
            isinstance(max_missed_frames, bool)
            or not isinstance(max_missed_frames, int)
            or max_missed_frames < 0
        ):
            raise ValueError("max_missed_frames must be a non-negative integer")
        if not isinstance(track_prefix, str) or not track_prefix.strip():
            raise ValueError("track_prefix must be a non-empty string")
        if (
            isinstance(processed_frame_cache_size, bool)
            or not isinstance(processed_frame_cache_size, int)
            or processed_frame_cache_size < 0
        ):
            raise ValueError("processed_frame_cache_size must be a non-negative integer")
        if (
            isinstance(max_seen_frame_ids, bool)
            or not isinstance(max_seen_frame_ids, int)
            or max_seen_frame_ids < 0
        ):
            raise ValueError("max_seen_frame_ids must be a non-negative integer")

        self.iou_threshold = float(iou_threshold)
        self.max_missed_frames = max_missed_frames
        self.track_prefix = track_prefix.strip()
        self._processed_frame_cache_size = processed_frame_cache_size
        self._max_seen_frame_ids = max_seen_frame_ids
        self._tracks: dict[str, _TrackState] = {}
        self._next_track_number = 1
        self._next_frame_index = 0
        self._processed_frames: OrderedDict[
            bytes, tuple[FrameAnalysis, TrackingUpdate]
        ] = OrderedDict()
        self._seen_frame_id_digests: set[bytes] = set()

    @property
    def active_track_ids(self) -> tuple[str, ...]:
        """Current unexpired track IDs in stable creation order."""
        return tuple(sorted(self._tracks, key=self._track_number))

    def reset(self) -> None:
        """Forget all tracks and restart the per-instance frame/ID sequence."""
        self.clear()

    def clear(self) -> None:
        """Release all retained state, e.g. when the owning capture is stopped.

        The tracker remains reusable after this call, starting from frame and
        track index zero just as it does after :meth:`reset`.
        """
        self._tracks.clear()
        self._next_track_number = 1
        self._next_frame_index = 0
        self._processed_frames.clear()
        self._seen_frame_id_digests.clear()

    def update(self, analysis: FrameAnalysis) -> TrackingUpdate:
        """Track a frame once; identical retries are idempotent by ``frame_id``."""
        if not isinstance(analysis, FrameAnalysis):
            raise TypeError("analysis must be a FrameAnalysis")

        frame_id_digest = sha256(analysis.frame_id.encode("utf-8")).digest()
        previous = self._processed_frames.get(frame_id_digest)
        if previous is not None:
            previous_analysis, previous_update = previous
            if previous_analysis.frame_id != analysis.frame_id:
                raise ValueError("frame_id digest collision; refusing to process frame")
            if previous_analysis != analysis:
                raise ValueError(
                    f"frame_id {analysis.frame_id!r} was already processed with different content"
                )
            return previous_update
        if frame_id_digest in self._seen_frame_id_digests:
            raise ValueError(
                f"frame_id {analysis.frame_id!r} was already processed, "
                "but its cached result was evicted"
            )
        if len(self._seen_frame_id_digests) >= self._max_seen_frame_ids:
            raise ValueError(
                f"frame_id limit of {self._max_seen_frame_ids} reached; "
                "call clear() or reset() to start a new tracking cycle"
            )

        frame_index = self._next_frame_index
        self._next_frame_index += 1
        if analysis.status is AnalysisStatus.FAILED:
            update = TrackingUpdate(
                frame_id=analysis.frame_id,
                frame_index=frame_index,
                assignments=(),
                expired_track_ids=(),
            )
            self._remember_processed_frame(frame_id_digest, analysis, update)
            return update

        observations = analysis.object_observations
        # Sort observations by their contract-unique ID to make tie resolution
        # stable even when a provider changes tuple ordering between analyses.
        ordered_observations = sorted(observations, key=lambda item: item.observation_id)
        observations_by_id = {
            item.observation_id: item for item in ordered_observations
        }
        eligible_tracks = {
            track_id: state
            for track_id, state in self._tracks.items()
            if state.missed_frames <= self.max_missed_frames
        }

        candidates: list[tuple[float, int, str, str]] = []
        for track_id, state in eligible_tracks.items():
            for observation in ordered_observations:
                if state.observation.label != observation.label:
                    continue
                overlap = intersection_over_union(
                    state.observation.bounds, observation.bounds
                )
                if overlap >= self.iou_threshold:
                    candidates.append(
                        (
                            overlap,
                            self._track_number(track_id),
                            observation.observation_id,
                            track_id,
                        )
                    )

        candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
        matched_tracks: set[str] = set()
        matched_observation_ids: set[str] = set()
        assignment_by_observation: dict[str, tuple[str, bool, int]] = {}
        for _overlap, _track_order, observation_id, track_id in candidates:
            if track_id in matched_tracks or observation_id in matched_observation_ids:
                continue
            matched_tracks.add(track_id)
            matched_observation_ids.add(observation_id)
            state = self._tracks[track_id]
            state.observation = observations_by_id[observation_id]
            state.age += 1
            state.missed_frames = 0
            assignment_by_observation[observation_id] = (track_id, False, state.age)

        current_track_ids = set(matched_tracks)
        for observation in ordered_observations:
            if observation.observation_id in matched_observation_ids:
                continue
            track_id = self._new_track_id()
            self._tracks[track_id] = _TrackState(observation=observation, age=1)
            current_track_ids.add(track_id)
            assignment_by_observation[observation.observation_id] = (track_id, True, 1)

        expired: list[str] = []
        for track_id in tuple(self._tracks):
            if track_id in current_track_ids:
                continue
            state = self._tracks[track_id]
            state.missed_frames += 1
            if state.missed_frames > self.max_missed_frames:
                expired.append(track_id)
                del self._tracks[track_id]

        assignments = tuple(
            TrackedObservation(
                track_id=assignment_by_observation[observation.observation_id][0],
                observation=observation,
                frame_id=analysis.frame_id,
                frame_index=frame_index,
                age=assignment_by_observation[observation.observation_id][2],
                is_new=assignment_by_observation[observation.observation_id][1],
            )
            for observation in observations
        )
        update = TrackingUpdate(
            frame_id=analysis.frame_id,
            frame_index=frame_index,
            assignments=assignments,
            expired_track_ids=tuple(sorted(expired, key=self._track_number)),
        )
        self._remember_processed_frame(frame_id_digest, analysis, update)
        return update

    def _remember_processed_frame(
        self,
        frame_id_digest: bytes,
        analysis: FrameAnalysis,
        update: TrackingUpdate,
    ) -> None:
        self._seen_frame_id_digests.add(frame_id_digest)
        if self._processed_frame_cache_size == 0:
            return
        self._processed_frames[frame_id_digest] = (analysis, update)
        while len(self._processed_frames) > self._processed_frame_cache_size:
            self._processed_frames.popitem(last=False)

    def _new_track_id(self) -> str:
        track_id = f"{self.track_prefix}-{self._next_track_number:06d}"
        self._next_track_number += 1
        return track_id

    def _track_number(self, track_id: str) -> int:
        prefix = f"{self.track_prefix}-"
        try:
            return int(track_id.removeprefix(prefix))
        except ValueError:
            # IDs in this tracker are generated internally; keep a fallback if
            # the representation changes in a future version.
            return 0
