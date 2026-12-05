"""Provider-neutral contract for observations made about a screen frame.

This module defines data shapes only; it does not capture screens or run OCR or
object detection. Every text/object item is an *unverified observation*, not a
claim of ground truth. Confidence values, when supplied, are provider-reported
scores and are not assumed to be calibrated probabilities.

Geometry uses source-frame pixel coordinates with origin at the top-left.
Bounding boxes are ``(x, y, width, height)`` and cover the half-open region
``[x, x + width) × [y, y + height)``. Polygon vertices use image-edge
coordinates, so a vertex may lie on the right or bottom image edge.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Protocol


SCHEMA_VERSION = "1.0"


class ContractError(ValueError):
    """Raised when a frame-analysis value violates this contract."""


class AnalysisStatus(str, Enum):
    """Execution outcome, not a guarantee about the truth of any observation."""

    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class UncertaintyLevel(str, Enum):
    """Qualitative uncertainty; ``UNASSESSED`` is not equivalent to low."""

    UNASSESSED = "unassessed"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class Uncertainty:
    """Explicitly records whether uncertainty was assessed and any caveats."""

    level: UncertaintyLevel = UncertaintyLevel.UNASSESSED
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.level, UncertaintyLevel):
            raise ContractError("uncertainty.level must be an UncertaintyLevel")
        if not isinstance(self.reasons, tuple) or any(
            not isinstance(reason, str) or not reason.strip() for reason in self.reasons
        ):
            raise ContractError("uncertainty.reasons must be a tuple of non-empty strings")

    def to_dict(self) -> dict[str, object]:
        return {"level": self.level.value, "reasons": list(self.reasons)}


@dataclass(frozen=True)
class Point:
    """A point in source-frame pixel-edge coordinates."""

    x: float
    y: float

    def __post_init__(self) -> None:
        for name, value in (("x", self.x), ("y", self.y)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ContractError(f"point.{name} must be a finite number")
            if not math.isfinite(value) or value < 0:
                raise ContractError(f"point.{name} must be a finite, non-negative number")

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y}


@dataclass(frozen=True)
class BoundingBox:
    """An axis-aligned source-frame pixel box using x/y/width/height."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        values = (("x", self.x), ("y", self.y), ("width", self.width), ("height", self.height))
        for name, value in values:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ContractError(f"box.{name} must be an integer")
        if self.x < 0 or self.y < 0:
            raise ContractError("box.x and box.y must be non-negative")
        if self.width <= 0 or self.height <= 0:
            raise ContractError("box.width and box.height must be positive")

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def validate_within(self, frame_width: int, frame_height: int) -> None:
        if self.right > frame_width or self.bottom > frame_height:
            raise ContractError(
                f"box {self.to_dict()} is outside the {frame_width}×{frame_height} source frame"
            )

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass(frozen=True)
class TextGeometry:
    """OCR geometry: an enclosing box and, optionally, a text polygon."""

    bounds: BoundingBox
    vertices: tuple[Point, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.bounds, BoundingBox):
            raise ContractError("text geometry bounds must be a BoundingBox")
        if not isinstance(self.vertices, tuple) or any(
            not isinstance(point, Point) for point in self.vertices
        ):
            raise ContractError("text geometry vertices must be a tuple of Point values")
        if self.vertices and len(self.vertices) < 3:
            raise ContractError("a text polygon must contain at least three vertices")
        for point in self.vertices:
            if not (
                self.bounds.x <= point.x <= self.bounds.right
                and self.bounds.y <= point.y <= self.bounds.bottom
            ):
                raise ContractError("text polygon vertices must lie within their enclosing box")

    def validate_within(self, frame_width: int, frame_height: int) -> None:
        self.bounds.validate_within(frame_width, frame_height)
        for point in self.vertices:
            if point.x > frame_width or point.y > frame_height:
                raise ContractError("text polygon vertex is outside the source frame")

    def to_dict(self) -> dict[str, object]:
        return {
            "bounds": self.bounds.to_dict(),
            "vertices": [point.to_dict() for point in self.vertices],
        }


def _validate_confidence(confidence: float | None) -> None:
    if confidence is None:
        return
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not math.isfinite(confidence)
        or confidence < 0
        or confidence > 1
    ):
        raise ContractError("confidence must be a finite provider-reported score from 0 to 1, or None")


