"""Local YOLOX weapon inference. A detection is a suspicion, requiring human review."""
import hashlib
import json
import os
import threading
import time

import numpy as np

SIZE = 416
STRIDES = (8, 16, 32)
MIN_SCORE = 0.35
EVENT_TYPE = "SUSPECTED WEAPON"


def prepare_image(image):
    """YOLOX uses top-left letterboxing, BGR input and the original 0–255 scale."""
    import cv2
    height, width = image.shape[:2]
    scale = min(SIZE / width, SIZE / height)
    w, h = max(1, int(width * scale)), max(1, int(height * scale))
    padded = np.full((SIZE, SIZE, 3), 114, dtype=np.uint8)
    padded[:h, :w] = cv2.resize(image, (w, h), interpolation=cv2.INTER_LINEAR)
    return padded, scale


def decode_output(output, scale, width, height, min_score=MIN_SCORE):
    """Decode the fixed-size single-class YOLOX raw ONNX output into pixel boxes."""
    import cv2
    rows = np.asarray(output, dtype=np.float32)
    expected = sum((SIZE // stride) ** 2 for stride in STRIDES)
    if rows.shape != (1, expected, 6):
        raise ValueError(f"Unexpected weapon model output: {rows.shape}")
    rows = rows[0]
    grids, strides = [], []
    for stride in STRIDES:
        y, x = np.mgrid[:SIZE // stride, :SIZE // stride]
        grids.append(np.stack((x, y), axis=-1).reshape(-1, 2))
        strides.append(np.full((x.size, 1), stride, dtype=np.float32))
    grid, stride = np.concatenate(grids), np.concatenate(strides)
    score = rows[:, 4] * rows[:, 5]
    valid = np.isfinite(rows).all(axis=1) & (score >= min_score) & (score <= 1)
    if not valid.any():
        return []
    xy = (rows[valid, :2] + grid[valid]) * stride[valid] / scale
    wh = np.exp(np.clip(rows[valid, 2:4], -12, 12)) * stride[valid] / scale
    lo = np.maximum(0, xy - wh / 2)
    hi = np.minimum([width, height], xy + wh / 2)
    boxes = np.concatenate((lo, hi - lo), axis=1)
    conf = score[valid]
    valid_boxes = (boxes[:, 2] >= 2) & (boxes[:, 3] >= 2)
    boxes, conf = boxes[valid_boxes], conf[valid_boxes]
    if not len(boxes):
        return []
    indices = np.asarray(cv2.dnn.NMSBoxes(boxes.tolist(), conf.tolist(), min_score, 0.45)).reshape(-1)
    return [{"label": "suspected weapon", "score": round(float(conf[i]), 4),
             "box": [round(float(n), 1) for n in boxes[i]]} for i in indices]


def infer_image(net, image, min_score=MIN_SCORE):
    """Check the full frame and four overlapping crops to retain small CCTV objects."""
    import cv2
    height, width = image.shape[:2]
    regions = [(0, 0, width, height)]
    if min(height, width) >= 320:
        for y in (0, int(height * 0.38)):
            for x in (0, int(width * 0.38)):
                regions.append((x, y, min(width, x + int(width * 0.62)),
                                min(height, y + int(height * 0.62))))
    detections = []
    for x, y, right, bottom in regions:
        padded, scale = prepare_image(image[y:bottom, x:right])
        net.setInput(cv2.dnn.blobFromImage(padded, size=(SIZE, SIZE), swapRB=False))
        for detection in decode_output(net.forward(), scale, right - x, bottom - y, min_score):
            detection["box"][0] += x
            detection["box"][1] += y
            detections.append(detection)
    if not detections:
        return []
    indices = np.asarray(cv2.dnn.NMSBoxes([d["box"] for d in detections],
                                        [d["score"] for d in detections], min_score, 0.45)).reshape(-1)
    return [detections[int(index)] for index in indices]


class WeaponModel:
    def __init__(self, path):
        self.path = path
        self.net = None
        self.error = ""
        self._lock = threading.Lock()
        self._retry_at = 0

    def find(self, jpeg, min_score=MIN_SCORE):
        import cv2
        with self._lock:
            try:
                if self.net is None:
                    if time.monotonic() < self._retry_at:
                        return []
                    self.net = cv2.dnn.readNetFromONNX(self.path)
                image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if image is None:
                    raise ValueError("Invalid camera JPEG")
                results = infer_image(self.net, image, min_score)
                self.error = ""
                return results
            except Exception as exc:
                self.error = str(exc)[:240]
                self.net = None
                self._retry_at = time.monotonic() + 30
                return []

    def status(self):
        return {"available": os.path.isfile(self.path), "loaded": self.net is not None,
                "error": self.error}


def annotate(jpeg, detections):
    import cv2
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return jpeg
    for detection in detections:
        x, y, w, h = map(round, detection["box"])
        cv2.rectangle(image, (x, y), (x + w, y + h), (0, 130, 255), 2)
    if detections:
        score = max(item["score"] for item in detections)
        caption = f"Possible weapon | {score:.0%} confidence"
        (width, height), baseline = cv2.getTextSize(caption, cv2.FONT_HERSHEY_SIMPLEX, 0.65, 2)
        cv2.rectangle(image, (0, 0), (width + 14, height + baseline + 14), (15, 20, 27), -1)
        cv2.putText(image, caption, (7, height + 7), cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, (0, 170, 255), 2, cv2.LINE_AA)
    ok, encoded = cv2.imencode(".jpg", image)
    return encoded.tobytes() if ok else jpeg


class WeaponMonitor:
    """Serial camera checks with persistent admin enablement and per-camera alert suppression."""
    def __init__(self, settings_path, model, snapshot, cameras, alert, clock=time.monotonic):
        self.settings_path = settings_path
        self.model, self.snapshot, self.cameras, self.alert = model, snapshot, cameras, alert
        self.clock = clock
        self.lock = threading.RLock()
        self.checks = {}
        self._armed = {}
        self._enabled = self._load_enabled()
        self._generation = 0

    def _load_enabled(self):
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                return json.load(f).get("enabled", True) is True
        except FileNotFoundError:
            return True
        except (OSError, AttributeError, ValueError):
            return False

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be true or false")
        with self.lock:
            os.makedirs(os.path.dirname(self.settings_path) or ".", exist_ok=True)
            tmp = self.settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"enabled": enabled}, f)
            os.replace(tmp, self.settings_path)
            self._enabled = enabled
            self._generation += 1
            self._armed.clear()
            self.checks.clear()

    def status(self):
        with self.lock:
            return {"enabled": self._enabled, "model": self.model.status(),
                    "cameras": dict(self.checks)}

    def tick(self):
        with self.lock:
            if not self._enabled:
                return
            generation = self._generation
        cameras = self.cameras()
        for camera in cameras:
            with self.lock:
                if not self._enabled or generation != self._generation:
                    return
            jpeg = self.snapshot(camera)
            detections = self.model.find(jpeg) if jpeg else []
            now = self.clock()
            with self.lock:
                if not self._enabled or generation != self._generation:
                    return
                error = self.model.status()["error"] if jpeg else "Camera snapshot unavailable"
                self.checks[camera] = {"at": time.time(), "error": error,
                                       "detections": detections}
                state = self._armed.setdefault(camera, {"count": 0, "last_seen": None, "alerted": False, "image": None})
                if error:
                    state["count"] = 0
                    continue
                fingerprint = hashlib.sha256(jpeg).digest()
                if state["image"] == fingerprint:
                    continue  # repeated cached snapshots do not establish a second detection
                state["image"] = fingerprint
                if not detections:
                    state["count"] = 0
                    if state["last_seen"] is not None and now - state["last_seen"] >= 30:
                        state["alerted"] = False
                    continue
                state["count"] = state["count"] + 1 if state["last_seen"] is not None and now - state["last_seen"] <= 20 else 1
                state["last_seen"] = now
                if state["count"] >= 2 and not state["alerted"]:
                    self.alert(camera, detections, jpeg)
                    state["alerted"] = True
        with self.lock:
            if generation == self._generation:
                for camera in set(self.checks) - set(cameras):
                    self.checks.pop(camera, None)
                    self._armed.pop(camera, None)



