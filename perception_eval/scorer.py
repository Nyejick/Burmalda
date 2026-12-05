"""Offline scorer for synthetic perception fixtures.

The evaluator consumes FrameAnalysis.to_dict()-shaped payloads, validates them
through the project's existing dataclasses, and never captures or transmits
screen content. Its metrics describe this fixture only; they do not establish
real-model accuracy or confidence calibration.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from screenshot_mcp_server.object_tracking import ObjectTracker
from screenshot_mcp_server.perception import (
    SCHEMA_VERSION,
    AnalysisStatus,
    BoundingBox,
    ContractError,
    FrameAnalysis,
    ObjectObservation,
    Point,
    TextGeometry,
    TextObservation,
    Uncertainty,
    UncertaintyLevel,
)


DEFAULT_FIXTURE = Path(__file__).with_name("fixtures") / "synthetic_smoke.json"


@dataclass(frozen=True)
class FrameCase:
    """Reference and prediction for one frame, plus synthetic identity labels."""

    reference: FrameAnalysis
    prediction: FrameAnalysis
    ground_truth_track_ids: Mapping[str, str]


@dataclass(frozen=True)
class Dataset:
    """A sequence of paired, contract-shaped frame analyses."""

    fixture_id: str
    synthetic: bool
    frames: tuple[FrameCase, ...]


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a JSON object")
    return value


def _require_sequence(value: Any, name: str) -> Sequence[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a JSON array")
    return value


def _uncertainty_from_dict(value: Any, name: str) -> Uncertainty:
    raw = _require_mapping(value, name)
    try:
        level = UncertaintyLevel(raw.get("level", "unassessed"))
    except ValueError as exc:
        raise ValueError(f"{name}.level is not a known uncertainty level") from exc
    reasons = _require_sequence(raw.get("reasons", []), f"{name}.reasons")
    return Uncertainty(level=level, reasons=tuple(reasons))


def _box_from_dict(value: Any, name: str) -> BoundingBox:
    raw = _require_mapping(value, name)
    try:
        return BoundingBox(
            x=raw["x"], y=raw["y"], width=raw["width"], height=raw["height"]
        )
    except KeyError as exc:
        raise ValueError(f"{name} is missing {exc.args[0]!r}") from exc


def analysis_from_dict(value: Any) -> FrameAnalysis:
    """Parse and validate a serialized ``FrameAnalysis`` using the contract."""
    raw = _require_mapping(value, "analysis")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"analysis.schema_version must be {SCHEMA_VERSION!r}; "
            f"got {raw.get('schema_version')!r}"
        )

    frame = _require_mapping(raw.get("frame"), "analysis.frame")
    text_items: list[TextObservation] = []
    for index, item_value in enumerate(_require_sequence(raw.get("text_observations", []), "text_observations")):
        item = _require_mapping(item_value, f"text_observations[{index}]")
        geometry = _require_mapping(item.get("geometry"), f"text_observations[{index}].geometry")
        vertices = tuple(
            Point(x=vertex["x"], y=vertex["y"])
            for vertex in (
                _require_mapping(v, f"text_observations[{index}].geometry.vertices")
                for v in _require_sequence(geometry.get("vertices", []), "text vertices")
            )
        )
        text_items.append(
            TextObservation(
                observation_id=item["observation_id"],
                text=item["text"],
                geometry=TextGeometry(
                    bounds=_box_from_dict(geometry.get("bounds"), "text bounds"),
                    vertices=vertices,
                ),
                confidence=item.get("confidence"),
                uncertainty=_uncertainty_from_dict(
                    item.get("uncertainty", {}), f"text_observations[{index}].uncertainty"
                ),
            )
        )

    object_items: list[ObjectObservation] = []
    for index, item_value in enumerate(_require_sequence(raw.get("object_observations", []), "object_observations")):
        item = _require_mapping(item_value, f"object_observations[{index}]")
        object_items.append(
            ObjectObservation(
                observation_id=item["observation_id"],
                label=item["label"],
                bounds=_box_from_dict(item.get("bounds"), f"object_observations[{index}].bounds"),
                confidence=item.get("confidence"),
                uncertainty=_uncertainty_from_dict(
                    item.get("uncertainty", {}), f"object_observations[{index}].uncertainty"
                ),
            )
        )

    try:
        status = AnalysisStatus(raw["status"])
    except (KeyError, ValueError) as exc:
        raise ValueError("analysis.status must be completed, partial, or failed") from exc

    notices = _require_sequence(raw.get("notices", []), "analysis.notices")
    try:
        return FrameAnalysis(
            frame_id=frame["frame_id"],
            frame_width=frame["width"],
            frame_height=frame["height"],
            analyzer=raw["analyzer"],
            status=status,
            text_observations=tuple(text_items),
            object_observations=tuple(object_items),
            uncertainty=_uncertainty_from_dict(raw.get("uncertainty", {}), "analysis.uncertainty"),
            notices=tuple(notices),
            error=raw.get("error"),
        )
    except (KeyError, ContractError) as exc:
        raise ValueError(f"invalid FrameAnalysis payload: {exc}") from exc


def dataset_from_dict(value: Any) -> Dataset:
    """Validate a fixture document and parse each reference/prediction pair."""
    raw = _require_mapping(value, "dataset")
    fixture_id = raw.get("fixture_id")
    if not isinstance(fixture_id, str) or not fixture_id.strip():
        raise ValueError("dataset.fixture_id must be a non-empty string")
    synthetic = raw.get("synthetic")
    if not isinstance(synthetic, bool):
        raise ValueError("dataset.synthetic must be a boolean")

    cases: list[FrameCase] = []
    for index, frame_value in enumerate(_require_sequence(raw.get("frames"), "dataset.frames")):
        row = _require_mapping(frame_value, f"frames[{index}]")
        reference = analysis_from_dict(row.get("reference"))
        prediction = analysis_from_dict(row.get("prediction"))
        track_raw = _require_mapping(row.get("ground_truth_track_ids", {}), f"frames[{index}].ground_truth_track_ids")
        track_ids: dict[str, str] = {}
        valid_reference_ids = {item.observation_id for item in reference.object_observations}
        for observation_id, track_id in track_raw.items():
            if not isinstance(observation_id, str) or observation_id not in valid_reference_ids:
                raise ValueError(
                    f"frames[{index}].ground_truth_track_ids contains unknown reference object "
                    f"{observation_id!r}"
                )
            if not isinstance(track_id, str) or not track_id.strip():
                raise ValueError(f"ground-truth track ID for {observation_id!r} must be non-empty")
            track_ids[observation_id] = track_id
        cases.append(FrameCase(reference, prediction, track_ids))

    if not cases:
        raise ValueError("dataset.frames must contain at least one frame pair")
    return Dataset(fixture_id=fixture_id, synthetic=synthetic, frames=tuple(cases))


def load_dataset(path: str | Path = DEFAULT_FIXTURE) -> Dataset:
    """Load a local JSON fixture; no network or image access is performed."""
    fixture_path = Path(path)
    try:
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not load fixture {fixture_path}: {exc}") from exc
    return dataset_from_dict(payload)


def _iou(first: BoundingBox, second: BoundingBox) -> float:
    left, top = max(first.x, second.x), max(first.y, second.y)
    right, bottom = min(first.right, second.right), min(first.bottom, second.bottom)
    intersection = max(0, right - left) * max(0, bottom - top)
    union = first.width * first.height + second.width * second.height - intersection
    return intersection / union


def _match_by_box(
    references: Sequence[Any],
    predictions: Sequence[Any],
    *,
    reference_box: Any,
    prediction_box: Any,
    iou_threshold: float,
    reference_label: Any | None = None,
    prediction_label: Any | None = None,
) -> tuple[list[tuple[Any, Any, float]], list[Any], list[Any]]:
    """Greedy one-to-one maximum-IoU matches with stable observation-ID ties."""
    candidates: list[tuple[float, str, str, Any, Any]] = []
    for ref in references:
        for pred in predictions:
            if reference_label is not None and reference_label(ref) != prediction_label(pred):
                continue
            overlap = _iou(reference_box(ref), prediction_box(pred))
            if overlap >= iou_threshold:
                candidates.append((-overlap, ref.observation_id, pred.observation_id, ref, pred))
    candidates.sort(key=lambda row: (row[0], row[1], row[2]))

    matched_references: set[str] = set()
    matched_predictions: set[str] = set()
    matches: list[tuple[Any, Any, float]] = []
    for negative_iou, ref_id, pred_id, ref, pred in candidates:
        if ref_id in matched_references or pred_id in matched_predictions:
            continue
        matched_references.add(ref_id)
        matched_predictions.add(pred_id)
        matches.append((ref, pred, -negative_iou))
    unmatched_references = [item for item in references if item.observation_id not in matched_references]
    unmatched_predictions = [item for item in predictions if item.observation_id not in matched_predictions]
    return matches, unmatched_references, unmatched_predictions


def _prf(reference_count: int, prediction_count: int, true_positive: int) -> dict[str, float | None]:
    false_positive = prediction_count - true_positive
    false_negative = reference_count - true_positive
    denominator = 2 * true_positive + false_positive + false_negative
    return {
        "precision": true_positive / prediction_count if prediction_count else None,
        "recall": true_positive / reference_count if reference_count else None,
        "f1": (2 * true_positive / denominator) if denominator else None,
    }


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _edit_distance(first: str, second: str) -> int:
    previous = list(range(len(second) + 1))
    for row_index, left in enumerate(first, start=1):
        current = [row_index]
        for column_index, right in enumerate(second, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column_index] + 1,
                    previous[column_index - 1] + (left != right),
                )
            )
        previous = current
    return previous[-1]


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def score_dataset(
    dataset: Dataset,
    *,
    iou_threshold: float = 0.5,
    max_missed_frames: int = 1,
) -> dict[str, Any]:
    """Score OCR, detections, tracker identity, uncertainty, and frame errors."""
    if not isinstance(dataset, Dataset):
        raise TypeError("dataset must be a Dataset returned by load_dataset or dataset_from_dict")
    if not 0 <= iou_threshold <= 1:
        raise ValueError("iou_threshold must be between 0 and 1")
    if max_missed_frames < 0:
        raise ValueError("max_missed_frames must be non-negative")

    text_results: list[tuple[list[tuple[Any, Any, float]], list[Any], list[Any]]] = []
    object_results: list[tuple[list[tuple[Any, Any, float]], list[Any], list[Any]]] = []
    for case in dataset.frames:
        text_results.append(
            _match_by_box(
                case.reference.text_observations,
                case.prediction.text_observations,
                reference_box=lambda item: item.geometry.bounds,
                prediction_box=lambda item: item.geometry.bounds,
                iou_threshold=iou_threshold,
            )
        )
        object_results.append(
            _match_by_box(
                case.reference.object_observations,
                case.prediction.object_observations,
                reference_box=lambda item: item.bounds,
                prediction_box=lambda item: item.bounds,
                reference_label=lambda item: item.label,
                prediction_label=lambda item: item.label,
                iou_threshold=iou_threshold,
            )
        )

    ref_text_count = sum(len(case.reference.text_observations) for case in dataset.frames)
    pred_text_count = sum(len(case.prediction.text_observations) for case in dataset.frames)
    text_matches = [match for result in text_results for match in result[0]]
    text_tp = len(text_matches)
    exact_text = sum(_normalize_text(ref.text) == _normalize_text(pred.text) for ref, pred, _ in text_matches)
    total_edits = sum(_edit_distance(_normalize_text(ref.text), _normalize_text(pred.text)) for ref, pred, _ in text_matches)
    total_reference_chars = sum(len(_normalize_text(ref.text)) for ref, _, _ in text_matches)
    text_prf = _prf(ref_text_count, pred_text_count, text_tp)

    ref_object_count = sum(len(case.reference.object_observations) for case in dataset.frames)
    pred_object_count = sum(len(case.prediction.object_observations) for case in dataset.frames)
    object_matches = [match for result in object_results for match in result[0]]
    object_tp = len(object_matches)
    object_prf = _prf(ref_object_count, pred_object_count, object_tp)

    # Uncertainty agreement is measured only for frame pairs and spatially matched
    # observations. Coverage separately includes every predicted annotation.
    uncertainty_pairs: list[tuple[Uncertainty, Uncertainty]] = []
    prediction_uncertainties: list[Uncertainty] = []
    for case, text_result, object_result in zip(dataset.frames, text_results, object_results):
        uncertainty_pairs.append((case.reference.uncertainty, case.prediction.uncertainty))
        prediction_uncertainties.append(case.prediction.uncertainty)
        for item in case.prediction.text_observations:
            prediction_uncertainties.append(item.uncertainty)
        for item in case.prediction.object_observations:
            prediction_uncertainties.append(item.uncertainty)
        uncertainty_pairs.extend((ref.uncertainty, pred.uncertainty) for ref, pred, _ in text_result[0])
        uncertainty_pairs.extend((ref.uncertainty, pred.uncertainty) for ref, pred, _ in object_result[0])
    uncertainty_scored = len(uncertainty_pairs)
    level_correct = sum(ref.level is pred.level for ref, pred in uncertainty_pairs)
    reasons_exact = sum(ref.reasons == pred.reasons for ref, pred in uncertainty_pairs)
    assessed_count = sum(item.level is not UncertaintyLevel.UNASSESSED for item in prediction_uncertainties)

    # ObjectTracker is run only on the serialized predictions, in frame order.
    tracker = ObjectTracker(iou_threshold=iou_threshold, max_missed_frames=max_missed_frames)
    tracker_history: dict[str, list[str | None]] = {}
    gt_track_observations = 0
    assigned_gt_observations = 0
    for case, object_result in zip(dataset.frames, object_results):
        update = tracker.update(case.prediction)
        assigned_track_by_observation = {
            item.observation.observation_id: item.track_id for item in update.assignments
        }
        predicted_by_reference_id = {
            ref.observation_id: pred
            for ref, pred, _ in object_result[0]
        }
        for reference_object in case.reference.object_observations:
            logical_track_id = case.ground_truth_track_ids.get(reference_object.observation_id)
            if logical_track_id is None:
                continue
            gt_track_observations += 1
            predicted_object = predicted_by_reference_id.get(reference_object.observation_id)
            predicted_track_id = (
                assigned_track_by_observation.get(predicted_object.observation_id)
                if predicted_object is not None
                else None
            )
            if predicted_track_id is not None:
                assigned_gt_observations += 1
            tracker_history.setdefault(logical_track_id, []).append(predicted_track_id)

    id_switches = 0
    identity_transitions = 0
    track_fragments = 0
    for track_assignments in tracker_history.values():
        assigned_ids = [track_id for track_id in track_assignments if track_id is not None]
        identity_transitions += max(0, len(assigned_ids) - 1)
        id_switches += sum(first != second for first, second in zip(assigned_ids, assigned_ids[1:]))
        track_fragments += max(0, len(set(assigned_ids)) - 1)

    status_correct = sum(case.reference.status is case.prediction.status for case in dataset.frames)
    expected_failed = sum(case.reference.status is AnalysisStatus.FAILED for case in dataset.frames)
    predicted_failed = sum(case.prediction.status is AnalysisStatus.FAILED for case in dataset.frames)
    failure_tp = sum(
        case.reference.status is AnalysisStatus.FAILED and case.prediction.status is AnalysisStatus.FAILED
        for case in dataset.frames
    )
    failure_prf = _prf(expected_failed, predicted_failed, failure_tp)
    expected_error_texts = sum(bool(case.reference.error) for case in dataset.frames)
    exact_error_texts = sum(
        case.reference.error is not None and case.reference.error == case.prediction.error
        for case in dataset.frames
    )
    error_presence_hits = sum(
        case.reference.status is AnalysisStatus.FAILED and bool(case.prediction.error)
        for case in dataset.frames
    )
    frame_id_mismatches = sum(case.reference.frame_id != case.prediction.frame_id for case in dataset.frames)
    status_mismatches = [
        {
            "reference_frame_id": case.reference.frame_id,
            "prediction_frame_id": case.prediction.frame_id,
            "reference_status": case.reference.status.value,
            "prediction_status": case.prediction.status.value,
        }
        for case in dataset.frames
        if case.reference.status is not case.prediction.status
    ]

    return {
        "fixture_id": dataset.fixture_id,
        "synthetic": dataset.synthetic,
        "frames": len(dataset.frames),
        "matching": {
            "iou_threshold": iou_threshold,
            "assignment": "greedy one-to-one maximum IoU; stable observation-ID tie-breaks",
        },
        "ocr": {
            **text_prf,
            "reference_observations": ref_text_count,
            "prediction_observations": pred_text_count,
            "matched_boxes": text_tp,
            "mean_matched_box_iou": _round(sum(iou for _, _, iou in text_matches) / text_tp if text_tp else None),
            "exact_text_accuracy_on_matched_boxes": _round(exact_text / text_tp if text_tp else None),
            "normalized_character_error_rate_on_matched_boxes": _round(total_edits / total_reference_chars if total_reference_chars else None),
        },
        "objects": {
            **object_prf,
            "reference_observations": ref_object_count,
            "prediction_observations": pred_object_count,
            "true_positive": object_tp,
            "false_positive": pred_object_count - object_tp,
            "false_negative": ref_object_count - object_tp,
            "mean_matched_box_iou": _round(sum(iou for _, _, iou in object_matches) / object_tp if object_tp else None),
        },
        "tracking": {
            "ground_truth_tracks": len(tracker_history),
            "ground_truth_track_observations": gt_track_observations,
            "observations_with_assigned_track_id": assigned_gt_observations,
            "track_id_assignment_coverage": _round(assigned_gt_observations / gt_track_observations if gt_track_observations else None),
            "identity_transitions": identity_transitions,
            "identity_switches": id_switches,
            "identity_consistency_on_consecutive_matched_appearances": _round(
                (identity_transitions - id_switches) / identity_transitions if identity_transitions else None
            ),
            "track_fragments": track_fragments,
            "max_missed_frames": max_missed_frames,
        },
        "uncertainty": {
            "matched_annotations_scored": uncertainty_scored,
            "level_accuracy": _round(level_correct / uncertainty_scored if uncertainty_scored else None),
            "reason_list_exact_rate": _round(reasons_exact / uncertainty_scored if uncertainty_scored else None),
            "prediction_assessed_annotations": assessed_count,
            "prediction_annotations_including_frame_level": len(prediction_uncertainties),
            "prediction_assessment_coverage": _round(assessed_count / len(prediction_uncertainties) if prediction_uncertainties else None),
        },
        "frame_errors": {
            "status_accuracy": _round(status_correct / len(dataset.frames)),
            "status_correct": status_correct,
            "failed_status_precision": _round(failure_prf["precision"]),
            "failed_status_recall": _round(failure_prf["recall"]),
            "failed_status_f1": _round(failure_prf["f1"]),
            "expected_failed_frames": expected_failed,
            "predicted_failed_frames": predicted_failed,
            "error_message_presence_recall_on_expected_failures": _round(
                error_presence_hits / expected_failed if expected_failed else None
            ),
            "error_message_exact_rate": _round(exact_error_texts / expected_error_texts if expected_error_texts else None),
            "frame_id_mismatches": frame_id_mismatches,
            "status_mismatches": status_mismatches,
        },
        "interpretation": (
            "Synthetic fixture scores only. They do not measure real-model accuracy or confidence calibration."
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score local synthetic perception fixtures")
    parser.add_argument("fixture", nargs="?", default=str(DEFAULT_FIXTURE), help="local fixture JSON path")
    parser.add_argument("--iou-threshold", type=float, default=0.5)
    parser.add_argument("--max-missed-frames", type=int, default=1)
    args = parser.parse_args(argv)
    result = score_dataset(
        load_dataset(args.fixture),
        iou_threshold=args.iou_threshold,
        max_missed_frames=args.max_missed_frames,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
