"""Evaluate the deployed ONNX inference path against held-out images."""
import argparse
import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from weapon_detector import MIN_SCORE, WeaponModel, annotate
from train_weapon_detector import get_boxes, iou, records


def evaluate_model(model, items):
    tp = fp = total = negatives = false_alerts = 0
    times = []
    example = None
    for path, label, classes in items:
        image = cv2.imread(str(path))
        height, width = image.shape[:2]
        boxes = get_boxes(label, classes, width, height)
        if height > 720:
            scale = 720 / height
            image = cv2.resize(image, (round(width * scale), 720))
            boxes *= scale
        boxes[:, :2] -= boxes[:, 2:] / 2
        total += len(boxes)
        negatives += int(len(boxes) == 0)
        ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise ValueError(f"Unable to encode {path}")
        start = time.monotonic()
        detections = model.find(jpeg.tobytes())
        times.append(time.monotonic() - start)
        if model.error:
            raise RuntimeError(model.error)
        false_alerts += int(not len(boxes) and bool(detections))
        matched = set()
        for detection in sorted(detections, key=lambda d: d["score"], reverse=True):
            overlap, index = max(((iou(detection["box"], box), i) for i, box in enumerate(boxes)
                                  if i not in matched), default=(0, -1))
            if overlap >= 0.5:
                tp += 1
                matched.add(index)
                if example is None or detection["score"] > example[0]:
                    example = (detection["score"], annotate(jpeg.tobytes(), detections))
            else:
                fp += 1
    return {"images": len(items), "weapons": total, "true_positives": tp, "false_positives": fp,
            "precision": tp / max(1, tp + fp), "recall": tp / max(1, total),
            "negative_images": negatives, "false_alert_negative_images": false_alerts,
            "median_inference_ms": round(float(np.median(times) * 1000), 1)}, example


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--synthetic", type=Path, required=True)
    parser.add_argument("--sohas", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--example", type=Path)
    args = parser.parse_args()
    _, val, test = records(args.synthetic, args.sohas)
    real = [item for item in test if item[0].is_relative_to(args.sohas)]
    synthetic = [item for item in test if item[0].is_relative_to(args.synthetic)]
    model = WeaponModel(str(args.model))
    results = {}
    for name, items in (("validation", val), ("real_test", real), ("synthetic_test", synthetic)):
        results[name], example = evaluate_model(model, items)
        print(name, results[name], flush=True)
        if name == "synthetic_test" and args.example and example:
            args.example.write_bytes(example[1])
    summary = {"confidence_threshold": MIN_SCORE, "iou_threshold": 0.5, "maximum_height": 720,
               "inference": "full frame plus 4 overlapping crops on images at least 320 pixels in both dimensions",
               "results": results}
    args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