def _validate_identifier(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{name} must be a non-empty string")


@dataclass(frozen=True)
class TextObservation:
    """An OCR/text hypothesis tied to source-frame geometry."""

    observation_id: str
    text: str
    geometry: TextGeometry
    confidence: float | None = None
    uncertainty: Uncertainty = field(default_factory=Uncertainty)

    def __post_init__(self) -> None:
        _validate_identifier("text observation_id", self.observation_id)
        if not isinstance(self.text, str) or not self.text.strip():
            raise ContractError("text observation text must be a non-empty string")
        if not isinstance(self.geometry, TextGeometry):
            raise ContractError("text observation geometry must be TextGeometry")
        if not isinstance(self.uncertainty, Uncertainty):
            raise ContractError("text observation uncertainty must be Uncertainty")
        _validate_confidence(self.confidence)

    def to_dict(self) -> dict[str, object]:
        return {
            "observation_id": self.observation_id,
            "text": self.text,
            "geometry": self.geometry.to_dict(),
            "confidence": self.confidence,
            "confidence_semantics": "provider-reported; not assumed calibrated",
            "uncertainty": self.uncertainty.to_dict(),
            "verification_status": "unverified",
        }


@dataclass(frozen=True)
class ObjectObservation:
    """A detected-object hypothesis; labels and attributes are not verified."""

    observation_id: str
    label: str
    bounds: BoundingBox
    confidence: float | None = None
    uncertainty: Uncertainty = field(default_factory=Uncertainty)

    def __post_init__(self) -> None:
        _validate_identifier("object observation_id", self.observation_id)
        if not isinstance(self.label, str) or not self.label.strip():
            raise ContractError("object observation label must be a non-empty string")
        if not isinstance(self.bounds, BoundingBox):
            raise ContractError("object observation bounds must be a BoundingBox")
        if not isinstance(self.uncertainty, Uncertainty):
            raise ContractError("object observation uncertainty must be Uncertainty")
        _validate_confidence(self.confidence)

    def to_dict(self) -> dict[str, object]:
        return {
            "observation_id": self.observation_id,
            "label": self.label,
            "bounds": self.bounds.to_dict(),
            "confidence": self.confidence,
            "confidence_semantics": "provider-reported; not assumed calibrated",
            "uncertainty": self.uncertainty.to_dict(),
            "verification_status": "unverified",
        }


@dataclass(frozen=True)
class CropRegion:
    """A crop descriptor into the original frame, not an embedded image.

    Consumers derive the crop pixels locally from the identified source frame.
    This keeps geometry consistent across providers and avoids implying that a
    crop descriptor itself is additional visual evidence.
    """

    crop_id: str
    bounds: BoundingBox
    purpose: str
    related_observation_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_identifier("crop_id", self.crop_id)
        if not isinstance(self.bounds, BoundingBox):
            raise ContractError("crop bounds must be a BoundingBox")
        _validate_identifier("crop purpose", self.purpose)
        if not isinstance(self.related_observation_ids, tuple) or any(
            not isinstance(item, str) or not item.strip()
            for item in self.related_observation_ids
        ):
            raise ContractError("related_observation_ids must be a tuple of non-empty strings")

    def to_dict(self) -> dict[str, object]:
        return {
            "crop_id": self.crop_id,
            "bounds": self.bounds.to_dict(),
            "purpose": self.purpose,
            "related_observation_ids": list(self.related_observation_ids),
        }


@dataclass(frozen=True)
class FrameAnalysisRequest:
    """Encoded frame plus its capture metadata, supplied to any analyzer."""

    frame_id: str
    width: int
    height: int
    image_bytes: bytes
    media_type: str = "image/jpeg"

    def __post_init__(self) -> None:
        _validate_identifier("frame_id", self.frame_id)
        for name, value in (("width", self.width), ("height", self.height)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ContractError(f"frame {name} must be a positive integer")
        if not isinstance(self.image_bytes, bytes) or not self.image_bytes:
            raise ContractError("image_bytes must be non-empty bytes")
        _validate_identifier("media_type", self.media_type)


@dataclass(frozen=True)
class FrameAnalysis:
    """Provider-neutral observations for one frame and one analysis attempt."""

    frame_id: str
    frame_width: int
    frame_height: int
    analyzer: str
    status: AnalysisStatus
    text_observations: tuple[TextObservation, ...] = ()
    object_observations: tuple[ObjectObservation, ...] = ()
    crops: tuple[CropRegion, ...] = ()
    uncertainty: Uncertainty = field(default_factory=Uncertainty)
    notices: tuple[str, ...] = ()
    error: str | None = None

    def __post_init__(self) -> None:
        _validate_identifier("frame_id", self.frame_id)
        _validate_identifier("analyzer", self.analyzer)
        for name, value in (("frame_width", self.frame_width), ("frame_height", self.frame_height)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ContractError(f"{name} must be a positive integer")
        if not isinstance(self.status, AnalysisStatus):
            raise ContractError("status must be an AnalysisStatus")
        if not isinstance(self.uncertainty, Uncertainty):
            raise ContractError("analysis uncertainty must be Uncertainty")
        collections = (
            ("text_observations", self.text_observations, TextObservation),
            ("object_observations", self.object_observations, ObjectObservation),
            ("crops", self.crops, CropRegion),
        )
        for name, values, expected_type in collections:
            if not isinstance(values, tuple) or any(not isinstance(item, expected_type) for item in values):
                raise ContractError(f"{name} must be a tuple of {expected_type.__name__} values")
        if not isinstance(self.notices, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.notices
        ):
            raise ContractError("notices must be a tuple of non-empty strings")
        if self.error is not None and (not isinstance(self.error, str) or not self.error.strip()):
            raise ContractError("error must be None or a non-empty string")

        observations = self.text_observations + self.object_observations
        observation_ids = [item.observation_id for item in observations]
        if len(observation_ids) != len(set(observation_ids)):
            raise ContractError("observation_id values must be unique within an analysis")
        known_ids = set(observation_ids)
        for item in self.text_observations:
            item.geometry.validate_within(self.frame_width, self.frame_height)
        for item in self.object_observations:
            item.bounds.validate_within(self.frame_width, self.frame_height)
        crop_ids: set[str] = set()
        for crop in self.crops:
            crop.bounds.validate_within(self.frame_width, self.frame_height)
            if crop.crop_id in crop_ids:
                raise ContractError("crop_id values must be unique within an analysis")
            crop_ids.add(crop.crop_id)
            unknown_links = set(crop.related_observation_ids) - known_ids
            if unknown_links:
                raise ContractError(f"crop links to unknown observation id(s): {sorted(unknown_links)}")

    @classmethod
    def from_request(
        cls,
        request: FrameAnalysisRequest,
        *,
        analyzer: str,
        status: AnalysisStatus,
        text_observations: tuple[TextObservation, ...] = (),
        object_observations: tuple[ObjectObservation, ...] = (),
        crops: tuple[CropRegion, ...] = (),
        uncertainty: Uncertainty | None = None,
        notices: tuple[str, ...] = (),
        error: str | None = None,
    ) -> "FrameAnalysis":
        """Construct a result bound to the exact frame described by a request."""
        return cls(
            frame_id=request.frame_id,
            frame_width=request.width,
            frame_height=request.height,
            analyzer=analyzer,
            status=status,
            text_observations=text_observations,
            object_observations=object_observations,
            crops=crops,
            uncertainty=uncertainty or Uncertainty(),
            notices=notices,
            error=error,
        )

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible representation with uncertainty explicit."""
        return {
            "schema_version": SCHEMA_VERSION,
            "frame": {
                "frame_id": self.frame_id,
                "width": self.frame_width,
                "height": self.frame_height,
            },
            "analyzer": self.analyzer,
            "status": self.status.value,
            "text_observations": [item.to_dict() for item in self.text_observations],
            "object_observations": [item.to_dict() for item in self.object_observations],
            "crops": [item.to_dict() for item in self.crops],
            "uncertainty": self.uncertainty.to_dict(),
            "notices": list(self.notices),
            "error": self.error,
            "interpretation_note": (
                "Observations are unverified analyzer outputs; an empty result is not proof that nothing is present."
            ),
        }


class FrameAnalyzer(Protocol):
    """Adapter seam implemented by local or remote analysis providers."""

    def analyze(self, request: FrameAnalysisRequest) -> FrameAnalysis:
        """Analyze one supplied frame and return observations using this schema."""
        ...
