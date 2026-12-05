"""Synthetic offline evaluation for screen-perception contracts."""

from .scorer import (
    Dataset,
    FrameCase,
    analysis_from_dict,
    dataset_from_dict,
    load_dataset,
    score_dataset,
)

__all__ = [
    "Dataset",
    "FrameCase",
    "analysis_from_dict",
    "dataset_from_dict",
    "load_dataset",
    "score_dataset",
]
