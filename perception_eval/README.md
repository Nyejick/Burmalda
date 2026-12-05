# Synthetic perception evaluation

This isolated package scores local JSON records shaped like `FrameAnalysis.to_dict()` from `screenshot_mcp_server.perception` and runs the existing `ObjectTracker` over the prediction sequence. The included fixture is entirely synthetic: it contains no captured screenshots, external OCR calls, or network access. The scorer itself reads local files only.

From the repository root:

```bash
python -m perception_eval
python -m perception_eval perception_eval/fixtures/synthetic_smoke.json --iou-threshold 0.5 --max-missed-frames 1
pytest -q perception_eval/tests
```

The JSON output includes OCR box precision/recall/F1, exact text accuracy and normalized CER on spatially matched boxes; object detection precision/recall/F1 and mean matched IoU; ObjectTracker ID assignment coverage, identity switches/consistency, and fragments; uncertainty-level agreement and prediction assessment coverage; and frame-status/error-message metrics.

Matching is deterministic greedy one-to-one maximum IoU, with stable observation-ID tie breaks. OCR boxes are matched by geometry regardless of recognized text, so a text substitution remains measurable. Object matches additionally require exact labels. Uncertainty agreement covers frame-level annotations and matched text/object pairs; prediction assessment coverage also includes unmatched predicted observations. The `unassessed` level is kept distinct from `low`. Tracking identity metrics are computed only for reference objects with explicit `ground_truth_track_ids`; transitions compare consecutive matched appearances of each synthetic reference identity.

The sample deliberately includes a transcription omission, one missed object, one spurious detection, differing uncertainty labels, and a failed frame with missing error text. Its scores are a smoke test of the evaluator, not model-accuracy claims or evidence of confidence calibration. Confidence values are not scored as probabilities. The JSON fixture can be copied and extended while keeping `synthetic: true` and adding reference/prediction payloads in the current contract format.
