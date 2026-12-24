import copy
import sys
import shutil
from pathlib import Path
import ssl
import yaml
import traceback
import socket
import re
import concurrent.futures
import ipaddress
import os
import math
import datetime
import csv
import time
import cv2
import json
import queue
import threading
import winsound
import pyttsx3
import subprocess
import tempfile

# Keep background Windows commands from opening console windows.
def run_background_command(*args, **kwargs):
    if os.name == "nt":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
    return subprocess.run(*args, **kwargs)

import urllib.parse
import requests

import paho.mqtt.client as mqtt

from flask import (
    Flask,
    Response,
    jsonify,
    render_template_string,
    send_from_directory,
    request,
    redirect,
    session,
    g,
    has_request_context,
)


# ============================================================
# CONFIG
# ============================================================

STREAM = "rtsp://localhost:8554/tony"
DRONE_STREAM = "rtsp://localhost:8556/drone"  # direct drone RTSP source

# V7: main dashboard drone display uses go2rtc WebRTC to bypass Python MJPEG re-encoding.
# The Python drone reader remains available for enrollment and existing AI-related workflows.
# OpenCV passes these options to its FFmpeg backend when opening the RTSP stream.
DRONE_FFMPEG_CAPTURE_OPTIONS = (
    "rtsp_transport;tcp|"
    "fflags;nobuffer|"
    "flags;low_delay|"
    "probesize;32|"
    "analyzeduration;0|"
    "max_delay;0"
)
CAMERA_NAME = "tony"

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
MQTT_TOPIC = "frigate/tracked_object_update"
MQTT_EVENTS_TOPIC = "frigate/events"
DRONE_CAMERA_NAME = "drone"
DRONE_STATE_TOPIC = f"frigate/{DRONE_CAMERA_NAME}/enabled/state"
DRONE_SET_TOPIC = f"frigate/{DRONE_CAMERA_NAME}/enabled/set"
CAMERA_STATE_TOPIC = f"frigate/{CAMERA_NAME}/enabled/state"
CAMERA_SET_TOPIC = f"frigate/{CAMERA_NAME}/enabled/set"
OVERLAY_SECONDS = 5
BEEP_COOLDOWN = 2

# Unknown-event capture settings
UNKNOWN_EVENT_COOLDOWN = 120      # fallback dedupe when Frigate object ID is unavailable
UNKNOWN_EVENT_ID_TTL = 900        # remember a tracked object for 15 minutes
UNKNOWN_FACE_WAIT_SECONDS = 30    # first look at a person's face-recognition result
UNKNOWN_FACE_MIN_ATTEMPTS = 6     # failed face attempts before an in-view person counts as unknown
UNKNOWN_FACE_MAX_SECONDS = 300    # decide by then even if the person is still in view

def _latlon(lat, lon):
    """(lat, lon) as floats; ValueError when it is not a real position on the map (missing, NaN, infinite, out of range).
    A NaN would also slip past every distance check (NaN > limit is false) and break the JSON answers."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise ValueError("That is not a position on the map.") from None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("That is not a position on the map.")
    return lat, lon


def _replace_file(src, dst):
    """os.replace, retried briefly: on Windows it is refused while another thread or program (backup,
    antivirus, a reader of the same settings) has the file open for a moment."""
    for attempt in range(20):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if os.name != "nt" or attempt == 19:
                raise
            time.sleep(0.05 * (attempt + 1))


BASE_FOLDER = os.environ.get(
    "AI_SECURITY_HOME",
    os.path.join(os.environ.get("LOCALAPPDATA", os.path.dirname(os.path.abspath(__file__))), "AI Security Command Center")
)
os.makedirs(BASE_FOLDER, exist_ok=True)
EVENT_FOLDER = os.path.join(BASE_FOLDER, "events")
EVENT_LOG = os.path.join(BASE_FOLDER, "event_history.csv")  # before V11.5; imported into the database once
DATA_FOLDER = os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER)
# Events, sightings, audit log and incidents: one SQLite database (store.py).
import store as _store_mod
import evidence as evidence_mod
import alarm_verify as _alarm_verify_mod
import risk_patrol as _risk_patrol_mod
import coverage
import audit  # needed early: the retention worker (started below) prunes the audit log
STORE = _store_mod.Store(os.path.join(DATA_FOLDER, "ai_security.db"))
STORE.migrate(event_csv=EVENT_LOG, sightings_jsonl=os.path.join(BASE_FOLDER, "sightings.jsonl"),
              audit_jsonl=os.path.join(DATA_FOLDER, "audit_log.jsonl"))
# The event pipeline (bus.py): detections, events, sightings and drone actions are published once;
# incidents and auto-dispatch subscribe.
import bus as _bus_mod
import incidents as _incidents_mod
PIPELINE = _bus_mod.Bus("pipeline")
INCIDENTS = _incidents_mod.Incidents(STORE)
INCIDENTS.attach(PIPELINE)
import patterns as _patterns_mod
PATTERNS = _patterns_mod.Patterns(STORE, lambda: _load_customer_settings(), PIPELINE.publish)
PATTERNS.attach(PIPELINE)
PLATE_FILE = os.path.join(BASE_FOLDER, "known_plates.json")
TELEGRAM_CONFIG_FILE = os.path.join(BASE_FOLDER, "telegram_config.json")
EDGE_AGENT_CONFIG_FILE = os.path.join(BASE_FOLDER, "edge_agent_config.json")
LOCAL_SETTINGS_FILE = os.path.join(BASE_FOLDER, "local_settings.json")
MANAGED_FRIGATE_DIR = os.path.join(BASE_FOLDER, "frigate")
MANAGED_FRIGATE_CONFIG = os.path.join(MANAGED_FRIGATE_DIR, "config.yml")
os.makedirs(MANAGED_FRIGATE_DIR, exist_ok=True)
# The config file the Frigate container actually reads (mounted by the launcher's runtime).
LIVE_FRIGATE_CONFIG = os.path.join(
    os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "frigate", "config", "config.yaml"
)

def load_local_settings():
    try:
        with open(LOCAL_SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_local_settings(updates):
    settings = load_local_settings()
    settings.update(updates)
    tmp = LOCAL_SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    _replace_file(tmp, LOCAL_SETTINGS_FILE)
    return settings

LOCAL_SETTINGS = load_local_settings()
CAMERA_NAME = str(LOCAL_SETTINGS.get("camera_name") or CAMERA_NAME)
STREAM = str(LOCAL_SETTINGS.get("camera_stream") or f"rtsp://localhost:8554/{CAMERA_NAME}")
CAMERA_STATE_TOPIC = f"frigate/{CAMERA_NAME}/enabled/state"
CAMERA_SET_TOPIC = f"frigate/{CAMERA_NAME}/enabled/set"


# Telegram alert defaults. Secrets stay in telegram_config.json, not in this Python file.
TELEGRAM_DEFAULTS = {
    "enabled": True,
    "bot_token": "",
    "chat_id": "",
    "known_face": True,
    "unknown_face": True,
    "known_vehicle": True,
    "unknown_vehicle": True,
    "cooldown_seconds": 60,
}

PORT = int(os.environ.get("AI_SECURITY_PORT", "8080"))
APP_VERSION = "V11.34.0"

DISPLAY_SECONDS = 7
SPEECH_COOLDOWN = 300
UNKNOWN_COOLDOWN = 60

JPEG_QUALITY = 60
MAIN_STREAM_FPS = 9
DRONE_STREAM_FPS = 12
DRONE_JPEG_QUALITY = 45  # lower drone-only JPEG cost for lower browser latency

# V6.4 Ultra Low Latency Drone: aggressive RTSP buffering reduction while preserving recognition.
# Recognition still comes from Frigate/MQTT, so these optimizations focus on
# lowering dashboard overhead and eliminating repeated disk work during LPR.
DRONE_FAST_RECOGNITION = True
DRONE_SCAN_LABEL_TTL = 2.5

# Faster face enrollment while still keeping center/left/right samples.
ENROLL_SAMPLES = 3

app = Flask(__name__)


def _no_nan(word):
    raise ValueError(f"{word} is not a number")


class _StrictJSON(app.json_provider_class):
    """Requests may not carry NaN / Infinity (Python's json accepts them): they slip past every limit check
    (NaN > limit is false) and, once saved, make the PC's own JSON answers unreadable to the browser."""

    def loads(self, s, **kwargs):
        kwargs.setdefault("parse_constant", _no_nan)
        return super().loads(s, **kwargs)


app.json_provider_class = _StrictJSON
app.json = _StrictJSON(app)

try:
    cv2.setNumThreads(1)
except Exception:
    pass


# ============================================================
# GLOBAL STATE
# ============================================================

latest_frame = None
latest_jpeg = None
drone_latest_frame = None
drone_latest_jpeg = None

frame_lock = threading.Lock()
jpeg_lock = threading.Lock()
drone_frame_lock = threading.Lock()
drone_jpeg_lock = threading.Lock()
state_lock = threading.Lock()

camera_connected = False
mqtt_connected = False
drone_enabled_runtime = False
drone_source_connected = False
camera_enabled_runtime = True

# V6.2 Fast Face + Vehicle: labels standard Frigate object classes from camera + drone.
object_ai_enabled_runtime = True
object_ai_lock = threading.Lock()
recent_objects = {}
OBJECT_AI_TTL = 12
OBJECT_AI_MAX = 40
OBJECT_AI_EXCLUDE = {"person", "car", "motorcycle", "truck", "bus", "face", "lpr"}

def record_object_detection(source, label, confidence=None, object_id="", box=None):
    if not object_ai_enabled_runtime:
        return
    label = str(label or "").strip().lower()
    if not label or label in OBJECT_AI_EXCLUDE:
        return
    try:
        conf = float(confidence) if confidence is not None else None
        if conf is not None and conf <= 1.0:
            conf *= 100.0
    except Exception:
        conf = None
    key = f"{source}:{object_id or label}"
    item = {
        "source": str(source or "camera"),
        "label": label.replace("_", " ").upper(),
        "confidence": round(conf, 1) if conf is not None else None,
        "object_id": str(object_id or ""),
        "box": box,
        "updated_at": time.time(),
    }
    with object_ai_lock:
        recent_objects[key] = item
        if len(recent_objects) > OBJECT_AI_MAX:
            oldest = sorted(recent_objects, key=lambda k: recent_objects[k].get("updated_at", 0))
            for k in oldest[:len(recent_objects)-OBJECT_AI_MAX]:
                recent_objects.pop(k, None)

def object_snapshot():
    now = time.time()
    with object_ai_lock:
        for key in list(recent_objects):
            if now - float(recent_objects[key].get("updated_at", 0)) > OBJECT_AI_TTL:
                recent_objects.pop(key, None)
        items = [dict(v) for v in recent_objects.values()]
    return sorted(items, key=lambda x: x.get("updated_at", 0), reverse=True)

tracking_assist_enabled = False
drone_tracking_lock = threading.Lock()
drone_tracking = {
    "active": False, "object_id": "", "label": "", "known": False,
    "box": None, "direction": "WAITING", "updated_at": 0.0,
}
DRONE_TRACK_TIMEOUT = 3.0
# Frigate's drone detect resolution (4:3, matching the DJI 1440x1080 stream); detection
# boxes arrive in this coordinate space.
DRONE_FRAME_WIDTH = 960
DRONE_FRAME_HEIGHT = 720

recognized_name = ""
recognized_until = 0

current_plate = ""
current_vehicle = ""
plate_until = 0

unknown_face_until = 0
unknown_vehicle_until = 0

face_count = 0
plate_count = 0

last_spoken = {}
last_unknown_alert = 0
last_detection_beep = {}

# Detection overlay state. Recognition still comes from Frigate/MQTT.
# Legacy single overlay values are preserved for compatibility, while the
# dictionaries below allow multiple people / vehicles to be shown at once.
overlay_lock = threading.Lock()
face_overlay = {"active_until": 0, "known": False, "label": "", "box": None}
plate_overlay = {"active_until": 0, "known": False, "label": "", "plate": "", "box": None}

face_overlays = {}
plate_overlays = {}
tracked_person_boxes = {}
tracked_vehicle_boxes = {}

drone_overlay_lock = threading.Lock()
drone_overlays = {}
MULTI_TARGET_TTL = 10.0
DRONE_MULTI_TARGET_TTL = 4.0
dr_recognition_stats_lock = threading.Lock()
dr_recognition_stats = {"last_face_at": 0.0, "last_plate_at": 0.0}

# Unknown-event capture / de-duplication state
event_log_lock = threading.Lock()
unknown_event_lock = threading.Lock()
seen_unknown_events = {}
pending_unknown_people = {}
recognized_person_ids = {}
recent_person_object_id = ""
recent_vehicle_object_id = ""

recent_person_box = None
recent_person_box_until = 0
recent_vehicle_box = None
recent_vehicle_box_until = 0
mqtt_message_count = 0
last_mqtt_update = ""
last_mqtt_at = 0

audio_queue = queue.Queue()
telegram_queue = queue.Queue()
telegram_last_sent = {}
telegram_lock = threading.Lock()
assistant_state = {"muted_until": 0}  # Telegram assistant: /mute pauses detection alerts


# ============================================================
# TELEGRAM PHONE ALERTS
# ============================================================

def load_telegram_config():
    config = dict(TELEGRAM_DEFAULTS)
    try:
        if os.path.exists(TELEGRAM_CONFIG_FILE):
            with open(TELEGRAM_CONFIG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                config.update(raw)
    except Exception as e:
        print("Telegram config error:", e)
    return config


def telegram_ready(config=None):
    config = config or load_telegram_config()
    return bool(
        config.get("enabled")
        and str(config.get("bot_token") or "").strip()
        and str(config.get("chat_id") or "").strip()
    )


def _alert_to_telegram(m):
    """Pipeline subscriber: every "alert" (unknown/known faces and plates, casing, unusual activity) goes to Telegram."""
    queue_telegram_alert(m.get("alert") or "alert", m.get("text") or "", m.get("key") or m.get("text") or "",
                         snapshot_bytes=m.get("snapshot"), buttons=m.get("buttons"))


PIPELINE.subscribe("alert", _alert_to_telegram)


# Settings → "Telegram: intruder warnings only" (on by default): Telegram gets only warnings that an intruder was
# detected (unknown person or vehicle, a confirmed intrusion, an unknown drone), questions that need an answer, and
# replies to what you ask the bot. Everything else (known faces and plates, drone, route and patrol notices, reports,
# dock and system notices) stays on the dashboard and in the logs.
INTRUDER_ALERT_KINDS = {"unknown_face", "unknown_vehicle", "verified_alarm"}
_tg_reply = threading.local()  # set while answering a message or button press from the owner's chat


def telegram_intruders_only():
    try:
        return bool(_load_customer_settings().get("telegram_intruders_only", True))
    except Exception:
        return True


def _telegram_allowed(warning=False, question=False):
    return warning or question or getattr(_tg_reply, "on", False) or not telegram_intruders_only()


def queue_telegram_alert(kind, text, key, snapshot_bytes=None, buttons=None):
    if not _telegram_allowed(warning=kind in INTRUDER_ALERT_KINDS):
        return False
    config = load_telegram_config()
    if not telegram_ready(config):
        return False
    if time.time() < float(assistant_state.get("muted_until") or 0) and kind in ("unknown_face", "unknown_vehicle", "known_face", "known_vehicle"):
        return False

    setting_name = {
        "known_face": "known_face",
        "unknown_face": "unknown_face",
        "known_vehicle": "known_vehicle",
        "unknown_vehicle": "unknown_vehicle",
    }.get(kind)
    if setting_name and not bool(config.get(setting_name, True)):
        return False

    try:
        cooldown = max(0, int(config.get("cooldown_seconds", 60)))
    except Exception:
        cooldown = 60

    now = time.time()
    with telegram_lock:
        last = telegram_last_sent.get(key, 0)
        if now - last < cooldown:
            return False
        telegram_last_sent[key] = now

    if snapshot_bytes is None:
        snapshot_bytes = _snapshot_bytes()

    telegram_queue.put({
        "text": str(text),
        "snapshot": snapshot_bytes,
        "buttons": buttons,
    })
    return True


def telegram_worker():
    while True:
        item = telegram_queue.get()
        try:
            config = load_telegram_config()
            if not telegram_ready(config):
                continue

            token = str(config.get("bot_token")).strip()
            chat_id = str(config.get("chat_id")).strip()
            base = f"https://api.telegram.org/bot{token}"
            text = str(item.get("text") or "Security event")
            snapshot = item.get("snapshot")
            extra = {}
            if item.get("buttons"):
                extra["reply_markup"] = json.dumps({"inline_keyboard": item["buttons"]})

            if snapshot:
                response = requests.post(
                    base + "/sendPhoto",
                    data={"chat_id": chat_id, "caption": text[:1000], **extra},
                    files={"photo": ("security_event.jpg", snapshot, "image/jpeg")},
                    timeout=15,
                )
            else:
                response = requests.post(
                    base + "/sendMessage",
                    data={"chat_id": chat_id, "text": text[:4000], **extra},
                    timeout=15,
                )

            if not response.ok:
                print("Telegram send error:", response.status_code, response.text[:300])
        except Exception as e:
            print("Telegram worker error:", e)
        finally:
            telegram_queue.task_done()


threading.Thread(target=telegram_worker, daemon=True).start()


# ============================================================
# FACE ENROLLMENT STATE
# ============================================================

enroll_lock = threading.Lock()

enrollment = {
    "running": False,
    "cancel": False,
    "name": "",
    "source": "camera",
    "stage": "READY",
    "message": "Ready for biometric enrollment.",
    "progress": 0,
    "sample": 0,
    "success": False,
    "error": "",
}


ENROLL_STEPS = [
    "CENTER FACE",
    "TURN SLIGHTLY LEFT",
    "TURN SLIGHTLY RIGHT",
]


# ============================================================
# FACE DETECTOR
# ============================================================

face_detector = cv2.CascadeClassifier(
    cv2.data.haarcascades
    + "haarcascade_frontalface_default.xml"
)


# ============================================================
# HELPERS
# ============================================================

# Cache the known-vehicle registry so every drone LPR hit does not reopen and
# parse known_plates.json. The cache automatically refreshes when the file changes.
_plate_cache_lock = threading.Lock()
_plate_cache_mtime = None
_plate_cache_data = {}

def load_known_plates():
    global _plate_cache_mtime, _plate_cache_data

    try:
        mtime = os.path.getmtime(PLATE_FILE) if os.path.exists(PLATE_FILE) else None
    except Exception:
        mtime = None

    with _plate_cache_lock:
        if mtime == _plate_cache_mtime:
            return dict(_plate_cache_data)

    if mtime is None:
        data = {}
    else:
        try:
            with open(PLATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            data = loaded if isinstance(loaded, dict) else {}
        except Exception as e:
            print("Known plate file error:", e)
            data = {}

    with _plate_cache_lock:
        _plate_cache_mtime = mtime
        _plate_cache_data = dict(data)

    return dict(data)

def save_known_plates(data):
    global _plate_cache_mtime, _plate_cache_data
    os.makedirs(
        os.path.dirname(PLATE_FILE),
        exist_ok=True
    )

    with open(
        PLATE_FILE,
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(
            data,
            f,
            indent=2
        )

    # Make the next read refresh immediately.
    with _plate_cache_lock:
        _plate_cache_mtime = None
        _plate_cache_data = dict(data) if isinstance(data, dict) else {}


def is_unknown(value):
    if not value:
        return True

    return str(value).strip().lower() in {
        "unknown",
        "unknown face",
        "unknown_face",
        "unknown vehicle",
        "unknown_vehicle",
        "unrecognized",
        "unrecognised",
        "none",
    }


def clean_name(value):
    return (
        str(value)
        .replace("_", " ")
        .strip()
        .title()
    )


def normalize_known_plate_lookup(data):
    """Accept both {PLATE: vehicle} and Frigate {vehicle: [plates]} formats."""
    lookup = {}
    if not isinstance(data, dict):
        return lookup
    for key, value in data.items():
        if isinstance(value, str):
            lookup[str(key).replace(" ", "").upper()] = value
        elif isinstance(value, (list, tuple)):
            for plate in value:
                lookup[str(plate).replace(" ", "").upper()] = str(key)
    return lookup


def payload_camera(data):
    if not isinstance(data, dict):
        return ""
    camera = data.get("camera")
    if camera:
        return str(camera)
    for key in ("after", "before", "event", "data"):
        nested = data.get(key)
        if isinstance(nested, dict) and nested.get("camera"):
            return str(nested.get("camera"))
    return ""


def payload_box(data):
    """Return [x1,y1,x2,y2] when a Frigate payload exposes a bounding box."""
    if not isinstance(data, dict):
        return None
    for key in ("box", "bbox", "bounding_box"):
        value = data.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 4:
            try:
                return [int(float(v)) for v in value]
            except Exception:
                pass
    for key in ("after", "event", "data"):
        nested = data.get(key)
        box = payload_box(nested) if isinstance(nested, dict) else None
        if box:
            return box
    return None


def _overlay_key(prefix, object_id="", label=""):
    object_id = str(object_id or "").strip()
    if object_id:
        return object_id
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(label or "")).strip("_")
    return f"{prefix}:{safe or 'latest'}"


def _tracked_box(store, object_id):
    object_id = str(object_id or "").strip()
    if not object_id:
        return None
    item = store.get(object_id)
    if not isinstance(item, dict):
        return None
    if time.time() - float(item.get("updated_at", 0)) > MULTI_TARGET_TTL:
        store.pop(object_id, None)
        return None
    return item.get("box")


def set_face_overlay(known, label, box=None, object_id="", preserve_identity=False):
    global face_overlay
    key = _overlay_key("face", object_id, label)
    with overlay_lock:
        if box is None:
            box = _tracked_box(tracked_person_boxes, object_id)
        if box is None and time.time() < recent_person_box_until:
            box = recent_person_box

        # Generic tracker updates only move the box; they must not reset a
        # recognized (or flagged unknown) face back to "PERSON".
        existing = face_overlays.get(key)
        if preserve_identity and existing and existing.get("label") not in (None, "", "PERSON"):
            known, label = existing.get("known"), existing.get("label")

        item = {
            "active_until": time.time() + OVERLAY_SECONDS,
            "updated_at": time.time(),
            "object_id": str(object_id or ""),
            "known": bool(known),
            "label": str(label or ("KNOWN FACE" if known else "UNKNOWN FACE")),
            "box": box,
        }
        face_overlays[key] = item
        face_overlay = dict(item)


def set_plate_overlay(known, label, plate, box=None, object_id="", preserve_identity=False):
    global plate_overlay
    key = _overlay_key("vehicle", object_id, plate or label)
    with overlay_lock:
        if box is None:
            box = _tracked_box(tracked_vehicle_boxes, object_id)
        if box is None and time.time() < recent_vehicle_box_until:
            box = recent_vehicle_box

        existing = plate_overlays.get(key)
        if preserve_identity and existing and existing.get("plate"):
            known, label, plate = existing.get("known"), existing.get("label"), existing.get("plate")

        item = {
            "active_until": time.time() + OVERLAY_SECONDS,
            "updated_at": time.time(),
            "object_id": str(object_id or ""),
            "known": bool(known),
            "label": str(label or ("KNOWN VEHICLE" if known else "UNKNOWN VEHICLE")),
            "plate": str(plate or ""),
            "box": box,
        }
        plate_overlays[key] = item
        plate_overlay = dict(item)


def active_overlay_snapshot():
    now = time.time()
    with overlay_lock:
        for key in list(face_overlays):
            if now >= float(face_overlays[key].get("active_until", 0)):
                face_overlays.pop(key, None)
        for key in list(plate_overlays):
            if now >= float(plate_overlays[key].get("active_until", 0)):
                plate_overlays.pop(key, None)

        faces = [dict(v) for v in face_overlays.values()]
        vehicles = [dict(v) for v in plate_overlays.values()]

    faces.sort(key=lambda x: float(x.get("updated_at", 0)), reverse=True)
    vehicles.sort(key=lambda x: float(x.get("updated_at", 0)), reverse=True)
    return faces, vehicles


def update_drone_overlay(data, known=None, identity_label=None, plate="", preserve_identity=False):
    """Maintain every detected drone person/vehicle, not just the guidance target."""
    if not isinstance(data, dict):
        return

    after = data.get("after") if isinstance(data.get("after"), dict) else data
    label = str(after.get("label") or data.get("type") or "object").lower()
    if label not in {"person", "car", "motorcycle", "truck", "bus", "face", "lpr"}:
        return

    object_id = payload_object_id(after) or payload_object_id(data) or ""
    box = payload_box(after) or payload_box(data)
    key = _overlay_key("drone", object_id, plate or identity_label or label)

    with drone_overlay_lock:
        previous = dict(drone_overlays.get(key, {}))
        if preserve_identity and (previous.get("known") or previous.get("plate")):
            known, identity_label = None, None
        known_value = previous.get("known", False) if known is None else bool(known)
        display = identity_label or previous.get("label") or label.replace("_", " ").upper()
        if label in {"face", "person"}:
            object_type = "person"
        else:
            object_type = "vehicle"

        drone_overlays[key] = {
            "object_id": str(object_id or ""),
            "type": object_type,
            "known": known_value,
            "label": str(display),
            "plate": str(plate or previous.get("plate") or ""),
            "box": box or previous.get("box"),
            "updated_at": time.time(),
        }


def drone_overlay_snapshot():
    now = time.time()
    with drone_overlay_lock:
        for key in list(drone_overlays):
            if now - float(drone_overlays[key].get("updated_at", 0)) > DRONE_MULTI_TARGET_TTL:
                drone_overlays.pop(key, None)
        items = [dict(v) for v in drone_overlays.values()]
    items.sort(key=lambda x: float(x.get("updated_at", 0)), reverse=True)
    return items


# ============================================================
# UNKNOWN EVENT CAPTURE
# ============================================================

def payload_object_id(data):
    """Best-effort extraction of Frigate's tracked object/event ID."""
    if not isinstance(data, dict):
        return ""
    for key in ("id", "object_id", "event_id"):
        value = data.get(key)
        if value not in (None, ""):
            return str(value)
    for key in ("after", "before", "event", "data"):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = payload_object_id(nested)
            if value:
                return value
    return ""


def _prune_unknown_tracking(now=None):
    now = now or time.time()
    with unknown_event_lock:
        for store in (seen_unknown_events, recognized_person_ids):
            stale = [key for key, ts in store.items() if now - ts > UNKNOWN_EVENT_ID_TTL]
            for key in stale:
                store.pop(key, None)
        stale_pending = [
            key for key, item in pending_unknown_people.items()
            if now - float(item.get("created", now)) > UNKNOWN_EVENT_ID_TTL
        ]
        for key in stale_pending:
            pending_unknown_people.pop(key, None)


def _snapshot_bytes():
    with jpeg_lock:
        if latest_jpeg:
            return bytes(latest_jpeg)
    # Local reader idle: take Frigate's latest frame, with detection boxes drawn.
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/{CAMERA_NAME}/latest.jpg",
                         params={"bbox": 1, "h": 720}, timeout=3)
        if r.ok and r.content[:2] == b"\xff\xd8":
            return r.content
    except Exception as e:
        print("Frigate snapshot error:", e)
    return None


def save_unknown_event(event_type, name, identifier="", object_id="", snapshot_bytes=None):
    """Save one unknown event and suppress repeats for the same tracked object."""
    now = time.time()
    _prune_unknown_tracking(now)
    event_type = str(event_type or "UNKNOWN").strip()
    name = str(name or "Unknown").strip()
    identifier = str(identifier or "").strip()
    object_id = str(object_id or "").strip()

    if object_id:
        dedupe_key = f"{event_type}:id:{object_id}"
        dedupe_window = UNKNOWN_EVENT_ID_TTL
    else:
        fallback = identifier or name
        dedupe_key = f"{event_type}:fallback:{fallback.lower()}"
        dedupe_window = UNKNOWN_EVENT_COOLDOWN

    with unknown_event_lock:
        last_saved = seen_unknown_events.get(dedupe_key, 0)
        if now - last_saved < dedupe_window:
            return False
        seen_unknown_events[dedupe_key] = now

    os.makedirs(EVENT_FOLDER, exist_ok=True)
    dt = time.localtime(now)
    date_text = time.strftime("%Y-%m-%d", dt)
    time_text = time.strftime("%H:%M:%S", dt)
    stamp = time.strftime("%Y%m%d_%H%M%S", dt)
    safe_kind = "".join(ch if ch.isalnum() else "_" for ch in event_type.lower()).strip("_") or "unknown"
    suffix = object_id[-8:] if object_id else str(int(now * 1000))[-8:]
    filename = f"{safe_kind}_{stamp}_{suffix}.jpg"
    snapshot_path = os.path.join(EVENT_FOLDER, filename)

    if snapshot_bytes is None:
        snapshot_bytes = _snapshot_bytes()
    if snapshot_bytes:
        try:
            with open(snapshot_path, "wb") as f:
                f.write(snapshot_bytes)
        except Exception as e:
            print("Unknown event snapshot error:", e)
            snapshot_path = ""
    else:
        snapshot_path = ""

    row = {
        "Date": date_text,
        "Time": time_text,
        "Type": event_type,
        "Name": name,
        "Identifier": identifier,
        "Camera": CAMERA_NAME,
        "Snapshot": snapshot_path,
    }
    try:
        event_id = STORE.add_event_row(row)
        PIPELINE.publish("event", camera=CAMERA_NAME, type=event_type, name=name, identifier=identifier,
                         snapshot=snapshot_path, event_id=event_id)
        print(f"Saved unknown event: {event_type} {identifier or name}")

        # Unknown alerts are queued only after the event was actually saved,
        # so the existing object-ID de-duplication also prevents Telegram spam.
        if event_type.upper() == "UNKNOWN FACE":
            PIPELINE.publish(
                "alert", alert="unknown_face", camera=CAMERA_NAME,
                text=f"⚠️ UNKNOWN PERSON detected at {CAMERA_NAME}\n{date_text} {time_text}",
                key=f"unknown_face:{object_id or identifier or name}",
                snapshot=snapshot_bytes, buttons=alert_buttons(CAMERA_NAME),
            )
        elif event_type.upper() in {"UNKNOWN PLATE", "UNKNOWN VEHICLE"}:
            plate_text = identifier or "Plate unavailable"
            PIPELINE.publish(
                "alert", alert="unknown_vehicle", camera=CAMERA_NAME,
                text=f"⚠️ UNKNOWN VEHICLE detected at {CAMERA_NAME}\nPlate: {plate_text}\n{date_text} {time_text}",
                key=f"unknown_vehicle:{object_id or plate_text}",
                snapshot=snapshot_bytes, buttons=alert_buttons(CAMERA_NAME),
            )

        return True
    except Exception as e:
        print("Unknown event log error:", e)
        return False


def mark_person_recognized(object_id=""):
    object_id = str(object_id or "").strip()
    if not object_id:
        return
    with unknown_event_lock:
        recognized_person_ids[object_id] = time.time()
        pending_unknown_people.pop(object_id, None)


face_attempts = {}  # object_id -> failed face-recognition attempts seen over MQTT


def record_face_attempt(object_id):
    """A face was seen but not matched. Counted, not saved: Frigate keeps trying."""
    object_id = str(object_id or "").strip()
    if object_id:
        with unknown_event_lock:
            face_attempts[object_id] = face_attempts.get(object_id, 0) + 1


def person_left(object_id):
    """Frigate ended this person's event: decide on the unknown-face question now."""
    object_id = str(object_id or "").strip()
    with unknown_event_lock:
        item = pending_unknown_people.get(object_id)
        if item:
            item["ended"] = True
            item["due"] = time.time()


def frigate_sub_label(object_id):
    """The name Frigate finally assigned to this person, if any."""
    try:
        ev = requests.get(f"{FRIGATE_API_URL}/api/events/{object_id}", timeout=3).json()
        sub = ev.get("sub_label")
        if isinstance(sub, (list, tuple)):
            sub = sub[0] if sub else None
        return None if is_unknown(sub) else str(sub)
    except Exception:
        return None


def queue_unknown_person(object_id, box=None):
    object_id = str(object_id or "").strip()
    if not object_id:
        return
    now = time.time()
    with unknown_event_lock:
        if object_id in recognized_person_ids or object_id in pending_unknown_people:
            return
        if f"UNKNOWN FACE:id:{object_id}" in seen_unknown_events:
            return
        pending_unknown_people[object_id] = {
            "created": now,
            "due": now + UNKNOWN_FACE_WAIT_SECONDS,
            "box": box,
        }


def unknown_person_worker():
    global unknown_face_until
    while True:
        try:
            now = time.time()
            due = []
            with unknown_event_lock:
                for object_id, item in list(pending_unknown_people.items()):
                    if now >= float(item.get("due", now + 1)):
                        due.append((object_id, dict(item)))
                        pending_unknown_people.pop(object_id, None)
            for object_id, item in due:
                with unknown_event_lock:
                    if object_id in recognized_person_ids:
                        face_attempts.pop(object_id, None)
                        continue
                    attempts = face_attempts.get(object_id, 0)
                age = now - float(item.get("created", now))
                ended = bool(item.get("ended"))
                # Unknown only when Frigate saw the face and kept failing to match it:
                # when the person leaves, after enough attempts, or after a long stay.
                if attempts == 0:
                    decide = None if (ended or age >= UNKNOWN_FACE_MAX_SECONDS) else "wait"
                elif ended or age >= UNKNOWN_FACE_MAX_SECONDS or (attempts >= UNKNOWN_FACE_MIN_ATTEMPTS and age >= 60):
                    decide = "unknown"
                else:
                    decide = "wait"
                if decide == "wait":
                    item["due"] = now + 10
                    with unknown_event_lock:
                        if object_id not in recognized_person_ids:
                            pending_unknown_people[object_id] = item
                    continue
                with unknown_event_lock:
                    face_attempts.pop(object_id, None)
                if decide is None:
                    continue  # no face ever seen (back turned, too far): not an unknown face
                name = frigate_sub_label(object_id)  # final check: Frigate may have matched late
                if name:
                    mark_person_recognized(object_id)
                    continue
                with state_lock:
                    unknown_face_until = time.time() + DISPLAY_SECONDS
                set_face_overlay(False, "UNKNOWN FACE", item.get("box"), object_id=object_id)
                detection_beep("unknown_person_" + object_id, False)
                warning_sound()
                save_unknown_event(
                    "UNKNOWN FACE",
                    "Unknown Person",
                    identifier=object_id,
                    object_id=object_id,
                )
            _prune_unknown_tracking(now)
        except Exception as e:
            print("Unknown person worker error:", e)
        time.sleep(0.5)


threading.Thread(target=unknown_person_worker, daemon=True).start()


# Event snapshots and history are pruned after this many days (0 keeps everything).
EVENT_RETENTION_DAYS = int(os.environ.get("AI_SECURITY_EVENT_RETENTION_DAYS", "30"))


def prune_old_events(days=None, now=None):
    """Delete event snapshots and history rows older than the retention period."""
    days = EVENT_RETENTION_DAYS if days is None else days
    if days <= 0:
        return 0, 0
    cutoff = (now or time.time()) - days * 86400
    cutoff_date = time.strftime("%Y-%m-%d", time.localtime(cutoff))
    removed_files = 0
    # Whole days, as before: everything from the cutoff day on is kept.
    removed_rows = STORE.prune_events(time.mktime(time.strptime(cutoff_date, "%Y-%m-%d")))
    if os.path.isdir(EVENT_FOLDER):
        for name in os.listdir(EVENT_FOLDER):
            path = os.path.join(EVENT_FOLDER, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed_files += 1
            except OSError:
                pass
    if removed_rows or removed_files:
        print(f"Event retention: removed {removed_rows} history rows and {removed_files} snapshots older than {days} days")
    return removed_rows, removed_files


def event_retention_worker():
    while True:
        try:
            prune_old_events()
            audit.prune(STORE)
            INCIDENTS.close_stale()
            if EVENT_RETENTION_DAYS > 0:
                INCIDENTS.prune(time.time() - EVENT_RETENTION_DAYS * 86400)
        except Exception as e:
            print("Event retention error:", e)
        time.sleep(6 * 3600)


threading.Thread(target=event_retention_worker, daemon=True).start()


# ============================================================
# AUDIO
# ============================================================

def speak(text, key):
    now = time.time()

    if (
        now
        - last_spoken.get(key, 0)
        < SPEECH_COOLDOWN
    ):
        return

    last_spoken[key] = now

    audio_queue.put(
        ("speech", text)
    )


def warning_sound():
    global last_unknown_alert

    now = time.time()

    if (
        now
        - last_unknown_alert
        < UNKNOWN_COOLDOWN
    ):
        return

    last_unknown_alert = now

    audio_queue.put(
        ("alert", None)
    )


def detection_beep(key, known):
    now = time.time()
    if now - last_detection_beep.get(key, 0) < BEEP_COOLDOWN:
        return
    last_detection_beep[key] = now
    audio_queue.put(("known_beep" if known else "unknown_beep", None))


def audio_worker():
    try:
        engine = pyttsx3.init()

        voices = engine.getProperty(
            "voices"
        )

        for voice in voices:
            info = (
                str(voice.name)
                + " "
                + str(voice.id)
            ).lower()

            if (
                "zira" in info
                or "aria" in info
                or "female" in info
            ):
                engine.setProperty(
                    "voice",
                    voice.id
                )
                break

        engine.setProperty(
            "rate",
            165
        )

        engine.setProperty(
            "volume",
            1.0
        )

    except Exception as e:
        print(
            "Voice error:",
            e
        )

        engine = None

    while True:
        action, text = (
            audio_queue.get()
        )

        try:
            if (
                action == "speech"
                and engine
            ):
                engine.say(text)

                engine.runAndWait()

            elif action == "alert":
                winsound.Beep(1000, 160)
                time.sleep(0.08)
                winsound.Beep(700, 220)

            elif action == "known_beep":
                winsound.Beep(1350, 100)
                time.sleep(0.05)
                winsound.Beep(1700, 120)

            elif action == "unknown_beep":
                winsound.Beep(900, 140)
                time.sleep(0.05)
                winsound.Beep(650, 180)

        except Exception as e:
            print(
                "Audio error:",
                e
            )

        finally:
            audio_queue.task_done()


threading.Thread(
    target=audio_worker,
    daemon=True
).start()


# ============================================================
# CAMERA
# ============================================================

# The browser plays the live view straight from Frigate's go2rtc relay, so the dashboard
# only decodes the camera itself when something needs frames here: an MJPEG fallback
# viewer, face enrollment, or a short on-demand request. Decoding the stream full-time
# in Python cost ~15-20% of the PC and lagged ~1 s behind.
FRIGATE_API_URL = os.environ.get("AI_SECURITY_FRIGATE_API", "http://127.0.0.1:5000")
GO2RTC_URL = os.environ.get("AI_SECURITY_GO2RTC_URL", "http://127.0.0.1:1984")
live_viewers = 0
live_viewers_lock = threading.Lock()
frame_demand_until = 0.0
_frigate_online_cache = {}


def request_frames(seconds=8.0):
    """Ask the camera reader to run for at least `seconds`."""
    global frame_demand_until
    frame_demand_until = max(frame_demand_until, time.time() + seconds)


def frames_wanted():
    return live_viewers > 0 or bool(enrollment.get("running")) or time.time() < frame_demand_until


def frigate_camera_online(camera=None):
    """Camera status from Frigate (cached 5 s per camera), used while the local reader is idle."""
    camera = camera or CAMERA_NAME
    now = time.time()
    cached = _frigate_online_cache.get(camera)
    if cached and now - cached[0] < 5:
        return cached[1]
    online = False
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=2).json()
        online = float(((stats.get("cameras") or {}).get(camera) or {}).get("camera_fps") or 0) > 0
    except Exception:
        pass
    _frigate_online_cache[camera] = (now, online)
    return online


def camera_worker():
    global latest_frame
    global camera_connected

    cap = None

    while True:
        try:
            # Close the local RTSP reader while Camera AI is disabled or nothing needs frames.
            if not camera_enabled_runtime or not frames_wanted():
                camera_connected = bool(camera_enabled_runtime and frigate_camera_online())
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                with frame_lock:
                    latest_frame = None
                with jpeg_lock:
                    global latest_jpeg
                    latest_jpeg = None
                time.sleep(0.5)
                continue

            if (
                cap is None
                or not cap.isOpened()
            ):
                camera_connected = False

                print(
                    "Connecting dashboard camera..."
                )

                cap = cv2.VideoCapture(
                    STREAM
                )

                try:
                    cap.set(
                        cv2.CAP_PROP_BUFFERSIZE,
                        1
                    )
                except Exception:
                    pass

                time.sleep(1)

            ret, frame = cap.read()

            if not ret:
                camera_connected = False

                try:
                    cap.release()
                except Exception:
                    pass

                cap = None

                time.sleep(2)

                continue

            camera_connected = True

            with frame_lock:
                latest_frame = frame

        except Exception as e:
            camera_connected = False

            print(
                "Camera error:",
                e
            )

            try:
                cap.release()
            except Exception:
                pass

            cap = None

            time.sleep(2)


def encoder_worker():
    global latest_jpeg

    delay = (
        1.0
        / MAIN_STREAM_FPS
    )

    while True:
        started = time.time()

        frame = None

        with frame_lock:
            if latest_frame is not None:
                frame = (
                    latest_frame.copy()
                )

        if frame is not None:
            # Draw temporary detection cadres. Green = known, orange = unknown.
            now = time.time()
            face_states, plate_states = active_overlay_snapshot()

            def draw_detection_box(img, box, label, known, fallback_face=False):
                color = (0, 220, 80) if known else (0, 165, 255)  # BGR green / orange
                h, w = img.shape[:2]
                chosen = box

                # For face events, prefer a real local face box so the cadre surrounds the face.
                if fallback_face:
                    try:
                        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                        faces = face_detector.detectMultiScale(
                            gray, scaleFactor=1.12, minNeighbors=6, minSize=(70, 70)
                        )
                        if len(faces):
                            x, y, fw, fh = max(faces, key=lambda r: r[2] * r[3])
                            chosen = [x, y, x + fw, y + fh]
                    except Exception:
                        pass

                if chosen and len(chosen) == 4:
                    x1, y1, x2, y2 = [int(v) for v in chosen]
                    x1, x2 = max(0, min(w - 1, x1)), max(0, min(w - 1, x2))
                    y1, y2 = max(0, min(h - 1, y1)), max(0, min(h - 1, y2))
                    if x2 <= x1 or y2 <= y1:
                        chosen = None

                # If Frigate did not provide a useful box, show a clear alert cadre around the feed.
                if not chosen:
                    x1, y1, x2, y2 = 18, 18, w - 18, h - 18

                cv2.rectangle(img, (x1, y1), (x2, y2), color, 3)
                text = str(label or "DETECTED")
                (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.65, 2)
                ty = max(th + 12, y1)
                cv2.rectangle(img, (x1, ty - th - 12), (min(w - 1, x1 + tw + 16), ty + 5), color, -1)
                cv2.putText(img, text, (x1 + 7, ty - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 2, cv2.LINE_AA)

            # Draw every active person/face simultaneously.
            # If only one face is active and Frigate did not provide a box,
            # retain the local Haar fallback used by the earlier working build.
            for face_state in face_states:
                draw_detection_box(
                    frame,
                    face_state.get("box"),
                    face_state.get("label"),
                    face_state.get("known", False),
                    fallback_face=(len(face_states) == 1 and not face_state.get("box")),
                )

            # Draw every active vehicle simultaneously.
            for plate_state in plate_states:
                plate_label = plate_state.get("label", "VEHICLE")
                if plate_state.get("plate"):
                    plate_label += " | " + plate_state.get("plate")
                draw_detection_box(
                    frame,
                    plate_state.get("box"),
                    plate_label,
                    plate_state.get("known", False),
                    fallback_face=False,
                )

            ok, buffer = cv2.imencode(
                ".jpg",
                frame,
                [
                    int(
                        cv2.IMWRITE_JPEG_QUALITY
                    ),
                    JPEG_QUALITY,
                ]
            )

            if ok:
                with jpeg_lock:
                    latest_jpeg = (
                        buffer.tobytes()
                    )

        remaining = (
            delay
            - (
                time.time()
                - started
            )
        )

        if remaining > 0:
            time.sleep(
                remaining
            )


threading.Thread(
    target=camera_worker,
    daemon=True
).start()

threading.Thread(
    target=encoder_worker,
    daemon=True
).start()


# ============================================================
# DRONE DASHBOARD VIDEO
# ============================================================

drone_viewers = 0
drone_viewers_lock = threading.Lock()


def drone_frames_wanted():
    """The browser plays the drone from the go2rtc relay; decode it here only for the
    MJPEG fallback viewer or drone face enrollment."""
    return drone_viewers > 0 or (bool(enrollment.get("running")) and enrollment.get("source") == "drone")


def drone_video_online():
    """Is the drone publishing? Checked without opening a stream: Frigate's drone camera
    fps while Drone AI is on, otherwise a quick look at the go2rtc relay."""
    if frigate_camera_online(DRONE_CAMERA_NAME):
        return True
    try:
        info = requests.get(f"{GO2RTC_URL}/api/streams", params={"src": DRONE_CAMERA_NAME}, timeout=2).json()
        return any(p.get("medias") for p in (info.get("producers") or []))
    except Exception:
        return False


def drone_camera_worker():
    global drone_latest_frame, drone_source_connected
    cap = None
    while True:
        try:
            # V10.8: do not probe the RTSP drone path while Drone runtime is OFF.
            # V11.1: and only decode here when something on this PC needs the frames.
            if not drone_enabled_runtime or not drone_frames_wanted():
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                with drone_frame_lock:
                    drone_latest_frame = None
                drone_source_connected = bool(drone_enabled_runtime and drone_video_online())
                time.sleep(2.0)
                continue
                print("Connecting dashboard drone camera...")
                # V8: use TCP because the MediaMTX service is configured for TCP RTSP transport.
                # This targets latency at the source rather than merely increasing UI FPS.
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = DRONE_FFMPEG_CAPTURE_OPTIONS
                try:
                    cap = cv2.VideoCapture(DRONE_STREAM, cv2.CAP_FFMPEG)
                except Exception:
                    cap = cv2.VideoCapture(DRONE_STREAM)
                try:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
                        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 2000)
                    if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
                        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 1500)
                except Exception:
                    pass
                # Very short settle time: avoid intentionally adding visible delay.
                time.sleep(0.03)

            ret, frame = cap.read()
            if not ret:
                try:
                    cap.release()
                except Exception:
                    pass
                cap = None
                with drone_frame_lock:
                    drone_latest_frame = None
                drone_source_connected = False
                # Retry quickly after a dropped drone frame without affecting other workers.
                time.sleep(0.12)
                continue

            with drone_frame_lock:
                drone_latest_frame = frame
            drone_source_connected = True

        except Exception as e:
            print("Drone camera error:", e)
            try:
                if cap is not None:
                    cap.release()
            except Exception:
                pass
            cap = None
            drone_source_connected = False
            time.sleep(0.25)


def drone_encoder_worker():
    global drone_latest_jpeg
    # Drone-only low-latency display. 12 FPS reduces browser/JPEG CPU so the system
    # can spend more time on Frigate face/LPR inference while keeping the newest frame.
    delay = 1.0 / DRONE_STREAM_FPS
    while True:
        started = time.time()
        frame = None
        with drone_frame_lock:
            if drone_latest_frame is not None:
                frame = drone_latest_frame.copy()

        if frame is not None:
            # Draw every Frigate-detected drone person/vehicle.
            # Green = recognized/known. Orange = detected but not yet identified.
            state = drone_tracking_snapshot()
            targets = drone_overlay_snapshot()
            h, w = frame.shape[:2]

            for target in targets:
                box = target.get("box")
                if not box or len(box) != 4:
                    continue

                try:
                    x1, y1, x2, y2 = [int(float(v)) for v in box]
                    sx = w / float(DRONE_FRAME_WIDTH)
                    sy = h / float(DRONE_FRAME_HEIGHT)
                    x1, x2 = int(x1 * sx), int(x2 * sx)
                    y1, y2 = int(y1 * sy), int(y2 * sy)
                    x1, x2 = max(0, min(w - 1, x1)), max(0, min(w - 1, x2))
                    y1, y2 = max(0, min(h - 1, y1)), max(0, min(h - 1, y2))
                    if x2 <= x1 or y2 <= y1:
                        continue

                    color = (0, 220, 80) if target.get("known") else (0, 165, 255)
                    label = str(target.get("label") or target.get("type") or "TARGET")
                    if target.get("plate"):
                        label += " | " + str(target.get("plate"))

                    # Tracking-assist direction is only appended to the selected
                    # primary target; all other detected targets remain visible.
                    if (
                        state.get("enabled")
                        and state.get("active")
                        and str(state.get("object_id") or "")
                        and str(state.get("object_id") or "") == str(target.get("object_id") or "")
                    ):
                        label += " • " + str(state.get("direction") or "")

                    cv2.rectangle(frame, (x1, y1), (x2, y2), color, 3)
                    cv2.putText(
                        frame,
                        label,
                        (x1, max(24, y1 - 9)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.65,
                        color,
                        2,
                        cv2.LINE_AA,
                    )
                except Exception:
                    pass

            ok, buffer = cv2.imencode(
                ".jpg", frame,
                [int(cv2.IMWRITE_JPEG_QUALITY), DRONE_JPEG_QUALITY]
            )
            if ok:
                with drone_jpeg_lock:
                    drone_latest_jpeg = buffer.tobytes()
        else:
            with drone_jpeg_lock:
                drone_latest_jpeg = None

        remaining = delay - (time.time() - started)
        if remaining > 0:
            time.sleep(remaining)


def generate_drone_frames():
    # MJPEG fallback / enrollment preview: keeps the local drone reader running while open.
    global drone_viewers
    with drone_viewers_lock:
        drone_viewers += 1
    try:
        last_sent = None
        while True:
            jpg = None
            with drone_jpeg_lock:
                if drone_latest_jpeg is not None:
                    jpg = drone_latest_jpeg
            if jpg is None or jpg is last_sent:
                # Only send newly encoded frames. Re-sending the same JPEG every few ms
                # floods the socket, and the browser-side buffering adds latency.
                time.sleep(0.005)
                continue
            last_sent = jpg
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Cache-Control: no-cache, no-store, must-revalidate\r\n"
                b"Pragma: no-cache\r\n"
                b"Expires: 0\r\n\r\n" + jpg + b"\r\n"
            )
    finally:
        with drone_viewers_lock:
            drone_viewers -= 1


threading.Thread(target=drone_camera_worker, daemon=True).start()
threading.Thread(target=drone_encoder_worker, daemon=True).start()


# ============================================================
# DRONE TRACKING ASSIST (VISUAL / MANUAL GUIDANCE ONLY)
# ============================================================

def _drone_direction(box, frame_width=DRONE_FRAME_WIDTH, frame_height=DRONE_FRAME_HEIGHT):
    if not box or len(box) != 4:
        return "TARGET DETECTED"
    x1, y1, x2, y2 = [float(v) for v in box]
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    fw, fh = max(float(frame_width or DRONE_FRAME_WIDTH), 1.0), max(float(frame_height or DRONE_FRAME_HEIGHT), 1.0)
    dx, dy = (cx - fw / 2.0) / (fw / 2.0), (cy - fh / 2.0) / (fh / 2.0)
    dead = 0.16
    horiz = "LEFT" if dx < -dead else ("RIGHT" if dx > dead else "")
    vert = "UP" if dy < -dead else ("DOWN" if dy > dead else "")
    if not horiz and not vert:
        return "CENTERED"
    return f"{horiz} + {vert}" if horiz and vert else (horiz or vert)

def update_drone_tracking(data, known=None, identity_label=None):
    global drone_tracking
    if not tracking_assist_enabled or not isinstance(data, dict):
        return
    after = data.get("after") if isinstance(data.get("after"), dict) else data
    label = str(after.get("label") or data.get("type") or "object").lower()
    if label not in {"person", "car", "motorcycle", "truck", "bus", "face", "lpr"}:
        return
    box = payload_box(after) or payload_box(data)
    object_id = payload_object_id(after) or payload_object_id(data) or ""
    frame_width = after.get("frame_width") or after.get("width") or DRONE_FRAME_WIDTH
    frame_height = after.get("frame_height") or after.get("height") or DRONE_FRAME_HEIGHT
    display = identity_label or label.replace("_", " ").upper()
    with drone_tracking_lock:
        existing_id = str(drone_tracking.get("object_id") or "")
        if object_id and existing_id and object_id != existing_id and time.time() - float(drone_tracking.get("updated_at", 0)) < DRONE_TRACK_TIMEOUT:
            return
        known_value = (bool(drone_tracking.get("known", False)) if known is None and object_id == existing_id else bool(known))
        drone_tracking = {
            "active": True, "object_id": str(object_id), "label": str(display),
            "known": known_value, "box": box,
            "direction": _drone_direction(box, frame_width, frame_height),
            "updated_at": time.time(),
        }

def drone_tracking_snapshot():
    with drone_tracking_lock:
        d = dict(drone_tracking)
    if time.time() - float(d.get("updated_at", 0)) > DRONE_TRACK_TIMEOUT:
        d["active"] = False
        d["direction"] = "WAITING"
    d["enabled"] = bool(tracking_assist_enabled)
    return d

# ============================================================
# MQTT
# ============================================================

def on_connect(
    client,
    userdata,
    flags,
    rc
):
    global mqtt_connected

    if rc == 0:
        mqtt_connected = True

        client.subscribe(MQTT_TOPIC)
        client.subscribe(MQTT_EVENTS_TOPIC)
        client.subscribe(DRONE_STATE_TOPIC)
        client.subscribe(CAMERA_STATE_TOPIC)

        # Re-apply sources the user stopped: Frigate starts every configured camera.
        for name in load_local_settings().get("paused_sources") or []:
            client.publish(f"frigate/{name}/enabled/set", "OFF")

        print(
            "Dashboard MQTT connected"
        )

    else:
        mqtt_connected = False


def on_disconnect(
    client,
    userdata,
    rc
):
    global mqtt_connected

    mqtt_connected = False


def on_message(
    client,
    userdata,
    msg
):
    global recognized_name
    global recognized_until

    global current_plate
    global current_vehicle
    global plate_until

    global unknown_face_until
    global unknown_vehicle_until

    global face_count
    global plate_count
    global drone_enabled_runtime
    global camera_enabled_runtime

    try:
        if msg.topic == DRONE_STATE_TOPIC:
            state = msg.payload.decode("utf-8", errors="ignore").strip().upper()
            drone_enabled_runtime = (state == "ON")
            print("Drone runtime state:", state)
            return

        if msg.topic == CAMERA_STATE_TOPIC:
            state = msg.payload.decode("utf-8", errors="ignore").strip().upper()
            camera_enabled_runtime = (state == "ON")
            print("Camera runtime state:", state)
            return

        data = json.loads(msg.payload.decode("utf-8"))

        global mqtt_message_count, last_mqtt_update, last_mqtt_at
        global recent_person_box, recent_person_box_until
        global recent_vehicle_box, recent_vehicle_box_until
        global recent_person_object_id, recent_vehicle_object_id

        camera = payload_camera(data)
        if msg.topic == MQTT_EVENTS_TOPIC and camera and (_is_drone_name(camera) or _is_dock_name(camera)) and data.get("type") in ("new", "update"):
            after_seen = data.get("after") if isinstance(data.get("after"), dict) else {}
            if after_seen.get("false_positive") is False:
                note_drone_detection(camera, str(after_seen.get("label") or "").lower(), str(after_seen.get("id") or ""))
        if camera == DRONE_CAMERA_NAME:
            if msg.topic == MQTT_EVENTS_TOPIC:
                after_obj = data.get("after") if isinstance(data.get("after"), dict) else {}
                record_object_detection(
                    "DRONE",
                    after_obj.get("label"),
                    after_obj.get("score") or after_obj.get("top_score"),
                    payload_object_id(after_obj) or payload_object_id(data),
                    payload_box(after_obj),
                )
                update_drone_overlay(data)
                update_drone_tracking(data)

                # Immediate visual feedback while Frigate finishes face/LPR recognition.
                # This does not replace Frigate recognition; it makes the drone UI react
                # as soon as the person/vehicle tracker event arrives.
                if DRONE_FAST_RECOGNITION:
                    quick_label = str(after_obj.get("label") or "").lower()
                    if quick_label == "person":
                        update_drone_overlay(
                            data,
                            known=False,
                            identity_label="SCANNING FACE...",
                            preserve_identity=True,
                        )
                    elif quick_label in {"car", "motorcycle", "truck", "bus"}:
                        update_drone_overlay(
                            data,
                            known=False,
                            identity_label="READING PLATE...",
                            preserve_identity=True,
                        )
            elif msg.topic == MQTT_TOPIC:
                update_type_for_drone = str(data.get("type") or "").lower()
                if update_type_for_drone == "face":
                    with dr_recognition_stats_lock:
                        dr_recognition_stats["last_face_at"] = time.time()
                    drone_name = data.get("name")
                    drone_known = not is_unknown(drone_name)
                    drone_label = clean_name(drone_name) if drone_known else "UNKNOWN PERSON"
                    update_drone_overlay(
                        data,
                        known=drone_known,
                        identity_label=drone_label,
                    )
                    update_drone_tracking(
                        data,
                        known=drone_known,
                        identity_label=drone_label,
                    )
                elif update_type_for_drone == "lpr":
                    with dr_recognition_stats_lock:
                        dr_recognition_stats["last_plate_at"] = time.time()
                    drone_plate = str(data.get("plate") or "").replace(" ", "").upper()
                    drone_known_plates = normalize_known_plate_lookup(load_known_plates())
                    drone_vehicle = drone_known_plates.get(drone_plate) or data.get("name")
                    drone_known = bool(drone_vehicle and not is_unknown(drone_vehicle))
                    drone_label = (
                        str(drone_vehicle).replace("_", " ")
                        if drone_known
                        else "UNKNOWN VEHICLE"
                    )
                    update_drone_overlay(
                        data,
                        known=drone_known,
                        identity_label=drone_label,
                        plate=drone_plate,
                    )
                    update_drone_tracking(
                        data,
                        known=drone_known,
                        identity_label=drone_label,
                    )
            return
        if msg.topic == MQTT_EVENTS_TOPIC and camera and not _is_drone_name(camera) and not _is_dock_name(camera) and data.get("type") in ("new", "update", "end"):
            after_t = data.get("after") if isinstance(data.get("after"), dict) else {}
            PIPELINE.publish("track", camera=camera, type=data.get("type"), object_id=str(after_t.get("id") or ""),
                             label=str(after_t.get("label") or "").lower(), box=payload_box(after_t),
                             stationary=bool(after_t.get("stationary")), false_positive=after_t.get("false_positive"))
        if msg.topic == MQTT_EVENTS_TOPIC and camera and not _is_drone_name(camera) and not _is_dock_name(camera) and data.get("type") in ("new", "update"):
            after_auto = data.get("after") if isinstance(data.get("after"), dict) else {}
            if after_auto.get("false_positive") is False:
                PIPELINE.publish("detection", camera=camera, label=str(after_auto.get("label") or "").lower(),
                                 object_id=str(after_auto.get("id") or ""), stationary=bool(after_auto.get("stationary")))
        if camera and camera != CAMERA_NAME:
            return

        mqtt_message_count += 1
        last_mqtt_at = time.time()

        # Standard Frigate events provide tracked-object boxes. Cache them so
        # face/LPR recognition updates can be drawn on the live dashboard feed.
        if msg.topic == MQTT_EVENTS_TOPIC:
            after = data.get("after") if isinstance(data.get("after"), dict) else {}
            label = str(after.get("label") or "").lower()
            box = payload_box(after)
            object_id = payload_object_id(after) or payload_object_id(data)
            record_object_detection(
                "CAMERA", label, after.get("score") or after.get("top_score"), object_id, box
            )

            if label == "person":
                if box:
                    recent_person_box = box
                    recent_person_box_until = time.time() + 10
                if object_id:
                    recent_person_object_id = object_id
                    tracked_person_boxes[object_id] = {
                        "box": box,
                        "updated_at": time.time(),
                    }
                    set_face_overlay(False, "PERSON", box, object_id=object_id, preserve_identity=True)
                    queue_unknown_person(object_id, box)
                    sub = after.get("sub_label")
                    if isinstance(sub, (list, tuple)):
                        sub = sub[0] if sub else None
                    if sub and not is_unknown(sub):
                        mark_person_recognized(object_id)  # Frigate matched the face
                    if data.get("type") == "end":
                        person_left(object_id)
                        tracked_person_boxes.pop(object_id, None)

            elif label in {"car", "motorcycle", "truck", "bus"}:
                if box:
                    recent_vehicle_box = box
                    recent_vehicle_box_until = time.time() + 10
                if object_id:
                    recent_vehicle_object_id = object_id
                    tracked_vehicle_boxes[object_id] = {
                        "box": box,
                        "updated_at": time.time(),
                    }
                    set_plate_overlay(False, label.upper(), "", box, object_id=object_id, preserve_identity=True)
                    if data.get("type") == "end":
                        tracked_vehicle_boxes.pop(object_id, None)

            return

        update_type = data.get("type")
        last_mqtt_update = str(update_type or "unknown")

        # ====================================================
        # FACE
        # ====================================================

        if update_type == "face":
            face_count += 1

            name = data.get(
                "name"
            )

            if is_unknown(name):
                # One failed attempt, not a verdict: Frigate keeps trying while the person
                # is in view. unknown_person_worker decides (and alerts) once it has its answer.
                face_object_id = payload_object_id(data) or recent_person_object_id
                record_face_attempt(face_object_id)
                queue_unknown_person(face_object_id, payload_box(data))
                set_face_overlay(False, "SCANNING FACE…", payload_box(data), object_id=face_object_id)
                return

            display_name = clean_name(
                name
            )

            with state_lock:
                recognized_name = (
                    display_name
                )

                recognized_until = (
                    time.time()
                    + DISPLAY_SECONDS
                )

                unknown_face_until = 0

            face_object_id = payload_object_id(data) or recent_person_object_id
            mark_person_recognized(face_object_id)
            set_face_overlay(True, display_name, payload_box(data), object_id=face_object_id)
            detection_beep("face_" + display_name.lower(), True)
            record_sighting("face", display_name, "", CAMERA_NAME, face_object_id)
            PIPELINE.publish(
                "alert", alert="known_face", camera=CAMERA_NAME,
                text=f"✅ {display_name} detected at {CAMERA_NAME}\n{time.strftime('%Y-%m-%d %H:%M:%S')}",
                key="known_face:" + display_name.lower(),
            )

            first_name = (
                display_name
                .split()[0]
            )

            speak(
                (
                    f"Welcome, {first_name}. "
                    "Identity verified."
                ),
                (
                    "face_"
                    + display_name.lower()
                ),
            )

        # ====================================================
        # LPR
        # ====================================================

        elif update_type == "lpr":
            plate = data.get(
                "plate"
            )

            if not plate:
                return

            plate_count += 1

            plate = (
                str(plate)
                .replace(" ", "")
                .upper()
            )

            known_plates = normalize_known_plate_lookup(load_known_plates())

            mqtt_vehicle = (
                data.get("name")
            )

            if plate in known_plates:
                vehicle = (
                    known_plates[plate]
                )

                known = True

            elif (
                mqtt_vehicle
                and not is_unknown(
                    mqtt_vehicle
                )
            ):
                vehicle = (
                    mqtt_vehicle
                )

                known = True

            else:
                vehicle = (
                    "Unknown Vehicle"
                )

                known = False

            vehicle = (
                str(vehicle)
                .replace("_", " ")
                .strip()
            )

            with state_lock:
                current_plate = plate

                current_vehicle = (
                    vehicle
                )

                plate_until = (
                    time.time()
                    + DISPLAY_SECONDS
                )

                if known:
                    unknown_vehicle_until = 0

                else:
                    unknown_vehicle_until = (
                        time.time()
                        + DISPLAY_SECONDS
                    )

            vehicle_object_id = payload_object_id(data) or recent_vehicle_object_id
            set_plate_overlay(
                known,
                vehicle,
                plate,
                payload_box(data),
                object_id=vehicle_object_id,
            )
            detection_beep("plate_" + plate, known)
            record_sighting("plate", vehicle if known else "", plate, CAMERA_NAME, vehicle_object_id, known=known)

            if known:
                PIPELINE.publish(
                    "alert", alert="known_vehicle", camera=CAMERA_NAME,
                    text=f"✅ Authorized vehicle detected at {CAMERA_NAME}\n{vehicle}\nPlate: {plate}\n{time.strftime('%Y-%m-%d %H:%M:%S')}",
                    key="known_vehicle:" + plate,
                )
                speak(
                    (
                        "Authorized vehicle "
                        f"detected. {vehicle}."
                    ),
                    (
                        "plate_"
                        + plate
                    ),
                )

            else:
                vehicle_object_id = payload_object_id(data) or recent_vehicle_object_id
                save_unknown_event(
                    "UNKNOWN PLATE",
                    "Unknown Vehicle",
                    identifier=plate,
                    object_id=vehicle_object_id,
                )
                warning_sound()

    except Exception as e:
        print(
            "MQTT message error:",
            e
        )


def start_mqtt():
    try:
        client = mqtt.Client()

        client.on_connect = (
            on_connect
        )

        client.on_disconnect = (
            on_disconnect
        )

        client.on_message = (
            on_message
        )

        # connect_async + loop_start keeps retrying in the background, so the
        # dashboard recovers if Mosquitto/Frigate start after this script.
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.connect_async(
            MQTT_HOST,
            MQTT_PORT,
            60
        )

        client.loop_start()

        return client

    except Exception as e:
        print(
            "MQTT connection error:",
            e
        )

        return None


mqtt_client = start_mqtt()


PAIR_DEVICE_URL = "https://qfnxwuejfotofuxlyqjd.supabase.co/functions/v1/pair-edge-device"

def pair_windows_device(pairing_code, device_name="Windows Edge"):
    """Pair this Windows installation once, then save its device credential locally."""
    code = str(pairing_code or "").strip().upper()
    if not code:
        return {"ok": False, "error": "Pairing code required"}
    try:
        r = requests.post(PAIR_DEVICE_URL, json={
            "code": code,
            "device_name": device_name,
            "app_version": APP_VERSION
        }, timeout=15)
        data = r.json()
        if not r.ok:
            return {"ok": False, "error": data.get("error", "Pairing failed")}
        tmp_cfg = EDGE_AGENT_CONFIG_FILE + ".tmp"
        with open(tmp_cfg, "w", encoding="utf-8") as f:
            json.dump({
                "device_name": device_name,
                "device_id": data["device_id"],
                "device_token": data["device_token"]
            }, f, indent=2)
        _replace_file(tmp_cfg, EDGE_AGENT_CONFIG_FILE)
        threading.Thread(target=cloud_control_worker, daemon=True).start()
        return {"ok": True, "device_id": data["device_id"]}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ============================================================
# SAAS EDGE AGENT / CLOUD ENTITLEMENTS
# ============================================================

CLOUD_CONTROL_URL = "https://qfnxwuejfotofuxlyqjd.supabase.co/functions/v1/edge-agent-control"
CLOUD_POLL_SECONDS = 30
cloud_lock = threading.Lock()
cloud_state = {
    "connected": False,
    "licensed": False,
    "organization_status": "unknown",
    "plan_code": "unknown",
    "features": {},
    "usage": {"cameras": 0, "drones": 0},
    "limits": {"cameras": None, "drones": None},
    "last_success": 0.0,
    "last_error": "",
    "offline_grace": False,
    "grace_expires_at": 0.0,
}

# A security system must keep running when the internet or the cloud is down.
# The cloud's signed lease is cached locally and honoured until it expires (about LICENSE_GRACE_SECONDS).
LICENSE_CACHE_FILE = os.path.join(BASE_FOLDER, "license_cache.json")
LICENSE_GRACE_SECONDS = 7 * 24 * 3600

def save_license_cache(token, data):
    """Keep the cloud-signed lease for offline use. Only the vendor's key can make one and it is
    bound to this PC's device token, so it can't be edited or copied (no lease = online only)."""
    lease = data.get("lease")
    ok, reason, _ = licensing.verify_lease(lease, token)
    if not ok:
        if lease:
            print("Cloud lease rejected:", reason)
        return
    try:
        tmp = LICENSE_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lease, f)
        _replace_file(tmp, LICENSE_CACHE_FILE)
    except Exception as e:
        print("License cache save error:", e)

def load_license_cache(token, now=None):
    """Return the cached lease's licence if it is genuine, for this PC and not expired."""
    try:
        with open(LICENSE_CACHE_FILE, "r", encoding="utf-8") as f:
            lease = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        print("License cache read error:", e)
        return None
    ok, reason, payload = licensing.verify_lease(lease, token, now=now)
    if not ok:
        print("License cache ignored:", reason)
        return None
    return payload

def _apply_license(data, connected, last_success):
    org_active = str(data.get("organization_status") or "").lower() in {"active", "trial"}
    features = data.get("features") if isinstance(data.get("features"), dict) else {}
    new_updates = data.get("updates") if isinstance(data.get("updates"), dict) else None
    with cloud_lock:
        changed = new_updates is not None and new_updates != cloud_state.get("updates")
    if changed and "UPDATER" in globals():
        UPDATER.poke()  # the portal set another version for this client: check (and install) now, not at the next hour
    with cloud_lock:
        cloud_state.update({
            "connected": connected,
            "licensed": org_active,
            "organization_status": str(data.get("organization_status") or "unknown"),
            "plan_code": str(data.get("plan_code") or "unknown"),
            "features": features,
            "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {"cameras": 0, "drones": 0},
            "limits": data.get("limits") if isinstance(data.get("limits"), dict) else {"cameras": None, "drones": None},
            "updates": data.get("updates") if isinstance(data.get("updates"), dict) else cloud_state.get("updates"),
            "trial_ends_at": data.get("trial_ends_at") or None,
            "last_success": last_success,
            "offline_grace": not connected,
            "grace_expires_at": last_success + LICENSE_GRACE_SECONDS,
        })
    return org_active, features

def load_edge_agent_config():
    try:
        with open(EDGE_AGENT_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print("Edge Agent config error:", e)
        return {}

def cloud_feature_enabled(feature_key):
    with cloud_lock:
        if not cloud_state.get("licensed"):
            return False
        feature = (cloud_state.get("features") or {}).get(feature_key) or {}
        return bool(feature.get("enabled"))

def cloud_status_snapshot():
    with cloud_lock:
        data = dict(cloud_state)
        data["features"] = dict(cloud_state.get("features") or {})
        data["usage"] = dict(cloud_state.get("usage") or {})
        data["limits"] = dict(cloud_state.get("limits") or {})
    data["drone_ai_allowed"] = cloud_feature_enabled("drone_ai")
    data["camera_ai_allowed"] = cloud_feature_enabled("camera_ai")
    data["face_ai_allowed"] = cloud_feature_enabled("face_ai")
    data["lpr_allowed"] = cloud_feature_enabled("lpr")
    data["drone_live_allowed"] = cloud_feature_enabled("drone_live")
    data["premium"] = {k: premium_allowed(k) for k in PREMIUM_FEATURES}
    data["drone_tracking_allowed"] = cloud_feature_enabled("drone_tracking")
    return data

def force_drone_ai_off(reason="Cloud entitlement disabled"):
    global drone_enabled_runtime, tracking_assist_enabled, drone_tracking
    if mqtt_client is not None and mqtt_connected:
        try:
            mqtt_client.publish(DRONE_SET_TOPIC, "OFF")
        except Exception as e:
            print("Cloud Drone AI disable publish error:", e)
    drone_enabled_runtime = False
    tracking_assist_enabled = False
    with drone_tracking_lock:
        drone_tracking = {
            "active": False, "object_id": "", "label": "", "known": False,
            "box": None, "direction": "WAITING", "updated_at": 0.0,
        }
    print("Drone AI forced OFF:", reason)

# ---------------- On-prem (offline license file) ----------------
import licensing
import edition
import nofly
import mapping
import weather
import airtraffic
import airspace
import rf
from geo import _bearing_deg, _distance_m, _wrap180  # noqa: E402
import virtual_drone
from virtual_drone import VirtualDrone  # noqa: E402
import satview as satellite_mod
import dronedetect as dronedetect_mod
import weapon_detector as weapon_detector_mod
import pages.weapons
import pages.satellite, pages.detector, pages.dialogs, pages.drone_control, pages.drone_grid, pages.virtual_drones, pages.drone_add, pages.fleet, pages.device_wizard, pages.maps, pages.safety, pages.live4d, pages.mapsearch, pages.coverage, pages.alarms, pages.replay, pages.reports, pages.robot_add, pages.robots, pages.dock_setup, pages.edgemarks, pages.devicelayer  # noqa: E401
import users as user_accounts
import web_access
import web_records

# Optional flag beside the brand subtitle (on-prem "Lebanon" edition sets BRAND_FLAG = "lb").
BRAND_FLAGS = {
    "lb": '<svg class="brand-flag" viewBox="0 0 30 20" width="18" height="12" aria-label="Lebanon" '
          'style="vertical-align:-2px;margin-left:5px;border-radius:1px;box-shadow:0 0 0 1px rgba(255,255,255,.15)">'
          '<rect width="30" height="20" fill="#ED1C24"/><rect y="5" width="30" height="10" fill="#fff"/>'
          '<polygon fill="#00A651" points="15,5.6 18.4,9.3 16.9,9.3 19.8,12.1 17.9,12.1 21.4,14.3 8.6,14.3 '
          '12.1,12.1 10.2,12.1 13.1,9.3 11.6,9.3"/><rect x="14.4" y="14.3" width="1.2" height="0.7" fill="#00A651"/></svg>'
}
BRAND_SUB_HTML = edition.BRAND_SUB + BRAND_FLAGS.get(getattr(edition, "BRAND_FLAG", ""), "")

LICENSE_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "license.lic")
offline_license = {"ok": False, "reason": "No licence installed.", "payload": None}


def check_offline_license():
    """Verify the installed license file and, when valid, use it instead of the cloud."""
    ok, reason, payload = licensing.check_file(LICENSE_FILE)
    offline_license.update(ok=ok, reason=reason, payload=payload if ok else None)
    if ok:
        with cloud_lock:
            cloud_state.update({
                "connected": False,
                "licensed": True,
                "organization_status": "active",
                "plan_code": str(payload.get("plan") or "on-prem"),
                "features": licensing.features_for_dashboard(payload),
                "limits": {"cameras": (payload.get("limits") or {}).get("cameras"),
                           "drones": (payload.get("limits") or {}).get("drones")},
                "last_error": "",
                "offline_grace": False,
                "license_mode": "offline",
                "license": {k: payload.get(k) for k in ("customer", "expires", "license_id", "plan")},
            })
    return ok


def onprem_mode():
    return bool(offline_license.get("ok"))


check_offline_license()


def local_source_usage():
    """Cameras/drones configured on this PC (on-prem plan limits are counted locally)."""
    names = _frigate_camera_names() if "_frigate_camera_names" in globals() else []
    names = [n for n in names if not _is_dock_name(n)]  # docks: their own licence count
    drones = sum(1 for n in names if str(n).lower().startswith(DRONE_CAMERA_NAME))
    return {"cameras": len(names) - drones, "drones": drones}


def cloud_control_worker():
    global camera_enabled_runtime
    if check_offline_license() or edition.EDITION == "onprem":
        # On-prem: never contact the cloud. Re-check the license (expiry) every hour.
        while True:
            if check_offline_license():
                with cloud_lock:
                    cloud_state["usage"] = local_source_usage()
            else:
                with cloud_lock:
                    cloud_state.update({"licensed": False, "license_mode": "offline",
                                        "last_error": offline_license.get("reason") or ""})
            time.sleep(3600)
    config = load_edge_agent_config()
    token = str(config.get("device_token") or "").strip()
    if not token:
        with cloud_lock:
            cloud_state["last_error"] = "Missing device_token in edge_agent_config.json"
        print("Cloud Edge Agent disabled: missing device token.")
        return

    # Start from the cached license so features work immediately, even offline.
    cached = load_license_cache(token)
    if cached:
        issued = datetime.datetime.fromisoformat(str(cached["issued_at"]).replace("Z", "+00:00")).timestamp()
        _apply_license(cached, connected=False, last_success=issued)
        print("Using cached license until cloud responds")

    while True:
        try:
            response = requests.post(
                CLOUD_CONTROL_URL,
                headers={"x-device-token": token},
                json={"app_version": APP_VERSION},
                timeout=12,
            )
            response.raise_for_status()
            data = response.json()
            now = time.time()
            org_active, features = _apply_license(data, connected=True, last_success=now)
            with cloud_lock:
                cloud_state["last_error"] = ""
            save_license_cache(token, data)

            # Enforce cloud subscription controls locally.
            drone_ai_allowed = org_active and bool((features.get("drone_ai") or {}).get("enabled"))
            tracking_allowed = org_active and bool((features.get("drone_tracking") or {}).get("enabled"))
            camera_ai_allowed = org_active and bool((features.get("camera_ai") or {}).get("enabled"))

            if not drone_ai_allowed and (drone_enabled_runtime or tracking_assist_enabled):
                force_drone_ai_off("SaaS Drone AI entitlement is OFF")
            elif not tracking_allowed and tracking_assist_enabled:
                force_drone_ai_off("SaaS Drone Tracking entitlement is OFF")

            if not camera_ai_allowed and camera_enabled_runtime:
                if mqtt_client is not None and mqtt_connected:
                    try:
                        mqtt_client.publish(CAMERA_SET_TOPIC, "OFF")
                    except Exception as e:
                        print("Cloud Camera AI disable publish error:", e)
                camera_enabled_runtime = False
                print("Camera AI forced OFF: SaaS entitlement is OFF")
        except Exception as e:
            with cloud_lock:
                cloud_state["connected"] = False
                cloud_state["last_error"] = str(e)
                last_success = float(cloud_state.get("last_success") or 0)
                if last_success and time.time() - last_success <= LICENSE_GRACE_SECONDS:
                    # Keep the last good license; features stay on while offline.
                    cloud_state["offline_grace"] = True
                elif cloud_state.get("licensed"):
                    cloud_state["licensed"] = False
                    cloud_state["offline_grace"] = False
                    print("Offline grace period expired: licensed features disabled")
            print("Cloud Edge Agent poll error:", e)

        time.sleep(CLOUD_POLL_SECONDS)

threading.Thread(target=cloud_control_worker, daemon=True).start()


# ============================================================
# EVENT HISTORY
# ============================================================

def get_events(limit=8):
    """Newest first, in the old CSV row shape (Date, Time, Type, Name, Identifier, Camera, Snapshot)."""
    try:
        return STORE.events(limit)
    except Exception as e:
        print("History error:", e)
        return []


# ============================================================
# VIDEO STREAM
# ============================================================

def generate_frames():
    # MJPEG fallback (and the enrollment preview): keeps the local reader running while open.
    global live_viewers
    with live_viewers_lock:
        live_viewers += 1
    try:
        while True:
            jpg = None

            with jpeg_lock:
                if latest_jpeg is not None:
                    jpg = latest_jpeg

            if jpg is None:
                time.sleep(0.1)

                continue

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n"
                + jpg
                + b"\r\n"
            )

            time.sleep(
                1.0 / MAIN_STREAM_FPS
            )
    finally:
        with live_viewers_lock:
            live_viewers -= 1


_detect_size_cache = {}


def camera_detect_size(camera=None):
    """Frigate's detect resolution: the coordinate space of detection boxes (cached 60 s)."""
    camera = camera or CAMERA_NAME
    now = time.time()
    cached = _detect_size_cache.get(camera)
    if cached and now - cached[0] < 60:
        return cached[1]
    size = cached[1] if cached else (1280, 720)
    try:
        cfg = requests.get(f"{FRIGATE_API_URL}/api/config", timeout=3).json()
        detect = ((cfg.get("cameras") or {}).get(camera) or {}).get("detect") or {}
        if detect.get("width") and detect.get("height"):
            size = (int(detect["width"]), int(detect["height"]))
    except Exception:
        pass
    _detect_size_cache[camera] = (now, size)
    return size


@app.route("/api/live/config")
def api_live_config():
    width, height = camera_detect_size()
    dwidth, dheight = camera_detect_size(DRONE_CAMERA_NAME)
    main = {"stream": CAMERA_NAME, "width": width, "height": height, "fallback": "/video_feed",
            "overlays": "/api/status", "fallback_on_timeout": True}
    drone = {"stream": DRONE_CAMERA_NAME, "width": dwidth, "height": dheight, "fallback": "/drone_video_feed",
             # The drone is often not flying: keep waiting on the relay instead of falling back.
             "overlays": "/api/drone/tracking/status", "fallback_on_timeout": False}
    cameras = {"main": main, "drone": drone}
    # Extra cameras and drones (multi-camera grid): relay only, no MJPEG fallback.
    for name in _frigate_camera_names():
        if name not in (CAMERA_NAME, DRONE_CAMERA_NAME):
            w, h = camera_detect_size(name)
            cameras[name] = {"stream": name, "width": w, "height": h, "fallback": None,
                             "overlays": None, "fallback_on_timeout": False}
    return jsonify({"go2rtc": GO2RTC_URL, **main, "cameras": cameras})


# ============================================================
# BIOMETRIC ENROLLMENT HELPERS
# ============================================================

def update_enrollment(**kwargs):
    with enroll_lock:
        for key, value in (
            kwargs.items()
        ):
            enrollment[key] = value


def enrollment_cancelled():
    with enroll_lock:
        return bool(
            enrollment.get(
                "cancel"
            )
        )


def inspect_face(frame):
    """
    Returns:
        ok
        message
        face crop
    """

    if frame is None:
        return (
            False,
            "Camera frame unavailable.",
            None,
        )

    gray = cv2.cvtColor(
        frame,
        cv2.COLOR_BGR2GRAY
    )

    faces = (
        face_detector
        .detectMultiScale(
            gray,
            scaleFactor=1.12,
            minNeighbors=6,
            minSize=(90, 90),
        )
    )

    if len(faces) == 0:
        return (
            False,
            "No face detected. Move into the scanner.",
            None,
        )

    if len(faces) > 1:
        return (
            False,
            "More than one face detected. Only one person can be enrolled.",
            None,
        )

    x, y, w, h = faces[0]

    if (
        w < 100
        or h < 100
    ):
        return (
            False,
            "Move closer to the camera.",
            None,
        )

    padding_x = int(
        w * 0.45
    )

    padding_y = int(
        h * 0.55
    )

    x1 = max(
        0,
        x - padding_x
    )

    y1 = max(
        0,
        y - padding_y
    )

    x2 = min(
        frame.shape[1],
        x + w + padding_x
    )

    y2 = min(
        frame.shape[0],
        y + h + padding_y
    )

    crop = frame[
        y1:y2,
        x1:x2
    ]

    if crop.size == 0:
        return (
            False,
            "Could not capture face region.",
            None,
        )

    gray_crop = cv2.cvtColor(
        crop,
        cv2.COLOR_BGR2GRAY
    )

    brightness = float(
        gray_crop.mean()
    )

    sharpness = float(
        cv2.Laplacian(
            gray_crop,
            cv2.CV_64F
        ).var()
    )

    if brightness < 35:
        return (
            False,
            "Face is too dark. Improve lighting.",
            None,
        )

    if sharpness < 25:
        return (
            False,
            "Image is blurry. Hold still.",
            None,
        )

    return (
        True,
        "Face quality accepted.",
        crop,
    )


def register_face_sample(
    name,
    image,
    sample_number
):
    safe_file_name = (
        "face_enroll_"
        + str(
            int(
                time.time()
                * 1000
            )
        )
        + "_"
        + str(sample_number)
        + ".jpg"
    )

    host_path = os.path.join(
        tempfile.gettempdir(),
        safe_file_name
    )

    container_path = (
        "/tmp/"
        + safe_file_name
    )

    written = cv2.imwrite(
        host_path,
        image,
        [
            int(
                cv2.IMWRITE_JPEG_QUALITY
            ),
            92,
        ]
    )

    if not written:
        raise RuntimeError(
            "Could not create face sample."
        )

    try:
        copy_result = run_background_command(
            [
                "docker",
                "cp",
                host_path,
                (
                    "frigate:"
                    + container_path
                ),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )

        if (
            copy_result.returncode
            != 0
        ):
            raise RuntimeError(
                "Could not copy image "
                "to Frigate: "
                + copy_result.stderr
            )

        encoded_name = (
            urllib.parse.quote(
                name.strip(),
                safe=""
            )
        )

        result = run_background_command(
            [
                "docker",
                "exec",
                "frigate",
                "curl",
                "-s",
                "-S",
                "-X",
                "POST",
                "-F",
                (
                    "file=@"
                    + container_path
                ),
                (
                    "http://127.0.0.1:5000"
                    "/api/faces/"
                    + encoded_name
                    + "/register"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

        if (
            result.returncode
            != 0
        ):
            raise RuntimeError(
                result.stderr
                or (
                    "Frigate face "
                    "registration failed."
                )
            )

        print(
            "Face sample",
            sample_number,
            "response:",
            result.stdout
        )

    finally:
        try:
            run_background_command(
                [
                    "docker",
                    "exec",
                    "frigate",
                    "rm",
                    "-f",
                    container_path,
                ],
                capture_output=True,
                timeout=10,
            )
        except Exception:
            pass

        try:
            os.remove(
                host_path
            )
        except Exception:
            pass


def enrollment_worker(name, source="camera"):
    try:
        update_enrollment(
            running=True,
            cancel=False,
            name=name,
            source=source,
            stage="INITIALIZING",
            message=(
                "Initializing biometric "
                "enrollment scanner..."
            ),
            progress=2,
            sample=0,
            success=False,
            error="",
        )

        time.sleep(0.25)

        # The local camera reader only runs on demand; give it time to connect.
        if source != "drone":
            request_frames(15)
            for _ in range(50):
                with frame_lock:
                    if latest_frame is not None:
                        break
                time.sleep(0.2)

        successful_samples = 0

        for index, instruction in enumerate(
            ENROLL_STEPS
        ):
            if enrollment_cancelled():
                raise RuntimeError(
                    "Enrollment cancelled."
                )

            sample_number = (
                index + 1
            )

            start_progress = int(
                (
                    index
                    / ENROLL_SAMPLES
                )
                * 100
            )

            update_enrollment(
                stage=instruction,
                message=(
                    instruction
                    + " — hold position."
                ),
                sample=sample_number,
                progress=start_progress,
            )

            # Give the user time to adjust.
            time.sleep(0.65)

            accepted_crop = None

            # Look for a good frame for several seconds.
            for attempt in range(20):
                if enrollment_cancelled():
                    raise RuntimeError(
                        "Enrollment cancelled."
                    )

                frame = None

                if source == "drone":
                    with drone_frame_lock:
                        if drone_latest_frame is not None:
                            frame = drone_latest_frame.copy()
                else:
                    with frame_lock:
                        if latest_frame is not None:
                            frame = latest_frame.copy()

                ok, message, crop = (
                    inspect_face(frame)
                )

                update_enrollment(
                    message=message
                )

                if ok:
                    accepted_crop = crop

                    break

                time.sleep(0.10)

            if accepted_crop is None:
                raise RuntimeError(
                    (
                        "Could not obtain a "
                        "clear face sample. "
                        "Try again with better "
                        "lighting and keep one "
                        "person in view."
                    )
                )

            update_enrollment(
                stage="BIOMETRIC CAPTURE",
                message=(
                    "Capturing sample "
                    f"{sample_number} "
                    f"of {ENROLL_SAMPLES}..."
                ),
                progress=min(
                    95,
                    start_progress + 10
                ),
            )

            time.sleep(0.12)

            update_enrollment(
                stage="REGISTERING",
                message=(
                    "Encrypting/registering "
                    "facial sample "
                    f"{sample_number}..."
                ),
                progress=min(
                    98,
                    start_progress + 15
                ),
            )

            register_face_sample(
                name,
                accepted_crop,
                sample_number,
            )

            successful_samples += 1

            update_enrollment(
                stage="SAMPLE ACCEPTED",
                message=(
                    f"Biometric sample "
                    f"{sample_number} accepted."
                ),
                progress=int(
                    (
                        sample_number
                        / ENROLL_SAMPLES
                    )
                    * 100
                ),
            )

            time.sleep(0.25)

        update_enrollment(
            running=False,
            cancel=False,
            stage="IDENTITY REGISTERED",
            message=(
                f"{name} enrolled successfully "
                f"with {successful_samples} "
                "face samples."
            ),
            progress=100,
            sample=successful_samples,
            success=True,
            error="",
        )

        speak(
            (
                f"{name} successfully "
                "added to face recognition."
            ),
            (
                "enrollment_"
                + name.lower()
            ),
        )

    except Exception as e:
        message = str(e)

        print(
            "Enrollment error:",
            message
        )

        update_enrollment(
            running=False,
            cancel=False,
            stage=(
                "CANCELLED"
                if "cancelled" in message.lower()
                else "ENROLLMENT FAILED"
            ),
            message=message,
            success=False,
            error=message,
        )


# ============================================================
# VEHICLE ENROLLMENT
# ============================================================

def save_vehicle(
    vehicle_name,
    plate
):
    vehicle_name = (
        str(vehicle_name)
        .strip()
    )

    plate = (
        str(plate)
        .replace(" ", "")
        .upper()
        .strip()
    )

    if len(vehicle_name) < 2:
        raise ValueError(
            "Enter a vehicle name."
        )

    if len(plate) < 2:
        raise ValueError(
            "Enter a valid plate number."
        )

    known = (
        load_known_plates()
    )

    known[plate] = (
        vehicle_name
    )

    save_known_plates(
        known
    )

    return plate


# ============================================================
# FRIGATE FACE LIBRARY
# ============================================================

def get_frigate_faces():
    """
    Tries Frigate's internal /api/faces endpoint.

    Different Frigate builds can return slightly
    different JSON structures, so this normalizes
    common formats.
    """

    try:
        result = run_background_command(
            [
                "docker",
                "exec",
                "frigate",
                "curl",
                "-s",
                "-S",
                "http://127.0.0.1:5000/api/faces",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )

        if (
            result.returncode
            != 0
        ):
            return {
                "ok": False,
                "faces": [],
                "error": (
                    "Could not read "
                    "Frigate face library."
                ),
            }

        raw = (
            result.stdout
            .strip()
        )

        if not raw:
            return {
                "ok": False,
                "faces": [],
                "error": (
                    "Frigate returned "
                    "an empty face library."
                ),
            }

        data = json.loads(raw)

        names = []

        if isinstance(
            data,
            list
        ):
            for item in data:
                if isinstance(
                    item,
                    str
                ):
                    names.append(
                        item
                    )

                elif isinstance(
                    item,
                    dict
                ):
                    name = (
                        item.get("name")
                        or item.get("id")
                        or item.get(
                            "label"
                        )
                    )

                    if name:
                        names.append(
                            str(name)
                        )

        elif isinstance(
            data,
            dict
        ):
            if (
                "faces" in data
                and isinstance(
                    data["faces"],
                    list
                )
            ):
                for item in data[
                    "faces"
                ]:
                    if isinstance(
                        item,
                        str
                    ):
                        names.append(
                            item
                        )

                    elif isinstance(
                        item,
                        dict
                    ):
                        name = (
                            item.get(
                                "name"
                            )
                            or item.get(
                                "id"
                            )
                        )

                        if name:
                            names.append(
                                str(name)
                            )

            else:
                for key in (
                    data.keys()
                ):
                    names.append(
                        str(key)
                    )

        names = sorted(
            set(names)
        )

        return {
            "ok": True,
            "faces": names,
            "error": "",
        }

    except Exception as e:
        return {
            "ok": False,
            "faces": [],
            "error": str(e),
        }


# ============================================================
# API ROUTES
# ============================================================

@app.route(
    "/api/status"
)
def api_status():
    now = time.time()

    with state_lock:
        face = (
            recognized_name
            if now < recognized_until
            else ""
        )

        plate = (
            current_plate
            if now < plate_until
            else ""
        )

        vehicle = (
            current_vehicle
            if now < plate_until
            else ""
        )

        unknown_face = (
            now
            < unknown_face_until
        )

        unknown_vehicle = (
            now
            < unknown_vehicle_until
        )

    active_faces, active_vehicles = active_overlay_snapshot()

    return jsonify({
        "camera": camera_connected,
        "mqtt": mqtt_connected,
        "mqtt_messages": mqtt_message_count,
        "last_mqtt_update": last_mqtt_update,
        "last_mqtt_age": (round(time.time() - last_mqtt_at, 1) if last_mqtt_at else None),

        "face": face,
        "plate": plate,
        "vehicle": vehicle,

        "unknown_face": unknown_face,
        "unknown_vehicle": unknown_vehicle,

        "active_faces": active_faces,
        "active_vehicles": active_vehicles,

        "face_count": face_count,
        "plate_count": plate_count,

        "total_events": (
            face_count
            + plate_count
        ),
    })


@app.route(
    "/api/enroll/face",
    methods=["POST"]
)
def api_enroll_face():
    if not cloud_feature_enabled("face_ai"):
        return jsonify({"ok": False, "error": "Face AI is not included in your current plan. Upgrade your plan to use face enrollment."}), 403
    data = (
        request.get_json(
            silent=True
        )
        or {}
    )

    name = (
        str(
            data.get(
                "name",
                ""
            )
        )
        .strip()
    )

    source = str(data.get("source", "camera") or "camera").strip().lower()
    if source not in {"camera", "drone"}:
        source = "camera"
    if source == "drone" and not drone_enabled_runtime:
        return jsonify({"ok": False, "error": "Turn DRONE AI ON before enrolling a face from the drone."}), 400

    if len(name) < 2:
        return jsonify({
            "ok": False,
            "error": (
                "Enter the person's name."
            ),
        }), 400

    with enroll_lock:
        if enrollment[
            "running"
        ]:
            return jsonify({
                "ok": False,
                "error": (
                    "A face enrollment "
                    "is already running."
                ),
            }), 409

    update_enrollment(
        running=True,
        cancel=False,
        name=name,
        source=source,
        stage="STARTING",
        message=(
            "Starting biometric scanner..."
        ),
        progress=1,
        sample=0,
        success=False,
        error="",
    )

    threading.Thread(
        target=enrollment_worker,
        args=(name, source),
        daemon=True,
    ).start()

    return jsonify({
        "ok": True
    })


@app.route(
    "/api/enroll/status"
)
def api_enroll_status():
    with enroll_lock:
        data = dict(
            enrollment
        )

    return jsonify(data)


@app.route(
    "/api/enroll/cancel",
    methods=["POST"]
)
def api_cancel_enrollment():
    with enroll_lock:
        if enrollment[
            "running"
        ]:
            enrollment[
                "cancel"
            ] = True

    return jsonify({
        "ok": True
    })


@app.route(
    "/api/add_vehicle",
    methods=["POST"]
)
def api_add_vehicle():
    if not cloud_feature_enabled("lpr"):
        return jsonify({"ok": False, "error": "Licence plate reading is not included in your current plan. Upgrade your plan to add vehicles."}), 403
    data = (
        request.get_json(
            silent=True
        )
        or {}
    )

    try:
        vehicle_name = (
            data.get(
                "vehicle",
                ""
            )
        )

        plate = (
            data.get(
                "plate",
                ""
            )
        )
        source = str(data.get("source", "camera") or "camera").strip().lower()
        if source not in {"camera", "drone"}:
            source = "camera"

        # If no plate was typed, use the most recent LPR result from the selected source.
        if not str(plate or "").strip():
            if source == "drone":
                candidates = [x for x in drone_overlay_snapshot() if x.get("plate")]
                if candidates:
                    plate = candidates[0].get("plate", "")
            else:
                with state_lock:
                    plate = current_plate or ""

        if not str(plate or "").strip():
            raise ValueError(
                "No plate available from the selected source. Point the camera at the plate until LPR reads it, or type the plate manually."
            )

        normalized_plate = (
            save_vehicle(
                vehicle_name,
                plate,
            )
        )

        return jsonify({
            "ok": True,
            "plate": normalized_plate,
            "vehicle": (
                str(vehicle_name)
                .strip()
            ),
        })

    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e),
        }), 400


@app.route(
    "/api/known_vehicles"
)
def api_known_vehicles():
    return jsonify(
        load_known_plates()
    )


@app.route(
    "/api/face_library"
)
def api_face_library():
    return jsonify(
        get_frigate_faces()
    )


# ============================================================
# OBJECT AI CONTROL / RECENT OBJECTS
# ============================================================

@app.route("/api/object_ai/status")
def api_object_ai_status():
    return jsonify({"ok": True, "enabled": bool(object_ai_enabled_runtime), "objects": object_snapshot()})

@app.route("/api/object_ai/toggle", methods=["POST"])
def api_object_ai_toggle():
    global object_ai_enabled_runtime
    data = request.get_json(silent=True) or {}
    requested = bool(data.get("enabled"))
    if requested and not cloud_feature_enabled("camera_ai"):
        return jsonify({"ok": False, "error": "Object/Camera AI is not included in your current plan."}), 403
    object_ai_enabled_runtime = requested
    if not object_ai_enabled_runtime:
        with object_ai_lock:
            recent_objects.clear()
    return jsonify({"ok": True, "enabled": object_ai_enabled_runtime})

# ============================================================
# CAMERA RUNTIME CONTROL
# ============================================================

@app.route("/api/camera/status")
def api_camera_status():
    return jsonify({
        "ok": True,
        "enabled": bool(camera_enabled_runtime),
        "connected": bool(camera_connected),
        "mqtt": bool(mqtt_connected),
    })


@app.route("/api/camera/toggle", methods=["POST"])
def api_camera_toggle():
    global camera_enabled_runtime
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))

    if enabled and not cloud_feature_enabled("camera_ai"):
        return jsonify({"ok": False, "error": "Camera AI is disabled by the SaaS subscription."}), 403

    if not mqtt_connected or mqtt_client is None:
        return jsonify({
            "ok": False,
            "error": "MQTT is offline. Camera control is unavailable.",
        }), 503

    payload = "ON" if enabled else "OFF"
    result = mqtt_client.publish(CAMERA_SET_TOPIC, payload)
    rc = getattr(result, "rc", 0)
    if rc != 0:
        return jsonify({
            "ok": False,
            "error": f"MQTT publish failed with code {rc}.",
        }), 500

    camera_enabled_runtime = enabled
    return jsonify({
        "ok": True,
        "enabled": enabled,
        "message": "Camera AI enabled." if enabled else "Camera AI disabled.",
    })


# ============================================================
# DRONE RUNTIME CONTROL
# ============================================================

@app.route("/api/drone/status")
def api_drone_status():
    return jsonify({
        "ok": True,
        "enabled": bool(drone_enabled_runtime),
        "mqtt": bool(mqtt_connected),
        "video": bool(drone_source_connected),
        "stream": DRONE_STREAM,
        "cloud_connected": bool(cloud_status_snapshot().get("connected")),
        "licensed": bool(cloud_feature_enabled("drone_ai")),
    })


@app.route("/api/drone/toggle", methods=["POST"])
def api_drone_toggle():
    global drone_enabled_runtime

    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))

    if enabled and not cloud_feature_enabled("drone_ai"):
        cloud = cloud_status_snapshot()
        return jsonify({
            "ok": False,
            "error": "Drone AI is disabled by the SaaS subscription.",
            "cloud_connected": bool(cloud.get("connected")),
            "organization_status": cloud.get("organization_status"),
        }), 403

    if not mqtt_connected or mqtt_client is None:
        return jsonify({
            "ok": False,
            "error": "MQTT is offline. Drone control is unavailable.",
        }), 503

    payload = "ON" if enabled else "OFF"
    result = mqtt_client.publish(DRONE_SET_TOPIC, payload)
    rc = getattr(result, "rc", 0)
    if rc != 0:
        return jsonify({
            "ok": False,
            "error": f"MQTT publish failed with code {rc}.",
        }), 500

    drone_enabled_runtime = enabled
    return jsonify({
        "ok": True,
        "enabled": enabled,
        "message": "Drone AI enabled." if enabled else "Drone AI disabled.",
    })


# ============================================================
# DRONE TRACKING ASSIST API
# ============================================================
@app.route("/api/drone/tracking/status")
def api_drone_tracking_status():
    return jsonify({
        "ok": True,
        **drone_tracking_snapshot(),
        "targets": drone_overlay_snapshot(),
    })

@app.route("/api/drone/tracking/toggle", methods=["POST"])
def api_drone_tracking_toggle():
    global tracking_assist_enabled, drone_tracking
    data = request.get_json(silent=True) or {}
    requested = bool(data.get("enabled"))
    if requested and not cloud_feature_enabled("drone_ai"):
        return jsonify({"ok": False, "error": "Drone AI is disabled by the SaaS subscription."}), 403
    if requested and not cloud_feature_enabled("drone_tracking"):
        return jsonify({"ok": False, "error": "Drone Tracking is disabled by the SaaS subscription."}), 403
    tracking_assist_enabled = requested
    if not tracking_assist_enabled:
        with drone_tracking_lock:
            drone_tracking = {"active": False, "object_id": "", "label": "", "known": False, "box": None, "direction": "WAITING", "updated_at": 0.0}
    return jsonify({"ok": True, "enabled": tracking_assist_enabled, "mode": "manual_guidance"})

@app.route("/api/cloud/pair", methods=["POST"])
def api_cloud_pair():
    data = request.get_json(silent=True) or {}
    result = pair_windows_device(data.get("code"), data.get("device_name") or "Windows Edge")
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/cloud/status")
def api_cloud_status():
    return jsonify({"ok": True, **cloud_status_snapshot()})

@app.route("/api/cloud/can-add-source/<source_type>")
def api_cloud_can_add_source(source_type):
    source_type = str(source_type or "").lower()
    if source_type not in {"camera", "drone"}:
        return jsonify({"ok": False, "error": "Invalid source type."}), 400
    c = cloud_status_snapshot()
    usage_key = "cameras" if source_type == "camera" else "drones"
    feature_key = "camera_ai" if source_type == "camera" else "drone_live"
    usage = local_source_usage() if onprem_mode() else (c.get("usage") or {})
    used = int(usage.get(usage_key) or 0)
    limit = (c.get("limits") or {}).get(usage_key)
    allowed = bool(c.get("licensed")) and cloud_feature_enabled(feature_key) and (limit is None or used < int(limit))
    plan = str(c.get("plan_code") or "current").upper()
    if allowed:
        message = f"{source_type.title()} can be added ({used}/{limit if limit is not None else 'unlimited'} used)."
    elif limit is not None and used >= int(limit):
        noun = usage_key if int(limit) != 1 else usage_key[:-1]
        more = "Contact your supplier for a licence with more." if onprem_mode() else "Upgrade your plan to add more."
        message = f"{plan} plan allows a maximum of {limit} {noun}. {more}"
    else:
        message = f"{source_type.title()} access is not included in the {plan} plan."
    return jsonify({"ok": True, "allowed": allowed, "plan_code": c.get("plan_code"), "used": used, "limit": limit, "message": message})


# ============================================================
# V10.5 CAMERA + DRONE AUTO DISCOVERY
# ============================================================
DISCOVERY_PORTS=(554,8554,8556,1935,80,443)

def _lan_ip():
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    try:s.connect(("8.8.8.8",80));return s.getsockname()[0]
    except Exception:return "127.0.0.1"
    finally:s.close()

def _port(ip,p,t=.35):
    try:
        with socket.create_connection((ip,p),timeout=t):return True
    except Exception:return False

def _windows_neighbors():
    found={}
    try:
        p=run_background_command(["arp","-a"],capture_output=True,text=True,timeout=3)
        for line in (p.stdout or "").splitlines():
            m=re.search(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17})\s+",line)
            if m:
                ip,mac=m.group(1),m.group(2).lower()
                if ipaddress.ip_address(ip).is_private and not ip.endswith(".255"):found[ip]=mac
    except Exception:pass
    return found

def _probe_neighbor(item):
    ip,mac=item; ports=[p for p in DISCOVERY_PORTS if _port(ip,p)]
    if not ports:return None
    kind="camera_candidate" if 554 in ports else ("stream_candidate" if any(p in ports for p in (8554,8556,1935)) else "network_device")
    return {"ip":ip,"mac":mac,"ports":ports,"kind":kind,"confidence":"medium" if kind!="network_device" else "low"}

@app.route("/api/discovery/scan",methods=["POST"])
def discovery_scan():
    host=_lan_ip()
    try:net=ipaddress.ip_network(host+"/24",strict=False)
    except Exception:return jsonify({"ok":False,"error":"Local IPv4 network not found","devices":[]}),400
    if ipaddress.ip_address(host).is_loopback:
        return jsonify({"ok":False,"error":"No LAN connection detected","devices":[]}),400
    known={str(v.get("mac", "")).lower():name for name,v in _load_recovery_state().get("cameras",{}).items() if v.get("mac")}
    neighbors={ip:mac for ip,mac in _windows_neighbors().items() if ipaddress.ip_address(ip) in net}
    # Probe uncached addresses too; ARP only contains recently contacted devices.
    for address in net.hosts():
        if str(address)!=host:neighbors.setdefault(str(address),None)
    found=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        futures=[ex.submit(_probe_neighbor,x) for x in neighbors.items()]
        done,_=concurrent.futures.wait(futures,timeout=20)
        for f in done:
            try:
                x=f.result()
                if x:found.append(x)
            except Exception:pass
    # Probing populates ARP even when the camera's stream service is closed.
    refreshed=_windows_neighbors()
    by_ip={x["ip"]:x for x in found}
    for ip,mac in refreshed.items():
        if ipaddress.ip_address(ip) not in net:continue
        if ip in by_ip:by_ip[ip]["mac"]=mac
        if mac.lower() in known:
            item=by_ip.get(ip)
            if item is None:
                item={"ip":ip,"mac":mac,"ports":[]};found.append(item)
            item.update({"kind":"known_camera", "confidence":"high", "camera_name":known[mac.lower()]})
    found.sort(key=lambda x:tuple(int(v) for v in x["ip"].split(".")))
    return jsonify({"ok":True,"host_ip":host,"network":str(net),"devices":found,"scanned_neighbors":len(neighbors),"scan_mode":"local_subnet"})

@app.route("/api/discovery/drone")
def discovery_drone():
    host=_lan_ip()
    return jsonify({"ok":True,"host_ip":host,"mediamtx_ready":_port("127.0.0.1",8556) or _port("127.0.0.1",1935),
      "publish_url":f"rtmp://{host}:1935/drone","local_rtsp_url":"rtsp://127.0.0.1:8556/drone"})

@app.route("/api/discovery/drone/test")
def discovery_drone_test():
    if not _port("127.0.0.1",8556,.15):
        return jsonify({"ok":False,"state":"offline","message":"Drone offline — ready to connect."}),200
    ok=_test_rtsp("rtsp://127.0.0.1:8556/drone")
    return jsonify({"ok":ok,"state":"online" if ok else "waiting","message":"Drone stream detected." if ok else "Drone service ready — waiting for live video."}),200

# ============================================================
# HUD THEME (shared by every page; same look as the Drones / control page)
# ============================================================

from pages.hud import HUD_CSS  # noqa: E402

# Live camera player shared by the dashboard pages. Any element with data-live-camera
# plays the camera straight from Frigate's go2rtc relay (MSE over WebSocket, decoded by
# the browser) with detection boxes drawn on a canvas. Falls back to /video_feed (MJPEG,
# decoded by this program) when the relay is unavailable.
from pages.live_player import LIVE_PLAYER_HTML  # noqa: E402

HUD_NAV_ITEMS = [
    ("dashboard", "/", "⌂", "Dashboard"),
    ("satellite", "/satellite", "◍", "Satellite"),
    ("fleet", "/fleet", "◈", "Fleet"),
    ("robots", "/robots", "⬣", "Robots"),
    ("drone", "/drone-control", "✈", "Drone"),
    ("detector", "/drone-detector", "⌖", "Detector drones"),
    ("weapons", "/weapon-detector", "⚠", "Weapons"),
    ("devices", "/setup/add", "＋", "Devices"),
    ("settings", "/settings", "⚙", "Settings"),
]
# Pages reached from inside a tab light up that tab: 3D maps and flight safety from Drone; events, people,
# vehicles, licence and users from Settings.
NAV_ALIAS = {"virtual": "drone", "drone_grid": "drone", "robot-add": "drone", "reports": "settings", "maps": "drone", "safety": "drone", "license": "settings", "users": "settings",
             "events": "settings", "people": "settings", "vehicles": "settings"}


# The Drone tab's own tabs, shown under the top bar on each of these pages.
DRONE_TABS = [
    ("drone", "/drone-control", "✈", "Drone control"),
    ("drone_grid", "/drone-grid", "▦", "Grid view"),
    ("virtual", "/virtual-drones", "◇", "Virtual drones"),
    ("maps", "/maps", "▲", "3D maps"),
    ("safety", "/safety", "⚠", "Flight safety"),
]


def drone_tabs(active):
    if active not in {k for k, *_ in DRONE_TABS}:
        return ""
    links = "".join(f'<a href="{href}" class="{"on" if key == active else ""}"><span>{ico}</span>{label}</a>'
                    for key, href, ico, label in DRONE_TABS)
    return ('<style>.drone-tabs{display:flex;gap:2px;overflow-x:auto;scrollbar-width:none;background:#03101a;'
            'border-bottom:1px solid #12405a;padding:0 18px}.drone-tabs a{display:flex;align-items:center;gap:7px;'
            'padding:9px 14px;color:#6d8b9d;text-decoration:none;font-size:10px;letter-spacing:1.4px;text-transform:uppercase;'
            'white-space:nowrap;border-bottom:2px solid transparent}.drone-tabs a span{color:#2f7fa3;font-size:12px}'
            '.drone-tabs a:hover{color:#bfefff}.drone-tabs a.on{color:#5bd9ff;border-bottom-color:#36cfff}</style>'
            f'<nav class="drone-tabs">{links}</nav>')


# Shown at the top right of every page: the version and the edition (online / on-prem).
VERSION_LABEL = f"{APP_VERSION} · {'ON-PREM' if edition.EDITION == 'onprem' else 'ONLINE'}"


def hud_topbar(active="", nav=True):
    raw_active = active
    active = NAV_ALIAS.get(active, active)
    active_attr = ' class="active"'
    links = "".join(
        f'<a href="{href}"{active_attr if key == active else ""}><span class="ico">{ico}</span>{label}</a>'
        for key, href, ico, label in HUD_NAV_ITEMS
    ) if nav else ""
    return (
        '<header class="hud-top">'
        '<a class="hud-brand" href="/"><div class="brand-shield">A</div>'
        f'<div><div class="brand-name">{edition.BRAND_TOP}</div><div class="brand-sub">{BRAND_SUB_HTML}</div></div></a>'
        f'<nav class="hud-nav">{links}</nav>'
        '<div class="hud-clock"><b id="hudClock">--:--:--</b><span><i class="dot good"></i>SYSTEM PROTECTED</span>'
        f'<em class="hud-ver" title="{edition.PRODUCT_NAME} version">{VERSION_LABEL}</em></div>'
        '</header>'
        '<script>(function(){const c=document.getElementById("hudClock");'
        'const t=()=>{c.textContent=new Date().toLocaleTimeString()};t();setInterval(t,1000)})()</script>'
        + (drone_tabs(raw_active) if nav else "")
    )


def trial_ends_ms():
    """When this client's free trial ends (ms since 1970), or None when it isn't on a trial."""
    with cloud_lock:
        status, ends = str(cloud_state.get("organization_status") or ""), cloud_state.get("trial_ends_at")
    if onprem_mode() or status not in ("trial", "trial_expired") or not ends:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ends).replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


CHOOSE_PLAN_URL = "https://www.aisecuritycommandcenter.com/choose-plan"


@app.after_request
def _themed_dialogs(resp):
    """Every page gets the themed dialogs (uiAlert / uiConfirm / uiPrompt) and, on a free trial, its counter."""
    if resp.mimetype != "text/html" or resp.direct_passthrough or resp.status_code >= 300:
        return resp
    try:
        html = resp.get_data(as_text=True)
        if "uiDialogJs" in html:
            return resp
        add = pages.dialogs.DIALOG_HTML
        ends = trial_ends_ms()
        i = html.find("</head>")
        if i == -1:
            i = html.find("<body>") + len("<body>") if "<body>" in html else 0
        html = html[:i] + add + html[i:]
        j = html.rfind("</body>")
        j = len(html) if j == -1 else j
        off = [t["paths"][0] for k, t in TAB_FEATURES.items() if not tab_on(k)]
        tail = "".join(f'<style>a[href="{p_}"]{{display:none!important}}</style>' for p_ in off)
        if "/drone-detector" not in off and request.path not in ("/login", "/reset-signin"):
            tail += pages.dialogs.ALARM_HTML
        if ends:
            tail += pages.dialogs.trial_html(ends, CHOOSE_PLAN_URL)
        html = html[:j] + tail + html[j:]
        resp.set_data(html)
    except Exception as e:
        print("Dialog injection error:", e)
    return resp


def hud_page(title, body, active="", head="", nav=True):
    """A complete page in the HUD theme. `body` is inserted under the top bar."""
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title} — {edition.PRODUCT_NAME}</title>'
        '<link rel="stylesheet" href="/hud.css">' + head + '</head><body>'
        + hud_topbar(active, nav) + body + '</body></html>'
    )


def hud_subnav(active=""):
    """Navigation strip for the Drones & Control page, which keeps its own status top bar."""
    active = NAV_ALIAS.get(active, active)
    links = "".join(
        f'<a href="{href}" class="{"active" if key == active else ""}"><span>{ico}</span>{label}</a>'
        for key, href, ico, label in HUD_NAV_ITEMS
    )
    return (
        '<style>.hud-subnav{position:relative;z-index:15;display:flex;overflow-x:auto;background:#03101a;'
        'border-bottom:1px solid #12405a;margin-bottom:10px;scrollbar-width:none}'
        '.hud-subnav a{position:relative;display:flex;align-items:center;gap:8px;padding:11px 16px;color:#6d8b9d;'
        'text-decoration:none;font-size:10px;letter-spacing:1.5px;text-transform:uppercase;border-right:1px solid #123447;white-space:nowrap}'
        '.hud-subnav a span{color:#2f7fa3;font-size:13px}.hud-subnav a:hover{color:#bfefff;background:rgba(14,88,128,.12)}'
        '.hud-subnav a.active{color:#5bd9ff;background:rgba(18,151,215,.10)}'
        '.hud-subnav a.active::after{content:"";position:absolute;left:0;right:0;bottom:0;height:2px;background:#36cfff;box-shadow:0 0 10px #36cfff}'
        '</style>'
        f'<nav class="hud-subnav">{links}</nav>'
    )


@app.route("/hud.css")
def hud_css():
    return Response(HUD_CSS, mimetype="text/css", headers={"Cache-Control": "max-age=300"})


@app.route("/setup/discover")
@app.route("/setup/camera")
def setup_legacy_pages():
    return redirect("/setup/add")
# ============================================================
# V10.5 PROFESSIONAL CAMERA ONBOARDING
# ============================================================
def _edge_token():
    try:
        with open(EDGE_AGENT_CONFIG_FILE, "r", encoding="utf-8") as f:
            return str((json.load(f) or {}).get("device_token") or "")
    except Exception:
        return ""

def _safe_camera_slug(name):
    import re
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(name or "camera").strip()).strip("_").lower()
    return (s or "camera")[:40]

# Registers camera/drone sources against the plan limits (supabase/functions/edge-source-control).
EDGE_SOURCE_CONTROL_URL = os.environ.get(
    "AI_SECURITY_SOURCE_CONTROL_URL",
    "https://qfnxwuejfotofuxlyqjd.supabase.co/functions/v1/edge-source-control",
)
def _test_rtsp(url):
    cap = cv2.VideoCapture(str(url), cv2.CAP_FFMPEG)
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        ok, frame = cap.read()
        return bool(ok and frame is not None and getattr(frame, "size", 0) > 0)
    finally:
        cap.release()

def _cloud_source(method="GET", payload=None):
    if onprem_mode():
        # On-prem licence: sources are tracked on this PC only (limits checked locally).
        return {"ok": True, "offline": True, "sources": [], "source": None}
    token = _edge_token()
    if not token:
        return {"ok": False, "error": "Pair this Windows device to your customer account first."}
    if not EDGE_SOURCE_CONTROL_URL:
        return {"ok": False, "error": "Cloud camera-source sync is not available in this version. Configure the camera on this PC."}
    try:
        r = requests.request(method, EDGE_SOURCE_CONTROL_URL, headers={"x-device-token": token, "content-type":"application/json"},
                             json=payload or {}, timeout=12)
        try: data=r.json()
        except Exception: data={"error": r.text[:300]}
        data["http_status"]=r.status_code
        return data
    except Exception as e:
        return {"ok": False, "error": f"Cloud source service unavailable: {e}"}

def _write_managed_frigate(camera_name, source_url):
    """Add or update one camera in the live Frigate config, keeping everything else
    (other cameras, drone, face recognition, LPR). Customer credentials stay on this PC."""
    import copy, shutil, yaml
    if not os.path.isfile(LIVE_FRIGATE_CONFIG):
        return _write_fresh_frigate(camera_name, source_url)
    with open(LIVE_FRIGATE_CONFIG, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cameras = cfg.setdefault("cameras", {})
    template = next((c for n, c in cameras.items() if n != "drone" and isinstance(c, dict)), None)
    camera = copy.deepcopy(cameras.get(camera_name) or template or {
        "objects": {"track": ["person", "car", "motorcycle"]}, "detect": {"enabled": True}})
    camera["enabled"] = True
    camera["ffmpeg"] = {"inputs": [{"path": f"rtsp://127.0.0.1:8554/{camera_name}",
                                    "input_args": "preset-rtsp-restream", "roles": ["detect", "record"]}]}
    cameras[camera_name] = camera
    cfg.setdefault("go2rtc", {}).setdefault("streams", {})[camera_name] = [source_url]
    shutil.copyfile(LIVE_FRIGATE_CONFIG, LIVE_FRIGATE_CONFIG + ".before-camera-setup")
    _save_frigate_config(cfg)

def _write_fresh_frigate(camera_name, source_url):
    # No live config yet (first setup): write a minimal one where Frigate reads it.
    import yaml
    cfg = {
      "mqtt":{"host":"host.docker.internal","port":1883},
      "go2rtc":{"streams":{camera_name: [source_url]}},
      # Same defaults as edge/runtime/frigate/config.example.yaml.
      "detectors":{"cpu1":{"type":"cpu","num_threads":3}},
      "record":{"enabled":True,"motion":{"days":3},
                "alerts":{"retain":{"days":14,"mode":"motion"}},"detections":{"retain":{"days":14,"mode":"motion"}}},
      "snapshots":{"enabled":True,"bounding_box":True,"retain":{"default":14}},
      "objects":{"track":["person","car","motorcycle"]},
      "cameras":{camera_name:{
        "ffmpeg":{"inputs":[
          {"path":f"rtsp://127.0.0.1:8554/{camera_name}","input_args":"preset-rtsp-restream","roles":["detect","record"]}
        ]},
        "detect":{"enabled":True}
      }}
    }
    os.makedirs(os.path.dirname(LIVE_FRIGATE_CONFIG), exist_ok=True)
    tmp=LIVE_FRIGATE_CONFIG+".tmp"
    with open(tmp,"w",encoding="utf-8") as f:
        yaml.safe_dump(cfg,f,sort_keys=False)
    _replace_file(tmp,LIVE_FRIGATE_CONFIG)

def _restart_frigate():
    try:
        p=run_background_command(["docker","restart","frigate"],capture_output=True,text=True,timeout=45)
        return p.returncode==0, (p.stdout or p.stderr).strip()
    except Exception as e:
        return False,str(e)

@app.route("/api/setup/cameras")
def api_setup_cameras():
    return jsonify(_cloud_source("GET"))

@app.route("/api/setup/camera/test", methods=["POST"])
def api_setup_camera_test():
    data=request.get_json(silent=True) or {}
    url=str(data.get("rtsp_url") or "").strip()
    if not url.lower().startswith(("rtsp://","rtsps://")):
        return jsonify({"ok":False,"error":"Enter a valid RTSP camera address."}),400
    ok=_test_rtsp(url)
    return jsonify({"ok":ok,"message":"Camera stream connected successfully." if ok else "Could not open the camera stream. Check the address, credentials and camera RTSP setting."}), (200 if ok else 400)

@app.route("/api/setup/camera", methods=["POST"])
def api_setup_camera():
    global CAMERA_NAME, STREAM, CAMERA_STATE_TOPIC, CAMERA_SET_TOPIC
    data=request.get_json(silent=True) or {}
    display=str(data.get("name") or "Camera").strip()[:80]
    url=str(data.get("rtsp_url") or "").strip()
    if not url.lower().startswith(("rtsp://","rtsps://")):
        return jsonify({"ok":False,"error":"A valid RTSP address is required."}),400
    allowed=requests.get("http://127.0.0.1:%d/api/cloud/can-add-source/camera"%PORT,timeout=4).json()
    if not allowed.get("allowed"):
        return jsonify({"ok":False,"error":allowed.get("message") or "Your plan does not allow another camera."}),403
    if not _test_rtsp(url):
        return jsonify({"ok":False,"error":"Camera test failed. Nothing was changed."}),400
    slug=_safe_camera_slug(display)
    if _is_drone_name(slug):
        slug="cam_"+slug  # names starting with "drone" are reserved for drones
    if slug in _frigate_camera_names():
        return jsonify({"ok":False,"error":f'A camera named "{slug}" already exists. Choose another name.'}),409
    cloud=_cloud_source("POST",{"source_type":"camera","name":display})
    if not cloud.get("ok"):
        return jsonify({"ok":False,"error":cloud.get("error") or "Cloud registration failed."}),409
    try:
        # The first camera becomes the main camera; later ones join the multi-camera grid.
        is_first = CAMERA_NAME not in _frigate_camera_names()
        _write_managed_frigate(slug,url)
        if is_first:
            settings=load_local_settings();settings.update({"camera_name":slug,"camera_stream":f"rtsp://localhost:8554/{slug}","camera_display_name":display})
            tmp=LOCAL_SETTINGS_FILE+".tmp"
            with open(tmp,"w",encoding="utf-8") as f: json.dump(settings,f,indent=2)
            _replace_file(tmp,LOCAL_SETTINGS_FILE)
            CAMERA_NAME=slug;STREAM=f"rtsp://localhost:8554/{slug}"
            CAMERA_STATE_TOPIC=f"frigate/{slug}/enabled/state";CAMERA_SET_TOPIC=f"frigate/{slug}/enabled/set"
        restarted,msg=_restart_frigate()
        return jsonify({"ok":True,"source":cloud.get("source"),"camera_name":slug,"frigate_restarted":restarted,
                        "message":"Camera added. Frigate restarted." if restarted else "Camera saved. Restart Frigate to activate it.",
                        "restart_detail":msg})
    except Exception as e:
        # Roll back cloud registration if local setup fails.
        sid=((cloud.get("source") or {}).get("id"))
        if sid:_cloud_source("DELETE",{"id":sid})
        return jsonify({"ok":False,"error":f"Camera setup failed safely: {e}"}),500

def _save_frigate_config(cfg):
    """Write the live Frigate config. Docker or Frigate can hold the file open for a few seconds
    (e.g. while Frigate restarts), which makes Windows refuse the swap, so retry, then write in place."""
    tmp = LIVE_FRIGATE_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, sort_keys=False)
    for _ in range(20):
        try:
            _replace_file(tmp, LIVE_FRIGATE_CONFIG)
            return
        except PermissionError:
            time.sleep(0.5)
    with open(tmp, "r", encoding="utf-8") as src, open(LIVE_FRIGATE_CONFIG, "w", encoding="utf-8") as dst:
        dst.write(src.read())
    try:
        os.remove(tmp)
    except OSError:
        pass


def _frigate_camera_names():
    """Camera names in the live Frigate config (main camera, extra cameras and drones)."""
    try:
        with open(LIVE_FRIGATE_CONFIG, "r", encoding="utf-8") as f:
            return list(((yaml.safe_load(f) or {}).get("cameras") or {}).keys())
    except Exception:
        return []


def _is_drone_name(name):
    return str(name).lower().startswith("drone")


def _is_dock_name(name):
    """A DJI Dock's video in Frigate (dock1, dock2, …): counted by the dock licence, not as a camera or a drone."""
    n = str(name).lower()
    return n.startswith("dock") and n[4:].isdigit()


def _write_drone_frigate(name):
    """Add one more drone to the live Frigate config, using the first drone's settings.
    The DJI app publishes to rtmp://<PC>:1935/<name>; MediaMTX serves it at :8556/<name>."""
    import copy, shutil
    with open(LIVE_FRIGATE_CONFIG, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cameras = cfg.setdefault("cameras", {})
    camera = copy.deepcopy(cameras.get(DRONE_CAMERA_NAME) or {
        "objects": {"track": ["person", "car", "motorcycle"]},
        "detect": {"enabled": True, "width": DRONE_FRAME_WIDTH, "height": DRONE_FRAME_HEIGHT, "fps": 5}})
    camera["enabled"] = True
    camera["ffmpeg"] = {"inputs": [{"path": f"rtsp://127.0.0.1:8554/{name}",
                                    "input_args": "preset-rtsp-restream", "roles": ["detect", "record"]}]}
    cameras[name] = camera
    cfg.setdefault("go2rtc", {}).setdefault("streams", {})[name] = [f"rtsp://host.docker.internal:8556/{name}"]
    shutil.copyfile(LIVE_FRIGATE_CONFIG, LIVE_FRIGATE_CONFIG + ".before-drone-setup")
    _save_frigate_config(cfg)


@app.route("/api/setup/drone", methods=["POST"])
def api_setup_drone():
    allowed = requests.get("http://127.0.0.1:%d/api/cloud/can-add-source/drone" % PORT, timeout=4).json()
    if not allowed.get("allowed"):
        return jsonify({"ok": False, "error": allowed.get("message") or "Your plan does not allow another drone."}), 403
    existing = set(_frigate_camera_names())
    n = 1 if DRONE_CAMERA_NAME not in existing else 2
    while n > 1 and f"{DRONE_CAMERA_NAME}{n}" in existing:
        n += 1
    name = DRONE_CAMERA_NAME if n == 1 else f"{DRONE_CAMERA_NAME}{n}"
    cloud = _cloud_source("POST", {"source_type": "drone", "name": f"Drone {n}"})
    if not cloud.get("ok"):
        return jsonify({"ok": False, "error": cloud.get("error") or "Cloud registration failed."}), 409
    try:
        _write_drone_frigate(name)
        restarted, msg = _restart_frigate()
        return jsonify({"ok": True, "name": name, "publish_url": f"rtmp://{_lan_ip()}:1935/{name}",
                        "frigate_restarted": restarted,
                        "message": f"Drone {n} added. In DJI Fly, stream RTMP to the address shown."})
    except Exception as e:
        sid = ((cloud.get("source") or {}).get("id"))
        if sid:
            _cloud_source("DELETE", {"id": sid})
        return jsonify({"ok": False, "error": f"Drone setup failed safely: {e}"}), 500


# Licence limits are enforced on what Frigate actually runs, however the camera or drone was
# added (wizard, launcher or a hand-edited config): sources beyond the limit are switched off.
over_limit_sources = set()


def _sources_over_limit(names=None):
    names = names if names is not None else _frigate_camera_names()
    with cloud_lock:
        limits = dict(cloud_state.get("limits") or {})
    cams = [n for n in names if not _is_drone_name(n) and not _is_dock_name(n)]
    drones = [n for n in names if _is_drone_name(n)]
    # Keep the main camera / first drone, then the rest in config order.
    cams.sort(key=lambda n: n != CAMERA_NAME)
    drones.sort(key=lambda n: n != DRONE_CAMERA_NAME)
    over = set()
    for group, limit in ((cams, limits.get("cameras")), (drones, limits.get("drones"))):
        if limit is not None:
            over.update(group[max(0, int(limit)):])
    return over


def _enforce_source_limits_worker():
    global over_limit_sources
    while True:
        try:
            over = _sources_over_limit()
            if over != over_limit_sources:
                if over:
                    print("Licence limit: switching off", ", ".join(sorted(over)))
                over_limit_sources = over
            if over and mqtt_connected and mqtt_client is not None:
                for name in over:
                    mqtt_client.publish(f"frigate/{name}/enabled/set", "OFF")
        except Exception as e:
            print("Licence limit check error:", e)
        time.sleep(30)


@app.route("/api/cameras")
def api_cameras():
    """Every camera and drone Frigate knows, with live status, for the multi-camera grid."""
    names = _frigate_camera_names()
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=3).json().get("cameras") or {}
    except Exception:
        stats = {}
    settings = load_local_settings()
    hidden = set(settings.get("hidden_feeds") or [])
    paused = set(settings.get("paused_sources") or [])
    items = []
    for name in names:
        fps = float((stats.get(name) or {}).get("camera_fps") or 0)
        items.append({"name": name, "kind": "drone" if _is_drone_name(name) else "camera",
                      "online": fps > 0, "fps": round(fps, 1),
                      "primary": name in (CAMERA_NAME, DRONE_CAMERA_NAME),
                      "feed_visible": name not in hidden, "paused": name in paused or name in over_limit_sources,
                      "over_limit": name in over_limit_sources})
    return jsonify({"ok": True, "main": CAMERA_NAME, "drone": DRONE_CAMERA_NAME, "cameras": items})


def _known_source_or_404(name):
    if name not in _frigate_camera_names():
        return jsonify({"ok": False, "error": "Unknown camera or drone."}), 404
    return None


@app.route("/api/sources/<name>/feed", methods=["POST"])
def api_source_feed(name):
    """Show or hide a live feed on the dashboard (display only; recording and AI continue)."""
    err = _known_source_or_404(name)
    if err:
        return err
    visible = bool((request.get_json(silent=True) or {}).get("visible"))
    hidden = set(load_local_settings().get("hidden_feeds") or [])
    (hidden.discard if visible else hidden.add)(name)
    save_local_settings({"hidden_feeds": sorted(hidden)})
    return jsonify({"ok": True, "name": name, "feed_visible": visible})


@app.route("/api/sources/<name>/pause", methods=["POST"])
def api_source_pause(name):
    """Stop or start Frigate's processing for an added camera/drone without removing it."""
    err = _known_source_or_404(name)
    if err:
        return err
    if name in (CAMERA_NAME, DRONE_CAMERA_NAME):
        return jsonify({"ok": False, "error": "Use the Camera AI / Drone AI switch for the main camera and drone."}), 400
    if not mqtt_connected or mqtt_client is None:
        return jsonify({"ok": False, "error": "MQTT is offline."}), 503
    paused = bool((request.get_json(silent=True) or {}).get("paused"))
    if not paused and name in _sources_over_limit():
        return jsonify({"ok": False, "error": "This source is beyond your licence limit. Remove another source or upgrade the licence."}), 403
    mqtt_client.publish(f"frigate/{name}/enabled/set", "OFF" if paused else "ON")
    current = set(load_local_settings().get("paused_sources") or [])
    (current.add if paused else current.discard)(name)
    save_local_settings({"paused_sources": sorted(current)})
    return jsonify({"ok": True, "name": name, "paused": paused})


@app.route("/api/sources/<name>", methods=["DELETE"])
def api_source_remove(name):
    """Remove an added camera/drone from Frigate and free its slot on the plan."""
    import shutil
    err = _known_source_or_404(name)
    if err:
        return err
    if name in (CAMERA_NAME, DRONE_CAMERA_NAME):
        return jsonify({"ok": False, "error": "The main camera and first drone can't be removed here."}), 400
    try:
        return _remove_source(name)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Could not update the camera settings file ({e.strerror or e}). Wait a few seconds and try again."}), 409


def _remove_source(name):
    import shutil
    with open(LIVE_FRIGATE_CONFIG, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    (cfg.get("cameras") or {}).pop(name, None)
    ((cfg.get("go2rtc") or {}).get("streams") or {}).pop(name, None)
    shutil.copyfile(LIVE_FRIGATE_CONFIG, LIVE_FRIGATE_CONFIG + ".before-remove-" + name)
    _save_frigate_config(cfg)
    settings = load_local_settings()
    save_local_settings({k: sorted(set(settings.get(k) or []) - {name}) for k in ("hidden_feeds", "paused_sources")})
    # Free the plan slot: drones are registered as "Drone N", cameras by their name.
    label = f"Drone {name[len(DRONE_CAMERA_NAME):]}" if _is_drone_name(name) else name
    cloud_note = ""
    sources = _cloud_source("GET").get("sources") or []
    match = next((s for s in sources if str(s.get("name", "")).lower() in (label.lower(), name.lower())), None)
    if match:
        if not _cloud_source("DELETE", {"id": match.get("id")}).get("ok"):
            cloud_note = " (could not free the plan slot in the cloud)"
    if _is_drone_name(name):  # forget that drone's phone link and pairing code
        _slots_cache["at"] = 0.0
        link = drone_links.get(name)
        if link and link["conn"] is not None:
            with link["lock"]:
                _drone_drop(link["conn"], "drone removed", name)
        drone_links.pop(name, None)
        try:
            os.remove(_token_file(name))
        except OSError:
            pass
    restarted, msg = _restart_frigate()
    return jsonify({"ok": True, "name": name, "frigate_restarted": restarted,
                    "message": f"{name} removed{cloud_note}."})


# ============================================================
# ADD-DEVICE WIZARD: brand presets, connection diagnosis, snapshot preview, drone QR
# ============================================================
# Main-stream RTSP paths per brand ({ch} = channel, 1 for a single camera; NVRs use 1..N).
CAMERA_BRANDS = {
    "hikvision": {"label": "Hikvision / HiLook / Annke", "user": "admin", "port": 554,
                  "paths": ["/Streaming/Channels/{ch}01"]},
    "dahua": {"label": "Dahua / Imou / Amcrest / Lorex", "user": "admin", "port": 554,
              "paths": ["/cam/realmonitor?channel={ch}&subtype=0"]},
    "reolink": {"label": "Reolink", "user": "admin", "port": 554,
                "paths": ["/h264Preview_{ch:02d}_main", "/Preview_{ch:02d}_main"]},
    "tapo": {"label": "TP-Link Tapo / VIGI", "user": "", "port": 554, "paths": ["/stream1"],
             "note": "Use the camera account from the Tapo app: Camera settings > Advanced > Camera account."},
    "uniview": {"label": "Uniview (UNV)", "user": "admin", "port": 554,
                "paths": ["/unicast/c{ch}/s0/live", "/media/video1"]},
    "ezviz": {"label": "EZVIZ", "user": "admin", "port": 554,
              "paths": ["/h264/ch{ch}/main/av_stream", "/Streaming/Channels/{ch}01"],
              "note": "The password is the 6-letter verification code on the camera label."},
    "axis": {"label": "Axis", "user": "root", "port": 554, "paths": ["/axis-media/media.amp"]},
    "hanwha": {"label": "Hanwha / Wisenet / Samsung", "user": "admin", "port": 554,
               "paths": ["/profile2/media.smp", "/profile1/media.smp"]},
    "other": {"label": "Other / not sure (try all)", "user": "admin", "port": 554, "paths": []},
}
# Words on a camera's web login page that identify the brand (used by the network scan).
_BRAND_HINTS = (("hikvision", ("hikvision", "doc/page/login.asp", "app-http")), ("dahua", ("dahua", "dhwebclient", "web service")),
                ("reolink", ("reolink",)), ("uniview", ("uniview", "unv")), ("axis", ("axis communications",)),
                ("hanwha", ("wisenet", "hanwha", "samsung techwin")), ("tapo", ("tapo", "tp-link")), ("ezviz", ("ezviz",)))


def _brand_paths(brand, channel):
    brands = [brand] if brand in CAMERA_BRANDS and brand != "other" else [b for b in CAMERA_BRANDS if b != "other"]
    paths = []
    for b in brands:
        for p in CAMERA_BRANDS[b]["paths"]:
            p = p.format(ch=channel)
            if p not in paths:
                paths.append(p)
    return paths


def _guess_brand(ip):
    try:
        r = requests.get(f"http://{ip}/", timeout=1.5, allow_redirects=True)
        text = (r.headers.get("Server", "") + " " + r.text[:4000]).lower()
    except Exception:
        return ""
    return next((b for b, words in _BRAND_HINTS if any(w in text for w in words)), "")


def _rtsp_describe(host, port, path, user, password, timeout=4):
    """Ask the camera for one stream (RTSP DESCRIBE). Returns the RTSP status code:
    200 = stream found, 401 = login refused, 404 = no such path. Raises OSError if unreachable."""
    import base64, hashlib
    url = f"rtsp://{host}:{port}{path}"

    def describe(auth=None):
        with socket.create_connection((host, int(port)), timeout=timeout) as s:
            s.settimeout(timeout)
            req = f"DESCRIBE {url} RTSP/1.0\r\nCSeq: {2 if auth else 1}\r\nAccept: application/sdp\r\nUser-Agent: AI-Security\r\n"
            if auth:
                req += f"Authorization: {auth}\r\n"
            s.sendall((req + "\r\n").encode())
            data = b""
            while b"\r\n\r\n" not in data and len(data) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        m = re.match(r"RTSP/1\.\d\s+(\d{3})", head)
        return (int(m.group(1)) if m else 0), head

    code, head = describe()
    if code != 401 or not (user or password):
        return code
    challenges = [l.split(":", 1)[1].strip() for l in head.split("\r\n") if l.lower().startswith("www-authenticate:")]
    digest = next((c for c in challenges if c.lower().startswith("digest")), None)
    if digest:
        p = dict(re.findall(r'(\w+)="?([^",]*)"?', digest[6:]))
        realm, nonce = p.get("realm", ""), p.get("nonce", "")
        ha1 = hashlib.md5(f"{user}:{realm}:{password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"DESCRIBE:{url}".encode()).hexdigest()
        auth = f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{url}"'
        if "auth" in p.get("qop", ""):
            cnonce, nc = os.urandom(8).hex(), "00000001"
            auth += f', qop=auth, nc={nc}, cnonce="{cnonce}", response="' + \
                hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode()).hexdigest() + '"'
        else:
            auth += ', response="' + hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest() + '"'
    else:
        auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return describe(auth)[0]


def _snapshot(url):
    """One frame from the stream: (jpeg data URI, width, height, fps) or None."""
    import base64
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG,
                           [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 8000])
    try:
        ok, frame = cap.read()
        if not ok or frame is None or not getattr(frame, "size", 0):
            return None
        h, w = frame.shape[:2]
        fps = cap.get(cv2.CAP_PROP_FPS) or 0
    finally:
        cap.release()
    preview = cv2.resize(frame, (640, max(1, int(h * 640 / w)))) if w > 640 else frame
    ok, jpg = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return ("data:image/jpeg;base64," + base64.b64encode(jpg.tobytes()).decode()) if ok else "", w, h, round(fps if 0 < fps < 121 else 0)


def _probe_camera(data):
    """Find a working stream from brand + IP + login (or a full RTSP address) and explain failures."""
    from urllib.parse import quote, unquote, urlsplit
    full = str(data.get("rtsp_url") or "").strip()
    if full:
        if not full.lower().startswith(("rtsp://", "rtsps://")):
            return {"ok": False, "error": "The address must start with rtsp://"}
        u = urlsplit(full)
        ip, port = u.hostname or "", u.port or 554
        user, password = unquote(u.username or ""), unquote(u.password or "")
        paths = [(u.path or "/") + (("?" + u.query) if u.query else "")]
        brand, channel = "custom", 1
    else:
        ip = str(data.get("ip") or "").strip()
        brand = str(data.get("brand") or "other")
        port = int(data.get("port") or CAMERA_BRANDS.get(brand, {}).get("port") or 554)
        user, password = str(data.get("user") or ""), str(data.get("password") or "")
        channel = max(1, min(64, int(data.get("channel") or 1)))
        paths = _brand_paths(brand, channel)
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return {"ok": False, "error": "Enter the camera's IP address, for example 192.168.1.64."}
    if not _port(ip, port, 1.5):
        if any(_port(ip, p, 1.0) for p in (80, 443, 8000)):
            return {"ok": False, "kind": "rtsp_closed",
                    "error": f"The device at {ip} is online, but its RTSP port {port} is closed. "
                             "Turn on RTSP in the camera's settings, or check the port number."}
        return {"ok": False, "kind": "unreachable",
                "error": f"No device answers at {ip}. Check the IP address, the cable / Wi-Fi, "
                         "and that the camera is on the same network as this PC."}
    login_refused = False
    for path in paths:
        try:
            code = _rtsp_describe(ip, port, path, user, password)
        except OSError:
            continue
        if code == 401:
            login_refused = True
            break  # cameras check the login before the path, so other paths won't help
        if code != 200:
            continue
        url = f"rtsp://{quote(user, safe='')}:{quote(password, safe='')}@{ip}:{port}{path}" if (user or password) \
            else f"rtsp://{ip}:{port}{path}"
        shot = _snapshot(url)
        if not shot:
            return {"ok": False, "kind": "no_video",
                    "error": "The camera accepted the login but sent no video. Set its video codec to H.264 "
                             "(or H.265) in the camera's settings and try again."}
        image, w, h, fps = shot
        if brand == "other":
            brand = next((b for b in CAMERA_BRANDS if b != "other" and path in _brand_paths(b, channel)), "other")
        return {"ok": True, "rtsp_url": url, "brand": brand, "path": path, "snapshot": image,
                "width": w, "height": h, "fps": fps,
                "message": f"Camera connected: {w}×{h}" + (f" at {fps} fps" if fps else "") + "."}
    if login_refused:
        return {"ok": False, "kind": "auth", "error": "The camera refused the username or password. "
                "Check them (they are the camera's own login, not your Wi-Fi password)."}
    return {"ok": False, "kind": "path",
            "error": "The camera answered but none of the stream addresses for this brand worked. "
                     "Pick the exact brand, or use “Enter full RTSP address”."}


# ---------- whole recorder (NVR/DVR) in one step ----------
# Lower-resolution "sub" streams per brand, for recorders with many channels (less CPU; faces/plates
# are read best from the main stream).
SUB_STREAM_PATHS = {"hikvision": "/Streaming/Channels/{ch}02", "dahua": "/cam/realmonitor?channel={ch}&subtype=1",
                    "reolink": "/h264Preview_{ch:02d}_sub", "uniview": "/unicast/c{ch}/s1/live",
                    "ezviz": "/h264/ch{ch}/sub/av_stream", "tapo": "/stream2"}
RECORDER_MAX_CHANNELS = 64


def _recorder_api(ip, user, password, http_port=80):
    """Ask the recorder itself (Hikvision ISAPI / Dahua CGI) for brand, model and channel names.
    Only a successful answer counts; a refused login is left to the RTSP check, which reports it reliably."""
    from requests.auth import HTTPDigestAuth, HTTPBasicAuth
    base = f"http://{ip}:{http_port}"
    for auth in (HTTPDigestAuth(user, password), HTTPBasicAuth(user, password)):
        try:
            r = requests.get(base + "/ISAPI/System/deviceInfo", auth=auth, timeout=4)
            if r.status_code == 200 and "<DeviceInfo" in r.text:
                model = (re.search(r"<model>([^<]*)</model>", r.text) or re.search(r"<deviceName>([^<]*)</deviceName>", r.text))
                chans = []
                for path in ("/ISAPI/ContentMgmt/InputProxy/channels", "/ISAPI/System/Video/inputs/channels"):
                    c = requests.get(base + path, auth=auth, timeout=6)
                    if c.status_code == 200:
                        for block in re.findall(r"<(?:InputProxyChannel|VideoInputChannel)>(.*?)</(?:InputProxyChannel|VideoInputChannel)>", c.text, re.S):
                            cid = re.search(r"<id>(\d+)</id>", block)
                            name = re.search(r"<name>([^<]*)</name>", block)
                            if cid and int(cid.group(1)) not in [x["ch"] for x in chans]:
                                chans.append({"ch": int(cid.group(1)), "name": (name.group(1).strip() if name else "")})
                return {"brand": "hikvision", "model": model.group(1) if model else "Hikvision recorder", "channels": sorted(chans, key=lambda x: x["ch"]), }
        except requests.RequestException:
            break
    for auth in (HTTPDigestAuth(user, password), HTTPBasicAuth(user, password)):
        try:
            r = requests.get(base + "/cgi-bin/magicBox.cgi?action=getDeviceType", auth=auth, timeout=4)
            if r.status_code == 200 and "type=" in r.text:
                model = r.text.split("=", 1)[1].strip()
                chans = []
                t = requests.get(base + "/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle", auth=auth, timeout=6)
                if t.status_code == 200:
                    for idx, name in re.findall(r"table\.ChannelTitle\[(\d+)\]\.Name=([^\r\n]*)", t.text):
                        chans.append({"ch": int(idx) + 1, "name": name.strip()})
                return {"brand": "dahua", "model": model or "Dahua recorder", "channels": chans, }
        except requests.RequestException:
            break
    return None


def _channel_url(brand, ip, port, user, password, ch, sub=False):
    from urllib.parse import quote
    path = (SUB_STREAM_PATHS.get(brand) if sub else None) or CAMERA_BRANDS[brand]["paths"][0]
    cred = f"{quote(user, safe='')}:{quote(password, safe='')}@" if (user or password) else ""
    return f"rtsp://{cred}{ip}:{port}{path.format(ch=ch)}", path.format(ch=ch)


def _thumb(url):
    shot = _snapshot(url)
    if not shot:
        return None
    image, w, h, fps = shot
    return {"snapshot": image, "width": w, "height": h, "fps": fps}


def scan_recorder(data):
    ip = str(data.get("ip") or "").strip()
    user, password = str(data.get("user") or ""), str(data.get("password") or "")
    rtsp_port = int(data.get("port") or 554)
    sub = bool(data.get("sub_stream"))
    brand = str(data.get("brand") or "other")
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return {"ok": False, "error": "Enter the recorder's IP address, for example 192.168.1.100."}
    if not _port(ip, rtsp_port, 1.5):
        if any(_port(ip, p, 1.0) for p in (80, 443, 8000, 37777)):
            return {"ok": False, "error": f"The recorder at {ip} is online but its RTSP port {rtsp_port} is closed. Turn on RTSP in the recorder's network settings."}
        return {"ok": False, "error": f"No device answers at {ip}. Check the IP address and that the recorder is on the same network."}

    api = _recorder_api(ip, user, password) if brand in ("other", "hikvision", "dahua") else None
    if api:
        brand = api["brand"]
    model = (api or {}).get("model") or ""
    channels = (api or {}).get("channels") or []

    if brand == "other":
        # Unknown brand: find which brand's stream address the recorder answers on channel 1.
        for b in [b for b in CAMERA_BRANDS if b != "other"]:
            try:
                code = _rtsp_describe(ip, rtsp_port, CAMERA_BRANDS[b]["paths"][0].format(ch=1), user, password)
            except OSError:
                continue
            if code == 401:
                return {"ok": False, "error": "The recorder refused the username or password."}
            if code == 200:
                brand = b
                break
        if brand == "other":
            return {"ok": False, "error": "Could not recognise this recorder. Choose its brand, or add cameras one by one with their RTSP address."}
    if brand not in CAMERA_BRANDS or not CAMERA_BRANDS[brand]["paths"]:
        return {"ok": False, "error": "This brand cannot be scanned as a recorder; add its cameras one by one."}

    if not channels:  # no API: try channel numbers until several in a row are missing
        misses = 0
        # Brands whose stream address has no channel number are single cameras, not recorders.
        last = RECORDER_MAX_CHANNELS if "{ch" in CAMERA_BRANDS[brand]["paths"][0] else 1
        for ch in range(1, last + 1):
            try:
                code = _rtsp_describe(ip, rtsp_port, _channel_url(brand, ip, rtsp_port, user, password, ch, sub)[1], user, password, timeout=3)
            except OSError:
                code = 0
            if code == 401:
                return {"ok": False, "error": "The recorder refused the username or password."}
            if code == 200:
                channels.append({"ch": ch, "name": ""})
                misses = 0
            else:
                misses += 1
                if misses >= 4 and ch >= 4:
                    break

    def probe(c):
        url, path = _channel_url(brand, ip, rtsp_port, user, password, c["ch"], sub)
        info = _thumb(url)
        return {"ch": c["ch"], "name": c["name"] or f"Camera {c['ch']}", "rtsp_url": url, "online": bool(info), **(info or {})}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        found = list(ex.map(probe, channels[:RECORDER_MAX_CHANNELS]))
    allowed = requests.get("http://127.0.0.1:%d/api/cloud/can-add-source/camera" % PORT, timeout=4).json()
    limit, used = allowed.get("limit"), int(allowed.get("used") or 0)
    return {"ok": True, "brand": brand, "brand_label": CAMERA_BRANDS[brand]["label"], "model": model, "channels": found,
            "existing": _frigate_camera_names(), "can_add": None if limit is None else max(0, int(limit) - used)}


def add_cameras_batch(cameras):
    """Add several cameras with a single Frigate restart. Returns (added, errors)."""
    global CAMERA_NAME, STREAM, CAMERA_STATE_TOPIC, CAMERA_SET_TOPIC
    added, errors = [], []
    existing = set(_frigate_camera_names())
    for cam in cameras:
        display = str(cam.get("name") or "Camera").strip()[:80]
        url = str(cam.get("rtsp_url") or "").strip()
        if not url.lower().startswith(("rtsp://", "rtsps://")):
            errors.append(f"{display}: invalid address"); continue
        allowed = requests.get("http://127.0.0.1:%d/api/cloud/can-add-source/camera" % PORT, timeout=4).json()
        if not allowed.get("allowed"):
            errors.append(f"{display}: {allowed.get('message') or 'licence limit reached'}"); break
        slug = _safe_camera_slug(display)
        if _is_drone_name(slug):
            slug = "cam_" + slug
        base, n = slug, 2
        while slug in existing:
            slug = f"{base}_{n}"[:40]; n += 1
        cloud = _cloud_source("POST", {"source_type": "camera", "name": display})
        if not cloud.get("ok"):
            errors.append(f"{display}: {cloud.get('error') or 'registration failed'}"); continue
        try:
            is_first = CAMERA_NAME not in existing
            _write_managed_frigate(slug, url)
            existing.add(slug)
            if is_first:
                settings = load_local_settings()
                settings.update({"camera_name": slug, "camera_stream": f"rtsp://localhost:8554/{slug}", "camera_display_name": display})
                tmp = LOCAL_SETTINGS_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(settings, f, indent=2)
                _replace_file(tmp, LOCAL_SETTINGS_FILE)
                CAMERA_NAME = slug; STREAM = f"rtsp://localhost:8554/{slug}"
                CAMERA_STATE_TOPIC = f"frigate/{slug}/enabled/state"; CAMERA_SET_TOPIC = f"frigate/{slug}/enabled/set"
            added.append({"name": display, "camera_name": slug})
        except Exception as e:
            sid = ((cloud.get("source") or {}).get("id"))
            if sid:
                _cloud_source("DELETE", {"id": sid})
            errors.append(f"{display}: {e}")
    restarted = _restart_frigate()[0] if added else False
    return added, errors, restarted


@app.route("/api/setup/recorder/scan", methods=["POST"])
def api_setup_recorder_scan():
    try:
        result = scan_recorder(request.get_json(silent=True) or {})
    except Exception as e:
        result = {"ok": False, "error": f"Scan failed: {e}"}
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/setup/recorder/add", methods=["POST"])
def api_setup_recorder_add():
    cams = (request.get_json(silent=True) or {}).get("cameras") or []
    if not isinstance(cams, list) or not cams:
        return jsonify({"ok": False, "error": "Choose at least one camera."}), 400
    added, errors, restarted = add_cameras_batch(cams[:RECORDER_MAX_CHANNELS])
    msg = f"{len(added)} camera(s) added" + (". Video processing restarted." if restarted else ".")
    return jsonify({"ok": bool(added), "added": added, "errors": errors, "message": msg + ((" Not added: " + "; ".join(errors)) if errors else "")}), (200 if added else 409)


@app.route("/api/setup/brands")
def api_setup_brands():
    return jsonify({"ok": True, "brands": [{"id": k, "label": v["label"], "user": v["user"], "port": v["port"],
                                            "note": v.get("note", "")} for k, v in CAMERA_BRANDS.items()]})


@app.route("/api/setup/camera/probe", methods=["POST"])
def api_setup_camera_probe():
    try:
        result = _probe_camera(request.get_json(silent=True) or {})
    except Exception as e:
        result = {"ok": False, "error": f"Camera test failed: {e}"}
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/setup/scan", methods=["POST"])
def api_setup_scan():
    """Network scan for the wizard: camera candidates first, with a brand guess."""
    resp = discovery_scan()
    data = (resp[0] if isinstance(resp, tuple) else resp).get_json()
    cams = [d for d in data.get("devices") or [] if 554 in (d.get("ports") or []) or d.get("kind") == "known_camera"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for d, brand in zip(cams, ex.map(lambda d: _guess_brand(d["ip"]), cams)):
            d["brand"] = brand
    data["cameras"] = cams
    return jsonify(data)


def _qr_svg(text):
    try:
        import segno
        return segno.make(text, error="m").svg_inline(scale=4, dark="#02131d", light="#ffffff", border=2)
    except Exception:
        return ""


@app.route("/api/setup/drones")
def api_setup_drones():
    """Every drone slot with its DJI Fly RTMP address (and QR code) and live status."""
    host = _lan_ip()
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=3).json().get("cameras") or {}
    except Exception:
        stats = {}
    drones = []
    for name in _frigate_camera_names():
        if not _is_drone_name(name):
            continue
        url = f"rtmp://{host}:1935/{name}"
        drones.append({"name": name, "publish_url": url, "qr": _qr_svg(url), "primary": name == DRONE_CAMERA_NAME,
                       "online": float((stats.get(name) or {}).get("camera_fps") or 0) > 0})
    return jsonify({"ok": True, "host_ip": host, "receiver_ready": _port("127.0.0.1", 1935, .3), "drones": drones})


@app.route("/setup/add")
def setup_add_page():
    return DEVICE_WIZARD_PAGE


DEVICE_WIZARD_PAGE = hud_page("Devices", pages.device_wizard.BODY, active="devices")


# ============================================================
# DRONE LINK: fly the drone from this PC through the "Drone Link" phone app
# ============================================================
# The phone (DJI MSDK app on the RC-N1/N2) connects to this PC over the LAN (TCP, one JSON
# message per line), proves it knows the pairing token (HMAC of a random challenge), then
# streams telemetry and carries out commands. The dashboard itself stays localhost-only.
#   PC -> phone: challenge, welcome, ping (heartbeat), cmd {id, cmd, args}, stick {x,y,z,r}
#   phone -> PC: hello {mac}, tel {...}, ack {id, ok, error}, event {msg}
# Safety: the phone zeroes the sticks when no stick update arrives for 0.5 s and releases
# control when the heartbeat stops for 1.5 s; the pilot's RC can always take control back.
DRONE_LINK_PORT = int(os.environ.get("AI_SECURITY_DRONE_LINK_PORT", "8765"))
DRONE_LINK_TOKEN_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "drone_link_token")
DRONE_STICK_TIMEOUT = 0.4    # browser stopped sending sticks -> send zero sticks (hover)
# max_distance_m: how far from its home point a drone may be sent (route stops, fly-to-a-point, responses).
# None = no limit: switched off for now on the owner's request (23 Nov 2026), to be put back (was 500 m).
DRONE_LIMITS = {"max_altitude_m": 120, "max_distance_m": None, "max_speed_level": 0.5}
DRONE_PLAN_RADIUS_M = 500  # area used for planning (radio coverage map, Smart patrol stops), whatever the limit


def too_far_from_home(dist_m):
    """True when the distance-from-home limit is on and dist_m is beyond it."""
    lim = DRONE_LIMITS["max_distance_m"]
    return lim is not None and dist_m > lim
DRONE_COMMANDS = {"takeoff", "land", "cancel_land", "confirm_land", "goto", "goto_cancel", "go_home", "cancel_go_home", "hover",
                  "control_on", "control_off", "gimbal", "photo", "record_start", "record_stop",
                  "sim_on", "sim_off", "stream_on", "stream_off"}
def _new_link():
    return {"conn": None, "lock": threading.Lock(), "telemetry": {}, "tel_at": 0.0, "device": "",
            "connected_at": 0.0, "events": [], "acks": {}, "next_id": 1, "stick_at": 0.0,
            "stick_active": False, "error": ""}


# One link per drone slot (drone, drone2, …: the drone cameras in Frigate, up to the licence).
# Each slot has its own phone, pairing code, telemetry and video path rtmp://PC:1935/<slot>.
drone_links = {DRONE_CAMERA_NAME: _new_link()}
drone_link = drone_links[DRONE_CAMERA_NAME]  # the first drone
drone_ack_cond = threading.Condition()


_slots_cache = {"at": 0.0, "slots": [DRONE_CAMERA_NAME]}


def drone_slots():
    """Drone slots in order (first drone first); always at least the first one."""
    if time.time() - _slots_cache["at"] > 5:  # sticks call this 10x per second; the config rarely changes
        names = {n for n in _frigate_camera_names() if _is_drone_name(n)} | {DRONE_CAMERA_NAME} | set(virtual_drones) | set(mavlink_drones)
        _slots_cache.update(at=time.time(), slots=sorted(names, key=lambda n: (is_virtual(n), n != DRONE_CAMERA_NAME, len(n), n)))
    return list(_slots_cache["slots"])


def drone_label(slot):
    if str(slot).startswith("drone-v"):  # virtual drones (simulator)
        return "Virtual " + slot[len("drone-v"):]
    if str(slot).startswith("drone-m"):  # MAVLink drones (PX4, ArduPilot): the name given when added
        m = mavlink_drones.get(slot) if "mavlink_drones" in globals() else None
        return (m.name if m and m.name else "MAVLink " + slot[len("drone-m"):])
    return "Drone 1" if slot == DRONE_CAMERA_NAME else "Drone " + (slot[len(DRONE_CAMERA_NAME):] or "?")


def get_link(slot=None):
    return drone_links.setdefault(slot or DRONE_CAMERA_NAME, _new_link())


def _req_slot():
    slot = request.args.get("drone") or (request.get_json(silent=True) or {}).get("drone") or DRONE_CAMERA_NAME
    return slot if slot in drone_slots() else None


def drone_control_allowed():
    if onprem_mode():
        return "drone_control" in set((offline_license.get("payload") or {}).get("features") or [])
    with cloud_lock:
        explicit = "drone_control" in (cloud_state.get("features") or {})
    # Set per client in the admin portal; accounts never given that setting keep the drone-live rule.
    return cloud_feature_enabled("drone_control" if explicit else "drone_live")


# Newer features the provider can switch on or off per client licence (admin portal → client → Feature access,
# or the on-prem licence's feature list). A cloud account never given the setting, or an on-prem licence issued
# before these were listed (no "feature_set" 2), keeps them all, as before.
PREMIUM_FEATURES = ("handoff", "smart_patrol", "verified_alarms", "incident_replay", "phone_access")


def premium_allowed(key):
    if onprem_mode():
        payload = offline_license.get("payload") or {}
        return key in set(payload.get("features") or []) if int(payload.get("feature_set") or 1) >= 2 else True
    with cloud_lock:
        explicit = key in (cloud_state.get("features") or {})
        status = str(cloud_state.get("organization_status") or "unknown").lower()
    if status not in ("unknown", "active", "trial"):
        return False  # suspended or cancelled in the portal: everything is off
    return cloud_feature_enabled(key) if explicit else True


def premium_refused(key, label):
    return f"{label} isn't included in this PC's licence. Ask your provider to switch it on."


def _token_file(slot):
    return DRONE_LINK_TOKEN_FILE if slot in (None, DRONE_CAMERA_NAME) else f"{DRONE_LINK_TOKEN_FILE}_{slot}"


def drone_link_token(reset=False, slot=None):
    import secrets
    path = _token_file(slot)
    if not reset:
        try:
            with open(path, "r", encoding="utf-8") as f:
                token = f.read().strip()
            if len(token) >= 32:
                return token
        except OSError:
            pass
    token = secrets.token_hex(24)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(token)
    _replace_file(tmp, path)
    return token


def _drone_send(msg, slot=None):
    """Send one message to that drone's phone; False when it is not connected."""
    link = get_link(slot)
    with link["lock"]:
        conn = link["conn"]
        if conn is None:
            return False
        try:
            conn.sendall((json.dumps(msg, separators=(",", ":")) + "\n").encode())
            return True
        except OSError:
            _drone_drop(conn, "send failed", slot)
            return False


def _drone_drop(conn, why, slot=None):
    # Caller holds the link's lock or owns conn.
    link = get_link(slot)
    if link["conn"] is conn:
        link["conn"] = None
        link["stick_active"] = False
        link["error"] = why
        _drone_event(f"Phone disconnected ({why}).", slot)
    try:
        conn.close()
    except OSError:
        pass


def _drone_event(msg, slot=None):
    link = get_link(slot)
    link["events"] = (link["events"] + [{"at": time.time(), "msg": str(msg)[:200]}])[-30:]
    key, now = (slot, str(msg)[:110]), time.time()
    if now - _drone_event_audited.get(key, 0) > 10:  # a message repeated many times a second is logged once
        _drone_event_audited[key] = now
        audit_record("drone: " + key[1], target=slot or DRONE_CAMERA_NAME)
        if drone_response.get("active") and drone_response.get("drone") == (slot or DRONE_CAMERA_NAME):
            PIPELINE.publish("drone", camera=drone_response.get("camera"), drone=slot, text=key[1])


_drone_event_audited = {}


TRACK_EVERY_S = 2  # one GPS point every 2 s while a drone responds (for the incident's evidence pack)
_track_last = {}


def _record_track(slot, tel):
    try:
        if not (drone_response.get("active") and drone_response.get("drone") == slot and tel.get("lat") is not None):
            return
        now = time.time()
        if now - _track_last.get(slot, 0) < TRACK_EVERY_S:
            return
        _track_last[slot] = now
        INCIDENTS.add_track_point(drone_response.get("camera"), now, slot, float(tel["lat"]), float(tel["lon"]),
                                  tel.get("altitude"))
    except Exception as e:
        print("Track error:", e)


def _drone_session(conn, addr):
    import hashlib, hmac, secrets
    conn.settimeout(10)
    reader = conn.makefile("r", encoding="utf-8", newline="\n")
    nonce = secrets.token_hex(16)
    conn.sendall((json.dumps({"t": "challenge", "nonce": nonce}) + "\n").encode())
    try:
        hello = json.loads(reader.readline() or "{}")
    except ValueError:
        hello = {}
    # The pairing code the phone holds tells which drone slot it is.
    slot = next((s for s in drone_slots() if hello.get("t") == "hello" and hmac.compare_digest(
        str(hello.get("mac", "")), hmac.new(drone_link_token(slot=s).encode(), nonce.encode(), hashlib.sha256).hexdigest())), None)
    if slot is None:
        conn.sendall(b'{"t":"denied","error":"Pairing code does not match. Scan the QR code again."}\n')
        conn.close()
        print(f"Drone link: refused {addr[0]} (wrong pairing code)")
        return
    if not drone_control_allowed():
        conn.sendall(b'{"t":"denied","error":"Drone control is not included in this license."}\n')
        conn.close()
        return
    if slot in _sources_over_limit():
        conn.sendall(b'{"t":"denied","error":"This drone is beyond the licence limit."}\n')
        conn.close()
        return
    link = get_link(slot)
    with link["lock"]:
        if link["conn"] is not None:
            _drone_drop(link["conn"], "replaced by a new phone connection", slot)
        link.update({"conn": conn, "device": str(hello.get("device", ""))[:80], "connected_at": time.time(),
                     "telemetry": {}, "tel_at": 0.0, "error": ""})
        _drone_event(f"Phone connected: {link['device'] or addr[0]}", slot)
    _phones_looking.pop(str(addr[0]), None)  # paired now: no longer "looking for a PC"
    conn.settimeout(5)  # telemetry arrives 5x per second; silence means the link is gone
    _drone_send({"t": "welcome", "rtmp": f"rtmp://{_lan_ip()}:1935/{slot}", "limits": DRONE_LIMITS}, slot)
    try:
        for line in reader:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("t")
            if kind == "tel":
                msg.pop("t", None)
                link["telemetry"], link["tel_at"] = msg, time.time()
                _record_track(slot, msg)
            elif kind == "ack":
                with drone_ack_cond:
                    link["acks"][int(msg.get("id") or 0)] = msg
                    drone_ack_cond.notify_all()
            elif kind == "event":
                _drone_event(msg.get("msg", ""), slot)
    except OSError:
        pass
    finally:
        with link["lock"]:
            _drone_drop(conn, "connection closed", slot)


def _drone_heartbeat_worker():
    while True:
        time.sleep(0.25)
        for slot, link in list(drone_links.items()):
            if link["conn"] is None:
                continue
            _drone_send({"t": "ping"}, slot)
            # The browser holds the sticks by re-sending them; if it stops (tab closed, crash),
            # centre the sticks so the drone hovers.
            if link["stick_active"] and time.time() - link["stick_at"] > DRONE_STICK_TIMEOUT:
                link["stick_active"] = False
                _drone_send({"t": "stick", "x": 0, "y": 0, "z": 0, "r": 0}, slot)


def _drone_link_server():
    try:
        srv = socket.create_server(("0.0.0.0", DRONE_LINK_PORT), reuse_port=False)
    except OSError as e:
        drone_link["error"] = f"Drone link port {DRONE_LINK_PORT} unavailable: {e}"
        print(drone_link["error"])
        return
    print(f"Drone link listening on port {DRONE_LINK_PORT}")
    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=_drone_session, args=(conn, addr), daemon=True).start()


# When the PC moves to another Wi-Fi or router, its address changes and the phone can't find it at the address in
# its QR code. The Drone Link app then asks the local network (UDP broadcast); this PC answers only a phone that holds
# one of its pairing codes, and signs the answer with that code, so no other device can redirect a drone.
DRONE_DISCOVERY_PORT = int(os.environ.get("AI_SECURITY_DRONE_DISCOVERY_PORT", "8766"))


def _token_id(token):
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _local_ip_towards(ip):
    """This PC's address on the network that reaches ip (the right one when the PC has several adapters)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((ip, 9))
            return s.getsockname()[0]
    except OSError:
        return _lan_ip()


def discovery_answer(data, sender_ip, local_ip=None):
    """The reply to a Drone Link phone looking for this PC, or None to stay silent."""
    import hashlib, hmac
    try:
        msg = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, dict) or msg.get("t") != "where":
        return None
    tid, nonce = str(msg.get("id") or ""), str(msg.get("nonce") or "")
    if len(tid) != 16 or not 8 <= len(nonce) <= 64:
        return None
    for slot in drone_slots():
        token = drone_link_token(slot=slot)
        if hmac.compare_digest(_token_id(token), tid):
            host = local_ip or _local_ip_towards(sender_ip)
            sig = hmac.new(token.encode(), f"here|{nonce}|{host}|{DRONE_LINK_PORT}".encode(), hashlib.sha256).hexdigest()
            _drone_event(f"Phone at {sender_ip} found this PC again at {host}", slot)
            return json.dumps({"t": "here", "id": tid, "host": host, "port": DRONE_LINK_PORT, "sig": sig},
                              separators=(",", ":")).encode()
    _phone_seen(sender_ip)
    return None


# Drone Link phones that looked for a PC but hold no pairing code of this one (new phones, or paired elsewhere):
# "Scan for drones" lists them so an admin can add a DJI drone and pair the phone with its QR code.
PHONE_SEEN_SECONDS = 120
_phones_looking = {}


def _phone_seen(ip):
    now = time.time()
    for k in [k for k, t in _phones_looking.items() if now - t > PHONE_SEEN_SECONDS]:
        _phones_looking.pop(k, None)
    if len(_phones_looking) < 64:
        _phones_looking[str(ip)] = now


def phones_looking():
    now = time.time()
    return [{"address": ip, "seen_s": int(now - t)} for ip, t in sorted(_phones_looking.items(), key=lambda x: -x[1])
            if now - t <= PHONE_SEEN_SECONDS]


discovery_state = {"bound": threading.Event(), "port": None, "error": ""}


def _drone_discovery_server():
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if hasattr(socket, "SIO_UDP_CONNRESET"):
            # Windows: a reply to a phone that has gone makes the next receive fail ("connection reset"); turn that off.
            srv.ioctl(socket.SIO_UDP_CONNRESET, False)
        srv.bind(("0.0.0.0", DRONE_DISCOVERY_PORT))
    except OSError as e:
        discovery_state["error"] = f"Drone discovery port {DRONE_DISCOVERY_PORT} unavailable: {e}"
        print(discovery_state["error"])
        return
    discovery_state["port"] = DRONE_DISCOVERY_PORT
    discovery_state["bound"].set()
    while True:
        try:
            data, addr = srv.recvfrom(2048)
            answer = discovery_answer(data, addr[0])
            if answer:
                srv.sendto(answer, addr)
        except OSError:
            time.sleep(0.5)
        except Exception as e:
            print("Drone discovery error:", e)


def start_drone_link():
    drone_link_token()
    threading.Thread(target=_drone_link_server, daemon=True).start()
    threading.Thread(target=_drone_discovery_server, daemon=True).start()
    threading.Thread(target=_drone_heartbeat_worker, daemon=True).start()


def drone_command(cmd, args=None, timeout=8.0, slot=None):
    """Send a command to that drone's phone and wait for its acknowledgement."""
    link = get_link(slot)
    with drone_ack_cond:
        cid = link["next_id"]
        link["next_id"] += 1
    if not _drone_send({"t": "cmd", "id": cid, "cmd": cmd, "args": args or {}}, slot):
        return {"ok": False, "error": f"The Drone Link phone for {drone_label(slot or DRONE_CAMERA_NAME)} is not connected."}
    deadline = time.time() + timeout
    with drone_ack_cond:
        while cid not in link["acks"]:
            left = deadline - time.time()
            if left <= 0:
                return {"ok": False, "error": "The phone did not answer in time."}
            drone_ack_cond.wait(left)
        ack = link["acks"].pop(cid)
    return {"ok": bool(ack.get("ok")), "error": ack.get("error") or ""}


def link_fresh(slot=None, seconds=3):
    link = get_link(slot)
    return link["conn"] is not None and time.time() - link["tel_at"] < seconds


def _drone_link_status(slot=None):
    link = get_link(slot)
    fresh = link_fresh(slot, 2)
    return {"ok": True, "drone": slot or DRONE_CAMERA_NAME, "label": drone_label(slot or DRONE_CAMERA_NAME),
            "allowed": drone_control_allowed(), "phone_connected": link["conn"] is not None,
            "telemetry_fresh": fresh, "device": link["device"], "telemetry": link["telemetry"] if fresh else {},
            "events": link["events"][-10:], "error": link["error"], "limits": DRONE_LIMITS,
            "link": {"host": _lan_ip(), "port": DRONE_LINK_PORT}}


@app.route("/api/drone/link")
def api_drone_link():
    slot = _req_slot()
    if slot is None:
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    return jsonify(_drone_link_status(slot))


@app.route("/api/drone/links")
def api_drone_links():
    """Every drone slot with a short status, for the drone selector and the map."""
    over = _sources_over_limit()
    out = []
    for s in drone_slots():
        link, fresh = get_link(s), link_fresh(s, 3)
        t = link["telemetry"] if fresh else {}
        out.append({"drone": s, "label": drone_label(s), "phone_connected": link["conn"] is not None,
                    "drone_connected": bool(t.get("drone_connected")), "battery": t.get("battery"), "flying": t.get("flying"),
                    "lat": t.get("lat"), "lon": t.get("lon"), "heading": t.get("heading"), "over_limit": s in over,
                    "virtual": is_virtual(s), "altitude": t.get("altitude"), "speed": t.get("speed"),
                    "gps": t.get("gps_satellites"), "mode": t.get("flight_mode"), "distance_home": t.get("distance_home")})
    allowed = api_cloud_can_add_source("drone").get_json()
    busy = {drone_response.get("drone"): "response"} if drone_response["active"] else {}
    for r in list(route_runs.values()):
        if r["active"]:
            busy[r["drone"]] = "route"
            if r.get("backup"):
                busy.setdefault(r["backup"], "backup")
    for d in out:
        d["mission"] = busy.get(d["drone"], "")
    return jsonify({"ok": True, "drones": out, "can_add": bool(allowed.get("allowed")), "limit": allowed.get("limit"),
                    "used": allowed.get("used"), "message": allowed.get("message")})


@app.route("/api/drone/link/pair")
def api_drone_link_pair():
    """QR code the phone app scans: where to connect and that drone's pairing code."""
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Drone control is not included in this license."}), 403
    slot = _req_slot()
    if slot is None:
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    host = _lan_ip()
    payload = json.dumps({"app": "ai-drone-link", "host": host, "port": DRONE_LINK_PORT,
                          "token": drone_link_token(slot=slot)}, separators=(",", ":"))
    return jsonify({"ok": True, "host": host, "port": DRONE_LINK_PORT, "drone": slot, "label": drone_label(slot), "qr": _qr_svg(payload)})


@app.route("/api/drone/link/pair/reset", methods=["POST"])
def api_drone_link_pair_reset():
    """New pairing code for one drone: its phone must scan again (use if a phone was lost)."""
    slot = _req_slot() or DRONE_CAMERA_NAME
    drone_link_token(reset=True, slot=slot)
    link = get_link(slot)
    with link["lock"]:
        if link["conn"] is not None:
            _drone_drop(link["conn"], "pairing code changed", slot)
    return jsonify({"ok": True})


@app.route("/api/drone/remove", methods=["POST"])
def api_drone_remove():
    """Remove a drone (admins; the sign-in rules keep operators out). A virtual drone is deleted, an added drone is
    removed from the cameras and the plan, and the first drone, which always stays, is unpaired instead."""
    slot = (request.get_json(silent=True) or {}).get("drone")
    if slot not in drone_slots():
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    tel = get_link(slot)["telemetry"] if link_fresh(slot, 5) else {}
    if tel.get("flying"):
        return jsonify({"ok": False, "error": f"{drone_label(slot)} is flying. Land it first."}), 409
    if _drone_busy(slot):
        return jsonify({"ok": False, "error": f"{drone_label(slot)} is on a mission (route, response or backup). Stop it first."}), 409
    label = drone_label(slot)
    if is_virtual(slot):
        with app.test_request_context(method="DELETE"):
            r = api_virtual_drone(slot)
        resp = r[0] if isinstance(r, tuple) else r
        if not resp.get_json().get("ok", True):
            return resp, (r[1] if isinstance(r, tuple) else 400)
        drone_trails.pop(slot, None)
        return jsonify({"ok": True, "removed": True, "message": f"{label} removed."})
    if slot == DRONE_CAMERA_NAME:
        drone_link_token(reset=True, slot=slot)
        link = get_link(slot)
        with link["lock"]:
            if link["conn"] is not None:
                _drone_drop(link["conn"], "drone removed (unpaired)", slot)
        link.update(telemetry={}, tel_at=0.0, device="")
        drone_trails.pop(slot, None)
        set_my_drone(slot, False)  # the next phone paired here is a new drone until marked as ours
        return jsonify({"ok": True, "removed": False,
                        "message": f"{label} unpaired: its phone was disconnected and it has a new pairing code. "
                                   "The first drone slot always stays; pair another phone when you need it."})
    try:
        r = _remove_source(slot)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Could not update the camera settings file ({e.strerror or e}). Try again."}), 409
    drone_trails.pop(slot, None)
    set_my_drone(slot, False)
    return jsonify({**r.get_json(), "removed": True, "message": f"{label} removed."})


LAND_ASSIST_SECONDS = 120


def start_land_assist(slot, why):
    """See a landing through to motors off. DJI drones stop about 0.5 m above the ground and wait
    for a landing confirmation (and never land from the sticks alone), so confirm or re-ask as needed."""
    link = get_link(slot)
    token = time.time()
    link["land_assist"] = token
    _drone_event(f"Landing ({why})", slot)

    def run():
        start, last_ask, low_since = time.time(), 0.0, 0.0
        while link.get("land_assist") == token and time.time() - start < LAND_ASSIST_SECONDS:
            time.sleep(0.3)
            t = link["telemetry"]
            if time.time() - link["tel_at"] > 3:
                continue
            if not t.get("flying") and not t.get("motors_on"):
                _drone_event("Landed, motors off", slot)
                break
            now = time.time()
            if t.get("landing_confirm_needed"):
                if now - last_ask > 2:
                    last_ask = now
                    r = drone_command("confirm_land", timeout=5.0, slot=slot)
                    _drone_event("Landing confirmed" if r["ok"] else f"Confirm landing failed: {r['error']}", slot)
                continue
            # Hovering just above the ground and not descending: the landing was paused, ask again.
            low = (t.get("altitude") or 0) < 1.0 and (t.get("vertical_speed") or 0) > -0.15
            low_since = (low_since or now) if low else 0.0
            if low_since and now - low_since > 3 and now - last_ask > 4:
                last_ask = now
                r = drone_command("land", timeout=8.0, slot=slot)
                if r["ok"]:
                    drone_command("confirm_land", timeout=5.0, slot=slot)
        if link.get("land_assist") == token:
            link["land_assist"] = 0

    threading.Thread(target=run, daemon=True).start()


def stop_land_assist(slot):
    get_link(slot)["land_assist"] = 0


@app.route("/api/drone/command", methods=["POST"])
def api_drone_command():
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Drone control is not included in this license."}), 403
    slot = _req_slot()
    if slot is None:
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    link = get_link(slot)
    data = request.get_json(silent=True) or {}
    cmd = str(data.get("cmd") or "")
    if cmd not in DRONE_COMMANDS:
        return jsonify({"ok": False, "error": "Unknown drone command."}), 400
    args = data.get("args") if isinstance(data.get("args"), dict) else {}
    if cmd == "takeoff" and not link["telemetry"].get("flying"):
        tel = link["telemetry"]
        home = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
        loc = home if None not in home else None
        problem = flight_conditions(loc)[0]
        if problem:
            weather_only = not flight_conditions(loc, ignore_weather=True)[0]
            if not (weather_only and args.get("force")):  # crewed aircraft nearby can't be overridden
                return jsonify({"ok": False, "error": problem, "can_force": weather_only, "weather_override": weather_only}), 409
            audit_record("drone: take-off despite the weather", target=drone_label(slot), detail={"problem": problem})
            _drone_event(f"Taking off despite the weather ({problem})", slot)
        args = {}
    if cmd == "gimbal":
        args = {"pitch": max(-90.0, min(30.0, float(args.get("pitch") or 0)))}
    elif cmd == "sim_on":
        try:
            args = dict(zip(("lat", "lon"), _latlon(args.get("lat") or 0, args.get("lon") or 0)))
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
    elif cmd == "control_on":
        args = {"speed": max(0.1, min(DRONE_LIMITS["max_speed_level"], float(args.get("speed") or 0.3)))}
    elif cmd == "goto":
        try:
            lat, lon = _latlon(args["lat"], args["lon"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Click the map to choose where to fly."}), 400
        tel = link["telemetry"]
        home = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
        if None in home:
            return jsonify({"ok": False, "error": "The drone has no GPS position yet."}), 409
        if too_far_from_home(_distance_m(home[0], home[1], lat, lon)):
            return jsonify({"ok": False, "error": f"That point is more than {DRONE_LIMITS['max_distance_m']} m from home."}), 400
        z = nofly.zone_at(nofly_zones(), lat, lon)
        if z:
            return jsonify({"ok": False, "error": f"That point is inside no-fly zone “{z['name']}”."}), 400
        if tel.get("lat") and nofly.leg_zone(nofly_zones(), (tel["lat"], tel["lon"]), (lat, lon),
                                             {x["id"] for x in nofly_zones() if nofly.zone_at([x], tel["lat"], tel["lon"])}):
            return jsonify({"ok": False, "error": "The straight line there crosses a no-fly zone. Add it as a route stop instead and the route flies round it."}), 400
        arrive = args.get("arrive") if args.get("arrive") in ("hover", "land", "home") else "hover"
        args = {"lat": lat, "lon": lon, "arrive": arrive,
                "alt": max(5.0, min(float(DRONE_LIMITS["max_altitude_m"]), float(args.get("alt") or 30))),
                "speed": max(1.0, min(8.0, float(args.get("speed") or 5)))}
    if cmd == "sim_on" and time.time() - link.get("sim_off_at", 0) < 60:
        # Re-enabling the simulator soon after disabling it made the Mini 3 Pro switch itself off.
        wait = int(60 - (time.time() - link["sim_off_at"]))
        return jsonify({"ok": False, "error": f"Wait {wait} s before starting the simulator again (the drone can switch off otherwise)."}), 409
    if cmd == "sim_off":
        link["sim_off_at"] = time.time()
    if cmd in ("hover", "control_off"):
        link["stick_active"] = False
    if cmd in ("cancel_land", "takeoff", "goto", "go_home", "hover", "control_on"):
        stop_land_assist(slot)
    if cmd == "go_home":
        result = _go_home_safe(slot, "Return home pressed")  # flies round no-fly zones first if needed
    else:
        result = drone_command(cmd, args, timeout=15.0 if cmd in ("takeoff", "sim_on", "control_on") else 8.0, slot=slot)
    _drone_event(f"{cmd}: {'OK' if result['ok'] else result['error']}", slot)
    if cmd == "land" and result["ok"]:
        start_land_assist(slot, "Land pressed")
    return jsonify(result), (200 if result["ok"] else 409)


@app.route("/api/drone/stick", methods=["POST"])
def api_drone_stick():
    """Virtual sticks from the browser (keyboard/gamepad), each -1..1, re-sent ~10x per second."""
    if not drone_control_allowed():
        return jsonify({"ok": False}), 403
    slot = _req_slot()
    if slot is None:
        return jsonify({"ok": False}), 404
    link = get_link(slot)
    data = request.get_json(silent=True) or {}
    clamp = lambda v: max(-1.0, min(1.0, float(v or 0)))
    stick = {"t": "stick", "x": clamp(data.get("x")), "y": clamp(data.get("y")),
             "z": clamp(data.get("z")), "r": clamp(data.get("r"))}
    link["stick_at"] = time.time()
    link["stick_active"] = any(stick[k] for k in "xyzr")
    # Holding "down" close to the ground lands, like holding the throttle down on the DJI controller.
    t = link["telemetry"]
    near_ground = t.get("flying") and (t.get("altitude") if t.get("altitude") is not None else 99) < 1.2
    if stick["z"] <= -0.6 and near_ground and not stick["x"] and not stick["y"]:
        link["down_since"] = link.get("down_since") or time.time()
        if time.time() - link["down_since"] >= 1.0 and not link.get("land_assist"):
            link["down_since"] = 0
            threading.Thread(target=lambda: drone_command("land", timeout=8.0, slot=slot)["ok"]
                             and start_land_assist(slot, "down held near the ground"), daemon=True).start()
    else:
        link["down_since"] = 0
    # Holding "up" on the ground (keyboard control on) takes off, no confirmation box.
    on_ground = t.get("drone_connected") and not t.get("flying") and not t.get("motors_on") and time.time() - link["tel_at"] < 2
    if stick["z"] >= 0.6 and on_ground:
        link["up_since"] = link.get("up_since") or time.time()
        if time.time() - link["up_since"] >= 0.7 and time.time() - link.get("auto_takeoff_at", 0) > 8:
            link["up_since"], link["auto_takeoff_at"] = 0, time.time()
            stop_land_assist(slot)

            def go():
                r = drone_command("takeoff", timeout=15.0, slot=slot)
                _drone_event("Take-off (up key held)" if r["ok"] else f"Take-off failed: {r['error']}", slot)
            threading.Thread(target=go, daemon=True).start()
    else:
        link["up_since"] = 0
    return jsonify({"ok": _drone_send(stick, slot)})


@app.route("/api/drone/add", methods=["POST"])
def api_drone_add():
    """Add the next drone slot (within the licence): its video path and pairing code."""
    _slots_cache["at"] = 0.0
    r = api_setup_drone()
    _slots_cache["at"] = 0.0
    return r


# ---------- virtual drones (simulated Drone Link phones, for testing, training and demos) ----------
# Each one connects to the drone link port with its own pairing code, exactly like the phone app,
# so the Drone page, routes, patrols, responses and Telegram treat it as a real drone.
VIRTUAL_PREFIX = "drone-v"
VIRTUAL_MAX = 5
VIRTUAL_FILE = os.path.join(BASE_FOLDER, "virtual_drones.json")
VIRTUAL_DEFAULT_HOME = (33.8938, 35.5018)
virtual_drones = {}  # slot -> VirtualDrone
virtual_lock = threading.Lock()


def is_virtual(slot):
    return str(slot or "").startswith(VIRTUAL_PREFIX)


def _load_virtual_config():
    try:
        with open(VIRTUAL_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_virtual_config():
    with virtual_lock:
        data = {"demo_auto": bool(_virtual_cfg.get("demo_auto")),
                "drones": [{"slot": v.slot, "home_lat": v.home[0], "home_lon": v.home[1]} for v in virtual_drones.values()]}
    tmp = VIRTUAL_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    _replace_file(tmp, VIRTUAL_FILE)


_virtual_cfg = _load_virtual_config()


virtual_drone.host = sys.modules[__name__]


def start_virtual_drones():
    for d in _virtual_cfg.get("drones") or []:
        slot = str(d.get("slot") or "")
        if is_virtual(slot) and slot not in virtual_drones:
            v = VirtualDrone(slot, (d.get("home_lat") or VIRTUAL_DEFAULT_HOME[0], d.get("home_lon") or VIRTUAL_DEFAULT_HOME[1]))
            virtual_drones[slot] = v
            v.start()
    _slots_cache["at"] = 0.0


# ---------- MAVLink drones (PX4, ArduPilot, other MAVLink autopilots; mavlink_bridge.py) ----------
# Each one is linked to the PC like a Drone Link phone, so every drone feature works with it.
import mavlink_bridge  # noqa: E402

mavlink_bridge.host = sys.modules[__name__]
MAVLINK_PREFIX = "drone-m"
MAVLINK_FILE = os.path.join(DATA_FOLDER, "mavlink_drones.json")
mavlink_drones = {}  # slot -> MavlinkDrone
mavlink_lock = threading.Lock()


def _mavlink_saved():
    try:
        with open(MAVLINK_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _mavlink_save():
    data = [{"slot": d.slot, "name": d.name, "connection": d.connection} for d in mavlink_drones.values()]
    tmp = MAVLINK_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    _replace_file(tmp, MAVLINK_FILE)


def _clean_mavlink_connection(c):
    """udpin:/udpout:/udp:/tcp:host:port only (a telemetry radio, companion computer, network link or simulator)."""
    c = str(c or "").strip()
    m = re.fullmatch(r"(udpin|udpout|udp|tcp):([A-Za-z0-9.\-]{1,253}):(\d{2,5})", c)
    if not m or not 1 <= int(m.group(3)) <= 65535:
        raise ValueError("Connection must look like udpin:0.0.0.0:14550 or tcp:192.168.1.50:5760.")
    return c


def start_mavlink_drones():
    for d in _mavlink_saved():
        slot = str(d.get("slot") or "")
        if slot.startswith(MAVLINK_PREFIX) and slot not in mavlink_drones:
            try:
                drone = mavlink_bridge.MavlinkDrone(slot, _clean_mavlink_connection(d.get("connection")), str(d.get("name") or "")[:40])
            except ValueError:
                continue
            mavlink_drones[slot] = drone
            drone.start()
    _slots_cache["at"] = 0.0


@app.route("/api/mavlink", methods=["GET", "POST"])
def api_mavlink():
    """GET: the MAVLink drones. POST (admins): {"name", "connection"} adds one (within the licence's drone count)."""
    if request.method == "GET":
        return jsonify({"ok": True, "drones": [d.summary() for d in mavlink_drones.values()]})
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Drone control is not included in this licence."}), 403
    allowed = api_cloud_can_add_source("drone").get_json()
    if not allowed.get("allowed", True):
        return jsonify({"ok": False, "error": allowed.get("message") or "The licence's drone limit is reached."}), 409
    data = request.get_json(silent=True) or {}
    try:
        conn = _clean_mavlink_connection(data.get("connection"))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if any(d.connection == conn for d in mavlink_drones.values()):
        return jsonify({"ok": False, "error": "A drone already uses that connection."}), 409
    name = re.sub(r"[\x00-\x1f<>]", "", str(data.get("name") or "")).strip()[:40]
    with mavlink_lock:
        n = next(i for i in range(1, 1000) if f"{MAVLINK_PREFIX}{i}" not in mavlink_drones)
        slot = f"{MAVLINK_PREFIX}{n}"
        drone_link_token(reset=True, slot=slot)
        drone = mavlink_bridge.MavlinkDrone(slot, conn, name)
        mavlink_drones[slot] = drone
        _mavlink_save()
    _slots_cache["at"] = 0.0
    drone.start()
    audit_record("drone: MAVLink drone added", target=drone_label(slot), detail={"connection": conn})
    return jsonify({"ok": True, "drone": slot, "label": drone_label(slot)})


@app.route("/api/mavlink/<slot>", methods=["DELETE"])
def api_mavlink_remove(slot):
    d = mavlink_drones.get(slot)
    if d is None:
        return jsonify({"ok": False, "error": "Unknown MAVLink drone."}), 404
    if d.flying():
        return jsonify({"ok": False, "error": f"{drone_label(slot)} is flying. Land it first."}), 409
    label = drone_label(slot)
    with mavlink_lock:
        mavlink_drones.pop(slot, None)
        _mavlink_save()
    d.close()
    drone_links.pop(slot, None)
    set_my_drone(slot, False)
    try:
        os.remove(_token_file(slot))
    except OSError:
        pass
    _slots_cache["at"] = 0.0
    audit_record("drone: MAVLink drone removed", target=label)
    return jsonify({"ok": True})


@app.route("/api/mavlink/scan", methods=["POST"])
def api_mavlink_scan():
    """Admins ("Others"): listen a few seconds for MAVLink aircraft on the usual UDP ports and say what each one is."""
    data = request.get_json(silent=True) or {}
    ports = [int(p) for p in (data.get("ports") or mavlink_bridge.DEFAULT_SCAN_PORTS) if str(p).isdigit() and 1024 <= int(p) <= 65535][:8]
    busy = {int(d.connection.rsplit(":", 1)[1]) for d in mavlink_drones.values() if d.connection.startswith(("udpin", "udp:"))}
    try:
        found = mavlink_bridge.scan(ports, seconds=float(data.get("seconds") or 6), busy=busy)
    except ImportError:
        return jsonify({"ok": False, "error": "MAVLink support is not installed on this PC."}), 500
    return jsonify({"ok": True, "found": found, "ports": ports})


@app.route("/api/drone/scan", methods=["POST"])
def api_drone_scan():
    """Admins: the one "Search for drones" button. Looks about 6 s for every kind of drone the PC can add:
    MAVLink aircraft (PX4, ArduPilot, others) on the usual UDP ports, DJI Docks that connected but aren't registered,
    and Drone Link phones looking for a PC they aren't paired with. Each result says how to add it."""
    data = request.get_json(silent=True) or {}
    ports = [int(p) for p in (data.get("ports") or mavlink_bridge.DEFAULT_SCAN_PORTS) if str(p).isdigit() and 1024 <= int(p) <= 65535][:8]
    busy = {int(d.connection.rsplit(":", 1)[1]) for d in mavlink_drones.values() if d.connection.startswith(("udpin", "udp:"))}
    found, notes = [], []
    try:
        seconds = min(max(float(data.get("seconds") or 6), 1.0), 10.0)
    except (TypeError, ValueError):
        seconds = 6.0
    try:
        for x in mavlink_bridge.scan(ports, seconds=seconds, busy=busy):
            if x.get("vehicle") in robotscan.ROVER_TYPES.values():
                continue  # ground and water vehicles are robots: Add Robot finds them
            found.append({"kind": "mavlink", "model": x["model"], "name": x["model"],
                          "detail": f"System {x['sysid']} · from {x.get('address') or '?'} · UDP port {x['port']}",
                          "connection": x["connection"]})
    except ImportError:
        notes.append("MAVLink support is not installed on this PC, so PX4 / ArduPilot drones can't be found.")
    if dock_allowed():
        for x in dock_hub.snapshot()["found"]:
            model = str(x.get("model") or "DJI Dock")
            drone = f" with {x['drone_model']}" if x.get("drone_model") else ""
            found.append({"kind": "dock", "model": model + drone, "name": model, "sn": x.get("sn"),
                          "detail": f"Serial number {x.get('sn')} · connected to this PC, not added yet"})
    for p in phones_looking():
        found.append({"kind": "phone", "model": "DJI drone (Drone Link phone)", "name": "DJI drone", "address": p["address"],
                      "detail": f"Phone at {p['address']} is looking for a PC it isn't paired with · seen {p['seen_s']} s ago"})
    audit_record("drone: network searched", detail={"found": len(found)})
    return jsonify({"ok": True, "found": found, "ports": ports, "notes": notes})


DRONE_ADD_PAGE = hud_page("Add a drone", pages.drone_add.BODY, active="drone")


DRONE_ADD_EMBED = hud_page("Add a drone", pages.drone_add.BODY + pages.robot_add.EMBED, active="devices", nav=False)


@app.route("/drone-add")
def drone_add_page():
    return Response(DRONE_ADD_EMBED if request.args.get("embed") else DRONE_ADD_PAGE, mimetype="text/html")


# Drone families that need a partner agreement before they can be connected: the PC sends a request to the provider.
DRONE_INTEGRATIONS_ON_REQUEST = {
    "azur": "Azur Drones (Skeyetech)", "asylon": "Asylon (DroneSentry)", "nightingale": "Nightingale Security",
    "percepto": "Percepto", "sunflower": "Sunflower Labs", "autel": "Autel Robotics (EVO II / Max, EVO Nest)",
    "flytbase": "FlytBase", "ros2": "ROS 2 robot / drone", "other": "Another drone or dock",
}
INTEGRATION_REQUEST_URL = "https://qfnxwuejfotofuxlyqjd.supabase.co/functions/v1/demo-request"


@app.route("/api/drone/integration-request", methods=["POST"])
def api_drone_integration_request():
    """Admins: ask the provider to connect a drone family that needs a partner agreement (emailed to the provider)."""
    data = request.get_json(silent=True) or {}
    key = str(data.get("kind") or "")
    if key not in DRONE_INTEGRATIONS_ON_REQUEST:
        return jsonify({"ok": False, "error": "Unknown drone family."}), 400
    email = str(data.get("email") or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify({"ok": False, "error": "Give an email address the provider can answer."}), 400
    details = re.sub(r"[\x00-\x08\x0b-\x1f]", " ", str(data.get("details") or ""))[:1500]
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    family = DRONE_INTEGRATIONS_ON_REQUEST[key]
    body = {"full_name": who if len(who) >= 2 else "Dashboard user", "email": email,
            "company": str(data.get("company") or "")[:160],
            "message": f"Drone integration request from a PC ({VERSION_LABEL}): {family}.\n\n{details}".strip()}
    audit_record("drone: integration requested", target=family, detail={"email": email})
    if onprem_mode():
        return jsonify({"ok": True, "sent": False, "message": f"Noted. Tell your provider you'd like {family} connected (this PC is offline)."})
    try:
        r = requests.post(INTEGRATION_REQUEST_URL, json=body, timeout=15)
        ok = r.ok and r.json().get("ok")
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return jsonify({"ok": False, "error": "The request couldn't be sent (no internet?). Try again later or contact your provider."}), 502
    return jsonify({"ok": True, "sent": True, "message": f"Request for {family} sent to your provider. They will contact you at {email}."})


# ============================================================
# ADD ROBOT: robots that can be connected (on request) and "Others" (find a robot on the network)
# ============================================================
import robotscan  # noqa: E402

ROBOT_KINDS = [  # (key, group, name, what it is)
    ("spot", "Robot dogs", "Boston Dynamics Spot", "The best-known security and inspection robot dog: stairs, rough ground, a PTZ and thermal camera option, and a self-charging dock. Connected through the Spot SDK: map, patrols, send to, home, picture, E-Stop."),
    ("anymal", "Robot dogs", "ANYbotics ANYmal", "Industrial patrol robot dog for plants and sites, built for rain and dust, with its own charging dock. ANYbotics API."),
    ("unitree_dog", "Robot dogs", "Unitree Go2 / B2", "Affordable robot dogs (Go2) and the heavy-duty B2 for outdoor patrols. Connected through the Unitree SDK: map, patrols, send to, home, picture (Go2), E-Stop."),
    ("ghost", "Robot dogs", "Ghost Robotics Vision 60", "Rugged all-weather robot dog used for perimeter and border security."),
    ("deep_robotics", "Robot dogs", "DEEP Robotics X30 / Lite3", "Industrial inspection robot dogs (X30) and compact ones (Lite3). ROS based."),
    ("unitree_humanoid", "Humanoids", "Unitree G1 / H1", "The most widely sold humanoids, with cameras and depth sensors. Unitree SDK 2 and ROS 2."),
    ("digit", "Humanoids", "Agility Robotics Digit", "A humanoid already working shifts in warehouses. Agility Arc API."),
    ("walker", "Humanoids", "UBTech Walker S", "A humanoid for factories, reception and guiding. UBTech SDK and ROS."),
    ("knightscope", "Security patrol robots", "Knightscope K5 / K1", "Outdoor and indoor security patrol robots with cameras, plate reading and a speaker."),
    ("cobalt", "Security patrol robots", "Cobalt Robotics", "Indoor security robot for offices and warehouses: patrols, badge checks and a remote guard on its screen."),
    ("smp", "Security patrol robots", "SMP Robotics S5", "Outdoor autonomous security robot for large sites and perimeters."),
    ("ascento", "Security patrol robots", "Ascento Guard", "Two-wheeled outdoor patrol robot for perimeters, day and night."),
    ("tug", "Hospital and service robots", "Aethon TUG", "Carries medicines and supplies through hospital corridors on its own. Fleet API."),
    ("moxi", "Hospital and service robots", "Diligent Moxi", "Hospital helper that fetches supplies for nurses, with an arm to open doors."),
    ("temi", "Hospital and service robots", "temi", "Telepresence and concierge robot: a screen on wheels a guard or a doctor drives remotely. temi SDK."),
    ("ohmni", "Hospital and service robots", "OhmniLabs Ohmni", "Telepresence robot for clinics and buildings, driven from a browser."),
    ("ros2_robot", "Open ground robots", "ROS 2 robot", "Any robot running ROS 2 (Clearpath, AgileX, Unitree and many more): position, camera and navigation goals."),
    ("rover", "Open ground robots", "ArduPilot / PX4 rover or boat", "Ground rovers and boats with an ArduPilot or PX4 autopilot (MAVLink), like the PX4 / ArduPilot drones."),
    ("virtual_robot", "Virtual", "Virtual robot", "A simulated robot dog for tests, training and demos: it walks on the map like a real one. Never controls a real robot."),
    ("others", "Others", "Others (find it automatically)", "The PC looks for robots on the network (ROS 2, MAVLink rovers and boats, makers' usual addresses) and tells you what it found."),
]
ROBOT_GROUPS = ["Robot dogs", "Humanoids", "Security patrol robots", "Hospital and service robots", "Open ground robots", "Virtual", "Others"]
ROBOT_READY = {"spot": "spot", "unitree_dog": "unitree", "virtual_robot": "virtual"}  # list key -> robots.py kind
ROBOT_REQUESTS_FILE = os.path.join(DATA_FOLDER, "robot_requests.json")


def _robot_requests():
    try:
        with open(ROBOT_REQUESTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


ROBOT_ADD_PAGE = hud_page("Add a robot", pages.robot_add.BODY, active="robots")


ROBOT_ADD_EMBED = hud_page("Add a robot", pages.robot_add.BODY + pages.robot_add.EMBED, active="devices", nav=False)


@app.route("/robot-add")
def robot_add_page():
    return Response(ROBOT_ADD_EMBED if request.args.get("embed") else ROBOT_ADD_PAGE, mimetype="text/html")


DOCK_SETUP_PAGE = hud_page("Set up DJI Docks", pages.dock_setup.BODY, active="devices")
DOCK_SETUP_EMBED = hud_page("Set up DJI Docks", pages.dock_setup.BODY + pages.robot_add.EMBED, active="devices", nav=False)


@app.route("/dock-setup")
def dock_setup_page():
    """Devices → Docks: setting up DJI Docks (admins; the page's calls are admin-only)."""
    return Response(DOCK_SETUP_EMBED if request.args.get("embed") else DOCK_SETUP_PAGE, mimetype="text/html")


@app.route("/api/robot/kinds")
def api_robot_kinds():
    return jsonify({"ok": True, "groups": ROBOT_GROUPS, "kinds": [{"k": k, "group": g, "t": t, "d": d, "ready": ROBOT_READY.get(k)}
                                                                   for k, g, t, d in ROBOT_KINDS]})


@app.route("/api/robot/scan", methods=["POST"])
def api_robot_scan():
    """Admins ("Others"): listen about 6 s for robots on the network (ROS 2 / DDS, MAVLink ground vehicles, usual addresses)."""
    busy = {int(d.connection.rsplit(":", 1)[1]) for d in mavlink_drones.values() if d.connection.startswith(("udpin", "udp:"))}

    def ground_vehicles(seconds):
        try:
            return [x for x in mavlink_bridge.scan(mavlink_bridge.DEFAULT_SCAN_PORTS, seconds=seconds, busy=busy)
                    if x.get("vehicle") in robotscan.ROVER_TYPES.values()]
        except ImportError:
            return []
    found = robotscan.scan(ground_vehicles, seconds=6.0)
    audit_record("robot: network searched", detail={"found": len(found)})
    return jsonify({"ok": True, "found": found})


@app.route("/api/robot/requests")
def api_robot_requests():
    return jsonify({"ok": True, "requests": list(reversed(_robot_requests()))[:50]})


@app.route("/api/robot/integration-request", methods=["POST"])
def api_robot_integration_request():
    """Admins: ask the provider to connect a robot (one from the list, or one the network search found)."""
    data = request.get_json(silent=True) or {}
    key = str(data.get("kind") or "")
    names = {k: t for k, _g, t, _d in ROBOT_KINDS}
    dev = data.get("device") if isinstance(data.get("device"), dict) else None
    if key == "found" and dev:
        label = "Found on the network: " + str(dev.get("label") or "robot")[:80]
    elif key == "other":
        label = "Another robot"
    elif key in names and key not in ("others",) and key not in ROBOT_READY:
        label = names[key]
    else:
        return jsonify({"ok": False, "error": "Unknown robot."}), 400
    email = str(data.get("email") or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return jsonify({"ok": False, "error": "Give an email address the provider can answer."}), 400
    details = re.sub(r"[\x00-\x08\x0b-\x1f]", " ", str(data.get("details") or ""))[:1500]
    if dev:
        details = (details + "\n\nFound by the PC: " + re.sub(r"[\x00-\x1f]", " ", str(dev.get("details") or ""))[:300]).strip()
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    body = {"full_name": who if len(who) >= 2 else "Dashboard user", "email": email, "company": str(data.get("company") or "")[:160],
            "message": f"Robot integration request from a PC ({VERSION_LABEL}): {label}.\n\n{details}".strip()}
    audit_record("robot: integration requested", target=label, detail={"email": email})
    sent = False
    if not onprem_mode():
        try:
            r = requests.post(INTEGRATION_REQUEST_URL, json=body, timeout=15)
            sent = bool(r.ok and r.json().get("ok"))
        except Exception:  # noqa: BLE001
            sent = False
        if not sent:
            return jsonify({"ok": False, "error": "The request couldn't be sent (no internet?). Try again later or contact your provider."}), 502
    reqs = _robot_requests()[-99:] + [{"label": label, "kind": key, "details": details[:400], "email": email, "at": time.time(), "sent": sent}]
    tmp = ROBOT_REQUESTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reqs, f, indent=1)
    _replace_file(tmp, ROBOT_REQUESTS_FILE)
    return jsonify({"ok": True, "sent": sent, "message": f"Request for {label} sent to your provider. They will contact you at {email}." if sent
                    else f"Noted. Tell your provider you'd like {label} connected (this PC is offline)."})


# ============================================================
# GROUND ROBOTS: Spot, Unitree Go2 / B2 and virtual robots (robots.py), on the Robots page and the Fleet map
# ============================================================
import robots as robots_mod  # noqa: E402

ROBOTS_FILE = os.path.join(DATA_FOLDER, "robots.json")
ground_robots = {}  # slot -> robots_mod.Robot
_robots_lock = threading.Lock()
ROBOTS_MAX = 20


def _robot_cfgs():
    try:
        with open(ROBOTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [c for c in data if isinstance(c, dict) and c.get("kind") in robots_mod.KINDS and c.get("slot")] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_robots():
    with _robots_lock:
        data = [r.cfg for r in ground_robots.values()]
    tmp = ROBOTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    _replace_file(tmp, ROBOTS_FILE)


def _start_robot(cfg):
    r = robots_mod.Robot(cfg, save=_save_robots)
    with _robots_lock:
        ground_robots[cfg["slot"]] = r
    threading.Thread(target=r.connect, daemon=True).start()
    return r


def start_robots():
    for cfg in _robot_cfgs():
        _start_robot(cfg)
    threading.Thread(target=_robot_reconnect_worker, daemon=True).start()


def _robot_reconnect_worker():
    """A real robot that could not be reached (switched off, out of Wi-Fi) is tried again every 30 seconds."""
    while True:
        time.sleep(30)
        for r in list(ground_robots.values()):
            if r.kind != "virtual" and not r.driver.state().get("connected") and not (r.run and r.run["active"]):
                try:
                    r.driver.close()
                except Exception:  # noqa: BLE001
                    pass
                r.connect()


def robot_list():
    return [r.telemetry() for r in list(ground_robots.values())]


def _robot_nogo(points, r):
    """The first no-fly zone (treated as a no-go zone for robots) a walk would cross, from where the robot is now."""
    t = r.telemetry()
    prev = (t["lat"], t["lon"]) if t["lat"] is not None else None
    zones = nofly_zones()
    for p in points:
        z = nofly.zone_at(zones, p["lat"], p["lon"])
        if z:
            return z
        if prev:
            z = nofly.leg_zone(zones, prev, (p["lat"], p["lon"]))
            if z:
                return z
        prev = (p["lat"], p["lon"])
    return None


ROBOTS_PAGE = hud_page("Robots", pages.robots.BODY, active="robots")


@app.route("/robots")
def robots_page():
    return Response(ROBOTS_PAGE, mimetype="text/html")


@app.route("/api/robots", methods=["GET", "POST"])
def api_robots():
    """GET: every robot with where it is and what it is doing. POST (admins): add a Spot, Unitree or virtual robot."""
    if request.method == "GET":
        return jsonify({"ok": True, "robots": robot_list(), "allowed": drone_control_allowed(),
                        "sdk": {"spot": _sdk_ok("bosdyn.client"), "unitree": _sdk_ok("unitree_sdk2py")}})
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind") or "")
    if kind not in robots_mod.KINDS:
        return jsonify({"ok": False, "error": "Choose Spot, Unitree or a virtual robot."}), 400
    if len(ground_robots) >= ROBOTS_MAX:
        return jsonify({"ok": False, "error": f"{ROBOTS_MAX} robots at most on one PC."}), 409
    n = 1
    while f"robot-{kind[0]}{n}" in ground_robots:
        n += 1
    cfg = {"slot": f"robot-{kind[0]}{n}", "kind": kind, "name": str(data.get("name") or "").strip()[:40] or f"{robots_mod.KINDS[kind]} {n}"}
    if kind in ("spot", "unitree"):
        addr = str(data.get("address") or "").strip()
        if kind == "spot" and not re.fullmatch(r"[A-Za-z0-9.\-:]{3,100}", addr):
            return jsonify({"ok": False, "error": "Give Spot's address (for example 192.168.80.3 on its Wi-Fi)."}), 400
        cfg["address"] = addr
    if kind == "spot":
        cfg["user"], cfg["password"] = str(data.get("user") or "")[:80], str(data.get("password") or "")[:200]
        if not cfg["user"] or not cfg["password"]:
            return jsonify({"ok": False, "error": "Give Spot's user name and password (from its admin console)."}), 400
    if kind == "unitree":
        cfg["model"] = data.get("model") if data.get("model") in robots_mod.UNITREE_MODELS else "go2"
        cfg["interface"] = re.sub(r"[^\w.\- ]", "", str(data.get("interface") or ""))[:60]
    r = _start_robot(cfg)
    if kind == "virtual" and data.get("lat") is not None and data.get("lon") is not None:
        for _ in range(20):
            if r.driver.state().get("connected"):
                break
            time.sleep(0.05)
        try:
            r.put_on_map(data["lat"], data["lon"], data.get("heading") or 0)
        except ValueError:
            pass  # added without a place: put it on the map from the Robots page
    _save_robots()
    audit_record("robot: added", target=cfg["name"], detail={"kind": kind, "slot": cfg["slot"]})
    return jsonify({"ok": True, "slot": cfg["slot"], "name": cfg["name"]})


def _sdk_ok(module):
    import importlib.util
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


@app.route("/api/robots/<slot>", methods=["DELETE"])
def api_robot_remove(slot):
    with _robots_lock:
        r = ground_robots.pop(slot, None)
    if not r:
        return jsonify({"ok": False, "error": "No such robot."}), 404
    r.close()
    _save_robots()
    audit_record("robot: removed", target=r.name)
    return jsonify({"ok": True})


@app.route("/api/robots/<slot>/command", methods=["POST"])
def api_robot_command(slot):
    """Operators, admins: place (lat, lon, heading), stand, sit, stop, home, goto (lat, lon), patrol (points, loop, end),
    cut (E-Stop: motors off at once)."""
    r = ground_robots.get(slot)
    if not r:
        return jsonify({"ok": False, "error": "No such robot."}), 404
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Controlling robots is not included in this licence (Fly drone from PC)."}), 403
    data = request.get_json(silent=True) or {}
    cmd = str(data.get("cmd") or "")
    if cmd != "place" and cmd != "cut" and not r.driver.state().get("connected"):
        return jsonify({"ok": False, "error": f"{r.name} is not connected" + (f": {r.error}" if r.error else ".")}), 409
    try:
        if cmd == "place":
            r.put_on_map(data["lat"], data["lon"], data.get("heading") or 0)
            msg = f"{r.name} put on the map."
        elif cmd in ("goto", "patrol"):
            raw = [data] if cmd == "goto" else data.get("points") or []
            if not isinstance(raw, list) or not all(isinstance(p, dict) for p in raw):
                raise ValueError("That is not a position on the map.")
            pts = [dict(zip(("lat", "lon"), _latlon(p.get("lat"), p.get("lon")))) for p in raw][:50]
            z = _robot_nogo(pts, r)
            if z:
                return jsonify({"ok": False, "error": f"That walk goes through the no-go zone “{z['name']}”."}), 409
            r.walk(pts, name=str(data.get("name") or ("Sent from the map" if cmd == "goto" else "Patrol"))[:60],
                   loop=bool(data.get("loop")) and cmd == "patrol", end=str(data.get("end") or "stay") if cmd == "patrol" else "stay")
            msg = f"{r.name} is walking" + (" there." if cmd == "goto" else f" the patrol ({len(pts)} stops).")
        elif cmd in ("stand", "sit", "stop", "home", "cut"):
            {"stand": r.stand, "sit": r.sit, "stop": r.stop, "home": r.go_home, "cut": r.cut_power}[cmd]()
            msg = {"stand": f"{r.name} is standing.", "sit": f"{r.name} is sitting down.", "stop": f"{r.name} stopped.",
                   "home": f"{r.name} is walking back to where it was placed.", "cut": f"{r.name}: motors cut (E-Stop)."}[cmd]
        else:
            return jsonify({"ok": False, "error": "Unknown command."}), 400
    except (KeyError, TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e) or "Missing position."}), 400
    except Exception as e:  # noqa: BLE001  (the robot's SDK refused)
        return jsonify({"ok": False, "error": f"{r.name}: {str(e)[:200]}"}), 502
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    audit_record(f"robot: {cmd}", target=r.name, detail={"by": who})
    return jsonify({"ok": True, "message": msg})


@app.route("/api/robots/<slot>/snapshot")
def api_robot_snapshot(slot):
    r = ground_robots.get(slot)
    jpg = r.snapshot() if r else None
    if not jpg:
        return jsonify({"ok": False, "error": "No picture from this robot."}), 404
    return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/virtual-drones", methods=["GET", "POST"])
def api_virtual_drones():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if "demo_auto" in data:
            _virtual_cfg["demo_auto"] = bool(data["demo_auto"])
            _save_virtual_config()
            return jsonify({"ok": True, "demo_auto": _virtual_cfg["demo_auto"]})
        if len(virtual_drones) >= VIRTUAL_MAX:
            return jsonify({"ok": False, "error": f"{VIRTUAL_MAX} virtual drones maximum."}), 409
        try:
            home = _latlon(data["lat"], data["lon"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Click the map to choose where the virtual drone starts."}), 400
        n = next(i for i in range(1, VIRTUAL_MAX + 2) if f"{VIRTUAL_PREFIX}{i}" not in virtual_drones)
        slot = f"{VIRTUAL_PREFIX}{n}"
        drone_link_token(reset=True, slot=slot)
        v = VirtualDrone(slot, home)
        with virtual_lock:
            virtual_drones[slot] = v
        _slots_cache["at"] = 0.0
        _save_virtual_config()
        v.start()
        return jsonify({"ok": True, "drone": slot, "label": drone_label(slot)})
    return jsonify({"ok": True, "allowed": drone_control_allowed(), "max": VIRTUAL_MAX, "demo_auto": bool(_virtual_cfg.get("demo_auto")),
                    "drones": [v.summary() for v in list(virtual_drones.values())]})


@app.route("/api/virtual-drones/<slot>", methods=["POST", "DELETE"])
def api_virtual_drone(slot):
    v = virtual_drones.get(slot)
    if v is None:
        return jsonify({"ok": False, "error": "Unknown virtual drone."}), 404
    if request.method == "DELETE":
        v.stop = True
        v._close()
        with virtual_lock:
            virtual_drones.pop(slot, None)
        drone_links.pop(slot, None)
        set_my_drone(slot, False)  # a new virtual drone later given this name is not one of ours until marked
        try:
            os.remove(_token_file(slot))
        except OSError:
            pass
        _slots_cache["at"] = 0.0
        _save_virtual_config()
        return jsonify({"ok": True})
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "")
    with v.lock:
        if action == "power":
            if v.flying:
                return jsonify({"ok": False, "error": "Land it before switching it off."}), 409
            v.powered = not v.powered
        elif action == "recharge":
            if v.flying:
                return jsonify({"ok": False, "error": "Land it first."}), 409
            v.battery = 100.0
        elif action == "low_battery":
            v.battery = min(v.battery, 20.0)
        elif action == "weak_gps":
            v.sats = 5 if v.sats > 5 else 17
        elif action == "drop_link":
            v.link_down_until = time.time() + 10
            v._close()
        elif action == "move":  # put it there now (testing): flying it keeps its height; landed, its home moves too
            try:
                lat, lon = _latlon(data["lat"], data["lon"])
            except (KeyError, TypeError, ValueError):
                return jsonify({"ok": False, "error": "No position."}), 400
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return jsonify({"ok": False, "error": "No position."}), 400
            v.lat, v.lon = lat, lon
            if not v.flying:
                v.home = (lat, lon)
        elif action == "home":
            if v.flying:
                return jsonify({"ok": False, "error": "Land it before moving its home point."}), 409
            try:
                v.home = _latlon(data["lat"], data["lon"])
            except (KeyError, TypeError, ValueError):
                return jsonify({"ok": False, "error": "No position."}), 400
            v.lat, v.lon = v.home
        else:
            return jsonify({"ok": False, "error": "Unknown action."}), 400
    if action in ("home", "move"):
        _save_virtual_config()
    return jsonify({"ok": True, "drone": v.summary()})


# ---------- DJI Docks (DJI Cloud API; Phase 1: registration and status, no flying yet) ----------
# Docks connect to the dock broker on this PC (docker-compose "dock-mqtt", LAN port 1884, password protected);
# DJI Pilot 2 on the dock's controller gets the address and keys from the setup page on LAN port 8767.
# Plan: docs/DJI-CLOUD-API-DOCK-PLAN.md.
import dock as dock_lib  # noqa: E402
from dock_sim import SimulatedDock  # noqa: E402

DOCK_DIR = os.path.join(DATA_FOLDER, "dock-mqtt")
dock_store = dock_lib.DockStore(os.path.join(DATA_FOLDER, "docks.json"))
dock_hub = dock_lib.DockHub(dock_store)
dock_mqtt = None
DOCK_PILOT_PORT = dock_lib.PILOT_PAGE_PORT
DOCK_SIM_MAX = 3
_dock_status = {"pilot_page": ""}
# Health alerts: DJI's own message texts are used when DJI's hms.json is put in the data folder; otherwise the code.
dock_health = dock_lib.DockHealth(dock_hub, dock_lib.load_hms_text(os.path.join(DATA_FOLDER, "hms.json")))
dock_health.skip = lambda: _docks_over_limit()
DOCK_HEALTH_SECONDS = 5


def dock_health_tick():
    """One health check: new problems and all-clears go to Telegram (text only) and the audit log."""
    if not dock_allowed():
        return []
    changes = dock_health.check()
    for a in changes:
        icon = ("⚠️" if a["level"] == "warning" else "🟡") if a["active"] else "✅"
        queue_telegram_alert("dock_health", f"{icon} DJI Dock · {a['text']}", f"dock:{a['sn']}:{a['key']}:{a['active']}",
                             snapshot_bytes=b"")
        audit_record("dock: " + ("alert" if a["active"] else "all clear"), target=a["sn"],
                     detail={"name": a["name"], "alert": a["key"], "level": a["level"], "text": a["text"]})
    return changes


def _dock_health_worker():
    while True:
        try:
            dock_health_tick()
            dock_missions_tick()
        except Exception as e:  # noqa: BLE001 - keep watching
            print("Dock health check error:", e)
        time.sleep(DOCK_HEALTH_SECONDS)


# Tabs that are licence features: off unless the provider switches them on (admin portal → client → Feature access,
# or ticked on an on-prem licence; the Enterprise plan includes them), and each has a Settings switch on the PC.
TAB_FEATURES = {
    "satellite": {"setting": "satellite_tab", "label": "Satellite view", "paths": ("/satellite", "/api/satellite/")},
    "drone_detector": {"setting": "detector_tab", "label": "Detector drones", "paths": ("/drone-detector", "/api/detector")},
}


def feature_licensed(key):
    if onprem_mode():
        return key in set((offline_license.get("payload") or {}).get("features") or [])
    return cloud_feature_enabled(key)


def tab_on(key):
    """The licence includes the feature and its Settings switch on this PC is on."""
    return feature_licensed(key) and bool(_load_customer_settings().get(TAB_FEATURES[key]["setting"], True))


def tab_off_reason(key):
    label = TAB_FEATURES[key]["label"]
    if not feature_licensed(key):
        return f"{label} isn't included in this PC's licence. Ask your provider to switch it on."
    return f"{label} is switched off in Settings (an admin can switch it on)."


@app.before_request
def _tab_gate():
    """Pages and APIs of a tab that is not licensed or switched off answer 'not available' (the alarm check stays quiet)."""
    path = request.path
    for key, t in TAB_FEATURES.items():
        if any(path == p_.rstrip("/") or path.startswith(p_) for p_ in t["paths"]) and not tab_on(key):
            if path == "/api/detector/alarm":
                return jsonify({"ok": True, "alarms": [], "intruders_now": 0, "off": True})
            if path.startswith("/api/"):
                return jsonify({"ok": False, "error": tab_off_reason(key), "off": True}), 403
            return Response(hud_page(t["label"], f'''<main class="hud-main narrow"><section class="panel"><div class="panel-body">
<div class="page-kicker">Not available</div><h1 class="page-title">{t["label"]}</h1><p class="muted">{tab_off_reason(key)}</p>
<a class="hud-btn" href="/settings" style="text-decoration:none">Settings</a></div></section></main>'''), mimetype="text/html", status=403)
    return None


def dock_allowed():
    return _dock_licensed()


def _dock_licensed():
    """DJI Docks: the per-client licence switch drone_dock (admin portal → client → Feature access, or "DJI Docks"
    ticked on an on-prem licence). Off unless the provider switches it on."""
    if onprem_mode():
        return "drone_dock" in set((offline_license.get("payload") or {}).get("features") or [])
    return cloud_feature_enabled("drone_dock")


def dock_limit():
    """How many real DJI Docks this PC may register: the client's drone_dock limit (portal licence form) or the on-prem
    licence's limits.docks. None = no number set (no cap). Simulated docks don't count."""
    if onprem_mode():
        limits = (offline_license.get("payload") or {}).get("limits") or {}
        v = limits.get("docks")
    else:
        with cloud_lock:
            v = ((cloud_state.get("features") or {}).get("drone_dock") or {}).get("limit_value")
    try:
        return None if v is None else max(0, int(v))
    except (TypeError, ValueError):
        return None


def _docks_over_limit():
    return dock_store.over_limit(dock_limit())


def _dock_creds():
    return dock_lib.ensure_broker_files(DOCK_DIR)


def _start_sim_dock(sn, home=None, model=None):
    if home is None:
        d = (dock_store.data.get("sim_homes") or {}).get(sn) or VIRTUAL_DEFAULT_HOME
        home = (d[0], d[1])
    model = model or (dock_store.data.get("sim_models") or {}).get(sn) or "dock3"
    sim = SimulatedDock(sn, dock_hub.handle, home, model=model)
    dock_hub.local[sn] = sim
    sim.start()
    return sim


def start_docks():
    global dock_mqtt
    try:
        creds = _dock_creds()
        dock_mqtt = dock_lib.MqttTransport(dock_hub, "127.0.0.1", dock_lib.BROKER_PORT, creds["edge_user"], creds["edge_password"])
        dock_mqtt.start()
    except Exception as e:  # noqa: BLE001
        print("Dock broker connection not started:", e)
    try:
        dock_lib.start_pilot_server(dock_store, _dock_creds, _lan_ip, port=DOCK_PILOT_PORT)
        _dock_status["pilot_page"] = "ok"
    except OSError as e:
        _dock_status["pilot_page"] = f"Port {DOCK_PILOT_PORT} is in use: {e}"
        print("Dock setup page not started:", e)
    for sn in dock_store.data.get("simulated") or []:
        if sn not in dock_hub.local:
            _start_sim_dock(sn)
    threading.Thread(target=_dock_health_worker, name="dock-health", daemon=True).start()
    threading.Thread(target=_dock_drc_worker, name="dock-sticks", daemon=True).start()
    try:
        dock_media.start_server(DOCK_MEDIA, port=DOCK_MEDIA_PORT)
        _dock_media_status["server"] = "ok"
    except OSError as e:
        _dock_media_status["server"] = f"Port {DOCK_MEDIA_PORT} is in use: {e}"
        print("Dock media receiver not started:", e)


def _dock_refused():
    return jsonify({"ok": False, "error": "DJI Docks aren't included in this PC's licence. Ask your provider to switch them on."}), 403


@app.route("/api/docks")
def api_docks():
    """Registered docks with their live state, and docks that connected but aren't registered yet (anyone signed in)."""
    snap = dock_hub.snapshot()
    over = _docks_over_limit()
    stored = dock_store.docks()
    for x in snap["docks"]:
        x["over_limit"] = x["sn"] in over
        st = stored.get(x["sn"]) or {}
        x["auto_flights"] = bool(st.get("auto_flights"))
        x["range_m"] = int(st.get("range_m") or DOCK_RANGE_DEFAULT)
        x["alerts"] = [{"key": a["key"], "level": a["level"], "text": a["text"], "t": a["t"]} for a in dock_health.active(x["sn"])]
    snap["health_log"] = dock_health.recent(15)
    now = time.time()
    snap["launches"] = [{k: v for k, v in x.items() if k != "target"} for x in dock_launches.values() if x["expires"] > now]
    snap["launch_without_asking"] = bool(dock_store.data.get("launch_without_asking"))
    return jsonify({"ok": True, "allowed": dock_allowed(), "cloud_ready": dock_store.cloud_ready(),
                    "broker": {"port": dock_lib.BROKER_PORT, "running": _port("127.0.0.1", dock_lib.BROKER_PORT),
                               "connected": bool(dock_mqtt and dock_mqtt.connected)},
                    "can_simulate": len(dock_hub.local) < DOCK_SIM_MAX,
                    "limit": dock_limit(), "used": len(dock_store.real_docks()), **snap})


@app.route("/api/docks/setup", methods=["GET", "POST"])
def api_docks_setup():
    """Admins: the Cloud API app keys, and the link Pilot 2 opens. GET never returns the App Key or App License."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if data.get("new_link"):
            dock_store.new_bind_token()
        elif "launch_without_asking" in data:
            dock_store.data["launch_without_asking"] = bool(data["launch_without_asking"])
            dock_store.save()
            audit_record("dock: launch without asking " + ("on" if data["launch_without_asking"] else "off"), target="DJI Docks")
        else:
            fields = {k: data.get(k) for k in ("app_id", "app_key", "app_license") if data.get(k) is not None}
            if not fields:
                return jsonify({"ok": False, "error": "Nothing to save."}), 400
            dock_store.set_cloud(**fields)
            audit_record("dock: Cloud API keys changed", target="DJI Cloud API", detail={"fields": sorted(fields)})
    c = dock_store.cloud()
    host = _lan_ip()
    link = f"http://{host}:{DOCK_PILOT_PORT}/pilot?k={dock_store.data['bind_token']}"
    return jsonify({"ok": True, "app_id": c["app_id"], "app_key_set": bool(c["app_key"]), "app_license_set": bool(c["app_license"]),
                    "cloud_ready": dock_store.cloud_ready(), "pilot_link": link, "qr": _qr_svg(link),
                    "pilot_page": _dock_status["pilot_page"], "broker": f"{host}:{dock_lib.BROKER_PORT}"})


@app.route("/api/docks/register", methods=["POST"])
def api_docks_register():
    """Admins: make a dock that connected part of this system."""
    if not dock_allowed():
        return _dock_refused()
    data = request.get_json(silent=True) or {}
    sn = dock_lib.clean_sn(data.get("sn"))
    if not sn or sn not in dock_hub.state:
        return jsonify({"ok": False, "error": "That dock hasn't connected to this PC. Set it up with Pilot 2 first."}), 404
    simulated = sn in dock_hub.local
    limit = dock_limit()
    if not simulated and limit is not None and len(dock_store.real_docks()) >= limit:
        return jsonify({"ok": False, "error": f"This licence allows {limit} DJI dock{'' if limit == 1 else 's'}. "
                        "Remove one first, or ask your provider for more."}), 409
    try:
        d = dock_store.register(sn, data.get("name"), simulated=simulated)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    audit_record("dock: registered", target=sn, detail={"name": d["name"], "slot": d["slot"]})
    if not simulated:  # its video camera in Frigate (simulated docks have no picture)
        _dock_camera_async(d["slot"], True)
    return jsonify({"ok": True, "dock": {**dock_hub.summary(sn), **d}})


@app.route("/api/docks/<sn>", methods=["POST", "DELETE"])
def api_dock(sn):
    """Admins: rename (POST {name}) or remove (DELETE) a registered dock. A simulated dock is deleted too."""
    if request.method == "DELETE":
        if (dock_hub.state.get(sn) or {}).get("live"):
            dock_hub.stop_video(sn)
        removed = dock_store.unregister(sn)
        if removed and not removed.get("simulated"):
            _dock_camera_async(removed["slot"], False)
        sim = dock_hub.local.pop(sn, None)
        if sim:
            sim.stop()
            dock_store.set_simulated([s for s in dock_store.data.get("simulated") or [] if s != sn])
            with dock_hub.lock:
                dock_hub.state.pop(sn, None)
        if not removed and not sim:
            return jsonify({"ok": False, "error": "Unknown dock."}), 404
        audit_record("dock: removed", target=sn, detail={"name": (removed or {}).get("name", ""), "simulated": bool(sim)})
        return jsonify({"ok": True})
    try:
        dock_store.rename(sn, (request.get_json(silent=True) or {}).get("name"))
    except KeyError:
        return jsonify({"ok": False, "error": "Unknown dock."}), 404
    return jsonify({"ok": True})


def _dock_camera(slot, add):
    """Add or remove a dock's video camera in Frigate (named after its slot), then restart Frigate (about 20 s).
    Its picture then goes through the same AI as the drones: detection, tracking, events and incidents."""
    import shutil
    with open(LIVE_FRIGATE_CONFIG, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    present = slot in (cfg.get("cameras") or {})
    if add and not present:
        _write_drone_frigate(slot)
    elif not add and present:
        cfg["cameras"].pop(slot, None)
        ((cfg.get("go2rtc") or {}).get("streams") or {}).pop(slot, None)
        shutil.copyfile(LIVE_FRIGATE_CONFIG, LIVE_FRIGATE_CONFIG + ".before-remove-" + slot)
        _save_frigate_config(cfg)
    else:
        return False
    restarted, _ = _restart_frigate()
    return restarted


def _dock_camera_async(slot, add):
    def run():
        try:
            _dock_camera(slot, add)
        except Exception as e:  # noqa: BLE001
            print(f"Dock camera {slot} {'add' if add else 'remove'} failed:", e)
    threading.Thread(target=run, name=f"dock-camera-{slot}", daemon=True).start()


@app.route("/api/docks/<sn>/video", methods=["POST"])
def api_dock_video(sn):
    """Operators: start or stop a dock's live video, or change lens. {"action": "start"|"stop"|"lens", "lens", "device"}.
    The dock pushes RTMP to rtmp://PC:1935/<slot>; the Drone page plays it and Frigate runs the AI on it."""
    if not dock_allowed():
        return _dock_refused()
    d = dock_store.docks().get(sn)
    if not d:
        return jsonify({"ok": False, "error": "Register this dock first."}), 404
    if sn in _docks_over_limit():
        return jsonify({"ok": False, "error": "This dock is over the licence's dock count."}), 403
    if not dock_hub.online(sn):
        return jsonify({"ok": False, "error": f"{d['name']} is offline."}), 409
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "")
    if action == "start":
        device = "dock" if data.get("device") == "dock" else "drone"
        ok, msg, _ = dock_hub.start_video(sn, f"rtmp://{_lan_ip()}:1935/{d['slot']}", device)
    elif action == "stop":
        ok, msg, _ = dock_hub.stop_video(sn)
    elif action == "lens":
        ok, msg, _ = dock_hub.change_lens(sn, str(data.get("lens") or ""))
    else:
        return jsonify({"ok": False, "error": "Unknown action."}), 400
    if not ok:
        return jsonify({"ok": False, "error": msg}), 409
    audit_record(f"dock: video {action}", target=sn, detail={"name": d["name"], "lens": data.get("lens"), "device": data.get("device")})
    return jsonify({"ok": True, "video": dock_hub.summary(sn)["video"], "camera": d["slot"]})


# ---------- Phase 3: the dock flies routes by itself (DJI flight plans) ----------
import uuid  # noqa: E402

import dock_wayline  # noqa: E402

DOCK_RANGE_DEFAULT, DOCK_RANGE_MAX = 500, 2000   # m from the dock


def dock_flight_problem(sn, points=None, loop=False):
    """Why this dock can't take off now for these stops ('' = clear to fly). Every check is shown and logged."""
    d = dock_store.docks().get(sn)
    if not d:
        return "Register this dock first."
    name = d["name"]
    if not dock_allowed():
        return "DJI Docks aren't included in this PC's licence."
    if sn in _docks_over_limit():
        return f"{name} is over the licence's dock count."
    if not d.get("auto_flights"):
        return f"Automatic flights are off for {name}. An admin can switch them on (Drone page → {name})."
    if not dock_hub.online(sn):
        return f"{name} is offline."
    m = dock_hub.mission(sn)
    if m and m["active"]:
        return f"{name}'s drone is already on a mission."
    x = dock_hub.summary(sn)
    if not x["drone_sn"]:
        return f"There is no drone in {name}."
    if x["drone_in_dock"] is False:
        return f"{name}'s drone isn't in the dock."
    if x["mode"] not in ("", "idle"):
        return f"{name} is busy ({x['mode']})."
    if x["cover"] == "cover fault":
        return f"{name}'s cover reports a fault."
    warn = [a for a in dock_health.active(sn) if a["level"] == "warning"]
    if warn:
        return "Dock warning: " + warn[0]["text"]
    battery, need = x["battery"], load_response_settings()["min_battery"]
    if battery is None or battery < need:
        bays = x.get("bays") or {}
        spare = f" A {bays['best']}% battery is in bay {bays['best_slot']}: swap it in from the Drone page." if (bays.get("best") or 0) >= need else ""
        return f"The drone's battery is {battery if battery is not None else '?'}% (needs {need}%).{spare}"
    if x["wind"] is not None and x["wind"] >= dock_lib.WIND_ALERT:
        return f"Wind at the dock is {x['wind']:.1f} m/s."
    if x["rain"] in ("moderate", "heavy"):
        return f"{x['rain'].capitalize()} rain at the dock."
    if not x["lat"]:
        return f"{name} hasn't reported its position yet."
    home = (x["lat"], x["lon"])
    limit = int(d.get("range_m") or DOCK_RANGE_DEFAULT)
    for i, p in enumerate(points or [], 1):
        dist = _distance_m(home[0], home[1], p["lat"], p["lon"])
        if dist > limit:
            return f"Stop {i} is {int(dist)} m from {name} (its range is {limit} m)."
    if points:
        problem = nofly.route_problem(nofly_zones(), points, loop, home, True)
        if problem:
            return problem
    return flight_conditions(home)[0]  # weather forecast and crewed aircraft, as for every automatic flight


def dock_fly_route(sn, name, by="dashboard", route=None):
    """Fly a saved route (or the route given) from a dock: pre-flight check, flight plan, start. {"ok", "error"|"message"}."""
    route = route or load_routes().get(name or "")
    if not route:
        return {"ok": False, "error": f"No saved route named “{name}”."}
    route = _clean_route(route)
    problem = dock_flight_problem(sn, route["points"], route["loop"])
    if problem:
        _dock_refusal(sn, f"route {name}", problem, by)
        return {"ok": False, "error": problem}
    x, s = dock_hub.summary(sn), dock_hub.state.get(sn) or {}
    try:
        pts = dock_wayline.plan_points((x["lat"], x["lon"]), route["points"],
                                       lambda a, b: nofly.detour(nofly_zones(), a, b), route["loop"])
        kmz = dock_wayline.build_kmz(pts, route["alt"], route["speed"], route["pause"],
                                     s.get("drone_enum") or (100, 1), dock_hub.payload_enum(sn) or 99, name=name)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    token = dock_lib.publish_wayline(kmz)
    url = f"http://{_lan_ip()}:{DOCK_PILOT_PORT}/wayline/{token}.kmz"
    flight_id = str(uuid.uuid4())
    ok, msg = dock_hub.start_mission(sn, flight_id, url, dock_wayline.fingerprint(kmz), max(dock_wayline.RTH_ALT, route["alt"]),
                                     name=name, points=[{"lat": p["lat"], "lon": p["lon"]} for p in pts])
    dname = dock_store.docks()[sn]["name"]
    if not ok:
        _dock_refusal(sn, f"route {name}", msg, by)
        return {"ok": False, "error": msg}
    audit_record("dock: route started", target=sn, detail={"name": dname, "route": name, "stops": len(route["points"]), "by": by,
                                                           "flight_id": flight_id})
    if not name.startswith("Alarm: "):  # an alarm launch reports itself
        queue_telegram_alert("dock_mission", f"🛫 {dname}: route {name} started ({len(route['points'])} stops).",
                             f"dock:{sn}:mission:{flight_id}", snapshot_bytes=b"")
    warnings = flight_conditions((x["lat"], x["lon"]))[1]
    return {"ok": True, "flight_id": flight_id,
            "message": f"{dname}: route {name} started." + "".join(f" ⚠ {w}" for w in warnings)}


def _dock_refusal(sn, what, why, by):
    audit_record("dock: flight refused", target=sn, detail={"what": what, "why": why, "by": by}, result="refused")


_dock_mission_seen = {}  # flight_id -> what has been done for it (video started, end reported)
_dock_arrivals = {}      # dock slot -> (flight_id, time the drone reached its alarm target)
dock_launches = {}       # launch id -> a launch waiting for a yes (Telegram or the Drone page)
DOCK_LAUNCH_EXPIRE_S = 300
DOCK_ARRIVED_M = 15


def dock_launch(sn, camera, loc, by="dashboard", ask=None):
    """Send a dock's drone to a camera or spot: pre-flight check, then ask first (Telegram and the Drone page) unless
    "launch without asking" is on. {"ok", "dock", "drone", "pending"|"launched", "message"|"error"}."""
    d = dock_store.docks().get(sn)
    if not d:
        return {"ok": False, "error": "Unknown dock."}
    problem = dock_flight_problem(sn, [loc])
    if problem:
        _dock_refusal(sn, f"alarm launch to {camera}", problem, by)
        return {"ok": False, "dock": sn, "error": f"{d['name']} can't launch: {problem}"}
    if ask is None:
        ask = not dock_store.data.get("launch_without_asking")
    if not ask:
        return _dock_launch_now(sn, camera, loc, by)
    now = time.time()
    for k in [k for k, v in dock_launches.items() if v["expires"] < now]:
        dock_launches.pop(k, None)
    lid = uuid.uuid4().hex[:10]
    dock_launches[lid] = {"id": lid, "sn": sn, "name": d["name"], "camera": camera, "target": loc, "by": by,
                          "asked": now, "expires": now + DOCK_LAUNCH_EXPIRE_S}
    audit_record("dock: launch asked", target=sn, detail={"camera": camera, "by": by, "launch": lid})
    if telegram_ready():
        x = dock_hub.summary(sn)
        far = f" ({int(_distance_m(x['lat'], x['lon'], loc['lat'], loc['lon']))} m away)" if x["lat"] else ""
        send_telegram(f"🚨 Launch {d['name']}{far} to {camera}? Reason: {by}. Its drone takes off by itself, looks, and comes back. "
                      f"(This question expires in {DOCK_LAUNCH_EXPIRE_S // 60} min.)", _camera_snapshot(camera),
                      [[{"text": "🚁 Launch", "callback_data": f"dlaunch:yes:{lid}"}, {"text": "✋ Don't", "callback_data": f"dlaunch:no:{lid}"}]])
    return {"ok": True, "pending": True, "launch": lid, "dock": sn, "drone": d["slot"],
            "message": f"Asked whether to launch {d['name']} to {camera} (Telegram and the Drone page)."}


def answer_dock_launch(lid, yes, who):
    req = dock_launches.pop(lid, None)
    if not req or req["expires"] < time.time():
        return {"ok": False, "error": "That launch request has expired or was already answered."}
    if not yes:
        audit_record("dock: launch declined", target=req["sn"], detail={"camera": req["camera"], "by": who, "launch": lid})
        return {"ok": True, "dock": req["sn"], "message": f"{req['name']} not launched."}
    return _dock_launch_now(req["sn"], req["camera"], req["target"], f"{req['by']}, confirmed by {who}")


def _dock_launch_now(sn, camera, loc, by):
    cfg = load_response_settings()
    route = {"points": [loc], "alt": cfg["altitude_m"], "speed": cfg["speed_ms"], "pause": cfg["hover_seconds"], "loop": False}
    r = dock_fly_route(sn, f"Alarm: {camera}", by=by, route=route)
    d = dock_store.docks()[sn]
    if not r["ok"]:
        return {**r, "dock": sn}
    PIPELINE.publish("dispatch", camera=camera, drone=d["slot"], drone_label=d["name"], by=by, lat=loc["lat"], lon=loc["lon"])
    with dock_hub.lock:
        m = (dock_hub.state.get(sn) or {}).get("mission")
        if m is not None:
            m.update(camera=camera, target=loc, kind="alarm")
    return {"ok": True, "launched": True, "dock": sn, "drone": d["slot"],
            "message": f"{d['name']} launched to {camera}: it flies there at {int(cfg['altitude_m'])} m, looks for "
                       f"{int(cfg['hover_seconds'])} s with video on, then returns to the dock."}


def dock_missions_tick():
    """While docks fly: start the video once the drone is out, report the end, and forget finished missions.
    Once an hour: delete dock photos and videos older than dock_media.KEEP_DAYS."""
    if time.time() - _dock_media_status["pruned_at"] > 3600:
        _dock_media_status["pruned_at"] = time.time()
        DOCK_MEDIA.prune()
    for sn, d in dock_store.docks().items():
        m = dock_hub.mission(sn)
        if not m:
            continue
        seen = _dock_mission_seen.setdefault(m["flight_id"], set())
        x = dock_hub.summary(sn)
        if m["active"] and x["drone_in_dock"] is False and "video" not in seen and not x["video"]["streaming"]:
            seen.add("video")
            ok, msg, _ = dock_hub.start_video(sn, f"rtmp://{_lan_ip()}:1935/{d['slot']}", "drone")
            if not ok:
                print(f"{d['name']}: video not started: {msg}")
        tgt = (dock_hub.state.get(sn) or {}).get("mission", {}).get("target")
        if m["active"] and tgt and x["drone_lat"] and "arrived" not in seen and (x["drone_height"] or 0) > 5 and \
                _distance_m(x["drone_lat"], x["drone_lon"], tgt["lat"], tgt["lon"]) <= DOCK_ARRIVED_M:
            seen.add("arrived")
            _dock_arrivals[d["slot"]] = (m["flight_id"], time.time())
            cam = (dock_hub.state.get(sn) or {}).get("mission", {}).get("camera")
            queue_telegram_alert("dock_mission", f"🛰 {d['name']} is over {cam}. Its camera and the AI are watching.",
                                 f"dock:{sn}:arrived:{m['flight_id']}", snapshot_bytes=_drone_snapshot(d["slot"]) or b"")
        if not m["active"] and "end" not in seen:
            seen.add("end")
            how = {"ok": "finished and is back in the dock", "canceled": "was called back and is back in the dock"}.get(
                m["status"], f"ended: {m['status']}")
            seen_kinds = {}
            for t, slot_, kind, _ in drone_detections[-2000:]:
                if slot_ == d["slot"] and t >= (m.get("since") or 0):
                    seen_kinds[kind] = seen_kinds.get(kind, 0) + 1
            how += (". Seen: " + ", ".join(f"{n} {k}{'s' if n > 1 and not k.endswith('s') else ''}" for k, n in seen_kinds.items())
                    if seen_kinds else ". Nothing seen by its camera")
            audit_record("dock: route ended", target=sn, detail={"name": d["name"], "route": m["name"], "status": m["status"]})
            queue_telegram_alert("dock_mission", f"{'🛬' if m['status'] in ('ok', 'canceled') else '⚠️'} {d['name']}: route {m['name']} {how}.",
                                 f"dock:{sn}:mission-end:{m['flight_id']}", snapshot_bytes=b"")
            if x["video"]["streaming"] and x["video"]["device"] == "drone":
                dock_hub.stop_video(sn)
        if not m["active"] and m.get("ended") and dock_hub.now() - m["ended"] > 600:
            dock_hub.clear_mission(sn)
            _dock_mission_seen.pop(m["flight_id"], None)


@app.route("/api/docks/<sn>/mission", methods=["POST"])
def api_dock_mission(sn):
    """Operators: {"action": "fly", "route": name} flies a saved route from the dock; {"action": "stop"} brings it back."""
    data = request.get_json(silent=True) or {}
    by = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    if data.get("action") == "fly":
        r = dock_fly_route(sn, str(data.get("route") or ""), by=by)
        return jsonify(r), (200 if r["ok"] else 409)
    if data.get("action") == "stop":
        m = dock_hub.mission(sn)
        if not m or not m["active"]:
            return jsonify({"ok": False, "error": "The drone isn't on a mission."}), 409
        ok, msg = dock_hub.return_home(sn)
        audit_record("dock: return to dock", target=sn, detail={"route": m["name"], "by": by}, result="ok" if ok else "failed")
        return jsonify({"ok": ok, "error": msg} if not ok else {"ok": True, "message": "Returning to the dock."}), (200 if ok else 409)
    return jsonify({"ok": False, "error": "Unknown action."}), 400


# ---------- Phase 5: photos and videos the docks upload ----------
import dock_media  # noqa: E402

DOCK_MEDIA = dock_media.MediaStore(os.path.join(DATA_FOLDER, "dock-media"))
DOCK_MEDIA_PORT = dock_media.PORT
dock_hub.storage_config = lambda gw: DOCK_MEDIA.storage_config(_lan_ip(), gw)
_dock_media_status = {"server": "", "pruned_at": 0.0}


def _dock_media_reported(gw, f):
    """The dock says a file is uploaded: list it; an alarm launch's first photo goes to Telegram and the incident."""
    key = str(f["object_key"]).lstrip("/")
    if key.startswith(dock_media.BUCKET + "/"):
        key = key[len(dock_media.BUCKET) + 1:]
    try:
        path = DOCK_MEDIA.path_for(key)
    except ValueError:
        return
    d = dock_store.docks().get(gw) or {}
    meta, ext = f.get("metadata") or {}, f.get("ext") or {}
    pos = meta.get("shoot_position") or {}
    item = DOCK_MEDIA.add({"key": key, "dock": gw, "dock_name": d.get("name") or gw, "name": str(f.get("name") or os.path.basename(key))[:120],
                           "kind": dock_media.media_kind(f.get("name") or key), "flight_id": str(ext.get("flight_id") or ""),
                           "lat": pos.get("lat"), "lon": pos.get("lng"), "height": meta.get("relative_altitude"),
                           "taken": str(meta.get("created_time") or ""), "size": os.path.getsize(path) if os.path.exists(path) else 0,
                           "present": os.path.exists(path)})
    m = (dock_hub.state.get(gw) or {}).get("mission") or {}
    if item["kind"] == "photo" and item["present"] and m.get("kind") == "alarm" and m.get("flight_id") == item["flight_id"] \
            and not m.get("photo_sent"):
        m["photo_sent"] = True
        with open(path, "rb") as fh:
            photo = fh.read()
        send_telegram(f"📷 {item['dock_name']} over {m.get('camera')}: photo {item['name']}", photo)
        INCIDENTS.add(m.get("camera") or "", time.time(), "alarm", f"Photo from {item['dock_name']}: {item['name']}", 2, {"dock_media": item["id"]})


dock_hub.on_media = _dock_media_reported


@app.route("/api/docks/media")
def api_dock_media():
    """Photos and videos the docks uploaded (newest first); ?dock=<sn> for one dock."""
    return jsonify({"ok": True, "items": DOCK_MEDIA.recent(60, request.args.get("dock") or None),
                    "server": _dock_media_status["server"], "keep_days": dock_media.KEEP_DAYS})


@app.route("/api/docks/media/<mid>")
def api_dock_media_file(mid):
    item = DOCK_MEDIA.get(mid)
    if not item:
        return jsonify({"ok": False, "error": "Not found."}), 404
    try:
        path = DOCK_MEDIA.path_for(item["key"])
    except ValueError:
        return jsonify({"ok": False, "error": "Not found."}), 404
    if not os.path.exists(path):
        return jsonify({"ok": False, "error": "The file is no longer on this PC."}), 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=request.args.get("download") == "1",
                               download_name=item["name"])


# ---------- Phase 4: live control of a dock's drone ----------
DOCK_STICK_TIMEOUT = 0.4   # no stick from the browser for this long: neutral sticks (the drone holds its position)
DOCK_STICK_IDLE_EXIT = 60  # no stick at all for this long: stick control ends (the drone keeps holding)
_dock_stick_speed = {}     # sn -> speed 0.1..1 chosen on the Drone page


def _dock_in_air(sn):
    m = dock_hub.mission(sn) or {}
    return bool(m.get("active")) and dock_hub.summary(sn)["drone_in_dock"] is False


def dock_drc_tick():
    """10 times a second: hold (neutral sticks) when the browser stopped sending, a heartbeat every second, and stop
    stick control after a minute without input."""
    now = dock_hub.now()
    for sn in list(dock_store.docks()):
        drc = (dock_hub.state.get(sn) or {}).get("drc")
        if not drc:
            continue
        if now - max(drc["stick_at"], drc["since"]) > DOCK_STICK_IDLE_EXIT:
            dock_hub.drc_exit(sn)
            audit_record("dock: stick control ended", target=sn, detail={"why": "no input for a minute"}, source="system")
            continue
        if now - drc["stick_at"] > DOCK_STICK_TIMEOUT:
            dock_hub.sticks(sn, 0, 0, 0, 0, from_operator=False)
        if now - drc["beat_at"] >= 1.0:
            dock_hub.drc_heartbeat(sn)


def _dock_drc_worker():
    while True:
        try:
            dock_drc_tick()
        except Exception as e:  # noqa: BLE001
            print("Dock stick control error:", e)
        time.sleep(0.1)


@app.route("/api/docks/<sn>/control", methods=["POST"])
def api_dock_control(sn):
    """Operators, while the dock's drone is out: {"action": "goto", "lat", "lon", "alt"} | "goto_stop" | "sticks_on" (speed) |
    "sticks_off" | "photo" | "record_start" | "record_stop" | "gimbal_down" | "gimbal_center" | "look_at" (lat, lon) |
    "aim" (x, y on the video, 0-1) | "thermal_point" (x, y) | "thermal_area" (x, y, w, h) | "thermal_off" |
    "orbit" (lat, lon, speed; Dock 4) | "orbit_stop" | "stop" (emergency stop: holds where it is)."""
    d = dock_store.docks().get(sn)
    if not d:
        return jsonify({"ok": False, "error": "Unknown dock."}), 404
    if not dock_allowed() or sn in _docks_over_limit():
        return _dock_refused()
    if not _dock_in_air(sn):
        return jsonify({"ok": False, "error": f"{d['name']}'s drone isn't flying. Start a route or a launch first."}), 409
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "")
    by = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    x = dock_hub.summary(sn)
    if action == "goto":
        try:
            lat, lon = _latlon(data["lat"], data["lon"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Click the map where the drone should go."}), 400
        alt = max(dock_wayline.MIN_ALT, min(dock_wayline.MAX_ALT, float(data.get("alt") or load_response_settings()["altitude_m"])))
        limit = int(d.get("range_m") or DOCK_RANGE_DEFAULT)
        dist = _distance_m(x["lat"], x["lon"], lat, lon) if x["lat"] else 0
        if dist > limit:
            return jsonify({"ok": False, "error": f"That spot is {int(dist)} m from {d['name']} (its range is {limit} m)."}), 409
        z = nofly.zone_at(nofly_zones(), lat, lon)
        if z:
            return jsonify({"ok": False, "error": f"That spot is inside no-fly zone “{z['name']}”."}), 409
        start = (x["drone_lat"], x["drone_lon"]) if x["drone_lat"] else (x["lat"], x["lon"])
        via = nofly.detour(nofly_zones(), start, (lat, lon))
        if via is None:
            return jsonify({"ok": False, "error": "There is no way round the no-fly zones to that spot."}), 409
        if dock_hub.drc_active(sn):
            dock_hub.drc_exit(sn)
        ok, msg = dock_hub.fly_to(sn, [(a, b, alt) for a, b in via] + [(lat, lon, alt)], load_response_settings()["speed_ms"])
        result = f"Flying to the spot at {int(alt)} m" + (f", round the no-fly zones ({len(via)} turns)" if via else "") + "; it then holds there."
    elif action == "goto_stop":
        ok, msg = dock_hub.fly_to_stop(sn)
        result = "Stopped: holding position."
    elif action == "sticks_on":
        _dock_stick_speed[sn] = max(0.1, min(1.0, float(data.get("speed") or 0.3)))
        creds = _dock_creds()
        ok, msg = dock_hub.drc_enter(sn, f"{_lan_ip()}:{dock_lib.BROKER_PORT}", creds["dock_user"], creds["dock_password"])
        result = "Keyboard control on: W/A/S/D move, arrows climb and turn, Space holds. Return to dock any time."
    elif action == "sticks_off":
        ok, msg = dock_hub.drc_exit(sn), ""
        result = "Keyboard control off: the drone holds its position."
    elif action in ("photo", "record_start", "record_stop", "gimbal_down", "gimbal_center"):
        ok, msg = dock_hub.camera(sn, action)
        result = {"photo": "Photo taken.", "record_start": "Recording on the drone.", "record_stop": "Recording stopped.",
                  "gimbal_down": "Camera pointing straight down.", "gimbal_center": "Camera level."}[action]
    elif action in ("look_at", "orbit"):
        try:
            lat, lon = _latlon(data["lat"], data["lon"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Click the map on the spot."}), 400
        limit = int(d.get("range_m") or DOCK_RANGE_DEFAULT)
        dist = _distance_m(x["lat"], x["lon"], lat, lon) if x["lat"] else 0
        if action == "look_at":
            if dist > max(limit, 2000):
                return jsonify({"ok": False, "error": f"That spot is {int(dist)} m from {d['name']}: too far to look at."}), 409
            ok, msg = dock_hub.look_at(sn, lat, lon)
            result = "The camera turns to the spot (the drone turns with it)."
        else:
            problem = _orbit_problem(sn, d, x, lat, lon)
            if problem:
                return jsonify({"ok": False, "error": problem}), 409
            if dock_hub.drc_active(sn):
                dock_hub.drc_exit(sn)
            ok, msg = dock_hub.orbit(sn, lat, lon, float(data.get("speed") or 3.0))
            result = "Orbiting the spot at the drone's current distance and height, camera on it. Stop orbit to hold."
    elif action == "orbit_stop":
        ok, msg = dock_hub.orbit_stop(sn)
        result = "Orbit stopped: holding position."
    elif action in ("aim", "thermal_point", "thermal_area"):
        try:
            vx, vy = float(data["x"]), float(data["y"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"ok": False, "error": "Click the drone's video."}), 400
        if action == "aim":
            ok, msg = dock_hub.aim(sn, vx, vy)
            result = "Camera pointed at the spot."
        elif action == "thermal_point":
            ok, msg = dock_hub.thermal(sn, "point", vx, vy)
            result = "Measuring the temperature at that spot (shown on the video)."
        else:
            ok, msg = dock_hub.thermal(sn, "area", vx, vy, float(data.get("w") or 0.2), float(data.get("h") or 0.2))
            result = "Measuring the temperatures in that area (shown on the video)."
    elif action == "thermal_off":
        ok, msg = dock_hub.thermal(sn, "off")
        result = "Temperature measuring off."
    elif action == "stop":
        ok, msg = dock_hub.emergency_stop(sn)
        result = "Emergency stop sent: the drone holds where it is. Use Return to dock or fly it on."
        if ok:
            queue_telegram_alert("dock_mission", f"⛔ {d['name']}: emergency stop by {by}. The drone is holding position.", f"dock-stop:{sn}")
    else:
        return jsonify({"ok": False, "error": "Unknown action."}), 400
    audit_record(f"dock: {action}", target=sn, detail={"name": d["name"], "by": by, **({k: data.get(k) for k in ("lat", "lon", "alt")} if action in ("goto", "look_at", "orbit") else {})},
                 result="ok" if ok else "failed")
    return (jsonify({"ok": True, "message": result}) if ok else jsonify({"ok": False, "error": msg or "The dock refused."})), (200 if ok else 409)


def _orbit_problem(sn, d, x, lat, lon):
    """'' when circling this spot at the drone's current distance stays inside the dock's range and out of no-fly zones."""
    if not dock_hub.is_dock4(sn):
        return "Orbiting a point needs a Dock 4."
    if not x["drone_lat"]:
        return "The drone's position isn't known yet."
    radius = _distance_m(x["drone_lat"], x["drone_lon"], lat, lon)
    if radius < 5:
        return "The drone is right above that spot: fly it a little away first (the orbit keeps its current distance)."
    if radius > 300:
        return f"The drone is {int(radius)} m from that spot: fly closer first (the orbit keeps its current distance, 300 m at most)."
    limit = int(d.get("range_m") or DOCK_RANGE_DEFAULT)
    for i in range(24):
        a = math.radians(i * 15)
        plat = lat + radius * math.cos(a) / 111320.0
        plon = lon + radius * math.sin(a) / (111320.0 * math.cos(math.radians(lat)))
        if x["lat"] and _distance_m(x["lat"], x["lon"], plat, plon) > limit:
            return f"The orbit would leave {d['name']}'s range ({limit} m)."
        z = nofly.zone_at(nofly_zones(), plat, plon)
        if z:
            return f"The orbit would cross no-fly zone “{z['name']}”."
    return ""


@app.route("/api/docks/<sn>/deterrent", methods=["POST"])
def api_dock_deterrent(sn):
    """Operators: the dock's siren-and-lights alarm and its floodlight ({"siren": true/false} and/or {"light": true/false})."""
    d = dock_store.docks().get(sn)
    if not d:
        return jsonify({"ok": False, "error": "Unknown dock."}), 404
    if not dock_allowed() or sn in _docks_over_limit():
        return _dock_refused()
    if not dock_hub.online(sn):
        return jsonify({"ok": False, "error": f"{d['name']} is offline."}), 409
    data = request.get_json(silent=True) or {}
    siren = None if data.get("siren") is None else bool(data["siren"])
    light = None if data.get("light") is None else bool(data["light"])
    if siren is None and light is None:
        return jsonify({"ok": False, "error": "Say siren or light."}), 400
    ok, msg = dock_hub.deterrent(sn, siren=siren, light=light)
    by = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    audit_record("dock: deterrent", target=sn, detail={"name": d["name"], "by": by, "siren": siren, "light": light},
                 result="ok" if ok else "failed")
    if not ok:
        return jsonify({"ok": False, "error": msg or "The dock refused."}), 409
    parts = ([f"siren {'on' if siren else 'off'}"] if siren is not None else []) + ([f"floodlight {'on' if light else 'off'}"] if light is not None else [])
    return jsonify({"ok": True, "message": f"{d['name']}: " + " and ".join(parts) + "."})


@app.route("/api/docks/<sn>/battery", methods=["POST"])
def api_dock_battery(sn):
    """Operators: a Dock 4 puts a charged battery from its bays into its drone now ({"slot"} optional: the fullest)."""
    d = dock_store.docks().get(sn)
    if not d:
        return jsonify({"ok": False, "error": "Unknown dock."}), 404
    if not dock_allowed() or sn in _docks_over_limit():
        return _dock_refused()
    x = dock_hub.summary(sn)
    if not x["bays"]:
        return jsonify({"ok": False, "error": f"{d['name']} charges its drone; it has no battery bays to swap from."}), 409
    if x["drone_in_dock"] is not True or _dock_in_air(sn):
        return jsonify({"ok": False, "error": f"{d['name']}'s drone must be in the dock to swap its battery."}), 409
    if x["swapping"]:
        return jsonify({"ok": False, "error": f"{d['name']} is already swapping the battery."}), 409
    data = request.get_json(silent=True) or {}
    try:
        slot = int(data["slot"]) if data.get("slot") else None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Bad bay number."}), 400
    ok, msg = dock_hub.swap_battery(sn, slot)
    by = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    audit_record("dock: battery swap", target=sn, detail={"name": d["name"], "by": by, "slot": slot or x["bays"]["best_slot"]},
                 result="ok" if ok else "failed")
    if not ok:
        return jsonify({"ok": False, "error": msg or "The dock refused."}), 409
    return jsonify({"ok": True, "message": f"{d['name']} is swapping the battery (about 25 seconds)."})


@app.route("/api/docks/<sn>/sticks", methods=["POST"])
def api_dock_sticks(sn):
    """Operators: one stick reading from the Drone page (x right, y forward, z up, r turn; -1..1), about 10 a second."""
    if not dock_hub.drc_active(sn):
        return jsonify({"ok": False, "error": "Keyboard control is off."}), 409
    data = request.get_json(silent=True) or {}
    try:
        vals = [float(data.get(k) or 0) for k in ("x", "y", "z", "r")]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Bad stick values."}), 400
    dock_hub.sticks(sn, *vals, speed=_dock_stick_speed.get(sn, 0.3))
    return jsonify({"ok": True})


@app.route("/api/docks/launches/<lid>", methods=["POST"])
def api_dock_launch_answer(lid):
    """Operators: answer a launch question from the Drone page. {"launch": true|false}."""
    who = (getattr(g, "user", None) or {}).get("username") or "the dashboard"
    r = answer_dock_launch(lid, bool((request.get_json(silent=True) or {}).get("launch")), who)
    return jsonify(r), (200 if r["ok"] else 409)


@app.route("/api/docks/<sn>/settings", methods=["POST"])
def api_dock_settings(sn):
    """Admins: {"auto_flights": bool, "confirm": true} (switching on needs the site's permission confirmed), {"range_m"}."""
    d = dock_store.docks().get(sn)
    if not d:
        return jsonify({"ok": False, "error": "Unknown dock."}), 404
    data = request.get_json(silent=True) or {}
    who = (getattr(g, "user", None) or {}).get("username") or "admin at this PC"
    values = {}
    if "auto_flights" in data:
        on = bool(data["auto_flights"])
        if on and not data.get("confirm"):
            return jsonify({"ok": False, "error": "Confirm that this site has permission for automated flights."}), 400
        values.update(auto_flights=on, auto_flights_by=who if on else "", auto_flights_at=time.time() if on else 0)
    if "range_m" in data:
        try:
            values["range_m"] = max(50, min(DOCK_RANGE_MAX, int(float(data["range_m"]))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Range must be a number of metres."}), 400
    if not values:
        return jsonify({"ok": False, "error": "Nothing to change."}), 400
    d = dock_store.set_settings(sn, **values)
    audit_record("dock: settings changed", target=sn, detail={"name": d["name"], **{k: v for k, v in values.items() if k != "auto_flights_at"}})
    return jsonify({"ok": True, "auto_flights": bool(d.get("auto_flights")), "range_m": int(d.get("range_m") or DOCK_RANGE_DEFAULT)})


DOCK_SIM_FAULTS = ("", "offline", "cover", "rain", "wind", "hot", "battery", "hms")


@app.route("/api/docks/<sn>/fault", methods=["POST"])
def api_dock_fault(sn):
    """Admins: make a simulated dock show a problem, to try the health alerts ("" = all clear)."""
    sim = dock_hub.local.get(sn)
    if sim is None:
        return jsonify({"ok": False, "error": "Only a simulated dock can be given a test problem."}), 404
    fault = str((request.get_json(silent=True) or {}).get("fault") or "")
    if fault not in DOCK_SIM_FAULTS:
        return jsonify({"ok": False, "error": "Unknown test problem."}), 400
    sim.set_fault(fault)
    return jsonify({"ok": True, "fault": fault})


@app.route("/api/docks/simulate", methods=["POST"])
def api_docks_simulate():
    """Admins: a simulated Dock 3 with a Matrice 4TD ({"model": "dock4"}: a Dock 4 with a Matrice 5TD behind an O4
    ground station, which swaps batteries), for testing without hardware. It connects like a real dock and shows
    under "Found", ready to register."""
    if not dock_allowed():
        return _dock_refused()
    if len(dock_hub.local) >= DOCK_SIM_MAX:
        return jsonify({"ok": False, "error": f"{DOCK_SIM_MAX} simulated docks maximum."}), 409
    data = request.get_json(silent=True) or {}
    try:
        home = _latlon(data["lat"], data["lon"])
    except (KeyError, TypeError, ValueError):
        home = VIRTUAL_DEFAULT_HOME
    n = next(i for i in range(1, DOCK_SIM_MAX + 2) if f"SIMDOCK{i}" not in dock_hub.local and f"SIMDOCK{i}" not in dock_store.docks())
    sn = f"SIMDOCK{n}"
    model = "dock4" if data.get("model") == "dock4" else "dock3"
    dock_store.data.setdefault("sim_homes", {})[sn] = [home[0], home[1]]
    dock_store.data.setdefault("sim_models", {})[sn] = model
    dock_store.set_simulated(list(dock_store.data.get("simulated") or []) + [sn])
    _start_sim_dock(sn, home, model)
    return jsonify({"ok": True, "sn": sn, "model": model})


@app.route("/virtual-drones")
def virtual_drones_page():
    return VIRTUAL_DRONES_PAGE


VIRTUAL_DRONES_PAGE = hud_page("Virtual Drones", pages.virtual_drones.BODY, active="virtual")


@app.route("/drone-grid")
def drone_grid_page():
    return DRONE_GRID_PAGE


DRONE_GRID_PAGE = hud_page("Drone Grid", pages.drone_grid.BODY, active="drone_grid")
_body_end = DRONE_GRID_PAGE.rfind("</body>")
DRONE_GRID_PAGE = DRONE_GRID_PAGE[:_body_end] + LIVE_PLAYER_HTML + DRONE_GRID_PAGE[_body_end:]


@app.route("/drone-control")
def drone_control_page():
    slot = request.args.get("drone") or DRONE_CAMERA_NAME
    if slot not in drone_slots():
        slot = DRONE_CAMERA_NAME
    page = DRONE_CONTROL_PAGE
    if is_virtual(slot):
        page = page.replace('<div class="live-slot" data-live-camera="drone"></div>',
                            '<div id="vcam" style="position:absolute;inset:0"></div><div class="vcam-x"></div>'
                            '<div class="vcam-tag">VIRTUAL CAMERA · SIMULATED VIEW</div>')
    user = getattr(g, "user", None)
    admin = user is None or user.get("role") == "admin"  # sign-in off: whoever is at the PC is the admin
    return (page.replace('data-live-camera="drone"', f'data-live-camera="{slot}"')
            .replace("const DRONE='drone';", f"const DRONE={json.dumps(slot)};const IS_ADMIN={json.dumps(admin)};"
                     f"const IS_VIRTUAL={json.dumps(is_virtual(slot))};")
            .replace("<title>", f"<title>{drone_label(slot)} · ", 1)
            .replace('<h1 class="page-title">Drone Control</h1>', f'<h1 class="page-title">Drone Control · {drone_label(slot)}</h1>', 1))


# A drone pinned on the Drone page map: where it is parked when it isn't sending its own position (not paired yet, off),
# so it shows on the map and routes can be planned from there. Its live GPS always wins when it has one.
DRONE_PINS_FILE = os.path.join(DATA_FOLDER, "drone_pins.json")


def load_drone_pins():
    try:
        with open(DRONE_PINS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@app.route("/api/drone/pin", methods=["GET", "POST"])
def api_drone_pin():
    """GET: this drone's pin (and every drone's). POST {"lat", "lon"} pins it there; {"clear": true} removes the pin."""
    slot = request.args.get("drone") or DRONE_CAMERA_NAME
    if slot not in drone_slots():
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    pins = load_drone_pins()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if data.get("clear"):
            pins.pop(slot, None)
        else:
            try:
                lat, lon = _latlon(data["lat"], data["lon"])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                return jsonify({"ok": False, "error": "Click the map where the drone is."}), 400
            pins[slot] = {"lat": round(lat, 7), "lon": round(lon, 7), "at": time.time()}
        tmp = DRONE_PINS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pins, f, indent=2)
        _replace_file(tmp, DRONE_PINS_FILE)
        audit_record("drone: " + ("pin removed" if data.get("clear") else "pinned on the map"), target=drone_label(slot),
                     detail=pins.get(slot) or {})
    return jsonify({"ok": True, "pin": pins.get(slot), "pins": {k: {**v, "label": drone_label(k)} for k, v in pins.items()
                                                               if k in drone_slots()}})


# ---------- Fleet: every drone on one page (and a card on the Dashboard) ----------
# Where each drone is, where it is going (its job, its next target and the distance), its route and its patrol route,
# with the controls of each drone (they use the same APIs and checks as the Drone page) and Stop all / Return all home.
FLEET_PAGE = hud_page("Fleet", pages.fleet.BODY, active="fleet")


@app.route("/fleet")
def fleet_page():
    return Response(FLEET_PAGE, mimetype="text/html")


def _fleet_drone(slot, pins, intercepts):
    link, fresh = get_link(slot), link_fresh(slot, 5)
    tel = link["telemetry"] if fresh else {}
    live = tel.get("lat") is not None and tel.get("lon") is not None
    x = {"slot": slot, "label": drone_label(slot), "virtual": is_virtual(slot), "mavlink": str(slot).startswith("drone-m"),
         "paired": link["conn"] is not None, "connected": bool(fresh and tel.get("drone_connected", True) and live),
         "flying": bool(tel.get("flying")), "battery": tel.get("battery"), "lat": tel.get("lat") if live else None,
         "lon": tel.get("lon") if live else None, "alt": tel.get("altitude"), "speed": tel.get("speed"),
         "heading": tel.get("heading"), "mode": tel.get("flight_mode"), "over_limit": slot in _sources_over_limit(),
         "home": [tel["home_lat"], tel["home_lon"]] if tel.get("home_lat") else None, "pin": pins.get(slot),
         "job": "", "job_text": "", "target": None, "route": None}
    run, backup = run_of(slot), backup_run_of(slot)
    mission = tel.get("mission") if isinstance(tel.get("mission"), dict) else None
    if run is not None:
        pts = run["route"]["points"]
        i = max(0, min(len(pts) - 1, int(run.get("index") or 1) - 1))  # the run counts stops from 1
        watch = str(run.get("name", "")).startswith(INTERCEPT_ROUTE)
        x["job"] = "watching" if watch else ("backup" if str(run.get("name", "")).startswith("Backup for") else "patrol")
        x["route"] = {"name": run["name"], "points": pts, "index": i, "total": len(pts), "loop": run["route"].get("loop")}
        x["job_text"] = run["name"] if watch else f"Route “{run['name']}” · stop {i + 1} of {len(pts)}"
        tgt = (mission["lat"], mission["lon"]) if mission and mission.get("lat") else (pts[i]["lat"], pts[i]["lon"])
        x["target"] = {"lat": tgt[0], "lon": tgt[1], "label": f"stop {i + 1}"}
    if drone_response.get("active") and drone_response.get("drone") == slot:
        loc = load_response_settings()["camera_locations"].get(drone_response.get("camera")) or {}
        x["job"], x["job_text"] = "response", f"Going to camera {drone_response.get('camera')}"
        if loc.get("lat") is not None:
            x["target"] = {"lat": loc["lat"], "lon": loc["lon"], "label": f"camera {drone_response.get('camera')}"}
    for t in intercepts:
        if any(d["slot"] == slot for d in t["drones"]):
            x["job"], x["job_text"] = "watching", f"Following {t['label']}"
            x["target"] = {"lat": t["lat"], "lon": t["lon"], "label": t["label"], "intruder": True}
    if backup is not None and not x["job"]:
        x["job"], x["job_text"] = "standby", f"Backup for route “{backup['name']}”"
    if not x["job"]:
        x["job"] = "flying" if x["flying"] else ("ready" if x["connected"] else "offline")
        x["job_text"] = {"flying": "Flying (by hand or a single point)", "ready": "On the ground, ready",
                         "offline": "Not connected" + (" · shown at its pin" if x["pin"] else "")}[x["job"]]
        if x["flying"] and mission and mission.get("lat"):
            x["target"] = {"lat": mission["lat"], "lon": mission["lon"], "label": "target"}
    if x["target"] and live:
        x["target"]["distance_m"] = round(_distance_m(x["lat"], x["lon"], x["target"]["lat"], x["target"]["lon"]))
    last = last_route_of(slot)
    x["patrol_route"] = {"name": last["name"], "points": last["route"]["points"], "alt": last["route"]["alt"],
                         "loop": last["route"].get("loop")} if last else None
    return x


@app.route("/api/fleet")
def api_fleet():
    """Every drone (and dock) with where it is, what it is doing and where it is going."""
    pins = load_drone_pins()
    intercepts = intercept_status()
    drones = [_fleet_drone(s, pins, intercepts) for s in drone_slots()]
    docks = []
    for sn, d in dock_store.docks().items():
        try:
            x = dock_hub.summary(sn)
        except Exception:  # noqa: BLE001
            continue
        docks.append({"sn": sn, "name": d.get("name") or sn, "lat": x.get("lat"), "lon": x.get("lon"), "online": x.get("online"),
                      "ready": x.get("ready"), "drone_in_dock": x.get("drone_in_dock"), "drone_lat": x.get("drone_lat"),
                      "drone_lon": x.get("drone_lon"), "battery": (x.get("battery") or {}).get("percent")
                      if isinstance(x.get("battery"), dict) else x.get("battery")})
    centre = _site_location()[0]
    return jsonify({"ok": True, "drones": drones, "docks": docks, "centre": list(centre) if centre else None,
                    "patrol_on": patrol_mode_on(), "allowed": drone_control_allowed(), "detectors": _fleet_detectors(),
                    "robots": [r for r in robot_list() if r["lat"] is not None],
                    "robots_unplaced": [{"slot": r["slot"], "name": r["name"], "connected": r["connected"]}
                                        for r in robot_list() if r["lat"] is None],
                    "cameras": _fleet_cameras(),
                    "intruders": [{"label": t["label"], "lat": t["lat"], "lon": t["lon"]} for t in intercepts],
                    "nofly": [{"name": z["name"], "points": z["points"]} for z in nofly_zones()]})


_cam_status_cache = {"t": 0.0, "items": []}


def _fleet_cameras():
    """Cameras (not drones) with whether they are sending a picture now and where they are on the map (Drone page →
    camera positions), for the Dashboard's Fleet card. Frigate is asked at most every 10 s."""
    now = time.time()
    if now - _cam_status_cache["t"] > 10:
        try:
            stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=1.5).json().get("cameras") or {}
        except Exception:  # noqa: BLE001
            stats = {}
        locs = load_response_settings()["camera_locations"]
        items = []
        for name in _frigate_camera_names():
            if _is_drone_name(name):
                continue
            loc = locs.get(name) or {}
            items.append({"name": name, "online": float((stats.get(name) or {}).get("camera_fps") or 0) > 0 and name not in over_limit_sources,
                          "lat": loc.get("lat"), "lon": loc.get("lon")})
        _cam_status_cache.update(t=now, items=items)
    return _cam_status_cache["items"]


def _fleet_detectors():
    """The Fleet map's Detectors layer: each detector with its range and whether it sees an unknown drone now, and the
    unknown drones the detectors know of. {"on": False} while the Detector drones tab is off (licence or Settings)."""
    if not tab_on("drone_detector"):
        return {"on": False, "detectors": [], "unknown": []}
    try:
        dets = dronedetect_mod.load_detectors(DETECTORS_FILE)
        known = _known_drones() if dets else []
    except Exception:  # noqa: BLE001
        return {"on": True, "detectors": [], "unknown": []}
    seen = dronedetect_mod.in_range(dets, known)
    ours = set(drone_slots())
    return {"on": True,
            "detectors": [{"id": d["id"], "name": d["name"], "lat": d["lat"], "lon": d["lon"], "range_m": d["range_m"],
                           "enabled": d["enabled"], "sensor": d.get("sensor") or "",
                           "sees": [x["label"] for x in seen.get(d["id"], []) if x.get("intruder")]} for d in dets],
            "unknown": [{"label": x["label"], "lat": x["lat"], "lon": x["lon"]} for x in known
                        if x.get("intruder") and x["slot"] not in ours]}


def _fleet_hold(slot, why):
    if patrol_mode_on():
        _patrol_mode["held"][slot] = why  # Run patrol leaves it alone until switched on again


@app.route("/api/fleet/stop-all", methods=["POST"])
def api_fleet_stop_all():
    """Operators, admins: every flying drone stops what it is doing and hovers where it is."""
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Drone control is not included in this license."}), 403
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    n = 0
    for slot in drone_slots():
        tel = get_link(slot)["telemetry"]
        if not (link_fresh(slot, 5) and tel.get("flying")):
            continue
        run = run_of(slot)
        if run is not None:
            run["stop"] = True
        drone_command("hover", timeout=5.0, slot=slot)
        _fleet_hold(slot, f"Stop all pressed by {who}")
        _drone_event(f"Stop all ({who}): hovering", slot)
        n += 1
    audit_record("drone: stop all", target="fleet", detail={"drones": n, "by": who})
    return jsonify({"ok": True, "stopped": n, "message": f"{n} drone{'s' if n != 1 else ''} hovering." if n else "No drone is flying."})


@app.route("/api/fleet/home-all", methods=["POST"])
def api_fleet_home_all():
    """Operators, admins: every flying drone returns home (round no-fly zones); responses and watches end."""
    if not drone_control_allowed():
        return jsonify({"ok": False, "error": "Drone control is not included in this license."}), 403
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    for k in list(_intercept):
        intercept_release(k, f"Return all home by {who}")
    if drone_response.get("active"):
        recall_drone(f"Return all home by {who}")
    n = 0
    for slot in drone_slots():
        tel = get_link(slot)["telemetry"]
        if not (link_fresh(slot, 5) and tel.get("flying")):
            continue
        run = run_of(slot)
        if run is not None:
            run["stop_home"] = True
            run["stop"] = True
        elif tel.get("flight_mode") not in ("GO_HOME", "AUTO_LANDING"):
            _go_home_safe(slot, f"Return all home by {who}")
        _fleet_hold(slot, f"Return all home pressed by {who}")
        _drone_event(f"Return all home ({who})", slot)
        n += 1
    audit_record("drone: return all home", target="fleet", detail={"drones": n, "by": who})
    return jsonify({"ok": True, "returning": n, "message": f"{n} drone{'s' if n != 1 else ''} returning home." if n else "No drone is flying."})


DRONE_CONTROL_PAGE = hud_page("Drone Control", pages.drone_control.BODY, active="drone", head=pages.live4d.IMPORTMAP)
_body_end = DRONE_CONTROL_PAGE.rfind("</body>")
DRONE_CONTROL_PAGE = DRONE_CONTROL_PAGE[:_body_end] + LIVE_PLAYER_HTML + DRONE_CONTROL_PAGE[_body_end:]


# ============================================================
# SIGHTINGS, DRONE RESPONSE AND TELEGRAM ASSISTANT
# ============================================================
# Sightings: known faces and plates (unknown faces are already in event_history.csv), kept 30 days,
# so the assistant can answer "who came today?" and build the morning briefing offline.
RESPONSE_SETTINGS_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "response_settings.json")
RESPONSE_DEFAULTS = {"camera_locations": {}, "altitude_m": 30, "speed_ms": 6, "hover_seconds": 60, "auto_return": True,
                     "response_backup": False,
                     "min_battery": 35, "briefing_enabled": True, "briefing_time": "08:00", "patrol_schedules": [],
                     # Auto-send the nearest drone when a camera sees someone at night (off until the owner turns it on).
                     "auto_dispatch": False, "auto_person": True, "auto_vehicle": True, "auto_from": "19:00", "auto_to": "06:00",
                     "auto_cooldown_min": 10,
                     # Digital twin (coverage.py): where each camera looks, and the site's outline.
                     "camera_views": {}, "site_outline": [],
                     # Camera-to-drone handoff: off until the owner turns it on (Drone page / Coverage).
                     "handoff": False,
                     # Drone-verified alarms to a monitoring centre (alarm_verify.py): off until turned on.
                     **_alarm_verify_mod.DEFAULTS,
                     # Smart patrols (risk_patrol.py): off until turned on.
                     **_risk_patrol_mod.DEFAULTS}
sightings_lock = threading.Lock()
_sighting_last = {}


def record_sighting(kind, name, identifier, camera, object_id="", known=True):
    """One line per person/vehicle visit (repeat reports of the same object within 2 min are skipped)."""
    key = (kind, object_id or identifier or name)
    now = time.time()
    if now - _sighting_last.get(key, 0) < 120:
        return
    _sighting_last[key] = now
    try:
        STORE.add_sighting(kind, name, identifier, camera, known=known, t=round(now))
        PIPELINE.publish("sighting", camera=camera, sighting=kind, name=name, identifier=identifier, known=known)
    except Exception as e:
        print("Sighting log error:", e)


def load_sightings(since, until=None):
    """Known faces/plates from the sightings plus unknown faces and plates from the event history."""
    until = until or time.time() + 60
    rows = STORE.sightings(since, until)
    for r in STORE.events(since=since, until=until):
        typ = str(r["Type"]).upper()
        if "FACE" not in typ and "PLATE" not in typ:
            continue  # drone responses and other events are not sightings
        kind = "face" if "FACE" in typ else "plate"
        rows.append({"t": r["t"], "kind": kind, "name": "", "id": r["Identifier"] if kind == "plate" else "",
                     "camera": r["Camera"] or CAMERA_NAME, "known": False, "snapshot": r["Snapshot"]})
    return sorted(rows, key=lambda r: r["t"])


def prune_sightings(days=30):
    STORE.prune_sightings(time.time() - days * 86400)


def load_response_settings():
    cfg = dict(RESPONSE_DEFAULTS)
    try:
        with open(RESPONSE_SETTINGS_FILE, "r", encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in RESPONSE_DEFAULTS})
    except (FileNotFoundError, ValueError):
        pass
    # The main camera can also use the location saved on the Settings page.
    legacy = _load_customer_settings() if "_load_customer_settings" in globals() else {}
    if CAMERA_NAME not in cfg["camera_locations"] and isinstance(legacy.get("camera_latitude"), (int, float)) and isinstance(legacy.get("camera_longitude"), (int, float)):
        cfg["camera_locations"] = {**cfg["camera_locations"], CAMERA_NAME: {"lat": legacy["camera_latitude"], "lon": legacy["camera_longitude"]}}
    # A feature the licence no longer includes is off, whatever was saved.
    for k in ("handoff", "smart_patrol", "verified_alarms"):
        if cfg.get(k) and not premium_allowed(k):
            cfg[k] = False
    return cfg


def save_response_settings(data):
    cfg = load_response_settings()
    data = dict(data)
    for k, label in (("handoff", "Camera-to-drone handoff"), ("smart_patrol", "Smart patrol"), ("verified_alarms", "Drone-verified alarms")):
        if data.get(k) is True and not premium_allowed(k):
            raise ValueError(premium_refused(k, label))
    if data.get("webhook_secret") == _alarm_verify_mod.SECRET_MASK:
        data.pop("webhook_secret")  # shown masked on the page: keep the saved one
    if any(k in data for k in _alarm_verify_mod.DEFAULTS):
        merged = {k: data.get(k, cfg.get(k)) for k in _alarm_verify_mod.DEFAULTS}
        data.update(_alarm_verify_mod.clean(merged))
    for k, v in data.items():
        if k not in RESPONSE_DEFAULTS:
            continue
        if k == "camera_locations" and isinstance(v, dict):
            v = {str(cam): {"lat": float(p["lat"]), "lon": float(p["lon"])} for cam, p in v.items()
                 if isinstance(p, dict) and -90 <= float(p.get("lat", 999)) <= 90 and -180 <= float(p.get("lon", 999)) <= 180}
        elif k in ("altitude_m", "speed_ms", "hover_seconds", "min_battery", "auto_cooldown_min"):
            lo, hi = {"altitude_m": (10, DRONE_LIMITS["max_altitude_m"]), "speed_ms": (1, 8), "hover_seconds": (10, 600), "min_battery": (20, 90),
                      "auto_cooldown_min": (1, 120)}[k]
            v = max(lo, min(hi, float(v)))
        elif k == "camera_views" and isinstance(v, dict):
            v = {str(cam)[:60]: coverage.clean_view(view) for cam, view in list(v.items())[:64]}
        elif k == "site_outline":
            v = [[float(p[0]), float(p[1])] for p in (v or [])[:200]
                 if isinstance(p, (list, tuple)) and len(p) == 2 and -90 <= float(p[0]) <= 90 and -180 <= float(p[1]) <= 180]
            v = v if len(v) >= 3 else []
        elif k in ("smart_patrol_stops", "smart_patrol_alt"):
            lo, hi = (2, ROUTE_MAX_POINTS) if k == "smart_patrol_stops" else (10, DRONE_LIMITS["max_altitude_m"])
            v = int(max(lo, min(hi, float(v))))
        elif k in ("auto_return", "response_backup", "briefing_enabled", "auto_dispatch", "auto_person", "auto_vehicle", "handoff",
                   "smart_patrol", "smart_patrol_auto_start"):
            v = bool(v)
        elif k in ("auto_from", "auto_to"):
            v = str(v) if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(v)) else RESPONSE_DEFAULTS[k]
        elif k == "patrol_schedules":
            v = _clean_schedules(v)
        elif k == "briefing_time":
            v = str(v) if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(v)) else RESPONSE_DEFAULTS["briefing_time"]
        cfg[k] = v
    tmp = RESPONSE_SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    _replace_file(tmp, RESPONSE_SETTINGS_FILE)
    return cfg


# ---------- drone response ----------
drone_response = {"active": False, "drone": DRONE_CAMERA_NAME, "camera": "", "phase": "", "started": 0.0, "arrived": 0.0,
                  "stay_until": 0.0, "by": "", "message": ""}


def _pick_drone(check, drone=None):
    """First drone (or the one asked for) that passes check(slot) == ''. Returns (slot, problem)."""
    # Automatic choices use real drones; virtual ones only in demo mode (Virtual Drones tab).
    slots = [drone] if drone else [d for d in drone_slots() if d not in _sources_over_limit()
                                   and (not is_virtual(d) or _virtual_cfg.get("demo_auto"))]
    problems = []
    for d in slots:
        problem = check(d)
        if not problem:
            return d, ""
        problems.append((d, problem))
    if len(problems) == 1:
        return None, problems[0][1]
    connected = [(d, pr) for d, pr in problems if get_link(d)["conn"] is not None] or problems
    return None, "No drone is ready. " + " ".join(f"{drone_label(d)}: {pr}" for d, pr in connected)


def _drone_busy(slot):
    return ((drone_response["active"] and drone_response.get("drone") == slot)
            or run_of(slot) is not None or backup_run_of(slot) is not None)


def _drone_ready_problem(camera, slot=None):
    """Why that drone (any drone when slot is None) can't be sent to this camera now ('' = ready)."""
    if slot is None:
        return _pick_drone(lambda d: _drone_ready_problem(camera, d))[1]
    if not drone_control_allowed():
        return "Drone control is not included in this licence."
    link = get_link(slot)
    if link["conn"] is None:
        return "The Drone Link phone is not connected."
    tel = link["telemetry"]
    if time.time() - link["tel_at"] > 3 or not tel.get("drone_connected"):
        return "The drone is not connected to the controller."
    cfg = load_response_settings()
    loc = cfg["camera_locations"].get(camera)
    if not loc:
        return f"No map location saved for camera '{camera}'. Set it on the Drone page."
    if (tel.get("battery") or 0) < cfg["min_battery"]:
        return f"Battery is {tel.get('battery')}% (minimum {int(cfg['min_battery'])}%)."
    home = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
    if None in home:
        return "The drone has no GPS position yet."
    if too_far_from_home(_distance_m(home[0], home[1], loc["lat"], loc["lon"])):
        return f"That camera is more than {DRONE_LIMITS['max_distance_m']} m from the drone's home point."
    problem = flight_conditions(home)[0]  # weather and crewed aircraft
    if problem:
        return problem
    b = backup_run_of(slot)
    if b:
        return f"It is the backup drone for {drone_label(b['drone'])} on route {b['name']}."
    if _drone_busy(slot):
        return "The drone is already on a mission."
    return ""


def _nearest_ready(camera):
    """The ready drone closest to the camera, judged by where each drone is right now. Returns (slot, problem)."""
    slot, problem = _pick_drone(lambda d: _drone_ready_problem(camera, d))
    loc = load_response_settings()["camera_locations"].get(camera)
    if not slot or not loc:
        return slot, problem
    ready = [d for d in drone_slots() if d not in _sources_over_limit() and (not is_virtual(d) or _virtual_cfg.get("demo_auto"))
             and not _drone_ready_problem(camera, d)]

    def far(d):
        tel = get_link(d)["telemetry"]
        return _distance_m(tel["lat"], tel["lon"], loc["lat"], loc["lon"]) if tel.get("lat") else math.inf
    return min(ready, key=far), ""


def dispatch_drone(camera, by="dashboard", drone=None, target=None):
    """Send a drone to a camera (or, with target=(lat, lon), to a spot near that camera): the nearest ready Drone Link
    drone or DJI Dock. A dock is launched with a one-stop flight plan, after a yes on Telegram unless set otherwise."""
    loc0 = {"lat": float(target[0]), "lon": float(target[1])} if target else load_response_settings()["camera_locations"].get(camera)
    if drone and _is_dock_name(drone):
        sn = _dock_sn(drone)
        if not sn:
            return {"ok": False, "error": "Unknown dock."}
        if not loc0:
            return {"ok": False, "error": f"Set {camera}'s place on the map first."}
        return dock_launch(sn, camera, loc0, by)
    if not drone and loc0 and dock_allowed():
        sn, link_err = _dock_nearer(camera, loc0)
        if sn:
            return dock_launch(sn, camera, loc0, by)
        if link_err:  # no Drone Link drone either: say why for both
            return {"ok": False, "error": link_err}
    if drone_response["active"]:
        return {"ok": False, "error": f"{drone_label(drone_response['drone'])} is already responding to {drone_response['camera']}."}
    slot, problem = _pick_drone(lambda d: _drone_ready_problem(camera, d), drone) if drone else _nearest_ready(camera)
    if problem:
        return {"ok": False, "error": problem}
    cfg = load_response_settings()
    loc = {"lat": float(target[0]), "lon": float(target[1])} if target else cfg["camera_locations"][camera]
    tel = get_link(slot)["telemetry"]
    if target:
        home = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
        if None not in home and too_far_from_home(_distance_m(home[0], home[1], loc["lat"], loc["lon"])):
            return {"ok": False, "error": f"That spot is more than {DRONE_LIMITS['max_distance_m']} m from the drone's home point."}
        z = nofly.zone_at(nofly_zones(), loc["lat"], loc["lon"])
        if z:
            return {"ok": False, "error": f"That spot is inside no-fly zone “{z['name']}”."}
    via = nofly.detour(nofly_zones(), (tel["lat"], tel["lon"]), (loc["lat"], loc["lon"])) if tel.get("lat") else []
    if via is None:
        z = nofly.zone_at(nofly_zones(), loc["lat"], loc["lon"])
        return {"ok": False, "error": f"Camera {camera} is inside no-fly zone “{z['name']}”." if z else
                f"There is no way round the no-fly zones to {camera}."}
    first = via[0] if via else (loc["lat"], loc["lon"])
    goto = {"alt": cfg["altitude_m"], "speed": cfg["speed_ms"], "arrive": "hover", "lost_link": "home"}
    result = drone_command("goto", {"lat": first[0], "lon": first[1], **goto}, timeout=15.0, slot=slot)
    if not result["ok"]:
        return result
    who = drone_label(slot) if len(drone_slots()) > 1 else "Drone"
    drone_response.update(active=True, drone=slot, camera=camera, phase="flying", started=time.time(), arrived=0.0, stay_until=0.0, by=by,
                          message=f"{who} on its way to {camera}", routing=bool(via),
                          began=time.time(), log_pending=True, cam_snap=None, drone_snap=None,
                          target=loc if target else None)
    # The camera's view when the drone was sent, for the event record (fetched in the background).
    threading.Thread(target=lambda: drone_response.update(cam_snap=_camera_snapshot(camera)), daemon=True).start()
    if via:
        def round_zones():
            # The response worker waits while the drone flies round the zones, then watches the last leg as usual.
            for q, nxt in zip(via, via[1:] + [(loc["lat"], loc["lon"])]):
                if _wait_point(slot, q, time.time(), lambda: not drone_response["active"]):
                    break
                if not drone_command("goto", {"lat": nxt[0], "lon": nxt[1], **goto}, timeout=15.0, slot=slot)["ok"]:
                    break
            drone_response.update(routing=False, started=time.time())
        threading.Thread(target=round_zones, daemon=True).start()
        _drone_event(f"Flying round the no-fly zones to {camera} ({len(via)} turn{'s' if len(via) > 1 else ''})", slot)
    _drone_event(f"Drone response to {camera} started ({by})", slot)
    PIPELINE.publish("dispatch", camera=camera, drone=slot, drone_label=drone_label(slot), by=by, lat=loc["lat"], lon=loc["lon"])
    backup_note = _send_response_backup(camera, slot, loc, cfg) if cfg.get("response_backup") else ""
    return {"ok": True, "drone": slot, "message": f"{who} on its way to {camera} at {int(cfg['altitude_m'])} m.{backup_note}"}


RESPONSE_BACKUP_SIDE_M = 25   # the backup hovers this far to the side of the spot…
RESPONSE_BACKUP_ABOVE_M = 10  # …and this much higher, so the two drones keep apart


def _send_response_backup(camera, primary, loc, cfg):
    """Drone tab switch "Send a backup drone with each response": the next ready drone flies to the same spot (to the side
    and higher), hovers there with its camera, ready to take over, and goes home when the response ends. Returns a note."""
    pool = [d for d in drone_slots() if d != primary and d not in _sources_over_limit()
            and (not is_virtual(d) or _virtual_cfg.get("demo_auto") or is_virtual(primary))]
    ready = [d for d in pool if not _drone_ready_problem(camera, d)]
    if not ready:
        _drone_event(f"No backup drone ready for the response to {camera}", primary)
        return " No backup drone is ready."

    def far(d):
        tel = get_link(d)["telemetry"]
        return _distance_m(tel["lat"], tel["lon"], loc["lat"], loc["lon"]) if tel.get("lat") else math.inf
    backup = min(ready, key=far)
    side = {"lat": loc["lat"], "lon": loc["lon"] + RESPONSE_BACKUP_SIDE_M / (111320.0 * max(0.05, math.cos(math.radians(loc["lat"]))))}
    alt = min(float(DRONE_LIMITS["max_altitude_m"]), float(cfg["altitude_m"]) + RESPONSE_BACKUP_ABOVE_M)
    r = fly_route(f"Backup for {camera}", {"points": [side], "alt": alt, "speed": cfg["speed_ms"], "pause": 0, "end": "hover",
                                           "loop": False, "lost_link": "home"}, by="response backup", drone=backup, oneoff=True)
    if not r.get("ok"):
        _drone_event(f"Backup drone not sent to {camera}: {r.get('error')}", backup)
        return f" Backup drone not sent: {r.get('error')}"
    drone_response["backup"] = backup
    _drone_event(f"Backup for the response to {camera}: flying to the spot ({int(alt)} m, {RESPONSE_BACKUP_SIDE_M} m to the side)", backup)
    send_telegram(f"🛡 {drone_label(backup)} is going to {camera} as the backup drone.") if telegram_ready() else None
    return f" Backup: {drone_label(backup)}."


def _release_response_backup(why):
    """The response is over: the backup drone goes home (round no-fly zones)."""
    backup = drone_response.pop("backup", None)
    if not backup:
        return
    run = run_of(backup)
    if run is not None:
        run["stop_home"] = True  # the route thread sends it home as it stops
        run["stop"] = True
    else:
        _go_home_safe(backup, f"backup released ({why})")
    _drone_event(f"Backup drone returning home ({why})", backup)


def _dock_sn(slot):
    return next((sn for sn, d in dock_store.docks().items() if d.get("slot") == slot), None)


def _ready_docks(loc):
    """[(distance m, sn)] of docks that could launch to loc now, nearest first, and the first dock's problem otherwise."""
    ready, problems = [], []
    for sn, d in dock_store.docks().items():
        problem = dock_flight_problem(sn, [loc])
        x = dock_hub.summary(sn)
        if problem:
            problems.append(f"{d['name']}: {problem}")
        elif x["lat"]:
            ready.append((_distance_m(x["lat"], x["lon"], loc["lat"], loc["lon"]), sn))
    return sorted(ready), problems


def _dock_nearer(camera, loc):
    """(dock sn to launch, '') when a ready dock is nearer than any ready Drone Link drone (or none is ready);
    (None, '') to use a Drone Link drone; (None, why) when nothing at all is ready."""
    ready, dock_problems = _ready_docks(loc)
    if drone_response["active"]:
        slot, problem = None, f"{drone_label(drone_response['drone'])} is already responding to {drone_response['camera']}."
    else:
        slot, problem = _nearest_ready(camera) if camera in load_response_settings()["camera_locations"] else (None, "")
    if ready:
        tel = get_link(slot)["telemetry"] if slot else {}
        link_far = _distance_m(tel["lat"], tel["lon"], loc["lat"], loc["lon"]) if slot and tel.get("lat") else math.inf
        if ready[0][0] <= link_far:
            return ready[0][1], ""
        return None, ""
    if slot:
        return None, ""
    if dock_problems:
        return None, (problem + " " if problem else "No drone is ready. ") + "Docks: " + " ".join(dock_problems)
    return None, ""


def send_drone_to_point(lat, lon, by="dashboard", drone=None):
    """Send the nearest ready drone to any spot (Coverage page, handoff). The response is filed under the
    nearest located camera, whose incident it joins."""
    locs = load_response_settings()["camera_locations"]
    if not locs:
        return {"ok": False, "error": "Set at least one camera's place on the map first."}
    camera = min(locs, key=lambda c: _distance_m(lat, lon, locs[c]["lat"], locs[c]["lon"]))
    return dispatch_drone(camera, by=by, drone=drone, target=(lat, lon))


def site_cameras():
    """{camera: {"lat", "lon", "view"}} for the cameras placed on the map."""
    cfg = load_response_settings()
    return {n: {**p, "view": coverage.clean_view((cfg.get("camera_views") or {}).get(n))} for n, p in cfg["camera_locations"].items()}


_frame_size_cache = {"mtime": None, "sizes": {}}


def _camera_frame_size(camera):
    """The camera's detection picture size from the Frigate config (Frigate's boxes are in it)."""
    path = _frigate_config_path()
    try:
        mtime = os.path.getmtime(path) if path else None
        if mtime != _frame_size_cache["mtime"]:
            with open(path, encoding="utf-8") as f:
                cams = (yaml.safe_load(f) or {}).get("cameras") or {}
            _frame_size_cache.update(mtime=mtime, sizes={n: ((c.get("detect") or {}).get("width"), (c.get("detect") or {}).get("height"))
                                                         for n, c in cams.items() if isinstance(c, dict)})
    except Exception:
        pass
    w, h = _frame_size_cache["sizes"].get(camera, (None, None))
    return (w or 1280, h or 720)


def _in_window(start, end, now=None):
    """Is the time now (HH:MM) inside start..end? The window may cross midnight; start == end means all day."""
    now = now or time.strftime("%H:%M")
    if start == end:
        return True
    return start <= now < end if start < end else (now >= start or now < end)


_auto_seen, _auto_last = set(), {}


def _auto_dispatch_from_pipeline(m):
    # Dispatching waits for the drone's answers: never hold up the pipeline for it.
    threading.Thread(target=auto_dispatch_check, daemon=True,
                     args=(m["camera"], m.get("label") or "", m.get("object_id") or "", bool(m.get("stationary")))).start()


PIPELINE.subscribe("detection", _auto_dispatch_from_pipeline)
import handoff as _handoff_mod
HANDOFF = _handoff_mod.Handoff(lambda: load_response_settings(), lambda: site_cameras(), lambda cam: _camera_frame_size(cam),
                               lambda lat, lon, by: send_drone_to_point(lat, lon, by=by), PIPELINE.publish,
                               lambda a, b: _in_window(a, b), lambda: drone_control_allowed())
HANDOFF.attach(PIPELINE)


# ---------------- Drone-verified alarms (alarm_verify.py) ----------------
def _alarm_arrived(slot):
    if _is_dock_name(slot):
        a = _dock_arrivals.get(slot)
        m = dock_hub.mission(_dock_sn(slot) or "") or {}
        return a[1] if a and m.get("active") and m.get("flight_id") == a[0] else 0
    r = drone_response
    return r.get("arrived") or 0 if r.get("active") and r.get("drone") == slot and r.get("phase") == "hovering" else 0


def _alarm_ask(vid, text, photo):
    send_telegram(text, photo, [[{"text": "✅ Real intrusion: send alarm", "callback_data": f"alarm:yes:{vid}"}],
                                [{"text": "❎ False alarm", "callback_data": f"alarm:no:{vid}"}]])


def _alarm_evidence(inc_id):
    inc = INCIDENTS.get(inc_id)
    if not inc:
        return None
    data, manifest, _ = evidence_mod.build(inc, INCIDENTS.track(inc_id), EVENT_FOLDER, web_records.evidence_key(),
                                           made_by="automatic (verified alarm)", product=edition.PRODUCT_NAME, version=APP_VERSION)
    return data, manifest


def _alarm_zone(camera):
    names = sorted(load_response_settings()["camera_locations"])
    return names.index(camera) + 1 if camera in names else 1


ALARMS = _alarm_verify_mod.Verifier(
    settings=lambda: {k: load_response_settings().get(k, v) for k, v in _alarm_verify_mod.DEFAULTS.items()},
    arrived=_alarm_arrived,
    drone_active=lambda slot: bool(drone_response.get("active") and drone_response.get("drone") == slot)
    or (_is_dock_name(slot) and bool((dock_hub.mission(_dock_sn(slot) or "") or {}).get("active"))),
    snapshots=lambda camera, slot: (_camera_snapshot(camera), _drone_snapshot(slot)),
    publish=PIPELINE.publish,
    incident_note=lambda camera, text, sev, data: INCIDENTS.add(camera, time.time(), "alarm", text, sev, data),
    audit=lambda action, target, detail, result: audit_record(action, target=target, detail=detail, result=result),
    ask_operator=_alarm_ask, evidence=_alarm_evidence, camera_zone=_alarm_zone,
    run_worker=os.environ.get("AI_SECURITY_NO_ALARM_WORKER") != "1")
ALARMS.attach(PIPELINE)


@app.route("/alarms")
def alarms_page():
    return Response(ALARMS_PAGE, mimetype="text/html")


@app.route("/api/alarms")
def api_alarms():
    return jsonify({"ok": True, "verifications": ALARMS.status(),
                    "settings": {k: v for k, v in _masked(load_response_settings()).items() if k in _alarm_verify_mod.DEFAULTS}})


@app.route("/api/alarms/settings", methods=["POST"])
def api_alarms_settings():
    data = {k: v for k, v in (request.get_json(silent=True) or {}).items() if k in _alarm_verify_mod.DEFAULTS}
    try:
        cfg = save_response_settings(data)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "settings": {k: v for k, v in _masked(cfg).items() if k in _alarm_verify_mod.DEFAULTS}})


@app.route("/api/alarms/test", methods=["POST"])
def api_alarms_test():
    out = ALARMS.test()
    if not out:
        return jsonify({"ok": False, "error": "Set a webhook address or an alarm receiver first."}), 400
    return jsonify({"ok": all(v == "ok" for v in out.values()), "results": out})


@app.route("/api/alarms/<vid>", methods=["POST"])
def api_alarm_decide(vid):
    u = getattr(g, "user", None)
    who = u["username"] if u else "dashboard"
    decision = (request.get_json(silent=True) or {}).get("decision")
    r = ALARMS.verify(vid, f"operator {who}", operator=who) if decision == "verify" else ALARMS.false_alarm(vid, who)
    return jsonify(r), (200 if r.get("ok") else 409)


def auto_dispatch_check(camera, label, object_id="", stationary=False):
    """A camera saw something: send the nearest ready drone if auto-dispatch is on and it is inside the night window."""
    try:
        cfg = load_response_settings()
        if not cfg["auto_dispatch"] or not (drone_control_allowed() or dock_allowed()) or stationary:
            return None
        vehicle = label in ("car", "motorcycle", "truck", "bus")
        if not ((label == "person" and cfg["auto_person"]) or (vehicle and cfg["auto_vehicle"])):
            return None
        if not _in_window(cfg["auto_from"], cfg["auto_to"]) or camera not in cfg["camera_locations"] or drone_response["active"]:
            return None
        if object_id and object_id in _auto_seen:
            return None
        if time.time() - _auto_last.get(camera, 0) < cfg["auto_cooldown_min"] * 60:
            return None
        _auto_last[camera] = time.time()
        if object_id:
            _auto_seen.add(object_id)
        what = "Person" if label == "person" else "Vehicle"
        r = dispatch_drone(camera, by=f"auto: {what.lower()} seen")
        if r.get("dock"):  # a dock: it asked on Telegram, or says itself that it launched
            return r
        if r["ok"]:
            tel, loc = get_link(r["drone"])["telemetry"], cfg["camera_locations"][camera]
            far = f", {int(_distance_m(tel['lat'], tel['lon'], loc['lat'], loc['lon']))} m away" if tel.get("lat") else ""
            send_telegram(f"🚨 {what} seen by {camera}. {drone_label(r['drone'])} (nearest ready drone{far}) is flying there now.",
                          _camera_snapshot(camera), [[{"text": "🏠 Recall drone", "callback_data": "home"}]], warning=True)
        else:
            send_telegram(f"🚨 {what} seen by {camera}, but no drone could be sent: {r['error']}", warning=True)
        return r
    except Exception as e:
        print("Auto-dispatch error:", e)
        return None


CLIP_DELAY_S = 20  # Frigate writes recordings in short segments; wait for the last one before asking for the clip


def _fetch_clip(slot, start, end):
    """The drone camera's recording between start and end (Frigate), or None. Virtual drones have no video."""
    if is_virtual(slot) or end - start > 1800:
        return None
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/{slot}/start/{int(start)}/end/{int(end) + 1}/clip.mp4", timeout=90)
        if r.ok and len(r.content) > 2000 and b"ftyp" in r.content[:64]:
            return r.content
    except Exception as e:
        print("Drone clip error:", e)
    return None


def _append_event_row(row):
    event_id = STORE.add_event_row(row)
    PIPELINE.publish("event", camera=row.get("Camera") or "", type=row.get("Type"), name=row.get("Name"),
                     identifier=row.get("Identifier"), snapshot=row.get("Snapshot"), event_id=event_id)
    return event_id


def save_response_event(resp, ended):
    """One event-history record per drone response: the camera's snapshot plus the drone's view and video.
    The drone files sit next to the snapshot as <name>_drone.jpg / <name>_drone.mp4."""
    try:
        time.sleep(CLIP_DELAY_S)
        slot, camera, began = resp.get("drone"), resp.get("camera"), resp.get("began") or resp.get("started") or ended
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(began))
        safe = re.sub(r"[^\w-]", "", str(slot))
        base = os.path.join(EVENT_FOLDER, f"drone_response_{stamp}_{safe}")
        os.makedirs(EVENT_FOLDER, exist_ok=True)
        cam_snap, drone_snap = resp.get("cam_snap"), resp.get("drone_snap")
        clip = _fetch_clip(slot, began, ended)
        snapshot = ""
        if cam_snap or drone_snap:
            snapshot = base + ".jpg"
            with open(snapshot, "wb") as f:
                f.write(cam_snap or drone_snap)
        if drone_snap and cam_snap:
            with open(base + "_drone.jpg", "wb") as f:
                f.write(drone_snap)
        if clip:
            if not snapshot:  # the row needs a snapshot name for the drone files to hang off
                snapshot = base + ".jpg"
                with open(snapshot, "wb") as f:
                    f.write(_drone_snapshot(slot) or b"")
            with open(base + "_drone.mp4", "wb") as f:
                f.write(clip)
        t = time.localtime(began)
        _append_event_row({"Date": time.strftime("%Y-%m-%d", t), "Time": time.strftime("%H:%M:%S", t), "Type": "DRONE RESPONSE",
                           "Name": f"{drone_label(slot)} → {camera}", "Identifier": f"{resp.get('by') or ''} · {resp.get('message') or ''}"[:120],
                           "Camera": camera, "Snapshot": snapshot})
    except Exception as e:
        print("Drone response event error:", e)


def recall_drone(reason="recalled"):
    if not drone_response["active"]:
        return {"ok": False, "error": "No drone response in progress."}
    result = _go_home_safe(drone_response["drone"], reason)
    drone_response.update(phase="returning", message=f"Returning home ({reason})")
    _drone_event(f"Drone response: returning home ({reason})", drone_response["drone"])
    _release_response_backup(reason)  # the backup comes home with it
    return result


def _drone_snapshot(slot=None):
    slot = slot or (drone_response["drone"] if drone_response["active"] else DRONE_CAMERA_NAME)
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/{slot}/latest.jpg", params={"bbox": 1, "h": 720}, timeout=4)
        if r.ok and r.content[:2] == b"\xff\xd8":
            return r.content
    except Exception:
        pass
    return None


def _drone_response_worker():
    while True:
        time.sleep(1)
        if drone_response.get("log_pending") and not drone_response["active"]:
            drone_response["log_pending"] = False
            threading.Thread(target=save_response_event, args=(dict(drone_response), time.time()), daemon=True).start()
        if not drone_response["active"]:
            if drone_response.get("backup"):
                try:
                    _release_response_backup(drone_response.get("message") or "response ended")
                except Exception as e:
                    print("Backup drone release error:", e)
            continue
        try:
            link = get_link(drone_response["drone"])
            if time.time() - link["tel_at"] > 5:
                continue  # no fresh telemetry (Wi-Fi hiccup): wait instead of deciding anything
            tel = link["telemetry"]
            mission = tel.get("mission")
            cam = drone_response["camera"]
            cfg = load_response_settings()
            if drone_response["phase"] == "flying" and drone_response.get("routing"):
                continue  # still flying round a no-fly zone
            if drone_response["phase"] == "flying":
                if not mission and drone_response["started"] and time.time() - drone_response["started"] > 5:
                    loc = drone_response.get("target") or cfg["camera_locations"].get(cam) or {}
                    near = tel.get("lat") and loc and _distance_m(tel["lat"], tel["lon"], loc["lat"], loc["lon"]) < 8
                    if near:
                        drone_response.update(phase="hovering", arrived=time.time(), stay_until=time.time() + cfg["hover_seconds"],
                                              message=f"Hovering over {cam}")
                        drone_response["drone_snap"] = snap = _drone_snapshot()
                        send_telegram(f"🚁 {drone_label(drone_response['drone'])} is over {cam} at {int(tel.get('altitude') or 0)} m. Battery {tel.get('battery')}%.\n"
                                      f"{'Returning home in ' + str(int(cfg['hover_seconds'])) + ' s.' if cfg['auto_return'] else 'Staying until you send it home.'}",
                                      snap, [[{"text": "🏠 Return now", "callback_data": "home"}, {"text": "⏱ Stay 2 min", "callback_data": "stay"}],
                                                          [{"text": "📷 New snapshot", "callback_data": "dsnap"}]])
                    else:
                        drone_response.update(active=False, phase="stopped", message="Stopped before arriving")
                        send_telegram(f"⚠️ Drone response to {cam} stopped before arriving (STOP pressed, pilot took control or link lost). The pilot has control.")
            elif drone_response["phase"] == "hovering":
                if tel.get("control") != "PC":
                    drone_response.update(active=False, phase="pilot", message="The pilot took control")
                    send_telegram("ℹ️ The pilot took control of the drone. Drone response ended.")
                elif cfg["auto_return"] and time.time() > drone_response["stay_until"]:
                    recall_drone("hover time over")
                    send_telegram("🏠 Drone returning home.")
            elif drone_response["phase"] == "returning":
                if tel.get("flight_mode") not in ("GO_HOME", "AUTO_LANDING") and not tel.get("flying"):
                    drone_response.update(active=False, phase="landed", message="Landed at home")
                    send_telegram(f"✅ Drone landed at home. Battery {tel.get('battery')}%.")
                elif time.time() - drone_response["started"] > 900:
                    drone_response.update(active=False, phase="", message="")
        except Exception as e:
            print("Drone response error:", e)


# ---------- Telegram assistant ----------
def _tg(method, **data):
    cfg = load_telegram_config()
    if not telegram_ready(cfg):
        return None
    files = data.pop("files", None)
    try:
        r = requests.post(f"https://api.telegram.org/bot{str(cfg['bot_token']).strip()}/{method}", data=data, files=files, timeout=35)
        return r.json() if r.ok else None
    except Exception as e:
        print("Telegram error:", e)
        return None


def send_telegram(text, photo=None, buttons=None, warning=False):
    """Assistant replies and drone notices (not subject to detection-alert mute/cooldown). With "intruder warnings only"
    on, only intruder warnings (warning=True), questions (buttons) and replies to the owner are sent."""
    if not _telegram_allowed(warning=warning, question=bool(buttons)):
        return None
    chat = str(load_telegram_config().get("chat_id") or "").strip()
    extra = {"reply_markup": json.dumps({"inline_keyboard": buttons})} if buttons else {}
    if photo:
        return _tg("sendPhoto", chat_id=chat, caption=text[:1000], files={"photo": ("snapshot.jpg", photo, "image/jpeg")}, **extra)
    return _tg("sendMessage", chat_id=chat, text=text[:4000], **extra)


_send_telegram_real = send_telegram  # the tests swap send_telegram for a recorder; they check the filter on this one


def alert_buttons(camera):
    row = []
    if drone_control_allowed() and load_response_settings()["camera_locations"].get(camera):
        row.append({"text": "🚁 Send drone", "callback_data": f"drone:{camera}"[:64]})
    row.append({"text": "📷 Live snapshot", "callback_data": f"snap:{camera}"[:64]})
    return [row, [{"text": "🔕 Mute 1 h", "callback_data": "mute:60"}]]


def _camera_snapshot(camera):
    try:
        r = requests.get(f"{FRIGATE_API_URL}/api/{camera}/latest.jpg", params={"bbox": 1, "h": 720}, timeout=4)
        if r.ok and r.content[:2] == b"\xff\xd8":
            return r.content
    except Exception:
        pass
    return None


def _fmt_time(t):
    return time.strftime("%H:%M", time.localtime(t))


def _period(text):
    """(start, end, label) for words like today / yesterday / last night / this week."""
    now = time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    t = text.lower()
    if "last night" in t or "tonight" in t or re.search(r"\bnight\b", t):
        start = midnight - 2 * 3600 if lt.tm_hour < 12 else midnight + 22 * 3600
        if lt.tm_hour < 12:
            return start, midnight + 6 * 3600, "last night (22:00–06:00)"
        return start, start + 8 * 3600, "tonight"
    if "yesterday" in t:
        return midnight - 86400, midnight, "yesterday"
    if "week" in t:
        return now - 7 * 86400, now + 60, "the last 7 days"
    return midnight, now + 60, "today"


def summary_text(start, end, label):
    rows = load_sightings(start, end)
    faces = [r for r in rows if r["kind"] == "face"]
    plates = [r for r in rows if r["kind"] == "plate"]
    known = {}
    for r in faces:
        if r["known"]:
            known.setdefault(r["name"], []).append(r["t"])
    unknown = [r for r in faces if not r["known"]]
    lines = [f"📋 Summary for {label}"]
    if known:
        lines.append(f"\n✅ Known people ({len(known)}):")
        for name, ts in sorted(known.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"• {name}: {len(ts)}× (first {_fmt_time(min(ts))}, last {_fmt_time(max(ts))})")
    lines.append(f"\n⚠️ Unknown people: {len(unknown)}" + (f" (last at {_fmt_time(unknown[-1]['t'])})" if unknown else ""))
    if plates:
        by_plate = {}
        for r in plates:
            by_plate.setdefault(r["id"] or "unreadable", []).append(r)
        lines.append(f"\n🚗 Vehicles ({len(by_plate)} plates):")
        for plate, rs in sorted(by_plate.items(), key=lambda kv: -len(kv[1]))[:12]:
            night = sum(1 for r in rs if time.localtime(r["t"]).tm_hour >= 22 or time.localtime(r["t"]).tm_hour < 6)
            tag = (rs[0]["name"] or "authorized") if rs[0]["known"] else "unknown"
            lines.append(f"• {plate} ({tag}): {len(rs)}×" + (f", {night} at night 🌙" if night else ""))
    if not rows:
        lines.append("\nNo activity recorded.")
    return "\n".join(lines)


def briefing_text():
    now = time.time()
    text = summary_text(now - 86400, now, "the last 24 hours").replace("📋 Summary for", "☀️ Good morning! Briefing for", 1)
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=3).json().get("cameras") or {}
        offline = [n for n in _frigate_camera_names() if not _is_drone_name(n) and not _is_dock_name(n) and float((stats.get(n) or {}).get("camera_fps") or 0) <= 0]
        text += "\n\n📹 Cameras: " + ("all online ✅" if not offline else "offline: " + ", ".join(offline) + " ⚠️")
    except Exception:
        text += "\n\n📹 Cameras: status unavailable"
    return text


def status_text():
    lines = [f"🛡️ {edition.PRODUCT_NAME} · {APP_VERSION}"]
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=3).json().get("cameras") or {}
        for n in _frigate_camera_names():
            fps = float((stats.get(n) or {}).get("camera_fps") or 0)
            lines.append(f"{'✈' if _is_drone_name(n) else '📹'} {n}: {'online ' + str(round(fps)) + ' fps' if fps > 0 else 'offline'}")
    except Exception:
        lines.append("📹 Video service not reachable (is Docker running?)")
    lines.append(_drone_status_line())
    today = load_sightings(_period("today")[0])
    lines.append(f"👥 Today: {len({r['name'] for r in today if r['kind'] == 'face' and r['known']})} known people, "
                 f"{sum(1 for r in today if r['kind'] == 'face' and not r['known'])} unknown, {len({r['id'] for r in today if r['kind'] == 'plate'})} plates")
    if time.time() < assistant_state["muted_until"]:
        lines.append(f"🔕 Alerts muted until {_fmt_time(assistant_state['muted_until'])}")
    return "\n".join(lines)


def _drone_status_line():
    if not drone_control_allowed():
        return "🚁 Drone control: not licensed"
    slots = drone_slots()
    lines = []
    for slot in slots:
        name = drone_label(slot) if len(slots) > 1 else "Drone"
        link = get_link(slot)
        t = link["telemetry"]
        if link["conn"] is None:
            lines.append(f"🚁 {name}: phone not connected")
        elif not t.get("drone_connected"):
            lines.append(f"🚁 {name}: not connected to the controller")
        else:
            state = "flying" if t.get("flying") else "on the ground"
            resp = (f" · responding to {drone_response['camera']} ({drone_response['phase']})"
                    if drone_response["active"] and drone_response["drone"] == slot else "")
            r, b = run_of(slot), backup_run_of(slot)
            route = (f" · flying route {r['name']}" if r else "") + (f" · backup for {drone_label(b['drone'])}" if b else "")
            lines.append(f"🚁 {name}: {state}, battery {t.get('battery')}%, GPS {t.get('gps_satellites')}{resp}{route}")
    return "\n".join(lines)


def answer_question(text):
    """Offline question answering over the sightings: plates, names, periods, unknown visitors."""
    t = text.strip()
    low = t.lower()
    start, end, label = _period(low)
    plate = re.search(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9-]{4,10}\b", t.upper())
    if plate and not re.match(r"^\d+$", plate.group(0)):
        p = plate.group(0).replace("-", "")
        rows = [r for r in load_sightings(time.time() - 30 * 86400) if r["kind"] == "plate" and r["id"].replace("-", "").upper() == p]
        if not rows:
            return f"🚗 Plate {p} has not been seen in the last 30 days."
        last = rows[-1]
        return (f"🚗 Plate {p}{' (' + last['name'] + ')' if last['name'] else ''}: seen {len(rows)}× in 30 days.\n"
                f"Last: {time.strftime('%Y-%m-%d %H:%M', time.localtime(last['t']))} at {last['camera']}.")
    names = {r["name"] for r in load_sightings(time.time() - 30 * 86400) if r["kind"] == "face" and r["known"] and r["name"]}
    for name in sorted(names, key=len, reverse=True):
        if name.lower() in low or name.split()[0].lower() in low.split():
            rows = [r for r in load_sightings(time.time() - 30 * 86400) if r["kind"] == "face" and r["name"] == name]
            in_period = [r for r in rows if start <= r["t"] <= end]
            last = rows[-1]
            return (f"👤 {name}: {len(in_period)}× {label}" + (f" (first {_fmt_time(in_period[0]['t'])}, last {_fmt_time(in_period[-1]['t'])})" if in_period else "") +
                    f".\nLast seen {time.strftime('%Y-%m-%d %H:%M', time.localtime(last['t']))} at {last['camera']}.")
    if "unknown" in low or "stranger" in low:
        rows = [r for r in load_sightings(start, end) if r["kind"] == "face" and not r["known"]]
        if not rows:
            return f"✅ No unknown people {label}."
        times = ", ".join(_fmt_time(r["t"]) for r in rows[-10:])
        return f"⚠️ {len(rows)} unknown {'person' if len(rows) == 1 else 'people'} {label}. Times: {times}"
    if any(w in low for w in ("who", "visitor", "came", "summary", "today", "yesterday", "night", "week", "activity", "happened")):
        return summary_text(start, end, label)
    return None


HELP_TEXT = ("🤖 I can help with:\n"
             "/status – cameras, drone and today's numbers\n/snapshot [camera] – live picture\n"
             "/today · /yesterday · /night – who came\n/briefing – the full daily report\n"
             "/drone – drone status · /send <camera> – send the drone · /home – bring it back\n"
             "/routes – saved routes · /fly <route> – fly a route · /patrols – scheduled patrols\n"
             "/mute [minutes] · /unmute – pause detection alerts\n\n"
             "Or just ask: “who came today?”, “unknown last night?”, “Tony”, or a plate like ABC123.")


def _handle_command(text):
    parts = text.strip().split()
    cmd = parts[0].lower().split("@")[0]
    arg = " ".join(parts[1:]).strip()
    cams = _frigate_camera_names()
    if cmd in ("/start", "/help"):
        send_telegram(HELP_TEXT)
    elif cmd == "/status":
        send_telegram(status_text())
    elif cmd == "/snapshot":
        cam = arg or CAMERA_NAME
        if cam not in cams:
            send_telegram("Cameras: " + ", ".join(cams))
            return
        photo = _camera_snapshot(cam)
        send_telegram(f"📷 {cam} · {time.strftime('%H:%M:%S')}" if photo else f"Could not get a picture from {cam}.", photo, alert_buttons(cam) if photo else None)
    elif cmd in ("/today", "/yesterday", "/night", "/week"):
        send_telegram(summary_text(*_period(cmd[1:])))
    elif cmd == "/briefing":
        send_telegram(briefing_text())
    elif cmd == "/drone":
        send_telegram(_drone_status_line())
    elif cmd == "/send":
        located = list(load_response_settings()["camera_locations"])
        cam = arg or (located[0] if len(located) == 1 else "")
        if cam not in located:
            send_telegram("Send the drone to which camera? " + (", ".join(located) if located else "No camera locations set yet (Drone page)."))
            return
        problem = _drone_ready_problem(cam)
        send_telegram(f"⚠️ {problem}" if problem else f"Send the drone to {cam}? It will take off if needed. Keep it in sight.",
                      buttons=None if problem else [[{"text": f"✅ Yes, send to {cam}", "callback_data": f"go:{cam}"[:64]}, {"text": "Cancel", "callback_data": "cancel"}]])
    elif cmd == "/routes":
        routes = load_routes()
        send_telegram("🗺️ Saved routes:\n" + "\n".join(f"• {n}: {len(r['points'])} stops, {int(r['alt'])} m" for n, r in routes.items())
                      + "\n\nFly one with /fly <name>" if routes else "No saved routes yet (draw one on the Drone page).")
    elif cmd == "/patrols":
        send_telegram(patrols_text())
    elif cmd == "/fly":
        routes = load_routes()
        if arg not in routes:
            send_telegram("Which route? " + (", ".join(routes) if routes else "No saved routes yet."))
            return
        problem = _route_problem(_clean_route(routes[arg]))
        send_telegram(f"⚠️ {problem}" if problem else f"Fly route “{arg}” ({len(routes[arg]['points'])} stops)? The drone takes off if needed. Keep it in sight.",
                      buttons=None if problem else [[{"text": "✅ Yes, fly it", "callback_data": f"route:{arg}"[:64]}, {"text": "Cancel", "callback_data": "cancel"}]])
    elif cmd == "/home":
        send_telegram(recall_drone("asked on Telegram").get("error") or "🏠 Drone returning home.")
    elif cmd == "/mute":
        minutes = int(arg) if arg.isdigit() else 60
        assistant_state["muted_until"] = time.time() + minutes * 60
        send_telegram(f"🔕 Detection alerts muted for {minutes} min (until {_fmt_time(assistant_state['muted_until'])}). /unmute to resume.")
    elif cmd == "/unmute":
        assistant_state["muted_until"] = 0
        send_telegram("🔔 Alerts are back on.")
    else:
        send_telegram("I don't know that command.\n\n" + HELP_TEXT)


def _handle_callback(data):
    if data.startswith("drone:"):
        cam = data.split(":", 1)[1]
        loc = load_response_settings()["camera_locations"].get(cam)
        problem = _drone_ready_problem(cam)
        if problem and loc and dock_allowed() and _ready_docks(loc)[0]:
            problem = ""  # a dock can go
        if problem:
            return send_telegram(f"⚠️ Can't send the drone: {problem}")
        send_telegram(f"Send the drone to {cam}? It will take off if needed. Keep it in sight.",
                      buttons=[[{"text": f"✅ Yes, send to {cam}", "callback_data": f"go:{cam}"[:64]}, {"text": "Cancel", "callback_data": "cancel"}]])
    elif data.startswith("dlaunch:"):
        _, answer, lid = (data.split(":") + ["", ""])[:3]
        r = answer_dock_launch(lid, answer == "yes", "Telegram")
        send_telegram(("🚁 " + r["message"]) if r["ok"] else f"⚠️ {r['error']}",
                      buttons=[[{"text": "🏠 Back to the dock", "callback_data": f"dhome:{r['dock']}"[:64]}]] if r.get("launched") else None)
    elif data.startswith("dhome:"):
        sn = data.split(":", 1)[1]
        m = dock_hub.mission(sn)
        if not m or not m["active"]:
            return send_telegram("That dock's drone isn't flying.")
        ok, msg = dock_hub.return_home(sn)
        audit_record("dock: return to dock", target=sn, detail={"by": "Telegram"}, result="ok" if ok else "failed")
        send_telegram("🏠 Returning to the dock." if ok else f"⚠️ {msg}")
    elif data.startswith("go:"):
        r = dispatch_drone(data.split(":", 1)[1], by="Telegram")
        send_telegram(("🚁 " + r["message"]) if r["ok"] else f"⚠️ {r['error']}")
    elif data.startswith("snap:"):
        cam = data.split(":", 1)[1]
        photo = _camera_snapshot(cam)
        send_telegram(f"📷 {cam} · {time.strftime('%H:%M:%S')}" if photo else f"Could not get a picture from {cam}.", photo)
    elif data.startswith("patrolgo:"):
        sid = data.split(":", 1)[1]
        if patrol_state["pending"].pop(sid, None) is None:
            return send_telegram("That patrol request has expired.")
        r = start_scheduled_patrol(sid, by="schedule (confirmed on Telegram)")
        send_telegram(("🗺️ " + r["message"]) if r["ok"] else f"⚠️ Patrol not started: {r['error']}")
    elif data.startswith("patrolskip:"):
        patrol_state["pending"].pop(data.split(":", 1)[1], None)
        send_telegram("⏭ Patrol skipped.")
    elif data.startswith("route:"):
        r = fly_route(data.split(":", 1)[1], by="Telegram")
        send_telegram(("🗺️ " + r["message"]) if r["ok"] else f"⚠️ {r['error']}")
    elif data.startswith("alarm:"):
        _, decision, vid = (data.split(":") + ["", ""])[:3]
        r = ALARMS.verify(vid, "operator on Telegram", operator="Telegram") if decision == "yes" else ALARMS.false_alarm(vid, "Telegram")
        send_telegram(r.get("error") or ("✅ Confirmed: sending the verified alarm." if decision == "yes" else "❎ Marked as a false alarm. Nothing was sent."))
    elif data == "dsnap":
        photo = _drone_snapshot()
        send_telegram("📷 Drone view" if photo else "No drone picture right now.", photo)
    elif data == "home":
        send_telegram(recall_drone("asked on Telegram").get("error") or "🏠 Drone returning home.")
    elif data == "stay":
        if drone_response["phase"] == "hovering":
            drone_response["stay_until"] = max(drone_response["stay_until"], time.time()) + 120
            send_telegram(f"⏱ Staying until {_fmt_time(drone_response['stay_until'])}.")
    elif data.startswith("mute:"):
        assistant_state["muted_until"] = time.time() + int(data.split(":")[1]) * 60
        send_telegram(f"🔕 Detection alerts muted until {_fmt_time(assistant_state['muted_until'])}. /unmute to resume.")
    elif data == "cancel":
        send_telegram("OK, cancelled.")


def telegram_assistant_worker():
    """Long-polls the bot for messages and button presses. Only the configured chat is obeyed."""
    offset, warned = 0, False
    while True:
        cfg = load_telegram_config()
        if not telegram_ready(cfg):
            time.sleep(30)
            continue
        res = _tg("getUpdates", offset=offset, timeout=25, allowed_updates=json.dumps(["message", "callback_query"]))
        if not res or not res.get("ok"):
            if not warned:
                print("Telegram assistant: cannot read messages (another program may use this bot, or a webhook is set)")
                warned = True
            time.sleep(10)
            continue
        warned = False
        own_chat = str(cfg.get("chat_id")).strip()
        for upd in res.get("result", []):
            offset = max(offset, upd["update_id"] + 1)
            try:
                _audit_actor.source = "telegram"
                _tg_reply.on = True  # answers to the owner always go out
                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    _tg("answerCallbackQuery", callback_query_id=cq["id"])
                    if str((cq.get("message") or {}).get("chat", {}).get("id")) == own_chat:
                        _handle_callback(str(cq.get("data") or ""))
                    continue
                msg = upd.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != own_chat:
                    continue  # strangers who find the bot get nothing
                text = str(msg.get("text") or "").strip()
                if not text:
                    continue
                if text.startswith("/"):
                    _handle_command(text)
                else:
                    send_telegram(answer_question(text) or "I didn't understand that.\n\n" + HELP_TEXT)
            except Exception as e:
                print("Telegram assistant error:", e)
                send_telegram("Sorry, something went wrong answering that.")
            finally:
                _tg_reply.on = False


# ============================================================
# REPORTS (Settings → Reports): daily / weekly / monthly, to Telegram with a PDF, kept on this PC
# ============================================================
import reports as reports_mod  # noqa: E402

REPORTS_SETTINGS_FILE = os.path.join(DATA_FOLDER, "reports_settings.json")
REPORTS_STATE_FILE = os.path.join(DATA_FOLDER, "reports_state.json")
REPORTS_DIR = os.path.join(DATA_FOLDER, "reports")
FLIGHT_LOG_FILE = os.path.join(DATA_FOLDER, "flight_log.jsonl")  # one line per drone flight (take-off to landing)
DETECTOR_LOG_FILE = os.path.join(DATA_FOLDER, "detector_alarms.jsonl")  # unknown-drone alarms
UPTIME_LOG_FILE = os.path.join(DATA_FOLDER, "uptime_log.jsonl")  # every 10 min: minutes the PC ran, cameras offline
_report_lock = threading.Lock()
REPORT_LOG_DAYS = 400


def _report_log(path, row):
    try:
        with _report_lock, open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        print("Report log error:", e)


def _report_read(path, since, key="t"):
    out = []
    try:
        with _report_lock, open(path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get(key, 0) >= since:
                    out.append(r)
    except OSError:
        pass
    return out


def _report_prune_logs():
    """Keep the report logs to 400 days."""
    cut = time.time() - REPORT_LOG_DAYS * 86400
    for path, key in ((FLIGHT_LOG_FILE, "start"), (DETECTOR_LOG_FILE, "t"), (UPTIME_LOG_FILE, "t")):
        rows = _report_read(path, cut, key)
        try:
            with _report_lock:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
                _replace_file(tmp, path)
        except OSError:
            pass


_flights_open = {}  # slot -> the flight in progress


def _track_flights(now=None):
    """Called every few seconds: a drone that takes off starts a flight, one that lands (or is lost > 60 s) ends it."""
    now = now or time.time()
    for slot in drone_slots():
        link = get_link(slot)
        tel = link["telemetry"]
        fresh = link_fresh(slot, 10)
        f = _flights_open.get(slot)
        if fresh and tel.get("flying") and tel.get("lat") is not None:
            if f is None:
                f = _flights_open[slot] = {"slot": slot, "label": drone_label(slot), "virtual": is_virtual(slot), "start": now,
                                           "distance_m": 0.0, "max_alt": 0.0, "pos": (tel["lat"], tel["lon"])}
            else:
                step = _distance_m(f["pos"][0], f["pos"][1], tel["lat"], tel["lon"])
                if step < 500:  # a GPS jump is not flown distance
                    f["distance_m"] += step
                f["pos"] = (tel["lat"], tel["lon"])
            f["max_alt"] = max(f["max_alt"], float(tel.get("altitude") or 0))
            f["seen"] = now
        elif f is not None and (fresh or now - f.get("seen", now) > 60):
            _flights_open.pop(slot, None)
            end = f.get("seen", now)
            if end - f["start"] >= 15:  # a hop of a few seconds is not a flight
                _report_log(FLIGHT_LOG_FILE, {"slot": slot, "label": f["label"], "virtual": f["virtual"], "start": round(f["start"], 1),
                                              "end": round(end, 1), "distance_m": round(f["distance_m"], 1), "max_alt": round(f["max_alt"], 1)})


def _cameras_offline():
    """Cameras (not drones or docks) whose AI gets no picture now."""
    names = [n for n in _frigate_camera_names() if not _is_drone_name(n) and not _is_dock_name(n)]
    try:
        stats = requests.get(f"{FRIGATE_API_URL}/api/stats", timeout=3).json().get("cameras") or {}
    except Exception:
        return names  # the video service is not running: no camera is watched
    return [n for n in names if float((stats.get(n) or {}).get("camera_fps") or 0) <= 0]


def _report_tracker_worker():
    bucket = {"t": time.time(), "pc": 0, "cams_off": {}}
    last_min = time.time()
    while True:
        time.sleep(5)
        try:
            _track_flights()
            now = time.time()
            if now - last_min >= 60:
                last_min = now
                bucket["pc"] += 1
                for c in _cameras_offline():
                    bucket["cams_off"][c] = bucket["cams_off"].get(c, 0) + 1
                if bucket["pc"] >= 10:
                    _report_log(UPTIME_LOG_FILE, bucket)
                    bucket = {"t": now, "pc": 0, "cams_off": {}}
        except Exception as e:
            print("Report tracker error:", e)


def load_report_settings():
    return reports_mod.load_settings(REPORTS_SETTINGS_FILE, legacy_briefing=load_response_settings())


def _report_state():
    try:
        with open(REPORTS_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_report_state(state):
    tmp = REPORTS_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    _replace_file(tmp, REPORTS_STATE_FILE)


def _report_data(since):
    """Everything the reports count, from `since` on (the previous period is included for the comparison)."""
    items = []
    for r in STORE.q("SELECT i.t AS t, i.kind AS kind, i.data AS data, c.camera AS camera FROM incident_items i "
                     "JOIN incidents c ON c.id = i.incident WHERE i.t >= ?", (since,)):
        try:
            data = json.loads(r["data"] or "{}")
        except ValueError:
            data = {}
        items.append({"t": r["t"], "kind": r["kind"], "camera": r["camera"], "data": data if isinstance(data, dict) else {}})
    incs = [dict(r) for r in STORE.q("SELECT id, started, updated, camera, title, severity FROM incidents WHERE updated >= ?", (since,))]
    audit_rows = [{"t": r["t"], "action": r["action"]} for r in STORE.q("SELECT t, action FROM audit WHERE t >= ?", (since,))]
    return {"sightings": load_sightings(since), "items": items, "incidents": incs, "audit": audit_rows,
            "flights": _report_read(FLIGHT_LOG_FILE, since, "start"), "detector_events": _report_read(DETECTOR_LOG_FILE, since),
            "uptime": _report_read(UPTIME_LOG_FILE, since)}


def _site_name():
    return str(load_edge_agent_config().get("device_name") or "").strip() or socket.gethostname()


def make_report(kind, end=None):
    """Build one report for the period ending at `end` (now by default): (report, pdf bytes, file name)."""
    cfg = load_report_settings()
    end = end or time.time()
    start, end = reports_mod.period(kind, end)
    data = _report_data(start - (end - start))
    r = reports_mod.build(kind, start, end, data, cfg, site=_site_name(), version=APP_VERSION)
    return r, reports_mod.pdf_bytes(r), reports_mod.file_name(r)


def send_report_telegram(text, pdf, name):
    """Reports are always sent, even with "intruder warnings only" on (they are asked for on their own)."""
    if not telegram_ready():
        return False
    chat = str(load_telegram_config().get("chat_id") or "").strip()
    _tg("sendMessage", chat_id=chat, text=text[:4000])
    return bool(_tg("sendDocument", chat_id=chat, caption=name, files={"document": (name, pdf, "application/pdf")}))


REPORT_EMAIL_ERRORS = {
    "not_member": "an address is no longer one of your company's portal accounts: choose the people again",
    "no_recipients": "nobody is chosen to receive it",
    "no_email_service": "email is not set up yet by your provider",
    "sender_not_verified": "email is not set up yet by your provider (a verified sending address is needed)",
    "too_many": "more than 12 reports were emailed today",
    "trial_expired": "your free trial has ended: choose a plan in the portal",
    "unauthorized": "this PC is not paired with the portal",
}


def report_email_available():
    """Online PCs paired with the portal can email reports (through the portal, to the company's portal accounts)."""
    return edition.EDITION != "onprem" and not onprem_mode() and bool(str(load_edge_agent_config().get("device_token") or "").strip())


def _edge_sync(body, timeout=30):
    token = str(load_edge_agent_config().get("device_token") or "").strip()
    try:
        r = requests.post(EDGE_SYNC_URL, json=body, headers={"x-device-token": token}, timeout=timeout)
    except requests.RequestException:
        return {"ok": False, "error": "offline"}
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "error": f"http_{r.status_code}"}


def send_report_email(report, pdf, name, to):
    """(sent to, problem): the report emailed through the portal to these portal accounts."""
    import base64
    d = _edge_sync({"action": "report_email", "to": list(to), "subject": reports_mod.title(report) + " · " + reports_mod.span(report),
                    "text": reports_mod.text_summary(report), "name": name, "pdf": base64.b64encode(pdf).decode("ascii")}, timeout=60)
    if d.get("ok"):
        return d.get("sent") or list(to), ""
    err = str(d.get("error") or "")
    return [], REPORT_EMAIL_ERRORS.get(err, "the portal did not answer" if err in ("offline", "") else err.replace("_", " "))


def deliver_report(kind, end=None, by="schedule"):
    """Make, keep and (if switched on) send one report. Returns a short message."""
    cfg = load_report_settings()
    r, pdf, name = make_report(kind, end)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    with open(os.path.join(REPORTS_DIR, name), "wb") as f:
        f.write(pdf)
    sent = cfg["telegram"] and send_report_telegram(reports_mod.text_summary(r), pdf, name)
    emailed, email_problem = [], ""
    if cfg["email"]["on"] and report_email_available():
        emailed, email_problem = send_report_email(r, pdf, name, cfg["email"]["to"]) if cfg["email"]["to"] else ([], REPORT_EMAIL_ERRORS["no_recipients"])
    audit_record(f"report: {kind} report made", target=name, detail={"by": by, "telegram": bool(sent), "emailed": len(emailed),
                                                                      **({"email_problem": email_problem} if email_problem else {})})
    if email_problem:
        _drone_event(f"Report not emailed: {email_problem}.")
    msg = f"{reports_mod.KIND_NAME[kind]} report made" + (" and sent to Telegram" if sent else
          " (Telegram is not set up)" if cfg["telegram"] and not telegram_ready() else "")
    msg += (f", emailed to {len(emailed)} {'person' if len(emailed) == 1 else 'people'}" if emailed else "")
    msg += (f"; not emailed: {email_problem}" if email_problem else "") + ". Kept on this PC."
    return {"name": name, "telegram": bool(sent), "emailed": emailed, "email_problem": email_problem, "message": msg}


def _reports_worker():
    """Sends each report at its time; also tidies old sightings, reports and report logs once a day."""
    tidy_on = ""
    while True:
        time.sleep(30)
        try:
            cfg = load_report_settings()
            state = _report_state()
            if not state.get("last"):  # first start: nothing is sent late for times already passed
                _save_report_state(reports_mod.mark_handled(cfg, state))
                continue
            for kind, moment in reports_mod.due(cfg, state):
                try:
                    deliver_report(kind, moment)
                finally:
                    state.setdefault("last", {})[kind] = moment
                    _save_report_state(state)
            today = time.strftime("%Y-%m-%d")
            if tidy_on != today:
                tidy_on = today
                prune_sightings()
                reports_mod.prune(REPORTS_DIR)
                _report_prune_logs()
        except Exception as e:
            print("Reports error:", e)


REPORTS_PAGE = hud_page("Reports", pages.reports.BODY, active="settings")


@app.route("/reports")
def reports_page():
    return Response(REPORTS_PAGE, mimetype="text/html")


def _report_list():
    return [{**x, "ends": time.strftime("%d %b %Y %H:%M", time.strptime(x["name"][-19:-4], "%Y-%m-%d-%H%M"))}
            for x in reports_mod.saved(REPORTS_DIR)]


@app.route("/api/reports", methods=["GET", "POST"])
def api_reports():
    """GET: settings, saved reports. POST (admins): save the settings."""
    if request.method == "POST":
        cfg = reports_mod.save_settings(REPORTS_SETTINGS_FILE, request.get_json(silent=True) or {})
        # Turning a report on after its time today does not send a late one.
        _save_report_state(reports_mod.mark_handled(cfg, _report_state()))
        audit_record("report: settings changed", detail={"schedule": reports_mod.describe_schedule(cfg)})
        return jsonify({"ok": True, "settings": cfg, "schedule": reports_mod.describe_schedule(cfg)})
    cfg = load_report_settings()
    return jsonify({"ok": True, "settings": cfg, "schedule": reports_mod.describe_schedule(cfg), "sections": list(reports_mod.SECTIONS.items()),  # a list keeps the order
                    "telegram_ready": telegram_ready(), "email_available": report_email_available(), "reports": _report_list()})


@app.route("/api/reports/people")
def api_reports_people():
    """Admins: the company's portal accounts, the only people its reports can be emailed to."""
    if not report_email_available():
        return jsonify({"ok": False, "error": "Email is for PCs paired with the portal (online edition)."}), 409
    d = _edge_sync({"action": "report_people"}, timeout=20)
    if not d.get("ok"):
        return jsonify({"ok": False, "error": "The portal did not answer: " + str(d.get("error") or "no answer")}), 502
    return jsonify({"ok": True, "people": d.get("people") or []})


@app.route("/api/reports/send", methods=["POST"])
def api_reports_send():
    """Operators, admins: make the daily / weekly / monthly report for the period up to now and send it."""
    kind = str((request.get_json(silent=True) or {}).get("kind") or "daily")
    if kind not in reports_mod.KINDS:
        return jsonify({"ok": False, "error": "Unknown report."}), 400
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    r = deliver_report(kind, by=who)
    return jsonify({"ok": True, **r})


@app.route("/api/reports/preview")
def api_reports_preview():
    """The report for the period up to now, as a PDF in the browser (not kept, not sent)."""
    kind = request.args.get("kind", "daily")
    if kind not in reports_mod.KINDS:
        return jsonify({"ok": False, "error": "Unknown report."}), 400
    _r, pdf, name = make_report(kind)
    return Response(pdf, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"'})


@app.route("/api/reports/file/<name>")
def api_reports_file(name):
    if not reports_mod.NAME_RX.match(name) or not os.path.isfile(os.path.join(REPORTS_DIR, name)):
        return jsonify({"ok": False, "error": "No such report."}), 404
    return send_from_directory(REPORTS_DIR, name, mimetype="application/pdf", as_attachment=bool(request.args.get("download")))


def start_assistant():
    threading.Thread(target=telegram_assistant_worker, daemon=True).start()
    threading.Thread(target=_reports_worker, daemon=True).start()  # the daily report replaced the morning briefing
    threading.Thread(target=_report_tracker_worker, daemon=True).start()
    threading.Thread(target=_drone_response_worker, daemon=True).start()
    threading.Thread(target=_patrol_scheduler_worker, daemon=True).start()
    threading.Thread(target=_smart_patrol_worker, daemon=True).start()
    threading.Thread(target=_patrol_mode_worker, daemon=True).start()
    threading.Thread(target=_detector_worker, daemon=True).start()
    threading.Thread(target=_weapon_worker, daemon=True).start()
    threading.Thread(target=_remoteid_udp_worker, daemon=True).start()
    threading.Thread(target=_nofly_watch_worker, daemon=True).start()
    start_mapping()
    threading.Thread(target=_traffic_worker, daemon=True).start()
    threading.Thread(target=_trail_worker, daemon=True).start()


# ---------- multi-stop routes (draw on the map, fly stop by stop) ----------
ROUTES_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "drone_routes.json")
ROUTE_MAX_POINTS = 25
NOFLY_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "nofly_zones.json")
LOST_LINK_ACTIONS = ("home", "hover", "land")


def nofly_zones():
    return nofly.active(nofly.load_zones(NOFLY_FILE))


def _lost_link_args(route):
    """What the phone does by itself if the PC link drops mid-flight ('' = hand control back to the pilot)."""
    return {"lost_link": route.get("lost_link", "home") if route.get("lost_link_on", True) else ""}


def _wait_point(slot, q, started, should_stop=lambda: False, limit=900):
    """Wait until the drone's auto-fly reaches q = (lat, lon). '' on arrival, else why it ended."""
    while True:
        time.sleep(0.5)
        if should_stop():
            return "stopped from the PC"
        link = get_link(slot)
        if time.time() - link["tel_at"] > 5:
            if time.time() - started > limit:
                return "lost contact with the drone"
            continue
        tel = link["telemetry"]
        if tel.get("mission") or time.time() - started < 3:
            continue
        if tel.get("lat") and _distance_m(tel["lat"], tel["lon"], q[0], q[1]) < 8:
            return ""
        return "STOP pressed, the pilot took control or the link dropped"


def _go_home_safe(slot, why="return home"):
    """Return home. DJI's return home flies straight back, so first fly round any no-fly zone in the way."""
    tel = get_link(slot)["telemetry"]
    home = (tel.get("home_lat"), tel.get("home_lon"))
    via = []
    if tel.get("lat") and None not in home:
        via = nofly.detour(nofly_zones(), (tel["lat"], tel["lon"]), home) or []
    if not via:
        return drone_command("go_home", timeout=10.0, slot=slot)
    alt = max(30.0, float(tel.get("altitude") or 0))

    def fly():
        _drone_event(f"Flying round a no-fly zone before returning home ({why})", slot)
        for q in via:
            r = drone_command("goto", {"lat": q[0], "lon": q[1], "alt": alt, "speed": 6, "arrive": "hover", "lost_link": "home"},
                              timeout=15.0, slot=slot)
            if not r["ok"] or _wait_point(slot, q, time.time()):
                break
        drone_command("go_home", timeout=10.0, slot=slot)
    threading.Thread(target=fly, daemon=True).start()
    return {"ok": True, "error": ""}


def _nofly_watch_worker():
    """Tell the owner when any drone is inside a no-fly zone (manual flying can still take it there)."""
    inside = {}
    while True:
        time.sleep(1)
        try:
            zones = nofly_zones()
            for slot in drone_slots():
                link = get_link(slot)
                tel = link["telemetry"]
                if not zones or time.time() - link["tel_at"] > 5 or not tel.get("flying") or not tel.get("lat"):
                    inside.pop(slot, None)
                    continue
                z = nofly.zone_at(zones, tel["lat"], tel["lon"])
                if z and inside.get(slot) != z["id"]:
                    _drone_event(f"⛔ Entered no-fly zone {z['name']}", slot)
                    send_telegram(f"⛔ {drone_label(slot)} is inside no-fly zone “{z['name']}”. Fly it out.") if telegram_ready() else None
                inside[slot] = z["id"] if z else None
        except Exception as e:
            print("No-fly watch error:", e)
route_runs = {}  # run id -> state; each drone can fly its own route (a run moves to the backup drone on a handover)


def run_of(slot):
    """The active route this drone is flying, if any."""
    return next((r for r in list(route_runs.values()) if r["active"] and r["drone"] == slot), None)


def backup_run_of(slot):
    """The active route this drone stands by for as the chosen backup, if any."""
    return next((r for r in list(route_runs.values()) if r["active"] and r.get("backup") == slot and r["drone"] != slot), None)


def load_routes():
    try:
        with open(ROUTES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _clean_route(r):
    # A 3D-map survey flies a grid with more stops than a patrol; it is built by the 3D Maps page, never typed in.
    survey = r.get("survey") if mapping._safe_id(r.get("survey")) else None
    pts = [{"lat": float(p["lat"]), "lon": float(p["lon"])} for p in (r.get("points") or [])
           if -90 <= float(p["lat"]) <= 90 and -180 <= float(p["lon"]) <= 180][:mapping.MAX_POINTS if survey else ROUTE_MAX_POINTS]
    return {**({"survey": survey} if survey else {}), "points": pts, "alt": max(10.0, min(float(DRONE_LIMITS["max_altitude_m"]), float(r.get("alt") or 30))),
            "speed": max(1.0, min(8.0, float(r.get("speed") or 5))), "pause": max(0.0, min(120.0, float(r.get("pause") or 0))),
            "end": r.get("end") if r.get("end") in ("hover", "home", "land") else "home",
            "loop": bool(r.get("loop") or r.get("ignore_battery")), "relay": bool(r.get("relay")),
            "ignore_battery": bool(r.get("ignore_battery")),
            "lost_link_on": r.get("lost_link_on", True) is not False,
            "lost_link": r.get("lost_link") if r.get("lost_link") in LOST_LINK_ACTIONS else "home",
            "swap_at": max(20, min(50, int(float(r.get("swap_at") or 20))))}


def save_route(name, route):
    name = re.sub(r"[^\w \-]", "", str(name or "")).strip()[:40]
    if not name:
        raise ValueError("Give the route a name")
    routes = load_routes()
    route = _clean_route(route)
    problem = nofly.route_problem(nofly_zones(), route["points"], route["loop"])
    if problem:
        raise ValueError(problem)
    routes[name] = route
    tmp = ROUTES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(routes, f, indent=2)
    _replace_file(tmp, ROUTES_FILE)
    return name, routes[name]


def delete_route(name):
    routes = load_routes()
    routes.pop(name, None)
    with open(ROUTES_FILE, "w", encoding="utf-8") as f:
        json.dump(routes, f, indent=2)


def _route_problem(route, slot=None, ignore_weather=False):
    if slot is None:
        return _pick_drone(lambda d: _route_problem(route, d, ignore_weather))[1]
    if not drone_control_allowed():
        return "Drone control is not included in this licence."
    link = get_link(slot)
    if link["conn"] is None:
        return "The Drone Link phone is not connected."
    tel = link["telemetry"]
    if time.time() - link["tel_at"] > 3 or not tel.get("drone_connected"):
        return "The drone is not connected to the controller."
    pts = route["points"]
    if len(pts) < 1:
        return "The route has no stops."
    home = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
    if None in home:
        return "The drone has no GPS position yet."
    for i, p in enumerate(pts, 1):
        d = _distance_m(home[0], home[1], p["lat"], p["lon"])
        if too_far_from_home(d):
            return f"Stop {i} is {int(d)} m from home (limit {DRONE_LIMITS['max_distance_m']} m)."
    problem = nofly.route_problem(nofly_zones(), pts, route.get("loop"), home, route.get("end") == "home")
    if problem:
        return problem
    problem = flight_conditions(home, ignore_weather)[0]  # weather (unless the user chose to fly anyway) and crewed aircraft
    if problem:
        return problem
    if (tel.get("battery") or 0) < load_response_settings()["min_battery"]:
        return f"Battery is {tel.get('battery')}%."
    b = backup_run_of(slot)
    if b:
        return f"It is the backup drone for {drone_label(b['drone'])} on route {b['name']}."
    if _drone_busy(slot):
        return "The drone is already on a mission."
    return ""


def _wait_arrival(p, started, run):
    """Wait until the phone's auto-fly reaches p. Returns '' on arrival, else why it ended."""
    while True:
        time.sleep(0.5)
        if run["stop"]:
            return "stopped from the PC"
        link = get_link(run["drone"])
        if time.time() - link["tel_at"] > 5:
            if time.time() - started > 900:
                return "lost contact with the drone"
            continue  # Wi-Fi hiccup: wait
        tel = link["telemetry"]
        if run.get("swap_at") and tel.get("battery") is not None and tel["battery"] <= run["swap_at"]:
            return SWAP
        if tel.get("mission"):
            continue
        if time.time() - started < 3:
            continue  # the mission may not have started yet
        if tel.get("lat") and _distance_m(tel["lat"], tel["lon"], p["lat"], p["lon"]) < 8:
            return ""
        b = tel.get("battery")
        if str(tel.get("flight_mode") or "").upper() in ("GO_HOME", "AUTO_LANDING", "LANDING"):
            mode = str(tel.get('flight_mode')).replace('_', ' ').lower()
            if b is not None and b <= 20:
                return f"the drone's own low-battery protection took over at {b}% ({mode})"
            return f"the drone took over by itself ({mode}): the link dropped and it did its lost-link action, or the pilot sent it"
        return "STOP pressed, the pilot took control or the link dropped"


SWAP = "__battery_swap__"
REPORT_LABELS = {"person": "person", "car": "vehicle", "motorcycle": "vehicle", "truck": "vehicle", "bus": "vehicle"}
drone_detections = []  # (time, drone, "person"/"vehicle", object id), last 2000


def note_drone_detection(slot, label, object_id=""):
    """A drone camera saw a person or vehicle. Kept for patrol reports; a patrol also grabs a photo of it."""
    kind = REPORT_LABELS.get(label)
    if not kind or any(o == object_id and d == slot for _, d, _, o in drone_detections[-200:] if object_id):
        return
    drone_detections.append((time.time(), slot, kind, object_id))
    del drone_detections[:-2000]
    PIPELINE.publish("drone_detection", drone=slot, label=kind, object_id=object_id)
    run = run_of(slot)
    if run is not None and len(run.get("photos", [])) < 8:
        _patrol_photo(run, slot, f"{kind} seen")


def _patrol_photo(run, slot, why):
    def grab():
        snap = _drone_snapshot(slot)
        if snap and len(run["photos"]) < 9:
            run["photos"].append((snap, f"{drone_label(slot)}: {why}"))
    threading.Thread(target=grab, daemon=True).start()


def send_telegram_album(photos, caption=""):
    """Up to 10 photos in one Telegram message (photos: list of jpg bytes)."""
    photos = photos[:10]
    if not photos or not _telegram_allowed():
        return None
    if len(photos) == 1:
        return send_telegram(caption, photos[0])
    chat = str(load_telegram_config().get("chat_id") or "").strip()
    media = [{"type": "photo", "media": f"attach://p{i}", **({"caption": caption[:1000]} if i == 0 and caption else {})} for i in range(len(photos))]
    return _tg("sendMediaGroup", chat_id=chat, media=json.dumps(media),
               files={f"p{i}": (f"p{i}.jpg", b, "image/jpeg") for i, b in enumerate(photos)})


def patrol_report(name, run, ended_how):
    """Short summary after a patrol: time, laps, battery used per drone, what the drones saw, photos."""
    end = time.time()
    began = run.get("began") or end
    mins = max(0, int(round((end - began) / 60)))
    survey = (run.get("route") or {}).get("survey")
    lines = [f"🗺 Mapping flight: “{name}”" if survey else f"📋 Patrol report: “{name}”", ended_how,
             f"⏱ {mins} min · {run.get('lap', 1)} lap{'s' if run.get('lap', 1) != 1 else ''} · {run.get('total', 0)} stops"]
    for slot, start in run.get("battery", {}).items():
        now_b = get_link(slot)["telemetry"].get("battery")
        last = run.get("battery_end", {}).get(slot, now_b)
        used = f" ({start - last}% used)" if isinstance(start, (int, float)) and isinstance(last, (int, float)) else ""
        lines.append(f"🚁 {drone_label(slot)}: {start if start is not None else '?'}% → {last if last is not None else '?'}%{used}")
    if run.get("handovers"):
        lines.append(f"🔁 {run['handovers']} handover{'s' if run['handovers'] > 1 else ''} between drones")
    seen = [k for t, dr, k, _ in drone_detections if began <= t <= end + 5 and dr in run.get("battery", {})]
    people, vehicles = seen.count("person"), seen.count("vehicle")
    lines.append(f"👁 Seen: {people} {'person' if people == 1 else 'people'}, {vehicles} vehicle{'s' if vehicles != 1 else ''}"
                 if seen else "👁 Nothing seen by the drone cameras")
    if survey:
        lines.append(f"📸 {run.get('frames', 0)} map images captured")
    text = "\n".join(lines)
    run["report"] = text
    if telegram_ready():
        send_telegram(text)
        photos = [b for b, _ in run.get("photos", [])]
        if photos:
            send_telegram_album(photos, f"Patrol “{name}”: " + ", ".join(w for _, w in run["photos"][:3]))
    return text


class PatrolEnded(Exception):
    """The patrol ended with the drone already on its way home (don't tell it to hover)."""


def _battery_low(slot, run):
    b = get_link(slot)["telemetry"].get("battery")
    return bool(run.get("swap_at")) and b is not None and b <= run["swap_at"]


def _fly_leg(slot, p, route, run):
    """Fly to stop p, round any no-fly zone on the way. '' on arrival, SWAP, or why it ended."""
    tel = get_link(slot)["telemetry"]
    via = nofly.detour(nofly_zones(), (tel["lat"], tel["lon"]), (p["lat"], p["lon"])) if tel.get("lat") else []
    if via is None:
        raise RuntimeError(f"no way round the no-fly zones to stop {run['index']}")
    for q in via + [(p["lat"], p["lon"])]:
        r = drone_command("goto", {"lat": q[0], "lon": q[1], "alt": route["alt"], "speed": route["speed"], "arrive": "hover",
                                   **_lost_link_args(route)}, timeout=15.0, slot=slot)
        if not r["ok"]:
            raise RuntimeError(r["error"] or "the drone refused the next stop")
        why = _wait_arrival({"lat": q[0], "lon": q[1]}, time.time(), run)
        if why:
            return why
    return ""


def _hand_over(name, route, old, stop, run):
    """Send the tired drone home and put the backup (or the next ready drone) on the route. Returns the new drone."""
    bat = get_link(old)["telemetry"].get("battery")
    _go_home_safe(old, f"battery {bat}%")
    _drone_event(f"Battery {bat}%: returning home from route {name}", old)
    backup, run["backup"] = run.get("backup"), None  # released, so it can take over
    nxt, problem = None, "no other drone"
    if backup:
        problem = _route_problem(route, backup, run.get("ignore_weather", False))
        if problem:
            problem = f"backup {drone_label(backup)} not ready ({problem})"
        else:
            nxt = backup
    if not nxt and route["relay"]:
        # Same kind of drone takes over (real → real, virtual → virtual) unless demo mode mixes them.
        over = _sources_over_limit()
        candidates = [d for d in drone_slots() if d not in (old, backup) and d not in over
                      and (is_virtual(d) == is_virtual(old) or _virtual_cfg.get("demo_auto"))]
        nxt = next((d for d in candidates if not _route_problem(route, d, run.get("ignore_weather", False))), None)
        if not nxt:
            problem = (problem + "; " if backup else "") + ("no other drone is ready" if candidates else "no other drone")
    if not nxt:
        send_telegram(f"🔋 {drone_label(old)} at {bat}% is returning home. Patrol “{name}” ended at stop {stop}: {problem}.") \
            if telegram_ready() else None
        raise PatrolEnded(f"battery {bat}%, {drone_label(old)} returning home; {problem}")
    # The tired drone becomes the backup, ready to take over again once its battery is swapped.
    run.update(drone=nxt, backup=old if backup else None, handovers=run.get("handovers", 0) + 1)
    run.setdefault("battery_end", {})[old] = bat
    run.setdefault("battery", {}).setdefault(nxt, get_link(nxt)["telemetry"].get("battery"))
    _drone_event(f"Taking over route {name} at stop {stop} from {drone_label(old)} ({bat}%)", nxt)
    send_telegram(f"🔁 {drone_label(old)} at {bat}% is returning home. {drone_label(nxt)} is taking off to continue patrol "
                  f"“{name}” from stop {stop}.") if telegram_ready() else None
    return nxt


def _run_route(name, route, by, slot, run):
    pts = route["points"]
    # "Ignore battery": the PC never sends the drone home or swaps it; only the drone's own low-battery protection acts.
    nobat = route.get("ignore_battery")
    run.update(swap_at=route["swap_at"] if not nobat and (route["loop"] or route["relay"] or run.get("backup")) else 0, lap=1, handovers=0,
               began=time.time(), battery={slot: get_link(slot)["telemetry"].get("battery")}, battery_end={}, photos=[])
    who = f" ({drone_label(slot)})" if len(drone_slots()) > 1 else ""
    kind = " · continuous patrol" if route["loop"] else ""
    kind += " · ignoring battery level" if nobat else ""
    kind += f" · relay at {route['swap_at']}%" if route["relay"] and not nobat else ""
    kind += f" · backup {drone_label(run['backup'])}" if run.get("backup") and not nobat else ""
    _drone_event(f"Route {name} started ({len(pts)} stops, {by}{kind})", slot)
    send_telegram(f"🗺️ Route “{name}”{who} started: {len(pts)} stops at {int(route['alt'])} m{kind}.") if telegram_ready() else None
    if route.get("survey"):  # 3D-map survey: camera straight down, grab images along the grid
        drone_command("gimbal", {"pitch": -90}, timeout=5.0, slot=slot)
        threading.Thread(target=_survey_capture_worker, args=(run,), daemon=True).start()
    i = 0
    try:
        while True:
            p = pts[i]
            if _battery_low(slot, run):
                slot = _hand_over(name, route, slot, i + 1, run)
            lap = f" · lap {run['lap']}" if route["loop"] else ""
            run.update(index=i + 1, phase="flying", message=f"{drone_label(slot)} flying to stop {i + 1} of {len(pts)}{lap}")
            why = _fly_leg(slot, p, route, run)
            if why == SWAP:
                slot = _hand_over(name, route, slot, i + 1, run)
                continue  # the new drone flies to the same stop
            if why:
                # The drone is already flying home or landing on its own: end the patrol without telling it to hover.
                raise (PatrolEnded if "took over" in why else RuntimeError)(why)
            run.update(phase="pause", message=f"{drone_label(slot)} at stop {i + 1} of {len(pts)}{lap}")
            if run["lap"] == 1 and i < 4:
                _patrol_photo(run, slot, f"stop {i + 1}")
            end = time.time() + route["pause"]
            while time.time() < end and not run["stop"]:
                time.sleep(0.5)
            if run["stop"]:
                raise RuntimeError("stopped from the PC")
            i += 1
            if i >= len(pts):
                if not route["loop"]:
                    break
                i = 0
                run["lap"] += 1
        if route["end"] == "home":
            _go_home_safe(slot, f"route {name} complete")
        elif route["end"] == "land":
            drone_command("land", timeout=10.0, slot=slot)
        done = {"home": "returning home", "land": "landing at the last stop", "hover": "hovering at the last stop"}[route["end"]]
        run.update(phase="done", message=f"Route {name} complete, {done}")
        _drone_event(f"Route {name} complete ({done})", slot)
        how = f"✅ Complete, {done}."
    except PatrolEnded as e:
        run.update(phase="done", message=f"Patrol {name} ended: {e}")
        _drone_event(f"Route {name} ended: {e}", slot)
        how = f"🔋 Ended: {e}."
    except Exception as e:
        if run.get("stop_home") and "stopped from the PC" in str(e):
            # Run patrol switched off: the drone flies home (round no-fly zones) instead of hovering.
            _go_home_safe(slot, "Run patrol switched off")
            run.update(phase="done", message=f"Run patrol switched off at stop {run['index']}: returning home")
            _drone_event(f"Route {name} ended: Run patrol switched off, returning home", slot)
            how = f"⏹ Run patrol switched off at stop {run['index']}; the drone is returning home."
        else:
            drone_command("hover", timeout=5.0, slot=slot)
            run.update(phase="stopped", message=f"Route stopped at stop {run['index']}: {e}")
            _drone_event(f"Route {name} stopped: {e}", slot)
            how = f"⚠️ Stopped at stop {run['index']}: {e}. The drone is hovering." if "stopped from the PC" not in str(e) else \
                f"⏹ Stopped from the PC at stop {run['index']}; the drone is hovering."
    finally:
        run.update(active=False, swap_at=0, backup=None, ended_at=time.time())
    run.setdefault("battery_end", {})[slot] = get_link(slot)["telemetry"].get("battery")
    if route.get("survey"):
        try:
            _survey_flight_ended(run, how)
        except Exception as e:
            print("Mapping flight end error:", e)
    try:
        time.sleep(1.5)  # let the last photo arrive
        patrol_report(name, run, how)
    except Exception as e:
        print("Patrol report error:", e)


route_lock = threading.Lock()


def fly_route(name=None, route=None, by="dashboard", drone=None, backup=None, ignore_weather=False, oneoff=False):
    """oneoff: a trip to one spot (Send to, a drone dragged on a map, a backup or a watch), not the drone's patrol route:
    it is not remembered as the route Run patrol flies for that drone."""
    if route is None:
        route = load_routes().get(name or "")
        if not route:
            return {"ok": False, "error": f"No saved route named “{name}”."}
    route = _clean_route(route)
    with route_lock:
        if drone and run_of(drone):
            return {"ok": False, "error": f"{drone_label(drone)} is already flying route {run_of(drone)['name']}. Stop it first."}
        if backup:
            if backup not in drone_slots() or backup == drone:
                return {"ok": False, "error": "Choose a different drone as the backup."}
            taken = run_of(backup) or backup_run_of(backup)
            if taken:
                return {"ok": False, "error": f"{drone_label(backup)} is already busy with route {taken['name']}; choose another backup."}
        slot, problem = _pick_drone(lambda d: "chosen as the backup" if d == backup else _route_problem(route, d, ignore_weather), drone)
        if problem:
            out = {"ok": False, "error": problem}
            if not ignore_weather and drone and _route_problem(route, drone, ignore_weather=True) == "":
                out["weather_override"] = True  # only the weather is in the way: the user may choose to fly anyway
            return out
        # Claimed under the lock (not in the thread) so a second request can't take the same drones meanwhile.
        run = {"active": True, "id": f"{slot}-{time.time():.3f}", "route": route,
               "drone": slot, "backup": backup, "name": name or "unsaved route", "index": 0,
               "total": len(route["points"]), "phase": "flying", "stop": False, "message": f"Route {name or 'unsaved route'} started",
               "by": by, "ignore_weather": bool(ignore_weather)}
        route_runs[run["id"]] = run
        if not route.get("survey") and by != PATROL_MODE_BY and not oneoff:
            remember_last_route(slot, name or "unsaved route", route)
        for k in [k for k, r in route_runs.items() if not r["active"] and time.time() - r.get("ended_at", time.time()) > 3600]:
            route_runs.pop(k, None)
    threading.Thread(target=_run_route, args=(name or "unsaved route", route, by, slot, run), daemon=True).start()
    who = f"{drone_label(slot)}: " if len(drone_slots()) > 1 else ""
    warnings = flight_conditions()[1]
    for w in warnings:
        _drone_event(f"⚠ {w}", slot)
    return {"ok": True, "drone": slot, "message": f"{who}Route started: {len(route['points'])} stops." + "".join(f" ⚠ {w}" for w in warnings)}


@app.route("/api/routes", methods=["GET", "POST", "DELETE"])
def api_routes():
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            name, route = save_route(data.get("name"), data)
            slot = request.args.get("drone") or data.get("drone")
            if slot in drone_slots():
                remember_last_route(slot, name, route)
            return jsonify({"ok": True, "name": name, "route": route})
        if request.method == "DELETE":
            delete_route(str((request.get_json(silent=True) or {}).get("name") or ""))
            return jsonify({"ok": True})
    except (TypeError, ValueError, KeyError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    slot = request.args.get("drone") or DRONE_CAMERA_NAME
    run = run_of(slot) or next((r for r in reversed(list(route_runs.values())) if r["drone"] == slot), None) or {}
    run = {k: v for k, v in run.items() if k != "photos"}
    b = backup_run_of(slot)
    return jsonify({"ok": True, "routes": load_routes(), "run": run, "max_distance_m": DRONE_LIMITS["max_distance_m"],
                    "backup_for": {"drone": b["drone"], "label": drone_label(b["drone"]), "name": b["name"],
                                   "id": b.get("id"), "route": b.get("route")} if b else None})


@app.route("/api/nofly", methods=["GET", "POST", "DELETE"])
def api_nofly():
    """No-fly zones shared by every drone. GET also gives a map centre for when no drone is connected."""
    zones = nofly_zones()
    every = nofly.load_zones(NOFLY_FILE)  # also imported airspace marked as authorised
    try:
        if request.method == "POST":
            z = nofly.clean_zone({k: v for k, v in (request.get_json(silent=True) or {}).items() if k != "source"})
            for slot in drone_slots():
                tel = get_link(slot)["telemetry"]
                if tel.get("home_lat") and nofly.zone_at([z], tel["home_lat"], tel["home_lon"]):
                    raise ValueError(f"{drone_label(slot)}'s home point is inside that zone. Draw it round the home point instead.")
            if any(x["id"] == z["id"] and x.get("source") for x in every):
                raise ValueError("Imported airspace is changed on the Flight Safety page.")
            every = [x for x in every if x["id"] != z["id"]] + [z]
            nofly.save_zones(NOFLY_FILE, every)
            return jsonify({"ok": True, "zone": z, "zones": nofly.active(every)})
        if request.method == "DELETE":
            zid = str((request.get_json(silent=True) or {}).get("id") or "")
            every = [x for x in every if x["id"] != zid]
            nofly.save_zones(NOFLY_FILE, every)
            return jsonify({"ok": True, "zones": nofly.active(every)})
    except (TypeError, ValueError, KeyError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    centre = None
    for slot in [request.args.get("drone") or DRONE_CAMERA_NAME] + drone_slots():
        tel = get_link(slot)["telemetry"]
        if tel.get("home_lat") or tel.get("lat"):
            centre = [tel.get("home_lat") or tel["lat"], tel.get("home_lon") or tel["lon"]]
            break
    locs = list(load_response_settings()["camera_locations"].values())
    if not centre and locs:
        centre = [locs[0]["lat"], locs[0]["lon"]]
    if not centre and zones:
        centre = [zones[0]["points"][0]["lat"], zones[0]["points"][0]["lon"]]
    return jsonify({"ok": True, "zones": zones, "centre": centre, "max_distance_m": DRONE_LIMITS["max_distance_m"],
                    "map_cache": map_cache_stats()})


@app.route("/api/routes/fly", methods=["POST"])
def api_routes_fly():
    data = request.get_json(silent=True) or {}
    try:
        drone = data.get("drone") or request.args.get("drone")
        backup = data.get("backup") if data.get("backup") in drone_slots() else None
        if data.get("ignore_battery"):
            backup = None  # nothing is swapped, so no drone is held back as backup
        ignore_weather = bool(data.get("ignore_weather"))
        r = fly_route(data.get("name"), data if data.get("points") else None, by="dashboard",
                      drone=drone if drone in drone_slots() else None, backup=backup, ignore_weather=ignore_weather,
                      oneoff=bool(data.get("oneoff")))
        if ignore_weather and r.get("ok"):
            who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
            audit_record("drone: flight despite the weather", target=drone_label(r["drone"]),
                         detail={"route": data.get("name") or "unsaved route", "by": who,
                                 "weather": ", ".join(weather_status().get("issues") or []) or "unknown"})
            _drone_event(f"Flying despite the weather (chosen by {who})", r["drone"])
    except (TypeError, ValueError, KeyError) as e:
        r = {"ok": False, "error": f"Invalid route: {e}"}
    return jsonify(r), (200 if r["ok"] else 409)


@app.route("/api/routes/stop", methods=["POST"])
def api_routes_stop():
    slot = request.args.get("drone") or DRONE_CAMERA_NAME
    run = run_of(slot)
    if run is None:
        return jsonify({"ok": False, "error": "This drone is not flying a route."}), 409
    run["stop"] = True
    drone_command("hover", timeout=5.0, slot=slot)
    if patrol_mode_on():
        _patrol_mode["held"][slot] = "Stop route pressed: left alone until Run patrol is switched on again"
    return jsonify({"ok": True})


# ---------- Run patrol: every connected or virtual drone flies its own last route, again and again ----------
PATROL_MODE_FILE = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "patrol_mode.json")
PATROL_MODE_BY = "Run patrol"
PATROL_MODE_RETRY_S = 20  # wait after a patrol ends before the drone is sent again
_patrol_mode = {"held": {}, "runs": {}, "why": {}, "ended": {}}  # per drone: left alone / its run id / why not flying / when it ended
_patrol_mode_lock = threading.RLock()


def _load_patrol_mode():
    try:
        with open(PATROL_MODE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {"on": bool(data.get("on")), "last": data.get("last") if isinstance(data.get("last"), dict) else {}}
    except (FileNotFoundError, ValueError):
        pass
    return {"on": False, "last": {}}


def _save_patrol_mode(data):
    tmp = PATROL_MODE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    _replace_file(tmp, PATROL_MODE_FILE)


def patrol_mode_on():
    return _load_patrol_mode()["on"]


def remember_last_route(slot, name, route):
    """The route this drone was last set (saved or flown on its page): what Run patrol flies for it."""
    try:
        with _patrol_mode_lock:
            data = _load_patrol_mode()
            data["last"][slot] = {"name": name, "route": _clean_route(route), "at": time.time()}
            _save_patrol_mode(data)
    except Exception as e:
        print("Last route save error:", e)


def last_route_of(slot):
    x = _load_patrol_mode()["last"].get(slot)
    return x if isinstance(x, dict) and (x.get("route") or {}).get("points") else None


def set_patrol_mode(on, by="dashboard"):
    """Switch Run patrol on (each drone flies its last route on repeat) or off (those patrols stop, drones fly home)."""
    with _patrol_mode_lock:
        data = _load_patrol_mode()
        data["on"] = bool(on)
        _save_patrol_mode(data)
        _patrol_mode["held"].clear()
        _patrol_mode["why"].clear()
        _patrol_mode["ended"].clear()
        stopped = []
        if not on:
            for slot, rid in list(_patrol_mode["runs"].items()):
                run = route_runs.get(rid)
                if run and run["active"]:
                    run["stop_home"] = True  # the route thread sends it home as it stops (no hover in between)
                    run["stop"] = True
                    stopped.append(run["drone"])
            _patrol_mode["runs"].clear()
    _drone_event("Run patrol switched " + ("on: every drone flies its last route" if on else "off"))
    audit_record("drone: run patrol " + ("on" if on else "off"), target="all drones", detail={"stopped": stopped} if stopped else None)
    if on:
        patrol_mode_tick()
    return stopped


def patrol_mode_tick():
    """One look (every 5 s while Run patrol is on): start each ready drone's last route, repeating."""
    if not patrol_mode_on():
        return
    with _patrol_mode_lock:
        over = _sources_over_limit()
        for slot in drone_slots():
            rid = _patrol_mode["runs"].get(slot)
            run = route_runs.get(rid) if rid else None
            if run and run["active"]:
                _patrol_mode["why"].pop(slot, None)
                continue
            if run is not None:
                _patrol_mode["runs"].pop(slot, None)
                _patrol_mode["ended"][slot] = time.time()
                if run.get("phase") == "stopped" or "took over" in str(run.get("message") or ""):
                    # STOP, the pilot or a fault ended it: never take the drone back from a pilot by itself.
                    _patrol_mode["held"][slot] = run.get("message") or "the patrol stopped"
                    send_telegram(f"⏸ Run patrol: {drone_label(slot)} is left alone ({run.get('message')}). "
                                  "Switch Run patrol off and on again to send it back out.") if telegram_ready() else None
            if slot in _patrol_mode["held"]:
                _patrol_mode["why"][slot] = _patrol_mode["held"][slot]
                continue
            if slot in over:
                _patrol_mode["why"][slot] = "over the licence's drone limit"
                continue
            last = last_route_of(slot)
            if not last:
                _patrol_mode["why"][slot] = "no route set yet: fly or save a route on its page first"
                continue
            if time.time() - _patrol_mode["ended"].get(slot, 0) < PATROL_MODE_RETRY_S:
                continue
            if _drone_busy(slot):
                _patrol_mode["why"][slot] = "busy with another mission"
                continue
            route = {**last["route"], "loop": True}  # a patrol: the route again and again until switched off
            problem = _route_problem(_clean_route(route), slot)
            if problem:
                _patrol_mode["why"][slot] = problem
                continue
            r = fly_route(last["name"], route, by=PATROL_MODE_BY, drone=slot)
            if r["ok"]:
                _patrol_mode["runs"][slot] = run_of(slot)["id"] if run_of(slot) else ""
                _patrol_mode["why"].pop(slot, None)
            else:
                _patrol_mode["why"][slot] = r.get("error") or "could not start"


def _patrol_mode_worker():
    while True:
        time.sleep(5)
        try:
            patrol_mode_tick()
        except Exception as e:
            print("Run patrol error:", e)


def patrol_mode_status():
    on = patrol_mode_on()
    drones = []
    for slot in drone_slots():
        last = last_route_of(slot)
        rid = _patrol_mode["runs"].get(slot)
        run = route_runs.get(rid) if rid else None
        if not on:
            state = ""
        elif run and run["active"]:
            state = run.get("message") or "patrolling"
        else:
            state = _patrol_mode["why"].get(slot) or "waiting"
        drones.append({"drone": slot, "label": drone_label(slot), "virtual": is_virtual(slot),
                       "route": last["name"] if last else None, "stops": len(last["route"]["points"]) if last else 0,
                       "patrolling": bool(run and run["active"]), "status": state})
    return {"ok": True, "on": on, "drones": drones}


@app.route("/api/routes/patrol", methods=["GET", "POST"])
def api_routes_patrol():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        stopped = set_patrol_mode(bool(data.get("on")))
        return jsonify({**patrol_mode_status(), "stopped": [drone_label(s) for s in stopped]})
    return jsonify(patrol_mode_status())


# ---------- drone 3D site maps (survey grid → images → OpenDroneMap → 3D model + orthophoto) ----------
MAPS_DIR = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "maps")
MAP_BUSY = ("queued", "starting", "uploading", "processing", "downloading")
MAP_ENGINE_WAIT_S = 45 * 60  # the first start downloads the engine (several GB)
MAP_POLL_S = 10
_map_queue = queue.Queue()
_map_engine = {"at": 0.0, "ok": False, "error": "", "version": "", "starting": False}


def mapping_engine_url():
    url = str(load_local_settings().get("mapping_engine_url") or "").strip().rstrip("/")
    return url if re.match(r"^https?://[\w.\-]+(:\d+)?$", url) else mapping.DEFAULT_ENGINE_URL


def mapping_engine_status(fresh=False):
    if fresh or time.time() - _map_engine["at"] > 10:
        try:
            info = mapping.engine_info(mapping_engine_url())
            _map_engine.update(ok=True, error="", version=str(info.get("engineVersion") or info.get("version") or ""),
                               queue=info.get("taskQueueCount", 0))
        except mapping.EngineError as e:
            _map_engine.update(ok=False, error=str(e), version="")
        _map_engine["at"] = time.time()
    return {"ok": _map_engine["ok"], "error": _map_engine["error"], "version": _map_engine["version"],
            "starting": _map_engine["starting"], "url": mapping_engine_url(),
            "local": mapping_engine_url() == mapping.DEFAULT_ENGINE_URL}


def _compose_file():
    here = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    for p in (os.path.join(here, "runtime", "docker-compose.yml"), os.path.join(os.path.dirname(here), "runtime", "docker-compose.yml")):
        if os.path.exists(p):
            return p
    return None


def start_mapping_engine():
    """Start the local engine container (docker compose profile "mapping"). Returns (ok, message)."""
    compose = _compose_file()
    if not compose:
        return False, "The Docker setup (runtime\\docker-compose.yml) was not found."
    env = os.environ.copy()
    env["AI_SECURITY_DATA"] = (os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER)).replace("\\", "/")
    _map_engine["starting"] = True
    try:
        p = run_background_command(["docker", "compose", "-p", "ai-security", "-f", compose, "--profile", "mapping", "up", "-d", "nodeodm"],
                                   capture_output=True, text=True, timeout=MAP_ENGINE_WAIT_S, env=env)
        return p.returncode == 0, (p.stdout + p.stderr).strip()[-400:]
    except Exception as e:
        return False, str(e)
    finally:
        _map_engine.update(starting=False, at=0.0)


def _ensure_engine(sid):
    """Wait for the engine; start the local one if needed. Raises EngineError when it never comes up."""
    if mapping_engine_status(fresh=True)["ok"]:
        return
    if mapping_engine_url() != mapping.DEFAULT_ENGINE_URL:
        raise mapping.EngineError(f"The mapping engine at {mapping_engine_url()} is not reachable.")
    _map_step(sid, status="starting",
              message="Starting the mapping engine. The first time, Docker downloads it (several GB): this can take a while.")
    result = {}
    t = threading.Thread(target=lambda: result.update(r=start_mapping_engine()), daemon=True)
    t.start()
    end = time.time() + MAP_ENGINE_WAIT_S
    while time.time() < end:
        time.sleep(MAP_POLL_S)
        _map_step(sid)  # stops here if cancelled
        if mapping_engine_status(fresh=True)["ok"]:
            return
        if not t.is_alive() and not result.get("r", (True,))[0]:
            raise mapping.EngineError("Could not start the mapping engine: " + (result["r"][1] or "Docker failed."))
    raise mapping.EngineError("The mapping engine did not start in time. Check that Docker Desktop is running.")


class _MapFrames:
    """The drone's live video, decoded in the background; jpeg() gives the newest frame at full stream quality."""

    def __init__(self, slot):
        self.url, self.frame, self.at, self.stop = f"rtsp://127.0.0.1:8556/{slot}", None, 0.0, False
        self.slot = slot
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        cap = None
        while not self.stop:
            try:
                if cap is None:
                    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = DRONE_FFMPEG_CAPTURE_OPTIONS
                    cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
                ok, frame = cap.read()
                if ok:
                    self.frame, self.at = frame, time.time()
                    continue
            except Exception as e:
                print("Map capture video error:", e)
            if cap is not None:
                cap.release()
                cap = None
            time.sleep(1.0)
        if cap is not None:
            cap.release()

    def jpeg(self):
        frame = self.frame
        if frame is not None and time.time() - self.at < 1.0:
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            if ok:
                return buf.tobytes()
        try:  # fallback: Frigate's latest drone frame (no boxes drawn on it)
            r = requests.get(f"{FRIGATE_API_URL}/api/{self.slot}/latest.jpg", params={"quality": 95}, timeout=2)
            if r.ok and r.content[:2] == b"\xff\xd8":
                return r.content
        except Exception:
            pass
        return None

    def close(self):
        self.stop = True


def _map_frame_source(slot):
    return _MapFrames(slot)


def _survey_capture_worker(run):
    """During a mapping flight: one image every `every_m` metres along the grid, tagged with the drone's position."""
    sid = run["route"]["survey"]
    try:
        s = mapping.load(MAPS_DIR, sid)
    except KeyError:
        return
    every, alt, photos = s["plan"]["every_m"], s["settings"]["alt"], s["settings"].get("photos")
    run["frames"], source, slot, last = s.get("frames", 0), None, None, None
    try:
        while run["active"] and not run["stop"]:
            time.sleep(0.2)
            if run["drone"] != slot:  # first start, or the backup drone took over
                if source:
                    source.close()
                slot, last = run["drone"], None
                source = _map_frame_source(slot)
            if run.get("index", 0) < 2 or run.get("phase") != "flying":
                continue  # still on the way to the first grid line
            link = get_link(slot)
            tel = link["telemetry"]
            if time.time() - link["tel_at"] > 2 or not tel.get("lat") or float(tel.get("altitude") or 0) < alt - 4:
                continue
            if tel.get("gimbal_pitch") is not None and float(tel["gimbal_pitch"]) > -75:
                continue  # camera not pointing down (yet)
            pos = (float(tel["lat"]), float(tel["lon"]))
            if last and _distance_m(last[0], last[1], pos[0], pos[1]) < every:
                continue
            jpeg = source.jpeg()
            if not jpeg:
                continue
            run["frames"] = mapping.add_frame(MAPS_DIR, sid, jpeg, pos[0], pos[1], float(tel.get("altitude") or alt))
            last = pos
            if photos:  # full-resolution photo on the drone's SD card too, to import after landing
                threading.Thread(target=drone_command, args=("photo",), kwargs={"timeout": 5.0, "slot": slot}, daemon=True).start()
    finally:
        if source:
            source.close()


def _survey_flight_ended(run, how):
    sid = run["route"]["survey"]
    s = mapping.load(MAPS_DIR, sid)
    frames = s.get("frames", 0)
    flights = (s.get("flights") or []) + [{"at": time.time(), "drone": run["drone"], "frames": run.get("frames", frames),
                                            "ended": re.sub(r"^\W+", "", how)[:200]}]
    images = frames + s.get("photos", 0)
    if images >= 5:
        msg = f"{images} images ready. Process them into a 3D map, or fly again to add more."
    elif is_virtual(run["drone"]):
        msg = "Virtual drones have no camera: the flight was a rehearsal and captured no images."
    else:
        msg = f"Only {images} images were captured. Check the drone's video reached this PC, then fly again or import photos."
    mapping.update(MAPS_DIR, sid, status="captured" if images >= 5 else "planned", message=msg, flights=flights[-20:])


class _MapCanceled(Exception):
    pass


def _map_step(sid, **fields):
    """Save progress, unless the map was cancelled (or deleted) meanwhile: then stop the job."""
    with mapping._lock:
        if mapping.load(MAPS_DIR, sid).get("status") == "canceled":
            raise _MapCanceled()
        return mapping.update(MAPS_DIR, sid, **fields)


def _process_map(sid):
    s = mapping.load(MAPS_DIR, sid)
    if s.get("status") not in MAP_BUSY:
        return  # cancelled while it waited in the queue
    base = mapping_engine_url()
    task = s.get("task")
    try:
        _ensure_engine(sid)
        if not (task and s.get("status") in ("processing", "downloading")):
            if task:
                mapping.remove_task(base, task)  # an upload cut short by a restart
                task = None
            files, geo = mapping.image_files(MAPS_DIR, sid)
            _map_step(sid, status="uploading", progress=0, task=None, message=f"Sending {len(files)} images to the mapping engine…")
            task = mapping.submit(base, s["name"], files, geo, s["settings"].get("quality", "balanced"),
                                  progress=lambda a, b: _map_step(sid, message=f"Sending images to the mapping engine: {a} of {b}"))
            _map_step(sid, status="processing", task=task, progress=0, message="Processing started.")
        while True:
            info = mapping.task_info(base, task)
            if info["state"] == "completed":
                break
            if info["state"] in ("failed", "canceled"):
                _map_step(sid)  # cancelled from here: stop quietly
                raise mapping.EngineError(info["error"] or f"Processing {info['state']}.")
            mins = info["seconds"] // 60
            _map_step(sid, progress=round(info["progress"], 1),
                      message=f"Building the 3D map: {int(info['progress'])}% ({mins} min so far)" if info["state"] == "running"
                      else "Waiting for the mapping engine (another map is being processed).")
            time.sleep(MAP_POLL_S)
        _map_step(sid, status="downloading", progress=100, message="Downloading the results…")
        folder = mapping.survey_dir(MAPS_DIR, sid)
        archive = os.path.join(folder, "results.zip")
        mapping.download(base, task, archive)
        found = mapping.extract_results(archive, os.path.join(folder, "result"))
        os.remove(archive)
        if not found["model"] and not found["tiles"]:
            raise mapping.EngineError("The engine finished but made no 3D model or map. Try more images with more overlap.")
        mapping.remove_task(base, task)
        s = mapping.update(MAPS_DIR, sid, status="ready", result=found, task=None, processed_at=time.time(),
                           message="3D map ready." + ("" if found["model"] else " (No 3D model: map view only.)"))
        if telegram_ready():
            send_telegram(f"🗺 3D map “{s['name']}” is ready. Open 3D Maps on the dashboard to see it.")
    except _MapCanceled:
        if task:
            mapping.cancel(base, task)
            mapping.remove_task(base, task)
        mapping.update(MAPS_DIR, sid, task=None)
    except (mapping.EngineError, OSError, ValueError, mapping.zipfile.BadZipFile) as e:
        try:
            _map_step(sid, status="failed", message=f"Processing failed: {e}")
        except _MapCanceled:
            pass
    except KeyError:
        pass  # the map was deleted meanwhile


def _map_worker():
    while True:
        sid = _map_queue.get()
        try:
            _process_map(sid)
        except Exception as e:
            print("3D map processing error:", e)


def start_mapping():
    """Background processing, and maps that were processing when the PC was restarted carry on."""
    threading.Thread(target=_map_worker, daemon=True).start()
    for s in mapping.list_all(MAPS_DIR):
        if s.get("status") in MAP_BUSY:
            _map_queue.put(s["id"])
        elif s.get("status") == "flying":
            mapping.update(MAPS_DIR, s["id"], status="captured" if s.get("frames", 0) + s.get("photos", 0) >= 5 else "planned",
                           message="The flight was interrupted by a restart. Fly again to add more images.")


def _survey_run(sid):
    return next((r for r in list(route_runs.values()) if r["active"] and r["route"].get("survey") == sid), None)


def _map_public(s):
    run = _survey_run(s["id"])
    out = {k: s.get(k) for k in ("id", "name", "created_at", "area", "settings", "status", "message", "frames", "photos",
                                  "progress", "result", "flights", "processed_at")}
    out["plan"] = {k: v for k, v in s["plan"].items() if k != "points"}
    out["points"] = s["plan"]["points"]
    out["bounds"] = mapping.bounds(s["area"])
    if run:
        out.update(status="flying", message=run.get("message", ""), frames=run.get("frames", s.get("frames", 0)), drone=run["drone"])
    return out


def _map_or_404(sid):
    try:
        return mapping.load(MAPS_DIR, sid), None
    except KeyError:
        return None, (jsonify({"ok": False, "error": "No such map."}), 404)


def _map_settings(data):
    return {k: data[k] for k in ("alt", "overlap", "sidelap", "speed", "photos") if k in data}


@app.route("/api/maps", methods=["GET", "POST"])
def api_maps():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        try:
            alt = float(data.get("alt") or 40)
            if not 15 <= alt <= DRONE_LIMITS["max_altitude_m"]:
                raise ValueError(f"Fly between 15 and {DRONE_LIMITS['max_altitude_m']} m.")
            s = mapping.create(MAPS_DIR, data.get("name"), data.get("area"), quality=data.get("quality") or "balanced",
                               **{**_map_settings(data), "alt": alt})
        except (TypeError, ValueError, KeyError) as e:
            return jsonify({"ok": False, "error": str(e) or "Invalid map settings."}), 400
        return jsonify({"ok": True, "map": _map_public(s)})
    return jsonify({"ok": True, "maps": [_map_public(s) for s in mapping.list_all(MAPS_DIR)],
                    "engine": mapping_engine_status(), "allowed": drone_control_allowed(),
                    "drones": [{"slot": d, "label": drone_label(d), "virtual": is_virtual(d)} for d in drone_slots()]})


@app.route("/api/maps/plan", methods=["POST"])
def api_maps_plan():
    """Preview the grid for an area before saving it."""
    data = request.get_json(silent=True) or {}
    try:
        plan = mapping.plan_grid(data.get("area"), **{**{"alt": 40}, **_map_settings(data)})
    except (TypeError, ValueError, KeyError) as e:
        return jsonify({"ok": False, "error": str(e) or "Invalid area."}), 400
    problem = nofly.route_problem(nofly_zones(), plan["points"], False)
    return jsonify({"ok": True, "plan": plan, "warning": problem or (
        f"About {plan['minutes']} minutes of flying: more than one battery. The flight swaps to the backup drone, "
        "or fly the rest after a battery swap." if plan["minutes"] > 18 else "")})


@app.route("/api/maps/<sid>", methods=["GET", "DELETE"])
def api_map(sid):
    s, err = _map_or_404(sid)
    if err:
        return err
    if request.method == "DELETE":
        if _survey_run(sid):
            return jsonify({"ok": False, "error": "The drone is flying this map. Stop the flight first."}), 409
        if s.get("task"):
            mapping.cancel(mapping_engine_url(), s["task"])
            mapping.remove_task(mapping_engine_url(), s["task"])
        mapping.delete(MAPS_DIR, sid)
        return jsonify({"ok": True})
    return jsonify({"ok": True, "map": _map_public(s)})


@app.route("/api/maps/<sid>/fly", methods=["POST"])
def api_map_fly(sid):
    s, err = _map_or_404(sid)
    if err:
        return err
    if s.get("status") in MAP_BUSY:
        return jsonify({"ok": False, "error": "This map is being processed."}), 409
    data = request.get_json(silent=True) or {}
    drone = data.get("drone") if data.get("drone") in drone_slots() else None
    backup = data.get("backup") if data.get("backup") in drone_slots() and data.get("backup") != drone else None
    route = {"survey": sid, "points": s["plan"]["points"], "alt": s["settings"]["alt"], "speed": s["settings"]["speed"],
             "pause": 0, "end": "home", "lost_link": "home", "relay": bool(backup), "swap_at": 25}
    r = fly_route(f"Map: {s['name']}", route, by="3D Maps", drone=drone, backup=backup)
    if r["ok"]:
        mapping.update(MAPS_DIR, sid, status="flying", message="Flying the mapping grid…")
    return jsonify(r), (200 if r["ok"] else 409)


@app.route("/api/maps/<sid>/stop", methods=["POST"])
def api_map_stop(sid):
    run = _survey_run(sid)
    if run is None:
        return jsonify({"ok": False, "error": "This map is not being flown."}), 409
    run["stop"] = True
    drone_command("hover", timeout=5.0, slot=run["drone"])
    return jsonify({"ok": True})


@app.route("/api/maps/<sid>/photos", methods=["POST"])
def api_map_photos(sid):
    """Photos copied from the drone's SD card (full resolution, GPS in each photo)."""
    s, err = _map_or_404(sid)
    if err:
        return err
    if s.get("status") in MAP_BUSY:
        return jsonify({"ok": False, "error": "This map is being processed."}), 409
    added, problems = 0, []
    for f in request.files.getlist("photos"):
        try:
            mapping.add_photo(MAPS_DIR, sid, f.filename, f.read())
            added += 1
        except ValueError as e:
            problems.append(str(e))
    s = mapping.load(MAPS_DIR, sid)
    if added and s["status"] in ("planned", "failed", "canceled", "ready", "captured"):
        images = s.get("frames", 0) + s.get("photos", 0)
        mapping.update(MAPS_DIR, sid, status="captured" if images >= 5 else "planned",
                       message=f"{images} images ready. Process them into a 3D map." if images >= 5 else f"{images} images so far (5 needed).")
    return jsonify({"ok": added > 0 or not problems, "added": added, "photos": s.get("photos", 0), "errors": problems[:5]})


@app.route("/api/maps/<sid>/process", methods=["POST"])
def api_map_process(sid):
    s, err = _map_or_404(sid)
    if err:
        return err
    if s.get("status") in MAP_BUSY or _survey_run(sid):
        return jsonify({"ok": False, "error": "This map is already flying or processing."}), 409
    files, _ = mapping.image_files(MAPS_DIR, sid)
    if len(files) < 5:
        return jsonify({"ok": False, "error": f"A 3D map needs at least 5 images; this one has {len(files)}."}), 409
    mapping.update(MAPS_DIR, sid, status="queued", progress=0, task=None, message="Waiting to be processed…")
    _map_queue.put(sid)
    return jsonify({"ok": True})


@app.route("/api/maps/<sid>/cancel", methods=["POST"])
def api_map_cancel(sid):
    s, err = _map_or_404(sid)
    if err:
        return err
    if s.get("status") not in MAP_BUSY:
        return jsonify({"ok": False, "error": "This map is not being processed."}), 409
    mapping.update(MAPS_DIR, sid, status="canceled", message="Processing cancelled.")
    if s.get("task"):
        mapping.cancel(mapping_engine_url(), s["task"])
    return jsonify({"ok": True})


@app.route("/api/maps/engine", methods=["GET", "POST"])
def api_map_engine():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if "url" in data:
            url = str(data.get("url") or "").strip().rstrip("/")
            if url and not re.match(r"^https?://[\w.\-]+(:\d+)?$", url):
                return jsonify({"ok": False, "error": "Enter the engine address like http://192.168.1.20:3000"}), 400
            save_local_settings({"mapping_engine_url": url})
        if data.get("start"):
            if mapping_engine_url() != mapping.DEFAULT_ENGINE_URL:
                return jsonify({"ok": False, "error": "The engine is on another computer: start it there."}), 409
            if not _map_engine["starting"]:
                threading.Thread(target=start_mapping_engine, daemon=True).start()
    return jsonify({"ok": True, "engine": mapping_engine_status(fresh=True)})


def _map_result_dir(sid, *sub):
    return os.path.join(mapping.survey_dir(MAPS_DIR, sid), "result", *sub)


@app.route("/maps/<sid>/model/<path:filename>")
def map_model_file(sid, filename):
    try:
        return send_from_directory(_map_result_dir(sid, "model"), filename, max_age=3600)
    except KeyError:
        return Response(status=404)


@app.route("/maps/<sid>/tiles/<int:z>/<int:x>/<int:y>.png")
def map_ortho_tile(sid, z, x, y):
    # gdal2tiles numbers rows from the south (TMS); the page's Leaflet layer is set to match.
    try:
        folder = _map_result_dir(sid, "tiles", str(z), str(x))
    except KeyError:
        return Response(status=404)
    if not os.path.exists(os.path.join(folder, f"{y}.png")):
        return Response(status=404)
    return send_from_directory(folder, f"{y}.png", mimetype="image/png", max_age=86400)


@app.route("/maps/<sid>/report.pdf")
def map_report(sid):
    try:
        return send_from_directory(_map_result_dir(sid), "report.pdf", mimetype="application/pdf")
    except KeyError:
        return Response(status=404)


@app.route("/vendor/three/<path:filename>")
def vendor_three(filename):
    mime = "text/javascript" if filename.endswith(".js") else None
    return send_from_directory(os.path.join(VENDOR_DIR, "three"), filename, mimetype=mime, max_age=7 * 86400)


@app.route("/maps")
def maps_page():
    return Response(MAPS_PAGE, mimetype="text/html")


@app.route("/maps/<sid>/3d")
def map_viewer_page(sid):
    s, err = _map_or_404(sid)
    if err or not (s.get("result") or {}).get("model"):
        return Response(hud_page("3D map", '<main class="hud-main"><h1 class="page-title">No 3D model yet</h1>'
                                           '<a class="hud-btn" href="/maps">Back to 3D Maps</a></main>', active="maps"),
                        status=404, mimetype="text/html")
    page = MAP_VIEWER_PAGE.replace("__MAP_ID__", sid).replace("__MODEL__", urllib.parse.quote(s["result"]["model"]))
    return Response(page.replace("__MAP_NAME__", html_escape(s["name"])), mimetype="text/html")


MAPS_PAGE = hud_page("3D Maps", pages.maps.BODY, active="maps")
MAP_VIEWER_PAGE = hud_page("3D map", pages.maps.VIEWER, active="maps", head=pages.maps.VIEWER_HEAD)


# ---------- flight safety: weather, crewed aircraft, official airspace, radio coverage, shortest routes ----------
SAFETY_DATA = os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER)
SAFETY_FILE = os.path.join(SAFETY_DATA, "flight_safety.json")
AIRPORTS_FILE = os.path.join(SAFETY_DATA, "airports.csv")  # OurAirports, kept for offline re-imports
AIRPORTS_REFRESH_DAYS = 90
TRAFFIC_STALE_S = 60


def load_safety():
    try:
        with open(SAFETY_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    site = raw.get("site")
    return {"site": {"lat": float(site["lat"]), "lon": float(site["lon"])} if isinstance(site, dict) and "lat" in site else None,
            "weather": weather.clean_settings(raw.get("weather")), "traffic": airtraffic.clean_settings(raw.get("traffic")),
            "rf": rf.clean_settings(raw.get("rf")),
            "airports": {"within_km": max(5.0, min(100.0, float((raw.get("airports") or {}).get("within_km") or 30))),
                         "radius_m": {k: float(v) for k, v in ((raw.get("airports") or {}).get("radius_m") or {}).items()
                                      if k in airspace.RADIUS_M and 200 <= float(v) <= 20000}}}


def save_safety(update):
    s = load_safety()
    for k in ("weather", "traffic", "rf", "airports"):
        if isinstance(update.get(k), dict):
            s[k] = {**s[k], **update[k]}
    if "site" in update:
        site = update["site"]
        s["site"] = dict(zip(("lat", "lon"), _latlon(site["lat"], site["lon"]))) if site else None
    s = {**s, "weather": weather.clean_settings(s["weather"]), "traffic": airtraffic.clean_settings(s["traffic"]),
         "rf": rf.clean_settings(s["rf"])}
    tmp = SAFETY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    _replace_file(tmp, SAFETY_FILE)
    return load_safety()


def _site_location():
    """Where the drones fly: a drone's home point, else the site position set on Flight Safety, else a camera."""
    for slot in drone_slots():
        tel = get_link(slot)["telemetry"]
        if link_fresh(slot, 10) and (tel.get("home_lat") or tel.get("lat")):
            return (tel.get("home_lat") or tel["lat"], tel.get("home_lon") or tel["lon"]), drone_label(slot)
    site = load_safety()["site"]
    if site:
        return (site["lat"], site["lon"]), "site position"
    locs = list(load_response_settings()["camera_locations"].values())
    if locs:
        return (locs[0]["lat"], locs[0]["lon"]), "camera location"
    pins = list(load_drone_pins().values())
    if pins:
        return (pins[0]["lat"], pins[0]["lon"]), "pinned drone"
    return None, ""


def _weather_fetch(lat, lon):
    return weather.fetch(lat, lon)


weather_cache = weather.Cache(lambda lat, lon: _weather_fetch(lat, lon))


def _elevation_fetch(cells):
    return rf.Elevation._fetch(cells)


elevation = rf.Elevation(os.path.join(SAFETY_DATA, "elevation_cache.json"), fetcher=lambda cells: _elevation_fetch(cells))
_site_elev = {}


def site_elevation_m(loc):
    """Ground height at the site (m above sea), for aircraft heights; 0 while unknown (retried every 10 minutes)."""
    key = (round(loc[0], 3), round(loc[1], 3))
    hit = _site_elev.get(key)
    if hit and (hit[0] is not None or time.time() - hit[1] < 600):
        return hit[0] or 0.0
    hs = elevation.heights([loc])
    _site_elev[key] = (hs[0] if hs else None, time.time())
    return hs[0] if hs else 0.0


def weather_status(loc=None):
    s = load_safety()["weather"]
    loc = loc or _site_location()[0]
    if not s["enabled"]:
        return {"enabled": False, "reading": None, "issues": [], "error": ""}
    if not loc:
        return {"enabled": True, "reading": None, "issues": [], "error": "No site position yet: connect a drone or set the site on Flight Safety."}
    reading, err, at = weather_cache.get(loc[0], loc[1])
    return {"enabled": True, "reading": reading, "at": at, "error": err, "mode": s["mode"],
            "issues": weather.assess(reading, s) if reading else []}


traffic_state = {"ok": False, "error": "Not checked yet.", "aircraft": [], "threats": [], "at": 0.0, "centre": None, "actions": []}
_traffic_alerted = {}


def _traffic_fetch(settings, lat, lon):
    return airtraffic.fetch(settings, lat, lon)


def flight_conditions(loc=None, ignore_weather=False):
    """(problem that blocks automatic flights or '' , warnings) from the weather and air traffic.
    ignore_weather: the user chose to fly anyway; a weather problem becomes a warning (air traffic still blocks)."""
    s = load_safety()
    problems, warnings = [], []
    w = weather_status(loc)
    wx = warnings if ignore_weather else problems
    if w["enabled"]:
        if w["reading"] and w["issues"]:
            (wx if s["weather"]["mode"] == "block" else warnings).append("Weather: " + ", ".join(w["issues"]) + ".")
        elif not w["reading"] and s["weather"]["unknown"] == "block":
            wx.append("The weather is unknown (no internet?) and Flight Safety requires a forecast to fly.")
    t = s["traffic"]
    if t["enabled"]:
        fresh = traffic_state["ok"] and time.time() - traffic_state["at"] < TRAFFIC_STALE_S
        if fresh and traffic_state["threats"]:
            text = "Crewed aircraft nearby: " + airtraffic.describe(traffic_state["threats"][0]) + ". Wait until it has passed."
            (problems if t["block_takeoff"] else warnings).append(text)
        elif not fresh and t["unknown"] == "block":
            problems.append("Air traffic is unknown (no ADS-B data) and Flight Safety requires it to fly.")
    return " ".join(problems), warnings


def _traffic_respond(threats, settings):
    """A crewed aircraft is close and low: tell everyone and get the flying drones out of its way."""
    flying = [d for d in drone_slots() if link_fresh(d, 5) and get_link(d)["telemetry"].get("flying")]
    docks_out = [sn for sn in dock_store.docks() if (dock_hub.mission(sn) or {}).get("active")
                 and (dock_hub.mission(sn) or {}).get("status") != "returning"]
    new = [a for a in threats if time.time() - _traffic_alerted.get(a["hex"] or a["call"], 0) > 600]
    if not (flying or docks_out) or not new:
        return
    for a in new:
        _traffic_alerted[a["hex"] or a["call"]] = time.time()
    act = settings["action"]
    what = {"warn": "", "descend": "Drones are descending to 15 m and hovering.", "land": "Drones are landing.",
            "home": "Drones are returning home."}[act]
    for slot in flying:
        _drone_event(f"✈ Crewed aircraft nearby: {airtraffic.describe(new[0])}", slot)
        if act == "warn":
            continue
        run = run_of(slot)
        if run:
            run["stop"] = True
            wait_until_s = time.time() + 5
            while run["active"] and time.time() < wait_until_s:
                time.sleep(0.2)
        if drone_response["active"] and drone_response.get("drone") == slot:
            drone_response.update(active=False, phase="", routing=False, message="Stopped: crewed aircraft nearby")
        tel = get_link(slot)["telemetry"]
        if act == "descend" and tel.get("lat"):
            drone_command("goto", {"lat": tel["lat"], "lon": tel["lon"], "alt": 15, "speed": 3, "arrive": "hover"}, timeout=8.0, slot=slot)
        elif act == "land":
            drone_command("land", timeout=8.0, slot=slot)
        elif act == "home":
            _go_home_safe(slot, "crewed aircraft nearby")
    if act != "warn":  # a dock's drone flying a mission: always back to its dock (it can't hold a hover there)
        for sn in docks_out:
            ok, msg = dock_hub.return_home(sn)
            audit_record("dock: return to dock", target=sn, detail={"why": "crewed aircraft nearby"}, result="ok" if ok else "failed")
    traffic_state["actions"] = (traffic_state["actions"] + [{"at": time.time(), "text": airtraffic.describe(new[0]), "action": act}])[-10:]
    if telegram_ready():
        send_telegram(f"✈ Crewed aircraft near the site: {airtraffic.describe(new[0])}. {what}".strip())


def traffic_check_once():
    s = load_safety()["traffic"]
    if not s["enabled"]:
        traffic_state.update(ok=False, error="Air traffic watch is off.", aircraft=[], threats=[], at=time.time())
        return
    loc = _site_location()[0]
    if not loc:
        traffic_state.update(ok=False, error="No site position yet.", aircraft=[], threats=[], at=time.time())
        return
    try:
        data = _traffic_fetch(s, loc[0], loc[1])
        if data is None:
            raise ValueError("no source")
        ac = airtraffic.parse(data, loc[0], loc[1], site_elevation_m(loc), s["watch_km"])
        traffic_state.update(ok=True, error="", aircraft=ac[:60], threats=airtraffic.threats(ac, s), at=time.time(), centre=loc)
    except Exception as e:
        src = "the ADS-B receiver" if s["source"] == "local" else "airplanes.live (no internet?)"
        traffic_state.update(ok=False, error=f"No air traffic data from {src}: {e.__class__.__name__}.", aircraft=[], threats=[],
                             at=time.time(), centre=loc)
        return
    if traffic_state["threats"]:
        _traffic_respond(traffic_state["threats"], s)


def _traffic_worker():
    while True:
        try:
            traffic_check_once()
        except Exception as e:
            print("Air traffic error:", e)
        time.sleep(5 if load_safety()["traffic"]["source"] == "local" else 10)


def _airports_fetch():
    """OurAirports' airports.csv on disk: downloaded when missing or older than 90 days, else the saved copy."""
    fresh = os.path.exists(AIRPORTS_FILE) and time.time() - os.path.getmtime(AIRPORTS_FILE) < AIRPORTS_REFRESH_DAYS * 86400
    if not fresh:
        try:
            with requests.get(airspace.OURAIRPORTS_URL, stream=True, timeout=30) as r:
                r.raise_for_status()
                with open(AIRPORTS_FILE + ".part", "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            _replace_file(AIRPORTS_FILE + ".part", AIRPORTS_FILE)
        except Exception:
            if not os.path.exists(AIRPORTS_FILE):
                raise ValueError("Could not download the airport list (no internet?). Import airports.csv from "
                                 "ourairports.com with “Import a file” instead.")
    return AIRPORTS_FILE


def _merge_zones(new, source):
    """Replace the imported zones of this source, keeping the authorised (switched off) setting of ones that stay."""
    zones = nofly.load_zones(NOFLY_FILE)
    old = {z["id"]: z for z in zones if z.get("source") == source}
    keep = [z for z in zones if z.get("source") != source]
    for z in new:
        if z["id"] in old:
            z["enabled"] = old[z["id"]].get("enabled", True)
    zones = keep + [nofly.clean_zone(z) for z in new]
    nofly.save_zones(NOFLY_FILE, zones)
    loc = _site_location()[0]
    inside = [z["name"] for z in new if z.get("enabled", True) and loc and nofly.zone_at([z], loc[0], loc[1])]
    return zones, inside


def _import_note(n, inside, kind):
    msg = f"{n} {kind} zone{'s' if n != 1 else ''} imported."
    if inside:
        msg += f" The site is inside {', '.join(inside[:3])}: flights there are refused until you mark it authorised (only with permission)."
    return msg


@app.route("/api/safety", methods=["GET"])
def api_safety():
    loc, where = _site_location()
    problem, warnings = flight_conditions(loc)
    t = dict(traffic_state)
    t["fresh"] = t["ok"] and time.time() - t["at"] < TRAFFIC_STALE_S
    return jsonify({"ok": True, "settings": load_safety(), "site": {"pos": loc, "from": where}, "weather": weather_status(loc),
                    "traffic": t, "zones": nofly.load_zones(NOFLY_FILE), "conditions": {"problem": problem, "warnings": warnings},
                    "max_distance_m": DRONE_LIMITS["max_distance_m"], "airports_cached": os.path.exists(AIRPORTS_FILE)})


@app.route("/api/safety/settings", methods=["POST"])
def api_safety_settings():
    try:
        s = save_safety(request.get_json(silent=True) or {})
    except (TypeError, ValueError, KeyError) as e:
        return jsonify({"ok": False, "error": str(e) or "Invalid settings."}), 400
    weather_cache.items.clear()
    return jsonify({"ok": True, "settings": s})


@app.route("/api/airspace/airports", methods=["POST"])
def api_airspace_airports():
    """Airports and heliports round the site as no-fly circles (OurAirports)."""
    data = request.get_json(silent=True) or {}
    loc = _site_location()[0]
    if not loc:
        return jsonify({"ok": False, "error": "Set the site position first (or connect a drone)."}), 409
    s = load_safety()["airports"]
    within = max(5.0, min(100.0, float(data.get("within_km") or s["within_km"])))
    try:
        with open(_airports_fetch(), "r", encoding="utf-8-sig", errors="replace") as f:
            found = airspace.airports_near(f, loc[0], loc[1], within)
    except (OSError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    zones, inside = _merge_zones(airspace.airport_zones(found, s["radius_m"]), "airport")
    save_safety({"airports": {"within_km": within}})
    return jsonify({"ok": True, "message": _import_note(len(found), inside, "airport") if found else
                    f"No airports or heliports within {within:g} km.", "zones": zones})


@app.route("/api/airspace/upload", methods=["POST"])
def api_airspace_upload():
    """An airspace GeoJSON (openAIP, the aviation authority) or OurAirports' airports.csv, for sites without internet."""
    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "Choose a file."}), 400
    raw = f.read(60 * 1024 * 1024)
    loc = _site_location()[0]
    try:
        if f.filename.lower().endswith(".csv"):
            if not loc:
                raise ValueError("Set the site position first (or connect a drone).")
            with open(AIRPORTS_FILE + ".tmp", "wb") as out:
                out.write(raw)
            _replace_file(AIRPORTS_FILE + ".tmp", AIRPORTS_FILE)
            s = load_safety()["airports"]
            found = airspace.airports_near(airspace.text_lines(raw), loc[0], loc[1], s["within_km"])
            zones, inside = _merge_zones(airspace.airport_zones(found, s["radius_m"]), "airport")
            return jsonify({"ok": True, "message": _import_note(len(found), inside, "airport"), "zones": zones})
        new, skipped = airspace.geojson_zones(json.loads(raw.decode("utf-8-sig")), loc)
        zones, inside = _merge_zones(new, "airspace")
        note = _import_note(len(new), inside, "airspace") + (f" {skipped} skipped (they start above 500 ft)." if skipped else "")
        return jsonify({"ok": True, "message": note, "zones": zones})
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"ok": False, "error": f"Could not read that file: {e}"}), 400


@app.route("/api/airspace/zone", methods=["POST", "DELETE"])
def api_airspace_zone():
    data = request.get_json(silent=True) or {}
    zones = nofly.load_zones(NOFLY_FILE)
    if request.method == "DELETE":
        source = data.get("source")
        if source not in ("airport", "airspace"):
            return jsonify({"ok": False, "error": "Unknown kind of zone."}), 400
        zones = [z for z in zones if z.get("source") != source]
    else:
        z = next((z for z in zones if z["id"] == data.get("id")), None)
        if not z or not z.get("source"):
            return jsonify({"ok": False, "error": "Only imported airspace can be switched off."}), 404
        z["enabled"] = bool(data.get("enabled"))
    nofly.save_zones(NOFLY_FILE, zones)
    return jsonify({"ok": True, "zones": zones})


@app.route("/api/routes/optimize", methods=["POST"])
def api_routes_optimize():
    """The route's stops in the order that flies the shortest distance (round the no-fly zones)."""
    data = request.get_json(silent=True) or {}
    try:
        stops = _clean_route({"points": data.get("points")})["points"]
    except (TypeError, ValueError, KeyError):
        return jsonify({"ok": False, "error": "Invalid stops."}), 400
    if len(stops) < 3:
        return jsonify({"ok": False, "error": "Add at least 3 stops to reorder."}), 400
    slot = data.get("drone") if data.get("drone") in drone_slots() else None
    tel = get_link(slot)["telemetry"] if slot else {}
    start = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
    start = start if None not in start else None
    order, before, after = nofly.best_order(nofly_zones(), stops, start, bool(data.get("loop")))
    if after == math.inf:
        return jsonify({"ok": False, "error": "Some stops can't be reached round the no-fly zones."}), 409
    return jsonify({"ok": True, "points": [stops[i] for i in order], "order": order, "before_m": round(before),
                    "after_m": round(after), "from_home": bool(start)})


def _rf_controller(s):
    c = s["rf"]["controller"]
    if c:
        return c
    loc = _site_location()[0]
    return {"lat": loc[0], "lon": loc[1]} if loc else None


@app.route("/api/rf/check", methods=["POST"])
def api_rf_check():
    """Expected controller signal at each route stop (and halfway along each leg)."""
    data = request.get_json(silent=True) or {}
    s = load_safety()
    c = _rf_controller(s)
    if not c:
        return jsonify({"ok": False, "error": "Set the controller position on Flight Safety, or connect a drone."}), 409
    try:
        stops = [_latlon(p["lat"], p["lon"]) for p in data.get("points") or []][:mapping.MAX_POINTS]
        alt = max(5.0, min(float(DRONE_LIMITS["max_altitude_m"]), float(data.get("alt") or 30)))
    except (TypeError, ValueError, KeyError):
        return jsonify({"ok": False, "error": "Invalid stops."}), 400
    if not stops:
        return jsonify({"ok": False, "error": "Add stops first."}), 400
    targets = []
    for a, b in zip([None] + stops, stops):
        if a:
            targets.append(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
        targets.append(b)
    results, terrain = rf.check({**s["rf"], "controller": c}, elevation, targets, alt)
    worst = min(results, key=lambda r: r["margin_db"])
    return jsonify({"ok": True, "results": results, "terrain": terrain, "controller": c, "worst": worst,
                    "summary": ("Good signal everywhere on the route." if worst["quality"] == "good" else
                                f"{'Weak' if worst['quality'] == 'weak' else 'Poor'} signal expected {worst['dist_m']} m out "
                                f"({worst['margin_db']:+.0f} dB margin{', hills in the way' if not worst['line_of_sight'] else ''})."
                                ) + ("" if terrain else " Terrain unknown (offline): open ground assumed.")})


@app.route("/api/rf/coverage")
def api_rf_coverage():
    s = load_safety()
    c = _rf_controller(s)
    if not c:
        return jsonify({"ok": False, "error": "Set the controller position first, or connect a drone."}), 409
    alt = max(5.0, min(float(DRONE_LIMITS["max_altitude_m"]), float(request.args.get("alt") or 30)))
    pts = rf.grid((c["lat"], c["lon"]), DRONE_LIMITS["max_distance_m"] or DRONE_PLAN_RADIUS_M)
    results, terrain = rf.check({**s["rf"], "controller": c}, elevation, pts, alt)
    step = 2 * (DRONE_LIMITS["max_distance_m"] or DRONE_PLAN_RADIUS_M) / 12
    return jsonify({"ok": True, "results": results, "terrain": terrain, "controller": c, "cell_m": step, "alt": alt})


# ---------- 4D live: every drone in 3D over the site, in real time (Drone page → map → 4D LIVE) ----------
TRAIL_SECONDS = 900  # the trail shows the last 15 minutes of flying
TRAIL_STEP_M = 2.0
drone_trails = {}  # slot -> [(lat, lon, alt, time)]


def record_trails(now=None):
    """Add each flying drone's position to its trail (called once a second)."""
    now = now or time.time()
    for slot in drone_slots():
        tel = get_link(slot)["telemetry"]
        trail = drone_trails.setdefault(slot, [])
        while trail and now - trail[0][3] > TRAIL_SECONDS:
            trail.pop(0)
        if not link_fresh(slot, 3) or not tel.get("lat") or not (tel.get("flying") or float(tel.get("altitude") or 0) > 0.5):
            continue
        p = (float(tel["lat"]), float(tel["lon"]), float(tel.get("altitude") or 0), now)
        last = trail[-1] if trail else None
        if last and _distance_m(last[0], last[1], p[0], p[1]) < TRAIL_STEP_M and abs(last[2] - p[2]) < 1 and now - last[3] < 10:
            continue
        trail.append(p)


def _trail_worker():
    while True:
        time.sleep(1)
        try:
            record_trails()
        except Exception as e:
            print("Trail error:", e)


def _live_drone(slot):
    link, fresh = get_link(slot), link_fresh(slot, 5)
    tel = link["telemetry"] if fresh else {}
    run = run_of(slot)
    mission = "route" if run else ("response" if drone_response["active"] and drone_response.get("drone") == slot else "")
    trail = drone_trails.get(slot, [])[-400:]
    return {"slot": slot, "label": drone_label(slot), "virtual": is_virtual(slot), "connected": fresh,
            "lat": tel.get("lat"), "lon": tel.get("lon"), "altitude": tel.get("altitude"), "heading": tel.get("heading"),
            "speed": tel.get("speed"), "battery": tel.get("battery"), "flying": bool(tel.get("flying")), "mission": mission,
            "home": {"lat": tel["home_lat"], "lon": tel["home_lon"]} if tel.get("home_lat") else None,
            "trail": [[round(a, 7), round(b, 7), round(c, 1)] for a, b, c, _ in trail],
            "route": {"points": run["route"]["points"], "alt": run["route"]["alt"], "index": run.get("index", 0)} if run else None}


@app.route("/api/live4d")
def api_live4d():
    slot = request.args.get("drone")
    tel = get_link(slot)["telemetry"] if slot in drone_slots() else {}
    centre = (tel.get("home_lat") or tel.get("lat"), tel.get("home_lon") or tel.get("lon"))
    if None in centre:
        centre = _site_location()[0]
    if not centre:
        return jsonify({"ok": False, "error": "No position yet: connect a drone or set the site on Flight safety."}), 409
    t = traffic_state
    fresh = t["ok"] and time.time() - t["at"] < TRAFFIC_STALE_S
    threats = {a["hex"] for a in t["threats"]} if fresh else set()
    maps = []
    for m in mapping.list_all(MAPS_DIR):
        r = m.get("result") or {}
        o = r.get("origin")
        if m.get("status") == "ready" and r.get("model") and o and _distance_m(centre[0], centre[1], o["lat"], o["lon"]) < 3000:
            maps.append({"id": m["id"], "name": m["name"], "model": r["model"], "origin": o})
    return jsonify({"ok": True, "centre": {"lat": centre[0], "lon": centre[1]},
                    "drones": [_live_drone(d) for d in drone_slots() if d not in _sources_over_limit()],
                    "zones": [{"id": z["id"], "name": z["name"], "source": z.get("source", ""), "points": z["points"]} for z in nofly_zones()],
                    "aircraft": [{**{k: a[k] for k in ("hex", "call", "lat", "lon", "height_ft", "track", "dist_m")}, "threat": a["hex"] in threats}
                                 for a in (t["aircraft"] if fresh else [])][:40],
                    "maps": maps[:1],
                    "cameras": [{"name": n, "lat": c["lat"], "lon": c["lon"], "view": c["view"]} for n, c in site_cameras().items()]})


GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
_geocode_cache = {}
_geocode_last = [0.0]
_geocode_lock = threading.Lock()


def _geocode_fetch(q):
    """Places matching q from OpenStreetMap's Nominatim (its rules: at most one request a second, a named app)."""
    with _geocode_lock:
        wait = 1.0 - (time.time() - _geocode_last[0])
        if wait > 0:
            time.sleep(wait)
        _geocode_last[0] = time.time()
    r = requests.get(GEOCODE_URL, params={"q": q, "format": "jsonv2", "limit": 5}, timeout=8,
                     headers={"User-Agent": f"AI-Security-Command-Center/{APP_VERSION}", "Accept-Language": "en"})
    r.raise_for_status()
    return [{"name": str(x.get("display_name") or "")[:160], "lat": float(x["lat"]), "lon": float(x["lon"])} for x in r.json()]


@app.route("/api/geocode")
def api_geocode():
    """Search by address for the maps' search box (cached, so repeated searches stay offline-friendly)."""
    q = " ".join(str(request.args.get("q") or "").split())[:200]
    if len(q) < 3:
        return jsonify({"ok": False, "error": "Type at least 3 letters."}), 400
    key = q.lower()
    if key not in _geocode_cache:
        try:
            _geocode_cache[key] = _geocode_fetch(q)
        except Exception:
            return jsonify({"ok": False, "error": "Address search needs internet. You can type coordinates instead, like 33.89, 35.50."}), 502
        while len(_geocode_cache) > 500:
            _geocode_cache.pop(next(iter(_geocode_cache)))
    return jsonify({"ok": True, "results": _geocode_cache[key]})


@app.route("/mapsearch.js")
def mapsearch_js():
    return Response(pages.mapsearch.JS, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/devicelayer.js")
def devicelayer_js():
    return Response(pages.devicelayer.JS, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/edgemarks.js")
def edgemarks_js():
    return Response(pages.edgemarks.JS, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/live4d.js")
def live4d_js():
    return Response(pages.live4d.JS, mimetype="text/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/maps-embed")
def maps_embed_page():
    """The 3D maps tool inside the Drone page's map panel (3D MAP switch): no top bar; links open full pages."""
    return Response('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<base target="_top"><link rel="stylesheet" href="/hud.css"><style>body{background:#020a10}.hud-main{padding:12px}'
                    '.page-head{display:none}</style></head><body>' + pages.maps.BODY + '</body></html>', mimetype="text/html")


# ---------------- 4D incident replay ----------------
@app.route("/incidents/<int:inc_id>/replay")
def incident_replay_page(inc_id):
    if not premium_allowed("incident_replay"):
        return Response(hud_page("Incident replay", '<main class="hud-main"><h1 class="page-title">4D replay</h1><p class="muted">'
                                 + premium_refused("incident_replay", "4D incident replay") + '</p></main>'), status=403, mimetype="text/html")
    return Response(REPLAY_PAGE, mimetype="text/html")


@app.route("/api/incidents/<int:inc_id>/replay")
def api_incident_replay(inc_id):
    """Everything the replay needs: timeline, pictures, the drone's track, cameras and their views, the site."""
    if not premium_allowed("incident_replay"):
        return jsonify({"ok": False, "error": premium_refused("incident_replay", "4D incident replay")}), 403
    INCIDENTS.close_stale()
    inc = INCIDENTS.get(inc_id)
    if not inc:
        return jsonify({"ok": False, "error": "No such incident."}), 404
    cams = site_cameras()
    track = INCIDENTS.track(inc_id)
    centre = None
    if inc["camera"] in cams:
        centre = (cams[inc["camera"]]["lat"], cams[inc["camera"]]["lon"])
    elif track:
        centre = (track[0]["lat"], track[0]["lon"])
    else:
        centre = _site_location()[0]
    if not centre:
        return jsonify({"ok": False, "error": "This incident's camera has no place on the map, so it can't be shown in 3D. "
                                              "Place the camera on the Drone page."}), 409
    maps = []
    for m in mapping.list_all(MAPS_DIR):
        r = m.get("result") or {}
        o = r.get("origin")
        if m.get("status") == "ready" and r.get("model") and o and _distance_m(centre[0], centre[1], o["lat"], o["lon"]) < 3000:
            maps.append({"id": m["id"], "name": m["name"], "model": r["model"], "origin": o})
    events = [{"t": e["t"], "type": e["type"], "identifier": e.get("identifier") or "",
               "image": "/events/" + os.path.basename(str(e["snapshot"]).replace("\\", "/")) if e.get("snapshot") else ""}
              for e in inc.get("events", [])]
    return jsonify({"ok": True, "centre": {"lat": centre[0], "lon": centre[1]},
                    "incident": {k: inc[k] for k in ("id", "title", "camera", "started", "updated", "level", "severity", "status")},
                    "items": inc["items"], "events": events, "track": track,
                    "cameras": [{"name": n, "lat": c["lat"], "lon": c["lon"], "view": c["view"]} for n, c in cams.items()],
                    "zones": [{"name": z["name"], "source": z.get("source", ""), "points": z["points"]} for z in nofly_zones()],
                    "maps": maps[:1]})


# ---------- Satellite tab (NASA GIBS imagery + FIRMS fire alerts; satellite.py) ----------
SATELLITE_PINS_FILE = os.path.join(DATA_FOLDER, "satellite_pins.json")
FIRMS_KEY_FILE = os.path.join(DATA_FOLDER, "firms_key.json")
WINDY_KEY_FILE = os.path.join(DATA_FOLDER, "windy_key.json")
SATELLITE_PAGE = hud_page("Satellite", pages.satellite.BODY, active="satellite")


@app.route("/satellite")
def satellite_page():
    return Response(SATELLITE_PAGE, mimetype="text/html")


@app.route("/api/satellite/pins", methods=["GET", "POST"])
def api_satellite_pins():
    """GET: the saved pins (and the site, to centre the map). POST (operators, admins): {"pins": [...]} replaces them."""
    if request.method == "POST":
        try:
            pins = satellite_mod.save_pins(SATELLITE_PINS_FILE, (request.get_json(silent=True) or {}).get("pins"))
        except (TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        audit_record("satellite: pins saved", target="satellite", detail={"pins": len(pins)})
        return jsonify({"ok": True, "pins": pins})
    centre = _site_location()[0]
    return jsonify({"ok": True, "pins": satellite_mod.load_pins(SATELLITE_PINS_FILE), "centre": list(centre) if centre else None})


def _firms_get(url, timeout):
    r = requests.get(url, timeout=timeout, headers={"User-Agent": "AI-Security-Command-Center"})
    return r.status_code, r.text


@app.route("/api/satellite/fires")
def api_satellite_fires():
    """Fires (NASA FIRMS) within 50 km of each pin. The key stays on this PC: only whether one is set is sent."""
    key = satellite_mod.load_key(FIRMS_KEY_FILE)
    if not key:
        return jsonify({"ok": True, "key_set": False, "fires": {}, "error": ""})
    pins = satellite_mod.load_pins(SATELLITE_PINS_FILE)
    try:
        days = int(request.args.get("days") or 1)
    except ValueError:
        days = 1
    fires, error = satellite_mod.fires_near(pins, key, days, _firms_get)
    return jsonify({"ok": not error, "key_set": True, "fires": fires, "error": error})


@app.route("/api/satellite/firms-key", methods=["POST"])
def api_satellite_firms_key():
    """Admins: save (or, with an empty key, remove) the NASA FIRMS MAP_KEY."""
    try:
        on = satellite_mod.save_key(FIRMS_KEY_FILE, (request.get_json(silent=True) or {}).get("key"))
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    audit_record("satellite: FIRMS key " + ("saved" if on else "removed"), target="FIRMS")
    return jsonify({"ok": True, "key_set": on})


def _windy_get(url, params, headers, timeout):
    r = requests.get(url, params=params, headers={**headers, "User-Agent": "AI-Security-Command-Center"}, timeout=timeout)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, None


@app.route("/api/satellite/webcams")
def api_satellite_webcams():
    """Public webcams (Windy) in the map area ?bbox=north,east,south,west. The key stays on this PC."""
    key = satellite_mod.load_key(WINDY_KEY_FILE)
    if not key:
        return jsonify({"ok": True, "key_set": False, "webcams": [], "error": ""})
    try:
        bbox = [float(v) for v in str(request.args.get("bbox") or "").split(",")]
        if len(bbox) != 4:
            raise ValueError("Send bbox=north,east,south,west.")
        cams, error = satellite_mod.webcams_in(bbox, key, _windy_get)
    except ValueError as e:
        return jsonify({"ok": False, "key_set": True, "webcams": [], "error": str(e)}), 400
    return jsonify({"ok": not error, "key_set": True, "webcams": cams, "error": error})


@app.route("/api/satellite/windy-key", methods=["POST"])
def api_satellite_windy_key():
    """Admins: save (or, with an empty key, remove) the Windy Webcams API key."""
    try:
        on = satellite_mod.save_key(WINDY_KEY_FILE, (request.get_json(silent=True) or {}).get("key"), what="Windy API key")
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    audit_record("satellite: Windy key " + ("saved" if on else "removed"), target="Windy Webcams")
    return jsonify({"ok": True, "key_set": on})


# ---------- Detector drones tab (dronedetect.py): detectors on the map, YOLO on cameras, drones by position ----------
DETECTORS_FILE = os.path.join(DATA_FOLDER, "drone_detectors.json")
DETECTOR_SETTINGS_FILE = os.path.join(DATA_FOLDER, "drone_detector_settings.json")
DETECTOR_MODEL_FILE = os.path.join(DATA_FOLDER, "drone_detector_model.onnx")
MY_DRONES_FILE = os.path.join(DATA_FOLDER, "my_drones.json")
DETECTOR_PAGE = hud_page("Detector drones", pages.detector.BODY, active="detector")
DETECTOR_CAMERA_EVERY_S = 3      # how often each detector's camera picture is checked by YOLO
DETECTOR_REALERT_S = 60          # the same drone at the same detector alerts again only after this long out of range
DETECTOR_YOLO = dronedetect_mod.Yolo(DETECTOR_MODEL_FILE)
REMOTE_ID = dronedetect_mod.RemoteIdTracks()
SENSORS = dronedetect_mod.SensorHits()  # acoustic and passive RF sensors
SENSOR_OWN_DRONE_DEG = 12  # a sensor hearing a drone in the direction of one of our flying drones is hearing ours
_detector = {"inside": {}, "left": {}, "cam_at": {}, "cam_alert": {}, "last_cam": {}, "events": [], "photos": {}, "alarms": [],
             "sensor_last": {}}
_detector_lock = threading.RLock()


def _detector_cameras():
    return sorted(n for n in _frigate_camera_names() if not _is_drone_name(n))


def my_drones(start=False):
    """This site's drones: {slot: {"since"}}. Made when the first detector is created, from every drone there is then
    (real and virtual; never at program start, when virtual drones may not be back yet). After that a new drone is
    unknown until someone marks it as theirs, and a removed drone leaves the list."""
    with _detector_lock:
        mine = dronedetect_mod.load_mine(MY_DRONES_FILE)
        if mine is None and start:
            mine = dronedetect_mod.save_mine(MY_DRONES_FILE, {s: {"since": time.time()} for s in drone_slots()})
        return mine if mine is not None else {s: {} for s in drone_slots()}  # no list yet: nothing is an intruder


def set_my_drone(slot, mine):
    with _detector_lock:
        if dronedetect_mod.load_mine(MY_DRONES_FILE) is None:
            return {}  # no detectors yet: the list is made with the first one
        m = my_drones()
        if mine:
            m[slot] = {"since": time.time()}
        else:
            m.pop(slot, None)
        dronedetect_mod.save_mine(MY_DRONES_FILE, m)
    return m


def _known_drones():
    """Drones whose position the system knows; those not on the my-drones list are intruders."""
    mine = my_drones()
    out = []
    for slot in drone_slots():
        tel = get_link(slot)["telemetry"]
        if not link_fresh(slot, 5) or tel.get("lat") is None or not tel.get("drone_connected", True):
            continue
        virt = is_virtual(slot)
        out.append({"slot": slot, "label": drone_label(slot), "lat": tel["lat"], "lon": tel["lon"],
                    "alt": round(float(tel.get("altitude") or 0), 1), "flying": bool(tel.get("flying")),
                    "virtual": virt, "mine": slot in mine, "intruder": slot not in mine})
    linked = list(out)
    for r in REMOTE_ID.live():
        slot = "rid:" + r["id"]
        # Our own drones broadcast Remote ID too: one heard right where a linked drone of ours is, is that drone.
        own = next((x for x in linked if x["mine"] and _distance_m(x["lat"], x["lon"], r["lat"], r["lon"]) <= dronedetect_mod.REMOTEID_SAME_DRONE_M), None)
        if own:
            own["remote_id"] = r["id"]
            continue
        x = {"slot": slot, "label": "Remote ID " + r["id"], "lat": r["lat"], "lon": r["lon"], "alt": r.get("alt") or 0,
             "flying": True, "virtual": False, "remote_id": r["id"], "mine": slot in mine, "intruder": slot not in mine,
             "seen_s": round(time.time() - r["seen"]), "speed": r.get("speed"), "heading": r.get("heading")}
        if r.get("op_lat") is not None:
            x["operator"] = {"lat": r["op_lat"], "lon": r["op_lon"]}
        out.append(x)
    # Acoustic / RF sensors: where two sensors' directions cross (or one gives a distance), an estimated drone.
    for n, f in enumerate(_sensor_fixes(), 1):
        if any(x["mine"] and _distance_m(x["lat"], x["lon"], f["lat"], f["lon"]) <= dronedetect_mod.SENSOR_FIX_MERGE_M for x in linked):
            continue  # one of our own flying drones, heard by our sensors
        how = " + ".join("acoustic" if k == "acoustic" else "RF" for k in f["kinds"])
        out.append({"slot": f"fix:{n}", "label": f"Drone located by {how}", "lat": f["lat"], "lon": f["lon"], "alt": 0,
                    "flying": True, "virtual": False, "estimated": True, "mine": False, "intruder": True,
                    "sensors": f["sensors"], "method": f["method"], "confidence": f["confidence"]})
    return out


def _sensor_fixes():
    return dronedetect_mod.locate(SENSORS.live(), dronedetect_mod.load_detectors(DETECTORS_FILE))


def _detector_event(det, kind, text, drone=None, photo=None, extra=None):
    ev = {"id": uuid.uuid4().hex[:12], "at": time.time(), "detector": det["id"], "detector_name": det["name"],
          "kind": kind, "text": text, **({"drone": drone} if drone else {}), **(extra or {}), "photo": bool(photo)}
    with _detector_lock:
        _detector["events"].append(ev)
        del _detector["events"][:-200]
        if photo:
            _detector["photos"][ev["id"]] = photo
            for k in list(_detector["photos"])[:-30]:
                _detector["photos"].pop(k, None)
    if kind in reports_mod.DETECTOR_ALARM_KINDS:  # kept on disk for the reports
        _report_log(DETECTOR_LOG_FILE, {"t": ev["at"], "kind": kind, "text": text, "detector_name": det["name"]})
    if kind in ("position", "camera", "remote_id", "acoustic", "rf"):
        with _detector_lock:
            _detector["alarms"].append({"id": ev["id"], "at": ev["at"], "text": text, "detector": det["name"], "kind": kind,
                                        "photo": bool(photo), "acked": False})
            del _detector["alarms"][:-50]
        try:  # the PC itself: spoken warning and the warning sound, even with no browser open
            speak(f"Warning. Unknown drone detected at {det['name']}.", "drone-detector-" + det["id"])
            warning_sound()
        except Exception as e:
            print("Drone alarm sound error:", e)
    PIPELINE.publish("drone_detected", detector=det["id"], via=kind, text=text)
    audit_record("drone detector: " + kind, target=det["name"], detail={"text": text}, source="system")
    if load_detector_settings()["telegram"] and telegram_ready():
        warn = kind in ("position", "camera", "remote_id", "acoustic", "rf")  # an unknown drone: an intruder warning
        send_telegram("🛸 " + text, photo, warning=warn) if photo else send_telegram("🛸 " + text, warning=warn)
    return ev


def load_detector_settings():
    return dronedetect_mod.load_settings(DETECTOR_SETTINGS_FILE)


def detector_tick(now=None):
    """One look (every 2 s): drones by position in each detector's range, and each detector camera through YOLO."""
    now = now or time.time()
    if not tab_on("drone_detector"):
        return {}
    dets = dronedetect_mod.load_detectors(DETECTORS_FILE)
    cfg = load_detector_settings()
    seen = dronedetect_mod.in_range(dets, _known_drones())
    by_id = {d["id"]: d for d in dets}
    with _detector_lock:
        for did, drones in seen.items():
            for x in drones:
                key = (did, x["slot"])
                first = key not in _detector["inside"]
                _detector["inside"][key] = now
                if x.get("estimated"):
                    continue  # located by sensors: their own alarm went off already
                if first and x["intruder"] and now - _detector["left"].get(key, 0) > DETECTOR_REALERT_S:
                    d = by_id[did]
                    pilot = ""
                    if x.get("operator"):
                        o = x["operator"]
                        pilot = (f" Pilot {round(_distance_m(d['lat'], d['lon'], o['lat'], o['lon']))} m from the detector "
                                 f"at {o['lat']:.5f}, {o['lon']:.5f}.")
                    _detector_event(d, "remote_id" if x.get("remote_id") else "position",
                                    f"{d['name']}: unknown drone ({x['label']}{', virtual' if x['virtual'] else ''}) "
                                    f"{x['distance_m']} m away, bearing {x['bearing']}°, {x['alt']:.0f} m high.{pilot}",
                                    drone={k: x[k] for k in ("slot", "label", "lat", "lon", "alt", "distance_m", "bearing", "virtual", "operator")
                                           if k in x})
        current = {(did, x["slot"]) for did, xs in seen.items() for x in xs}
        for key in [k for k in _detector["inside"] if k not in current]:
            _detector["inside"].pop(key, None)
            _detector["left"][key] = now
    # Acoustic and RF sensors: a sensor that starts hearing a drone (after a quiet minute) raises the alarm, unless the
    # direction it hears points at one of our own flying drones within its range (it's hearing ours).
    fixes, ours = None, None
    for h in SENSORS.live():
        d = by_id.get(h["detector"])
        if not d or not d["enabled"] or not d.get("sensor") or h["confidence"] < cfg["sensor_min_conf"]:
            continue
        if h.get("bearing") is not None:
            if ours is None:
                ours = [x for x in _known_drones() if x["mine"] and x["flying"]]
            if any(_distance_m(d["lat"], d["lon"], x["lat"], x["lon"]) <= d["range_m"]
                   and abs(_wrap180(_bearing_deg(d["lat"], d["lon"], x["lat"], x["lon"]) - h["bearing"])) <= SENSOR_OWN_DRONE_DEG
                   for x in ours):
                continue
        with _detector_lock:
            quiet = now - _detector["sensor_last"].get(d["id"], 0) > DETECTOR_REALERT_S
            _detector["sensor_last"][d["id"]] = now
        if not quiet:
            continue
        if fixes is None:
            fixes = _sensor_fixes()
        _detector_event(d, d["sensor"], _sensor_text(d, h, fixes),
                        extra={"sensor": {k: h.get(k) for k in ("confidence", "bearing", "distance_m", "drone_type", "protocol", "freq_mhz", "rssi_dbm")}})
    # Our drones sent to the unknown drones seen now (automatically, if switched on), following them, and home again.
    intruders = {}
    for did, xs in seen.items():
        for x in xs:
            if x["intruder"] and by_id[did]["enabled"]:
                intruders.setdefault(_intercept_key(x), (x["label"], x["lat"], x["lon"], by_id[did]))
    with _detector_lock:
        for did, at in _detector["cam_alert"].items():
            if now - at <= INTERCEPT_LOST_S and did in by_id and now - _detector["last_cam"].get(did, {}).get("at", 0) < 10 \
                    and _detector["last_cam"].get(did, {}).get("count"):
                d = by_id[did]
                intruders.setdefault("cam:" + did, (f"drone seen by camera {d['camera']}", d["lat"], d["lon"], d))
    try:
        intercept_tick(intruders, now, cfg)
    except Exception as e:
        print("Drone auto-send error:", e)
    if not DETECTOR_YOLO.installed():
        return seen
    for d in dets:
        if not (d["enabled"] and d["camera"]) or now - _detector["cam_at"].get(d["id"], 0) < DETECTOR_CAMERA_EVERY_S:
            continue
        _detector["cam_at"][d["id"]] = now
        jpeg = _camera_snapshot(d["camera"])
        if not jpeg:
            continue
        found = DETECTOR_YOLO.find(jpeg, cfg["classes"], cfg["min_score"])
        with _detector_lock:
            _detector["last_cam"][d["id"]] = {"at": now, "count": len(found), "best": max((f["score"] for f in found), default=0)}
        if found and now - _detector["cam_alert"].get(d["id"], 0) > DETECTOR_REALERT_S:
            _detector["cam_alert"][d["id"]] = now
            best = max(found, key=lambda f: f["score"])
            _detector_event(d, "camera", f"{d['name']}: camera {d['camera']} sees {len(found)} drone{'s' if len(found) > 1 else ''} "
                            f"(YOLO {best['score']:.0%}), within about {d['range_m']} m.", photo=jpeg,
                            extra={"boxes": found[:10], "camera": d["camera"]})
            if cfg["intercept_auto"]:  # its position isn't known: our drones go to the detector and look from there
                intercept_start("cam:" + d["id"], f"drone seen by camera {d['camera']}", d["lat"], d["lon"], by="auto-send", det=d)
    return seen


# ---------- Send our drones to an unknown drone (Detector drones → "Send drones to an unknown drone") ----------
# The chosen drones (or, with none chosen, the nearest ready drone) fly to the unknown drone, hold a set distance from it
# on their own side, at a set height, and follow it while it moves. They go home when it hasn't been seen for a minute,
# after 15 minutes, or when someone presses Recall. Automatic when switched on; "Send drones now" sends them by hand.
INTERCEPT_LOST_S = 60         # the unknown drone not seen for this long: our drones go home
INTERCEPT_MAX_S = 900         # never longer than this
INTERCEPT_FOLLOW_M = 40       # the unknown drone moved this far: our drones move with it…
INTERCEPT_FOLLOW_EVERY_S = 10  # …at most this often
INTERCEPT_STACK_M = 5         # each further drone flies this much higher, so ours keep apart
INTERCEPT_RETRY_S = 30        # no drone could go: try again after this long
INTERCEPT_SAME_FIX_M = 150    # a sensor fix this close to the one being watched is the same drone
INTERCEPT_ROUTE = "Watch "    # route name prefix of these flights
_intercept = {}               # target key -> {"label", "lat", "lon", "drones": {slot: {...}}, "started", "seen", "by", "tried"}
_intercept_lock = threading.RLock()


def _intercept_candidates(cfg, exclude=()):
    """The drones that may be sent, in the order to try, and whether they were chosen in the settings."""
    mine = my_drones()
    busy = {s for t in _intercept.values() for s in t["drones"]}
    chosen = [s for s in cfg["intercept_drones"] if s in drone_slots()]
    pool = chosen or [s for s in drone_slots() if s in mine and (not is_virtual(s) or _virtual_cfg.get("demo_auto"))]
    return [s for s in pool if s not in busy and s not in exclude and s in mine and s not in _sources_over_limit()], bool(chosen)


def _standoff(t, slot, cfg):
    """Where our drone holds: the set distance from the unknown drone, on the side our drone comes from."""
    tel = get_link(slot)["telemetry"]
    if tel.get("lat") is None:
        return {"lat": t["lat"] + cfg["intercept_standoff_m"] / 111320.0, "lon": t["lon"]}
    dist = _distance_m(t["lat"], t["lon"], tel["lat"], tel["lon"])
    if dist <= cfg["intercept_standoff_m"]:
        return {"lat": tel["lat"], "lon": tel["lon"]}
    b = _bearing_deg(t["lat"], t["lon"], tel["lat"], tel["lon"])
    lat, lon = dronedetect_mod._offset(t["lat"], t["lon"], b, cfg["intercept_standoff_m"])
    return {"lat": round(lat, 7), "lon": round(lon, 7)}


def _intercept_fly(t, slot, n, cfg, by):
    pt = _standoff(t, slot, cfg)
    alt = min(float(DRONE_LIMITS["max_altitude_m"]), float(cfg["intercept_alt_m"]) + n * INTERCEPT_STACK_M)
    r = fly_route(INTERCEPT_ROUTE + t["label"], {"points": [pt], "alt": alt, "speed": load_response_settings()["speed_ms"],
                                                  "pause": 0, "end": "hover", "loop": False, "lost_link": "home"},
                  by=by, drone=slot, oneoff=True)
    if r.get("ok"):
        t["drones"][slot] = {"lat": t["lat"], "lon": t["lon"], "at": time.time(), "alt": alt}
    return r


def intercept_start(key, label, lat, lon, by="auto", det=None):
    """Send our drones to the unknown drone `key` at lat, lon. Returns a message for the operator."""
    cfg = load_detector_settings()
    with _intercept_lock:
        t = _intercept.get(key)
        if t and t["drones"]:
            t.update(lat=lat, lon=lon, seen=time.time())
            return f"Already watching {label} with {', '.join(drone_label(s) for s in t['drones'])}."
        t = t or {"label": label, "lat": lat, "lon": lon, "drones": {}, "started": time.time(), "seen": time.time(), "by": by}
        t.update(lat=lat, lon=lon, seen=time.time(), tried=time.time())
        cands, chosen = _intercept_candidates(cfg, exclude={key})
        cands.sort(key=lambda s: _distance_m(lat, lon, get_link(s)["telemetry"].get("lat") or 90, get_link(s)["telemetry"].get("lon") or 0))
        errors = []
        for s in cands:
            r = _intercept_fly(t, s, len(t["drones"]), cfg, by)
            if not r.get("ok"):
                errors.append(f"{drone_label(s)}: {r.get('error')}")
            elif not chosen:
                break  # none chosen in the settings: the nearest ready drone is enough
        _intercept[key] = t
    if not t["drones"]:
        msg = f"No drone could be sent to {label}" + (": " + "; ".join(errors[:3]) if errors else ": no drone of yours is free.")
    else:
        names = ", ".join(drone_label(s) for s in t["drones"])
        msg = f"{names} {'is' if len(t['drones']) == 1 else 'are'} flying to watch {label}, holding {cfg['intercept_standoff_m']} m from it."
        for s in t["drones"]:
            _drone_event(f"Sent to watch {label} ({by})", s)
    if det:
        _detector_event(det, "intercept", f"{det['name']}: {msg}")
    else:
        audit_record("drone detector: drones sent", target=label, detail={"message": msg, "by": by})
    return msg


def intercept_release(key, why):
    with _intercept_lock:
        t = _intercept.pop(key, None)
    if not t:
        return
    for s in t["drones"]:
        run = run_of(s)
        if run is not None and str(run.get("name", "")).startswith(INTERCEPT_ROUTE):
            run["stop_home"] = True  # the route thread sends it home as it stops
            run["stop"] = True
        else:
            _go_home_safe(s, f"stopped watching {t['label']}")
        _drone_event(f"Returning home: stopped watching {t['label']} ({why})", s)
    if t["drones"]:
        audit_record("drone detector: drones recalled", target=t["label"], detail={"why": why}, source="system")
        if load_detector_settings()["telegram"] and telegram_ready():
            send_telegram(f"🏠 {', '.join(drone_label(s) for s in t['drones'])} returning home: {why}.")


def _intercept_key(x):
    """A stable key for an unknown drone: sensor fixes are renumbered every look, so match them by place."""
    if not str(x["slot"]).startswith("fix:"):
        return x["slot"]
    with _intercept_lock:
        for k, t in _intercept.items():
            if k.startswith("fix@") and _distance_m(t["lat"], t["lon"], x["lat"], x["lon"]) <= INTERCEPT_SAME_FIX_M:
                return k
    return f"fix@{time.time():.3f}"


def intercept_tick(intruders, now, cfg):
    """intruders: {key: (label, lat, lon, detector)} seen now. Start (if automatic), follow and release."""
    for key, (label, lat, lon, det) in intruders.items():
        with _intercept_lock:
            t = _intercept.get(key)
            if t:
                t.update(lat=lat, lon=lon, seen=now)
        if cfg["intercept_auto"] and (not t or (not t["drones"] and now - t.get("tried", 0) > INTERCEPT_RETRY_S)):
            intercept_start(key, label, lat, lon, by="auto-send", det=det)
    with _intercept_lock:
        items = list(_intercept.items())
    for key, t in items:
        if not t["drones"]:
            if key not in intruders and now - t["seen"] > INTERCEPT_LOST_S:
                with _intercept_lock:
                    _intercept.pop(key, None)
            continue
        if now - t["seen"] > INTERCEPT_LOST_S:
            intercept_release(key, f"{t['label']} not seen for {INTERCEPT_LOST_S} s")
            continue
        if now - t["started"] > INTERCEPT_MAX_S:
            intercept_release(key, f"watched for {INTERCEPT_MAX_S // 60} minutes")
            continue
        for n, (s, sent) in enumerate(list(t["drones"].items())):
            if _distance_m(sent["lat"], sent["lon"], t["lat"], t["lon"]) < INTERCEPT_FOLLOW_M or now - sent["at"] < INTERCEPT_FOLLOW_EVERY_S:
                continue
            run = run_of(s)
            if run is not None:
                if str(run.get("name", "")).startswith(INTERCEPT_ROUTE):
                    run["stop"] = True  # it hovers; it flies to the new place on the next look
                continue
            with _intercept_lock:
                t["drones"].pop(s, None)
            r = _intercept_fly(t, s, n, cfg, "follow")
            if r.get("ok"):
                _drone_event(f"Following {t['label']}: it moved", s)
            else:
                _drone_event(f"Can't follow {t['label']}: {r.get('error')}", s)
                t["drones"][s] = {**sent, "at": now}  # still ours to bring home; try again later


def intercept_status():
    now = time.time()
    with _intercept_lock:
        items = [(k, dict(t), list(t["drones"])) for k, t in _intercept.items() if t["drones"]]
    out = []
    for k, t, slots in items:
        drones = []
        for s in slots:
            tel = get_link(s)["telemetry"]
            live = link_fresh(s, 5) and tel.get("lat") is not None
            drones.append({"slot": s, "label": drone_label(s), "lat": tel.get("lat") if live else None,
                           "lon": tel.get("lon") if live else None, "alt": tel.get("altitude") if live else None,
                           # how far our drone still is from the unknown drone (straight line, metres)
                           "distance_m": round(_distance_m(tel["lat"], tel["lon"], t["lat"], t["lon"])) if live else None})
        out.append({"target": k, "label": t["label"], "lat": t["lat"], "lon": t["lon"], "by": t["by"], "drones": drones,
                    "for_s": round(now - t["started"]), "seen_s": round(now - t["seen"])})
    return out


def _sensor_text(d, h, fixes):
    """The alarm sentence for a sensor that hears a drone."""
    what = "acoustic sensor hears a drone" if d["sensor"] == "acoustic" else "RF sensor picks up a drone's radio"
    extra = [h["drone_type"]] if h.get("drone_type") else []
    if d["sensor"] == "rf":
        if h.get("protocol"):
            extra.append(h["protocol"])
        if h.get("freq_mhz"):
            extra.append(f"{h['freq_mhz'] / 1000:.2f} GHz" if h["freq_mhz"] >= 1000 else f"{h['freq_mhz']:.0f} MHz")
        if h.get("rssi_dbm") is not None:
            extra.append(f"{h['rssi_dbm']:.0f} dBm")
    extra.append(f"confidence {h['confidence']:.0%}")
    text = f"{d['name']}: {what} ({', '.join(extra)})"
    if h.get("bearing") is not None:
        text += f", from bearing {h['bearing']:.0f}°" + (f", about {h['distance_m']} m away" if h.get("distance_m") else "")
    text += "."
    fix = next((f for f in fixes if d["name"] in f["sensors"]), None)
    if fix:
        text += f" Located at {fix['lat']:.5f}, {fix['lon']:.5f}" + (
            f", where {' and '.join(fix['sensors'])} cross." if fix["method"] == "cross" else ".")
    return text


def _detector_worker():
    while True:
        time.sleep(2)
        try:
            detector_tick()
        except Exception as e:
            print("Drone detector error:", e)


# ---------- Visible weapon detection: separate local model, human review only ----------
WEAPON_MODEL = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
                            "models", "weapon_yolox.onnx")
WEAPON_SETTINGS = os.path.join(DATA_FOLDER, "weapon_detector_settings.json")


def _weapon_cameras():
    names = _frigate_camera_names()
    over = _sources_over_limit(names)
    return sorted(n for n in names if not _is_drone_name(n) and not _is_dock_name(n) and n not in over)


def _weapon_snapshot(camera):
    try:
        response = requests.get(f"{FRIGATE_API_URL}/api/{camera}/latest.jpg",
                                params={"bbox": 0, "h": 720}, timeout=4)
        if response.ok and response.content[:2] == b"\xff\xd8":
            return response.content
    except requests.RequestException:
        pass
    return None


def _weapon_alert(camera, detections, jpeg):
    """Persist annotated evidence and an incident for operator review. Never dispatch automatically."""
    now = time.time()
    score = max(d["score"] for d in detections)
    text = f"Possible visible weapon ({score:.0%} confidence). Human review required."
    os.makedirs(EVENT_FOLDER, exist_ok=True)
    path = os.path.join(EVENT_FOLDER, f"weapon_{uuid.uuid4().hex}.jpg")
    with open(path, "wb") as f:
        f.write(weapon_detector_mod.annotate(jpeg, detections))
    incident = INCIDENTS.add(camera, now, "weapon", text, 2, {"snapshot": path, "confidence": score,
                                                                   "detections": detections})
    STORE.add_event(weapon_detector_mod.EVENT_TYPE, "Human review required", f"{score:.0%}", camera,
                    path, t=now, incident=incident)
    audit_record("weapon detector: suspected weapon", target=camera,
                 detail={"confidence": score, "incident": incident}, source="system")
    speak(f"Possible weapon on camera {camera}. Review the detection.", "weapon-review-" + camera)


WEAPON_MONITOR = weapon_detector_mod.WeaponMonitor(
    WEAPON_SETTINGS, weapon_detector_mod.WeaponModel(WEAPON_MODEL),
    _weapon_snapshot, _weapon_cameras, _weapon_alert)


def _weapon_worker():
    while True:
        try:
            WEAPON_MONITOR.tick()
        except Exception as exc:
            print("Weapon detector error:", exc)
        time.sleep(2)


@app.route("/weapon-detector")
def weapon_detector_page():
    return Response(hud_page("Weapons", pages.weapons.BODY, active="weapons"), mimetype="text/html")


@app.route("/api/weapons")
def api_weapons():
    user = getattr(g, "user", None)
    rows = STORE.q("SELECT id FROM events WHERE type=? ORDER BY t DESC, id DESC LIMIT 30",
                   (weapon_detector_mod.EVENT_TYPE,))
    events = []
    for row in rows:
        event = STORE.event(row["id"])
        if event is None:
            continue
        incident = INCIDENTS.get(event["incident"]) if event["incident"] else None
        event["review_status"] = incident.get("status", "") if incident else ""
        event["photo"] = "/events/" + os.path.basename(event["Snapshot"]) if event["Snapshot"] else ""
        events.append(event)
    return jsonify({"ok": True, **WEAPON_MONITOR.status(), "events": events,
                    "can_manage": user is None or user.get("role") == "admin",
                    "can_review": user is None or user.get("role") in ("admin", "operator")})


@app.route("/api/weapons/laptop-test", methods=["POST"])
def api_weapons_laptop_test():
    user = getattr(g, "user", None)
    if user is not None and user.get("role") not in ("admin", "operator"):
        return jsonify(ok=False, error="Camera testing requires an admin or operator."), 403
    if not WEAPON_MONITOR.status()["enabled"]:
        return jsonify(ok=False, error="Weapon detection is disabled."), 409
    if request.mimetype != "image/jpeg" or not request.content_length or request.content_length > 2_000_000:
        return jsonify(ok=False, error="Expected a JPEG frame under 2 MB."), 400
    jpeg = request.get_data()
    if not jpeg.startswith(b"\xff\xd8"):
        return jsonify(ok=False, error="Invalid JPEG frame."), 400
    model = WEAPON_MONITOR.model
    detections = model.find(jpeg)
    status = model.status()
    if not status["loaded"] or status["error"]:
        return jsonify(ok=False, error="Weapon model unavailable: " + status["error"]), 503
    if not WEAPON_MONITOR.status()["enabled"]:
        return jsonify(ok=False, error="Weapon detection is disabled."), 409
    return jsonify(ok=True, detections=detections)


@app.route("/api/weapons/settings", methods=["POST"])
def api_weapons_settings():
    user = getattr(g, "user", None)
    if user is not None and user.get("role") != "admin":
        return jsonify({"ok": False, "error": "Only an admin can change weapon detection."}), 403
    data = request.get_json(silent=True) or {}
    try:
        WEAPON_MONITOR.set_enabled(data.get("enabled") if isinstance(data, dict) else None)
    except (ValueError, OSError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit_record("weapon detector: settings", target="weapons", detail={"enabled": data["enabled"]})
    return jsonify({"ok": True, **WEAPON_MONITOR.status()})


@app.route("/drone-detector")
def drone_detector_page():
    return Response(DETECTOR_PAGE, mimetype="text/html")


@app.route("/api/detector")
def api_detector():
    """Detectors, what each sees now, the latest detections, the cameras and the YOLO model's state."""
    dets = dronedetect_mod.load_detectors(DETECTORS_FILE)
    cfg = load_detector_settings()
    drones = _known_drones()
    seen = dronedetect_mod.in_range(dets, drones)
    with _detector_lock:
        events = list(reversed(_detector["events"][-50:]))
        last_cam = dict(_detector["last_cam"])
    DETECTOR_YOLO._load() if DETECTOR_YOLO.installed() else None
    centre = _site_location()[0]
    mine = my_drones()
    fleet = [{"slot": s_, "label": drone_label(s_), "virtual": is_virtual(s_), "mine": s_ in mine} for s_ in drone_slots()]
    fleet += [{"slot": x["slot"], "label": x["label"], "virtual": False, "remote_id": x["remote_id"], "mine": x["mine"]}
              for x in drones if str(x["slot"]).startswith("rid:")]
    cfg = {k: v for k, v in cfg.items() if k != "remoteid_token"}  # the receivers' token: admins, /api/detector/remoteid-config
    return jsonify({"ok": True, "detectors": dets, "settings": cfg, "drones": drones, "seen": seen, "events": events, "fleet": fleet,
                    "camera_checks": last_cam, "cameras": _detector_cameras(), "centre": list(centre) if centre else None,
                    "remote_id": {**REMOTE_ID.status(), "udp": _remoteid_udp["bound"], "udp_error": _remoteid_udp["error"]},
                    "sensors": {**SENSORS.status(), "hits": SENSORS.live()},
                    "intercept": intercept_status(),
                    "model": {"installed": DETECTOR_YOLO.installed(), "error": DETECTOR_YOLO.error if DETECTOR_YOLO.installed() else "",
                              "size_mb": round(os.path.getsize(DETECTOR_MODEL_FILE) / 1e6, 1) if DETECTOR_YOLO.installed() else 0}})


@app.route("/api/detector/sites", methods=["POST"])
def api_detector_sites():
    """Operators, admins: {"detectors": [...]} replaces the detectors."""
    try:
        dets = dronedetect_mod.save_detectors(DETECTORS_FILE, (request.get_json(silent=True) or {}).get("detectors"), _detector_cameras())
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if dets:
        my_drones(start=True)  # the first detector: every drone there is now is one of ours
    audit_record("drone detector: detectors saved", target="detectors", detail={"detectors": len(dets)})
    return jsonify({"ok": True, "detectors": dets})


@app.route("/api/detector/settings", methods=["POST"])
def api_detector_settings():
    """Operators, admins: test mode (virtual drones are intruders), Telegram alerts, YOLO score and class names."""
    try:
        cfg = dronedetect_mod.save_settings(DETECTOR_SETTINGS_FILE, request.get_json(silent=True) or {})
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    cfg = {k: v for k, v in cfg.items() if k != "remoteid_token"}  # the receivers' token: admins only (remoteid-config)
    audit_record("drone detector: settings", target="detectors", detail=cfg)
    return jsonify({"ok": True, "settings": cfg})


@app.route("/api/detector/mine", methods=["POST"])
def api_detector_mine():
    """Operators, admins: {"drone": slot, "mine": true/false}: a drone of this site (friendly) or not (an intruder)."""
    data = request.get_json(silent=True) or {}
    slot = str(data.get("drone") or "")
    rid_ok = slot.startswith("rid:") and re.fullmatch(r"rid:[\w\-.:]{1,40}", slot)
    if slot not in drone_slots() and not rid_ok:
        return jsonify({"ok": False, "error": "Unknown drone."}), 404
    set_my_drone(slot, bool(data.get("mine")))
    audit_record("drone detector: " + ("marked as ours" if data.get("mine") else "marked as not ours"),
                 target=("Remote ID " + slot[4:]) if slot.startswith("rid:") else drone_label(slot))
    return jsonify({"ok": True})


@app.route("/api/detector/intercept", methods=["POST", "DELETE"])
def api_detector_intercept():
    """Operators, admins. POST {"target": key or "all"}: send drones now to the unknown drone(s) seen now.
    DELETE {"target": key or "all"}: recall the drones watching them."""
    data = request.get_json(silent=True) or {}
    want = str(data.get("target") or "all")
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    if request.method == "DELETE":
        keys = [k for k in list(_intercept) if want in ("all", k)]
        for k in keys:
            intercept_release(k, f"recalled by {who}")
        return jsonify({"ok": True, "recalled": len(keys)})
    if not tab_on("drone_detector"):
        return jsonify({"ok": False, "error": tab_off_reason("drone_detector")}), 403
    dets = dronedetect_mod.load_detectors(DETECTORS_FILE)
    by_id = {d["id"]: d for d in dets}
    targets = {}
    for did, xs in dronedetect_mod.in_range(dets, _known_drones()).items():
        for x in xs:
            if x["intruder"] and by_id[did]["enabled"]:
                targets.setdefault(_intercept_key(x), (x["label"], x["lat"], x["lon"], by_id[did]))
    if want != "all":
        targets = {k: v for k, v in targets.items() if k == want}
    if not targets:
        return jsonify({"ok": False, "error": "No unknown drone with a known position is in a detector's range now."}), 409
    msgs = [intercept_start(k, v[0], v[1], v[2], by=who, det=v[3]) for k, v in targets.items()]
    return jsonify({"ok": True, "message": " ".join(msgs), "intercept": intercept_status()})


@app.route("/api/detector/alarm")
def api_detector_alarm():
    """The drone alarm every page shows: alarms not yet acknowledged, and how many intruders detectors see now."""
    with _detector_lock:
        alarms = [a for a in _detector["alarms"] if not a["acked"]]
        now_in = len({k[1] for k, _ in _detector["inside"].items() if k[1] not in my_drones()})
    return jsonify({"ok": True, "alarms": alarms[-10:], "intruders_now": now_in})


@app.route("/api/detector/alarm/ack", methods=["POST"])
def api_detector_alarm_ack():
    """Operators, admins: acknowledge the drone alarms (stops the alarm on every screen)."""
    with _detector_lock:
        n = sum(1 for a in _detector["alarms"] if not a["acked"])
        for a in _detector["alarms"]:
            a["acked"] = True
    who = (getattr(g, "user", None) or {}).get("username") or "dashboard"
    audit_record("drone detector: alarm acknowledged", target="drone alarm", detail={"alarms": n, "by": who})
    return jsonify({"ok": True, "acknowledged": n})


_remoteid_udp = {"bound": None, "error": ""}


def _remoteid_report(data, source):
    """A message from a Remote ID receiver or an acoustic / RF sensor: how many reports were accepted (a sensor report
    counts once it matches a detector on the map)."""
    sensors, reports = dronedetect_mod.split_payload(data)
    if reports:
        REMOTE_ID.update(reports, source)
    matched = SENSORS.update(sensors, source, dronedetect_mod.load_detectors(DETECTORS_FILE)) if sensors else 0
    return len(reports) + matched


@app.route("/api/remoteid/report", methods=["POST"])
@app.route("/api/sensors/report", methods=["POST"])
def api_remoteid_report():
    """Remote ID receivers and acoustic / RF sensors on the network (no sign-in): JSON report(s) with the receiver token
    (header X-RemoteID-Token or X-Sensor-Token, or ?token=). Shown on the Detector drones tab within 2 seconds."""
    import hmac
    token = request.headers.get("X-RemoteID-Token") or request.headers.get("X-Sensor-Token") or request.args.get("token") or ""
    if not hmac.compare_digest(str(token), load_detector_settings()["remoteid_token"]):
        return jsonify({"ok": False, "error": "Wrong or missing receiver token."}), 401
    if not tab_on("drone_detector"):
        return jsonify({"ok": False, "error": tab_off_reason("drone_detector")}), 403
    accepted = _remoteid_report(request.get_json(silent=True), "http " + (request.remote_addr or "?"))
    return jsonify({"ok": True, "accepted": accepted})


@app.route("/api/detector/remoteid-config", methods=["GET", "POST"])
def api_detector_remoteid_config():
    """Admins: the receivers' token and how to send (GET); {"new_token": true} makes a new token."""
    if request.method == "POST" and (request.get_json(silent=True) or {}).get("new_token"):
        dronedetect_mod.save_settings(DETECTOR_SETTINGS_FILE, {"remoteid_token": "new"})
        audit_record("drone detector: new Remote ID receiver token", target="Remote ID")
    cfg = load_detector_settings()
    return jsonify({"ok": True, "token": cfg["remoteid_token"], "udp": cfg["remoteid_udp"], "port": cfg["remoteid_port"],
                    "http_path": "/api/remoteid/report", "sensor_path": "/api/sensors/report"})


def _remoteid_udp_worker():
    """Listens for Remote ID receivers' JSON over UDP while switched on (site network only)."""
    sock, port = None, None
    while True:
        try:
            cfg = load_detector_settings()
            want = cfg["remoteid_port"] if cfg["remoteid_udp"] and tab_on("drone_detector") else None
            if want != port:
                if sock:
                    sock.close()
                sock, port = None, None
                _remoteid_udp.update(bound=None, error="")
                if want:
                    try:
                        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        sock.bind(("0.0.0.0", want))
                        sock.settimeout(1.0)
                        port = want
                        _remoteid_udp.update(bound=want, error="")
                    except OSError as e:
                        sock = None
                        _remoteid_udp.update(error=f"UDP port {want} can't be opened: {e.strerror or e}")
            if not sock:
                time.sleep(2)
                continue
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            ip = ipaddress.ip_address(addr[0])
            if not (ip.is_private or ip.is_loopback):
                continue  # only receivers on the site network
            try:
                _remoteid_report(json.loads(data.decode("utf-8", "replace")), "udp " + addr[0])
            except ValueError:
                pass
        except Exception as e:
            print("Remote ID UDP error:", e)
            time.sleep(2)


@app.route("/api/detector/model", methods=["POST", "DELETE"])
def api_detector_model():
    """Admins: upload (POST, file "model", an ONNX export of a YOLO model trained on drones) or remove the model."""
    if request.method == "DELETE":
        try:
            os.remove(DETECTOR_MODEL_FILE)
        except OSError:
            pass
        audit_record("drone detector: YOLO model removed", target="detectors")
        return jsonify({"ok": True})
    f = request.files.get("model")
    if not f or not f.filename.lower().endswith(".onnx"):
        return jsonify({"ok": False, "error": "Choose a YOLO model exported as .onnx."}), 400
    tmp = DETECTOR_MODEL_FILE + ".upload"
    f.save(tmp)
    if os.path.getsize(tmp) > 400e6:
        os.remove(tmp)
        return jsonify({"ok": False, "error": "That file is over 400 MB."}), 400
    try:
        import cv2
        cv2.dnn.readNetFromONNX(tmp)
    except Exception as e:  # noqa: BLE001
        os.remove(tmp)
        return jsonify({"ok": False, "error": f"OpenCV can't load that model: {str(e)[:160]}"}), 400
    _replace_file(tmp, DETECTOR_MODEL_FILE)
    audit_record("drone detector: YOLO model installed", target="detectors", detail={"file": f.filename})
    return jsonify({"ok": True})


@app.route("/api/detector/photo/<eid>")
def api_detector_photo(eid):
    with _detector_lock:
        jpeg = _detector["photos"].get(str(eid))
    return Response(jpeg, mimetype="image/jpeg") if jpeg else ("", 404)


@app.route("/coverage")
def coverage_page():
    return Response(COVERAGE_PAGE, mimetype="text/html")


@app.route("/api/coverage")
def api_coverage():
    return jsonify(coverage.analyse(site_cameras(), load_response_settings().get("site_outline") or None))


@app.route("/api/coverage/at")
def api_coverage_at():
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
    except (KeyError, ValueError):
        return jsonify({"ok": False, "error": "lat and lon needed"}), 400
    return jsonify({"ok": True, "cameras": coverage.who_sees(site_cameras(), lat, lon)})


@app.route("/api/coverage/send", methods=["POST"])
def api_coverage_send():
    data = request.get_json(silent=True) or {}
    try:
        lat, lon = _latlon(data["lat"], data["lon"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "lat and lon needed"}), 400
    r = send_drone_to_point(lat, lon, by="dashboard: send to spot")
    return jsonify(r), (200 if r.get("ok") else 409)


COVERAGE_PAGE = hud_page("Coverage", pages.coverage.BODY, active="settings")
ALARMS_PAGE = hud_page("Monitoring centre", pages.alarms.BODY, active="settings")
REPLAY_PAGE = hud_page("Incident replay", pages.replay.BODY, active="settings", head=pages.live4d.IMPORTMAP)


@app.route("/safety")
def safety_page():
    return Response(SAFETY_PAGE, mimetype="text/html")


SAFETY_PAGE = hud_page("Flight Safety", pages.safety.BODY, active="safety")


# ---------- scheduled patrols (a saved route on chosen days at a set time) ----------
PATROL_CONFIRM_MINUTES = 15
PATROL_MIN_SATELLITES = 8
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
patrol_state = {"fired": {}, "pending": {}}  # fired: schedule id -> date run; pending: id -> confirm deadline


def _clean_schedules(items):
    out = []
    for s in items if isinstance(items, list) else []:
        if not isinstance(s, dict) or not str(s.get("route") or "").strip():
            continue
        t = str(s.get("time") or "")
        days = sorted({int(d) for d in (s.get("days") or []) if str(d).isdigit() and 0 <= int(d) <= 6})
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", t) or not days:
            continue
        drone = str(s.get("drone") or "")
        out.append({"id": re.sub(r"[^\w-]", "", str(s.get("id") or "")) or os.urandom(4).hex(), "route": str(s["route"])[:40],
                    "time": t, "days": days, "enabled": bool(s.get("enabled", True)), "auto_start": bool(s.get("auto_start", False)),
                    "drone": drone if _is_drone_name(drone) or _is_dock_name(drone) else ""})
    return out[:20]


def _patrol_pick(route, drone=""):
    """Who flies a scheduled patrol: ("drone", slot, "") for a Drone Link drone, ("dock", sn, "") for a DJI Dock,
    or (None, None, why not). A named drone or dock must be ready; "any" tries the Drone Link drones first (as before
    docks existed), then the ready dock nearest the first stop."""
    if not route:
        return None, None, "The route no longer exists."
    if drone and _is_dock_name(drone):
        sn = _dock_sn(drone)
        if not sn:
            return None, None, "That dock is no longer registered."
        problem = dock_flight_problem(sn, _clean_route(route)["points"], _clean_route(route)["loop"])
        return ("dock", sn, "") if not problem else (None, None, f"{dock_store.docks()[sn]['name']}: {problem}")
    slot, problem = _pick_drone(lambda d: _patrol_preflight(route, d), drone or None)
    if slot or drone or not dock_allowed():
        return ("drone", slot, "") if slot else (None, None, problem)
    r = _clean_route(route)
    first = r["points"][0] if r["points"] else None
    ready, dock_problems = [], []
    for sn, d in dock_store.docks().items():
        why = dock_flight_problem(sn, r["points"], r["loop"])
        x = dock_hub.summary(sn)
        if why:
            dock_problems.append(f"{d['name']}: {why}")
        elif first and x["lat"]:
            ready.append((_distance_m(x["lat"], x["lon"], first["lat"], first["lon"]), sn))
    if ready:
        return "dock", min(ready)[1], ""
    return None, None, problem + (" Docks: " + " ".join(dock_problems) if dock_problems else "")


def _patrol_start(kind, who, name, by):
    return dock_fly_route(who, name, by=by) if kind == "dock" else fly_route(name, by=by, drone=who)


def _patrol_facts(kind, who, route):
    if kind == "dock":
        x = dock_hub.summary(who)
        return f"{dock_store.docks()[who]['name']}: drone battery {x['battery']}%, {len(route['points'])} stops, flies by itself."
    tel = get_link(who)["telemetry"]
    lead = f"{drone_label(who)}: " if len(drone_slots()) > 1 else ""
    return f"{lead}Battery {tel.get('battery')}%, GPS {tel.get('gps_satellites')}, {len(route['points'])} stops."


def _patrol_preflight(route, slot=None):
    """Everything a scheduled patrol must pass before take-off ('' = clear to fly); any drone when slot is None."""
    if slot is None:
        return _pick_drone(lambda d: _patrol_preflight(route, d))[1]
    problem = _route_problem(_clean_route(route), slot)
    if problem:
        return problem
    tel = get_link(slot)["telemetry"]
    if tel.get("flying"):
        return "The drone is already flying."
    if (tel.get("gps_satellites") or 0) < PATROL_MIN_SATELLITES:
        return f"Only {tel.get('gps_satellites') or 0} GPS satellites (need {PATROL_MIN_SATELLITES})."
    return ""


def _next_run(s, now=None):
    now = now or time.time()
    lt = time.localtime(now)
    hh, mm = map(int, s["time"].split(":"))
    for add in range(8):
        day = time.localtime(now + add * 86400)
        when = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hh, mm, 0, 0, 0, -1))
        if day.tm_wday in s["days"] and when > now:
            return when
    return None


def start_scheduled_patrol(sid, by):
    s = next((x for x in load_response_settings()["patrol_schedules"] if x["id"] == sid), None)
    if not s:
        return {"ok": False, "error": "That patrol schedule no longer exists."}
    route = load_routes().get(s["route"])
    if not route:
        return {"ok": False, "error": f"Route “{s['route']}” no longer exists."}
    kind, who, problem = _patrol_pick(route, s.get("drone") or "")
    if problem:
        return {"ok": False, "error": problem}
    return _patrol_start(kind, who, s["route"], by)


def _patrol_scheduler_worker():
    while True:
        time.sleep(20)
        try:
            patrol_scheduler_tick()
        except Exception as e:
            print("Patrol scheduler error:", e)


def patrol_scheduler_tick(now=None):
    """One look at the patrol schedules (every 20 s): expire unanswered questions, start or ask about what is due."""
    now = now or time.time()
    lt = time.localtime(now)
    today, hhmm, wday = time.strftime("%Y-%m-%d", lt), time.strftime("%H:%M", lt), lt.tm_wday
    for sid, deadline in list(patrol_state["pending"].items()):
        if now > deadline:
            patrol_state["pending"].pop(sid, None)
            send_telegram("⏭ Patrol skipped: no answer within %d minutes." % PATROL_CONFIRM_MINUTES)
    for s in load_response_settings()["patrol_schedules"]:
        if not s["enabled"] or wday not in s["days"] or s["time"] != hhmm or patrol_state["fired"].get(s["id"]) == today:
            continue
        patrol_state["fired"][s["id"]] = today  # once per day, never flown late
        route = load_routes().get(s["route"])
        kind, who, problem = (_patrol_pick(route, s.get("drone") or "") if route
                              else (None, None, f"Route “{s['route']}” no longer exists."))
        if problem:
            if not _is_dock_name(s.get("drone") or ""):
                _drone_event(f"Scheduled patrol {s['route']} skipped: {problem}", s.get("drone") or None)
            audit_record("patrol skipped", target=s["route"], detail={"why": problem}, result="refused", source="system")
            send_telegram(f"⏭ Scheduled patrol “{s['route']}” skipped: {problem}")
            continue
        facts = _patrol_facts(kind, who, route)
        if s["auto_start"]:
            r = _patrol_start(kind, who, s["route"], "schedule")
            if not r["ok"]:
                send_telegram(f"⚠️ Scheduled patrol “{s['route']}” could not start: {r['error']}")
        else:
            patrol_state["pending"][s["id"]] = now + PATROL_CONFIRM_MINUTES * 60
            send_telegram(f"🗺️ Patrol “{s['route']}” is due now. {facts}\nStart it? (skipped if no answer in {PATROL_CONFIRM_MINUTES} min)",
                          buttons=[[{"text": "✅ Start patrol", "callback_data": f"patrolgo:{s['id']}"[:64]},
                                    {"text": "⏭ Skip", "callback_data": f"patrolskip:{s['id']}"[:64]}]])


# ---------------- Smart patrols (risk_patrol.py) ----------------
def build_smart_patrol(by="dashboard"):
    """(Re)write the Smart patrol route and its daily schedule from blind spots and incident history."""
    cfg = load_response_settings()
    home = _site_location()[0]
    analysis = coverage.analyse(site_cameras(), cfg.get("site_outline") or None)
    incidents = INCIDENTS.list(time.time() - _risk_patrol_mod.HISTORY_DAYS * 86400, limit=5000, min_severity=1)
    stops, summary = _risk_patrol_mod.plan(analysis, site_cameras(), incidents, home, DRONE_LIMITS["max_distance_m"] or DRONE_PLAN_RADIUS_M,
                                           stops=int(cfg["smart_patrol_stops"]),
                                           zone_at=lambda lat, lon: nofly.zone_at(nofly_zones(), lat, lon))
    if summary.get("error"):
        STORE.meta("smart_patrol", json.dumps({**summary, "route": []}))
        return {"ok": False, "error": summary["error"]}
    try:
        save_route(_risk_patrol_mod.ROUTE_NAME, {"points": [{"lat": a, "lon": b} for a, b, _ in stops], "alt": cfg["smart_patrol_alt"],
                                                 "speed": 5, "pause": 8, "end": "home"})
    except ValueError as e:  # a leg crosses a no-fly zone
        STORE.meta("smart_patrol", json.dumps({**summary, "error": str(e), "route": []}))
        return {"ok": False, "error": f"Could not make a safe route: {e}"}
    days = list(range(7))
    sched = [x for x in cfg["patrol_schedules"] if x["id"] != _risk_patrol_mod.SCHEDULE_ID]
    sched.append({"id": _risk_patrol_mod.SCHEDULE_ID, "route": _risk_patrol_mod.ROUTE_NAME, "time": summary["time"], "days": days,
                  "enabled": True, "auto_start": bool(cfg["smart_patrol_auto_start"]), "drone": ""})
    save_response_settings({"patrol_schedules": sched})
    summary["route"] = [{"lat": a, "lon": b, "why": w} for a, b, w in stops]
    STORE.meta("smart_patrol", json.dumps(summary))
    audit_record("smart patrol built", target=_risk_patrol_mod.ROUTE_NAME, detail={k: summary[k] for k in ("stops", "time")},
                 source=None if has_request_context() else "system")
    return {"ok": True, **summary}


def remove_smart_patrol():
    cfg = load_response_settings()
    save_response_settings({"patrol_schedules": [x for x in cfg["patrol_schedules"] if x["id"] != _risk_patrol_mod.SCHEDULE_ID]})
    delete_route(_risk_patrol_mod.ROUTE_NAME)


def smart_patrol_info():
    try:
        return json.loads(STORE.meta("smart_patrol") or "{}")
    except ValueError:
        return {}


def _smart_patrol_worker():
    """Rebuild the Smart patrol once a week while it is on."""
    while True:
        time.sleep(3600)
        try:
            if load_response_settings().get("smart_patrol") and time.time() - smart_patrol_info().get("built", 0) > 7 * 86400:
                r = build_smart_patrol(by="weekly")
                send_telegram(f"🗺️ Smart patrol updated for this week: {r['stops']} stops ({r['blind_stops']} blind spots, "
                              f"{r['hot_stops']} incident spots), daily at {r['time']}." if r["ok"] else f"⚠️ Smart patrol not updated: {r['error']}")
        except Exception as e:
            print("Smart patrol error:", e)


@app.route("/api/smart-patrol", methods=["GET", "POST"])
def api_smart_patrol():
    if request.method == "POST":
        data = {k: v for k, v in (request.get_json(silent=True) or {}).items() if k in _risk_patrol_mod.DEFAULTS}
        try:
            cfg = save_response_settings(data)
        except (TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        if cfg["smart_patrol"]:
            r = build_smart_patrol()
            if not r["ok"]:
                return jsonify(r), 409
        else:
            remove_smart_patrol()
    cfg = load_response_settings()
    return jsonify({"ok": True, "settings": {k: cfg[k] for k in _risk_patrol_mod.DEFAULTS},
                    "info": smart_patrol_info() if cfg["smart_patrol"] else {}})


@app.route("/api/smart-patrol/rebuild", methods=["POST"])
def api_smart_patrol_rebuild():
    if not load_response_settings()["smart_patrol"]:
        return jsonify({"ok": False, "error": "Turn Smart patrol on first."}), 409
    r = build_smart_patrol()
    return jsonify(r), (200 if r["ok"] else 409)


def patrols_text():
    items = load_response_settings()["patrol_schedules"]
    if not items:
        return "No scheduled patrols yet (Drone page → Route → Schedule)."
    lines = ["🗓 Scheduled patrols:"]
    for s in items:
        nxt = _next_run(s)
        days = "every day" if len(s["days"]) == 7 else ", ".join(DAY_NAMES[d] for d in s["days"])
        lines.append(f"• {s['route']} at {s['time']}, {days} · {'auto-start' if s['auto_start'] else 'asks first'}"
                     + ("" if s["enabled"] else " · paused") + (f" · next {time.strftime('%a %H:%M', time.localtime(nxt))}" if nxt and s["enabled"] else ""))
    return "\n".join(lines)


def _masked(cfg):
    """Settings for the browser: the webhook secret is never sent back."""
    return {**cfg, "webhook_secret": _alarm_verify_mod.SECRET_MASK if cfg.get("webhook_secret") else ""}


@app.route("/api/response/settings", methods=["GET", "POST"])
def api_response_settings():
    if request.method == "POST":
        try:
            return jsonify({"ok": True, "settings": _masked(save_response_settings(request.get_json(silent=True) or {}))})
        except (TypeError, ValueError) as e:
            return jsonify({"ok": False, "error": f"Invalid value: {e}"}), 400
    return jsonify({"ok": True, "settings": _masked(load_response_settings()), "cameras": _frigate_camera_names(),
                    "response": drone_response, "telegram": telegram_ready()})


@app.route("/api/response/dispatch", methods=["POST"])
def api_response_dispatch():
    data = request.get_json(silent=True) or {}
    cam = str(data.get("camera") or "")
    drone = data.get("drone") or request.args.get("drone")
    r = dispatch_drone(cam, by="dashboard", drone=drone if drone in drone_slots() else None)
    if r["ok"]:
        send_telegram(f"🚁 {drone_label(r['drone']) if len(drone_slots()) > 1 else 'Drone'} sent to {cam} from the dashboard.")
    return jsonify(r), (200 if r["ok"] else 409)


@app.route("/api/response/recall", methods=["POST"])
def api_response_recall():
    r = recall_drone("dashboard")
    return jsonify(r), (200 if r.get("ok") else 409)


@app.route("/api/assistant/briefing", methods=["POST"])
def api_assistant_briefing():
    if not telegram_ready():
        return jsonify({"ok": False, "error": "Telegram is not set up."}), 409
    r = deliver_report("daily", by=(getattr(g, "user", None) or {}).get("username") or "dashboard")
    return jsonify({"ok": True, **r})


# ============================================================
# TELEGRAM API
# ============================================================


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "ai-security-command-center", "version": APP_VERSION})



@app.route("/api/system/readiness")
def api_system_readiness():
    """Customer-facing local readiness check for the V10 setup experience."""
    import socket
    checks = {}
    def port_open(host, port):
        try:
            with socket.create_connection((host, port), timeout=0.6):
                return True
        except Exception:
            return False
    checks["dashboard"] = True
    checks["frigate"] = port_open("127.0.0.1", 8971)
    checks["mqtt"] = port_open("127.0.0.1", 1883)
    checks["mediamtx"] = port_open("127.0.0.1", 8556) or port_open("127.0.0.1", 1935)
    cloud = cloud_status_snapshot()
    checks["cloud"] = bool(cloud.get("connected"))
    checks["paired"] = bool(cloud.get("licensed"))
    drone_required = bool((cloud.get("features") or {}).get("drone_live", {}).get("enabled"))
    required = [checks["dashboard"], checks["frigate"], checks["mqtt"], checks["cloud"], checks["paired"]]
    if drone_required:
        required.append(checks["mediamtx"])
    return jsonify({
        "ok": all(required),
        "version": APP_VERSION,
        "checks": checks,
        "plan": cloud.get("plan_code"),
        "organization_status": cloud.get("organization_status"),
        "limits": cloud.get("limits") or {},
        "usage": cloud.get("usage") or {},
        "last_cloud_error": cloud.get("last_error"),
    })

@app.route("/api/telegram/status")
def api_telegram_status():
    config = load_telegram_config()
    return jsonify({
        "enabled": bool(config.get("enabled")),
        "configured": telegram_ready(config),
        "known_face": bool(config.get("known_face", True)),
        "unknown_face": bool(config.get("unknown_face", True)),
        "known_vehicle": bool(config.get("known_vehicle", True)),
        "unknown_vehicle": bool(config.get("unknown_vehicle", True)),
        "cooldown_seconds": int(config.get("cooldown_seconds", 60) or 60),
    })


@app.route("/api/telegram/test", methods=["POST"])
def api_telegram_test():
    config = load_telegram_config()
    if not telegram_ready(config):
        return jsonify({"ok": False, "error": "Telegram is not configured."}), 400
    telegram_queue.put({
        "text": f"✅ AI Security test notification from {CAMERA_NAME}\n{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "snapshot": _snapshot_bytes(),
    })
    return jsonify({"ok": True})


# ============================================================
# EVENT DELETE API
# ============================================================

def event_key(row):
    """Stable identity for a history row (list indexes shift as new events arrive)."""
    return "|".join(str(row.get(k, "") or "") for k in ("Date", "Time", "Identifier", "Snapshot"))


def delete_history_event(event_index, key=""):
    with event_log_lock:
        newest_first = STORE.events()
        if key:
            matches = [row for row in newest_first if event_key(row) == key]
            if not matches:
                raise RuntimeError("Event could not be found. Refresh the page and try again.")
            event_to_delete = matches[0]
        else:
            if event_index < 0 or event_index >= len(newest_first):
                raise RuntimeError("Event could not be found.")
            event_to_delete = newest_first[event_index]
        snapshot = event_to_delete.get("Snapshot", "") or ""
        STORE.delete_event(event_to_delete["id"])

    if snapshot:
        snapshot_name = os.path.basename(snapshot.replace("\\", "/"))
        snapshot_path = os.path.join(EVENT_FOLDER, snapshot_name)
        for path in (snapshot_path, os.path.splitext(snapshot_path)[0] + "_drone.jpg", os.path.splitext(snapshot_path)[0] + "_drone.mp4"):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception as e:
                print("Could not delete snapshot:", e)

    return event_to_delete


@app.route("/api/events/<int:event_index>", methods=["DELETE"])
def api_delete_event(event_index):
    try:
        data = request.get_json(silent=True) or {}
        deleted = delete_history_event(event_index, str(data.get("key") or ""))
        return jsonify({"ok": True, "message": "Event deleted.", "event": deleted})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


def clear_all_history_events():
    """Remove all event-history rows and their locally saved snapshots."""
    with event_log_lock:
        snapshots = STORE.clear_events()
    deleted_count = len(snapshots)

    for snapshot in snapshots:
        if not snapshot:
            continue
        snapshot_name = os.path.basename(snapshot.replace("\\", "/"))
        snapshot_path = os.path.join(EVENT_FOLDER, snapshot_name)
        for extra in ("_drone.jpg", "_drone.mp4"):
            try:
                os.remove(os.path.splitext(snapshot_path)[0] + extra)
            except OSError:
                pass
        try:
            if os.path.exists(snapshot_path):
                os.remove(snapshot_path)
        except Exception as e:
            print("Could not delete snapshot during clear all:", e)

    # Reset the in-memory unknown dedupe state so a new object can be recorded immediately.
    with unknown_event_lock:
        seen_unknown_events.clear()
        pending_unknown_people.clear()
        recognized_person_ids.clear()

    return deleted_count


@app.route("/api/events", methods=["DELETE"])
def api_clear_all_events():
    try:
        deleted_count = clear_all_history_events()
        return jsonify({
            "ok": True,
            "message": "All security events cleared.",
            "deleted_count": deleted_count,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# ============================================================
# HTML
# ============================================================

from pages.main_page import PAGE  # noqa: E402
CAMERA_FEED_SWITCH = ('<button type="button" class="feed-switch" data-feed-switch="main" aria-pressed="true" '
                      'title="Show or hide this live feed">LIVE FEED <span class="knob"></span></button>')


PAGE = PAGE.replace("<!--HUD_SUBNAV-->", hud_subnav("dashboard")).replace("<!--APP_VERSION-->", VERSION_LABEL)
PAGE = PAGE.replace("<!--FLEET_CARD-->", pages.fleet.CARD)  # the Fleet card: every drone on a small map
# Edition branding (e.g. "AI Command Centre Lebanon" for the on-prem build).
PAGE = (PAGE.replace("<title>\nAI Security Command Center\n</title>", f"<title>\n{edition.PRODUCT_NAME}\n</title>")
            .replace('<div class="brand-name">\nAI SECURITY\n</div>', f'<div class="brand-name">\n{edition.BRAND_TOP}\n</div>')
            .replace('<div class="brand-sub">\nCOMMAND CENTER\n</div>', f'<div class="brand-sub">\n{BRAND_SUB_HTML}\n</div>')
            .replace('<div class="rec-title">\nAI SECURITY CONTROLS\n</div>', f'<div class="rec-title">\n{edition.BRAND_TOP} CONTROLS\n</div>'))
_body_end = PAGE.rfind("</body>")
# Settings → Events / People / Vehicles: the dashboard's own screens for them, each on its own page (without the
# dashboard's columns or live video), so every button keeps working as before.
SETTINGS_SECTIONS = {
    "events": ("Events", "Every detection and alert one by one: unknown faces and vehicles, drone responses. Incidents tells the same as stories.",
               "openEventHistory()", "#eventHistoryOverlay", "closeEventHistory",
               '<a href="/incidents" style="margin-right:10px">⚑ Incidents</a>'),
    "people": ("People", "Known faces: add, check and remove the people the cameras recognise.",
               "document.getElementById('openFaceLibrary').click()", "#faceLibraryOverlay", "closeFaceLibrary",
               '<button class="sp-add" onclick="document.getElementById(\'openFaceEnroll\').click()">＋ Add person</button>'),
    "vehicles": ("Vehicles", "Known vehicles and their plates.", "document.getElementById('openVehicleLibrary').click()",
                 "#vehicleLibraryOverlay", "closeVehicleLibrary",
                 '<button class="sp-add" onclick="document.getElementById(\'openVehicleEnroll\').click()">＋ Add vehicle</button>'),
}


def _section_page(key):
    title, sub, opener, overlay, close_id, extra = SETTINGS_SECTIONS[key]
    tabs = "".join(f'<a href="/settings/{k}" class="{"on" if k == key else ""}">{v[0]}</a>' for k, v in SETTINGS_SECTIONS.items())
    block = f"""<style>
.left-column,.center-column,.right-column{{display:none!important}}
.sp-head{{position:relative;z-index:5;max-width:1180px;margin:18px auto 0;padding:0 18px;display:flex;align-items:flex-end;gap:16px;flex-wrap:wrap}}
.sp-head h1{{margin:4px 0 2px;color:#5bd9ff;font-size:24px;letter-spacing:2px;text-transform:uppercase}}
.sp-head .kick{{color:#6d8b9d;font-size:10px;letter-spacing:2.5px;text-transform:uppercase}}
.sp-head .kick a{{color:#5bd9ff;text-decoration:none}}.sp-head p{{margin:0;color:#8ba9b8;font-size:12px}}
.sp-tabs{{display:flex;gap:6px;margin-left:auto;align-items:center;flex-wrap:wrap}}
.sp-tabs a{{padding:8px 14px;border:1px solid #155879;border-radius:4px;color:#9edfff;text-decoration:none;font:bold 10px Arial;letter-spacing:1.5px;text-transform:uppercase;background:#05131d}}
.sp-tabs a.on{{background:#25c7ff;color:#02131d;border-color:#45d0ff}}
.sp-add{{margin-right:10px;padding:8px 16px;border:1px solid #45d0ff;border-radius:4px;background:#25c7ff;color:#02131d;font:bold 10px Arial;letter-spacing:1.5px;text-transform:uppercase;cursor:pointer;box-shadow:0 0 16px rgba(37,199,255,.25)}}
.sp-add:hover{{background:#5bd9ff}}
/* the screen is the page here, not a pop-up over the dashboard */
{overlay}{{position:relative!important;inset:auto!important;display:flex!important;background:none!important;min-height:auto!important;padding:14px 18px 40px!important;
  max-width:1180px;margin:0 auto;opacity:1!important;visibility:visible!important;pointer-events:auto!important}}
{overlay}>*{{max-width:none!important;width:100%!important;max-height:none!important;margin:0!important}}
#{close_id}{{display:none!important}}
</style>
<div class="sp-head"><div><div class="kick"><a href="/settings">Settings</a> › {title}</div><h1>{title}</h1><p>{sub}</p></div>
<div class="sp-tabs">{extra}{tabs}</div></div>
<script>(function(){{try{{{opener}}}catch(e){{}}
  const o=document.querySelector('{overlay}'),h=document.querySelector('.sp-head');
  if(o&&h)h.after(o);  // show the screen right under the page title
}})();</script>"""
    page = PAGE.replace(hud_subnav("dashboard"), hud_subnav("settings"), 1).replace(
        f"<title>\n{edition.PRODUCT_NAME}\n</title>", f"<title>\n{title} — {edition.PRODUCT_NAME}\n</title>", 1)
    end = page.rfind("</body>")
    return page[:end] + block + page[end:]


SECTION_PAGES = {k: _section_page(k) for k in SETTINGS_SECTIONS}
# On the dashboard itself, events, people and vehicles now live under Settings.
_hide_moved = ("<style>#historyPanel,#openFaceEnroll,#openVehicleEnroll,#openFaceLibrary,#openVehicleLibrary"
               "{display:none!important}</style>")
_body_end = PAGE.rfind("</body>")
PAGE = PAGE[:_body_end] + _hide_moved + PAGE[_body_end:]
_body_end = PAGE.rfind("</body>")
PAGE = PAGE[:_body_end] + LIVE_PLAYER_HTML + PAGE[_body_end:]

PAIRING_PAGE = hud_page("Pair Device", """
<main class="hud-main" style="max-width:560px;padding-top:8vh">
<section class="panel"><div class="panel-head"><div class="panel-title">⌁ Device pairing</div><div class="live">SECURE</div></div>
<div class="panel-body">
<div class="page-kicker">Setup</div><h1 class="page-title" style="margin-bottom:10px">Pair this Windows device</h1>
<p class="muted">In your Customer Portal, choose <b>Pair a Windows device</b>, then enter the one-time code below.</p>
<label for="name">Device name</label><input id="name" value="Windows Edge" placeholder="Device name">
<label for="code">Pairing code</label><input id="code" maxlength="8" placeholder="PAIRING CODE" style="text-transform:uppercase;letter-spacing:6px;font-size:18px;text-align:center">
<button id="pair" class="hud-btn primary" style="width:100%;margin-top:18px;min-height:44px">Pair device</button>
<div id="msg" class="hud-msg"></div>
</div></section></main>
<script>
const btn=document.getElementById("pair"),msg=document.getElementById("msg");
btn.onclick=async()=>{
 const code=document.getElementById("code").value.trim().toUpperCase();
 const device_name=document.getElementById("name").value.trim()||"Windows Edge";
 if(code.length!==8){msg.innerText="Enter the 8-character pairing code.";return}
 btn.disabled=true;msg.innerText="Pairing securely...";
 try{
  const r=await fetch("/api/cloud/pair",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({code,device_name})});
  const d=await r.json();
  if(!r.ok||!d.ok)throw new Error(d.error||"Pairing failed");
  msg.innerText="✓ DEVICE PAIRED — starting Command Center...";
  setTimeout(()=>location.href="/",1200);
 }catch(e){msg.innerText=e.message||"Pairing failed";btn.disabled=false}
};
</script>
<p class="muted" style="text-align:center;margin-top:-6px">Installing without internet? <a href="/license">Use a licence file instead</a>.</p>""", nav=False)


LICENSE_PAGE = hud_page("License", r"""
<main class="hud-main narrow">
<div class="page-head"><div><div class="page-kicker" id="kick">On-prem licence</div><h1 class="page-title" id="prod">Licence</h1>
<div class="page-sub" id="lsub">Runs fully on this computer with a licence file: no internet or cloud account needed.</div></div></div>
<section class="panel" id="onlinePanel" style="display:none"><div class="panel-head"><div class="panel-title">☁ Online licence</div><div class="live" id="oState"></div></div>
<div class="panel-body"><p class="muted" style="margin-top:0">This PC is paired with your portal account: its plan, features and limits come from there and change by themselves. No licence file is needed.</p>
<div id="oDetails"></div></div></section>
<section class="panel" id="filePanel"><div class="panel-head"><div class="panel-title">⚿ This computer</div><div class="live" id="state">CHECKING</div></div>
<div class="panel-body">
<div class="hud-row"><div><b>Machine ID</b><div class="muted">Send this to your supplier to receive your licence file.</div></div><code id="mid">…</code></div>
<div class="hud-row"><div><b>Status</b><div class="muted" id="reason">…</div></div><span class="state" id="valid">…</span></div>
<div id="details"></div>
</div></section>
<section class="panel" id="installPanel"><div class="panel-head"><div class="panel-title" id="installTitle">⤓ Install licence file</div></div>
<div class="panel-body">
<p class="muted" style="margin-top:0">Choose the <b>.lic</b> file you received. It only works on the computer whose Machine ID it was issued for.</p>
<input type="file" id="file" accept=".lic,application/json" style="color:#9edfff">
<div class="actions" style="margin-top:14px"><button class="hud-btn primary" id="install">Install licence</button><button class="hud-btn" onclick="location.href='/'">Open dashboard</button></div>
<div id="msg" class="hud-msg"></div>
</div></section>
</main>
<script>
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
async function load(){
  const d=await fetch('/api/license',{cache:'no-store'}).then(r=>r.json());
  document.getElementById('prod').textContent=d.product+' — Licence';
  const o=d.online;
  if(o&&!d.valid){const $=id=>document.getElementById(id);
    $('kick').textContent='Online licence';$('lsub').textContent='This PC\'s licence comes from your portal account.';$('onlinePanel').style.display='';
    $('oState').innerHTML=o.licensed?'<i class="dot good"></i>ACTIVE':'<i class="dot bad"></i>'+(o.connected?'NOT ACTIVE':'NOT CONNECTED');
    const ou=o.usage||{},ol=o.limits||{};
    $('oDetails').innerHTML='<div class="hud-row"><div><b>Plan</b><div class="muted">'+esc(o.status)+(o.trial_ends_at?' · trial ends '+esc(new Date(o.trial_ends_at).toLocaleDateString()):'')+'</div></div><span class="state">'+esc(String(o.plan||'').toUpperCase())+'</span></div>'+
      '<div class="hud-row"><div><b>Features</b><div class="muted">'+esc(o.features.join(', ').replace(/_/g,' '))+'</div></div><span class="state">'+o.features.length+'</span></div>'+
      '<div class="hud-row"><div><b>Cameras</b></div><span class="state">'+esc(ou.cameras??0)+' / '+esc(ol.cameras??'∞')+'</span></div>'+
      '<div class="hud-row"><div><b>Drones</b></div><span class="state">'+esc(ou.drones??0)+' / '+esc(ol.drones??'∞')+'</span></div>';
    $('filePanel').style.display='none';$('installTitle').textContent='⤓ Licence file (only for a PC without internet)'}
  document.getElementById('mid').textContent=d.machine_id;
  document.getElementById('valid').innerHTML=d.valid?'<i class="dot good"></i>LICENSED':'<i class="dot bad"></i>NOT LICENSED';
  document.getElementById('state').textContent=d.valid?'ACTIVE':'REQUIRED';
  document.getElementById('reason').textContent=d.valid?('Valid until '+d.expires):d.reason;
  const u=d.usage||{},l=d.limits||{};
  document.getElementById('details').innerHTML=d.valid?
    '<div class="hud-row"><div><b>Licensed to</b></div><span class="state">'+esc(d.customer)+'</span></div>'+
    '<div class="hud-row"><div><b>Plan</b><div class="muted">'+esc((d.features||[]).join(', '))+'</div></div><span class="state">'+esc(String(d.plan||'').toUpperCase())+'</span></div>'+
    '<div class="hud-row"><div><b>Cameras</b></div><span class="state">'+esc(u.cameras)+' / '+esc(l.cameras??'∞')+'</span></div>'+
    '<div class="hud-row"><div><b>Drones</b></div><span class="state">'+esc(u.drones)+' / '+esc(l.drones??'∞')+'</span></div>'+
    '<div class="hud-row"><div><b>Licence ID</b><div class="muted">Same ID as in your supplier records</div></div><span class="state">'+esc(String(d.license_id||'').slice(0,8).toUpperCase())+'</span></div>':'';
}
document.getElementById('install').onclick=async()=>{
  const f=document.getElementById('file').files[0],m=document.getElementById('msg');
  if(!f){m.className='hud-msg bad';m.textContent='Choose a licence file first.';return}
  const r=await fetch('/api/license',{method:'POST',headers:{'Content-Type':'application/json'},body:await f.text()});
  const d=await r.json();m.className='hud-msg '+(d.ok?'ok':'bad');m.textContent=d.ok?'Licence installed. Opening the dashboard…':d.error;
  if(d.ok){load();setTimeout(()=>location.href='/',1500)}
};
load();
</script>""", active="license")


CUSTOMER_SETTINGS_FILE = Path(BASE_FOLDER) / "customer_settings.json"
DEFAULT_CUSTOMER_SETTINGS={"camera_ai":True,"face_ai":True,"lpr":True,"drone_runtime":False,"drone_ai":False,"drone_tracking":False,"gps_dispatch":False,"camera_latitude":None,"camera_longitude":None,"gps_safety_radius_m":120,"require_dispatch_confirmation":True,"dashboard_camera_feed":False,"stop_with_browser":False,"cloud_incidents":False,"satellite_tab":True,"detector_tab":True,"telegram_intruders_only":True,
                           **_patterns_mod.DEFAULTS}
def _load_customer_settings():
    try:return {**DEFAULT_CUSTOMER_SETTINGS,**json.loads(CUSTOMER_SETTINGS_FILE.read_text(encoding="utf-8"))}
    except Exception:return dict(DEFAULT_CUSTOMER_SETTINGS)
def _save_customer_settings(data):
    safe={**DEFAULT_CUSTOMER_SETTINGS}
    for k in safe:
        if k in data:safe[k]=data[k]
    CUSTOMER_SETTINGS_FILE.parent.mkdir(parents=True,exist_ok=True)
    tmp=CUSTOMER_SETTINGS_FILE.with_suffix(".tmp");tmp.write_text(json.dumps(safe,indent=2),encoding="utf-8");_replace_file(tmp,CUSTOMER_SETTINGS_FILE);return safe

# ---------- automatic updates (Settings → Updates) ----------
import updater as updater_lib  # noqa: E402


def _update_busy():
    """'' when the program may restart for an update now; otherwise why not."""
    if drone_response.get("active"):
        return "a drone is answering an alarm."
    for slot in list(drone_links):
        if (get_link(slot).get("telemetry") or {}).get("flying"):
            return f"{drone_label(slot)} is flying."
    for sn, dk in dock_store.docks().items():
        m = dock_hub.mission(sn)
        if m and m.get("active"):
            return f"{dk['name']}'s drone is flying."
    return ""


def _update_audit(action, detail=None):
    detail = detail or {}
    audit_record(action, target="app", detail=detail, user=detail.get("by") or "automatic", source="updates")


def _update_policy():
    """The update channel the admin portal set for this client. On-prem PCs (no portal) follow the newest release;
    a paired online PC waits until the portal has said (so a Normal client never takes an unapproved version)."""
    if edition.EDITION == "onprem" or onprem_mode():
        return None
    with cloud_lock:
        p = cloud_state.get("updates")
    if isinstance(p, dict):
        return p
    return {"channel": "wait"}


UPDATER = updater_lib.Updater(DATA_FOLDER, APP_VERSION, edition.EDITION, busy=_update_busy, audit=_update_audit,
                              policy=_update_policy)


def _updater_user():
    return (getattr(g, "user", None) or {}).get("username") or "dashboard"


@app.route("/api/updates", methods=["GET", "POST"])
def api_updates():
    """GET: update status (?check=1 checks now). POST (admins): {"auto": true/false}; the answer's "ask" means a
    new version is waiting and the page should offer it."""
    if request.method == "GET":
        if request.args.get("check"):
            UPDATER.check()
        return jsonify({"ok": True, **UPDATER.status(), "can_install": updater_lib.frozen() and os.name == "nt"})
    data = request.get_json(silent=True) or {}
    if "auto" not in data:
        return jsonify({"ok": False, "error": "Say auto: true or false."}), 400
    return jsonify({"ok": True, **UPDATER.set_auto(bool(data["auto"]), by=_updater_user())})


@app.route("/api/updates/install", methods=["POST"])
def api_updates_install():
    """Admins: install the newest version now (the answer to "Install now")."""
    if not (updater_lib.frozen() and os.name == "nt"):
        return jsonify({"ok": False, "error": "Only the installed Windows program can update itself."}), 409
    ok, msg = UPDATER.install(by=_updater_user())
    return (jsonify({"ok": True, "message": msg}) if ok else jsonify({"ok": False, "error": msg})), (200 if ok else 409)


@app.route("/api/updates/skip", methods=["POST"])
def api_updates_skip():
    """Admins: "Not now": don't install this version automatically."""
    UPDATER.skip((request.get_json(silent=True) or {}).get("version") or "", by=_updater_user())
    return jsonify({"ok": True})


SETTINGS_PAGE = hud_page("Settings", r"""
<main class="hud-main narrow">
<div class="page-head"><div><div class="page-kicker">Configuration</div><h1 class="page-title">Settings</h1><div class="page-sub">Simple controls for AI, cameras and drones.</div></div></div>
<style>.set-hub{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-bottom:16px}
.set-hub a{display:flex;flex-direction:column;gap:4px;padding:14px;border:1px solid #155879;border-radius:5px;background:#05131d;color:#e9f8ff;text-decoration:none}
.set-hub a:hover{border-color:#36cfff;box-shadow:0 0 12px rgba(53,203,255,.16)}
.set-hub b{font-size:13px;letter-spacing:.5px}.set-hub span{font-size:20px;color:#5bd9ff}.set-hub small{color:#6d8b9d;font-size:11px}</style>
<nav class="set-hub">
<a href="/settings/people"><span>◎</span><b>People</b><small>Known faces</small></a>
<a href="/settings/vehicles"><span>▱</span><b>Vehicles</b><small>Known plates</small></a>
<a href="/license"><span>⚿</span><b>Licence</b><small>This PC's licence</small></a>
<a href="/users"><span>👤</span><b>Users</b><small>Sign-in and roles</small></a>
<a href="/safety"><span>⚠</span><b>Flight safety</b><small>Weather, aircraft, airspace limits</small></a>
<a href="/incidents"><span>⚑</span><b>Incidents &amp; events</b><small>What happened, as stories or one by one</small></a>
<a href="/coverage"><span>◔</span><b>Coverage</b><small>What cameras see, blind spots</small></a>
<a href="/alarms"><span>☎</span><b>Monitoring centre</b><small>Drone-verified alarms</small></a>
<a href="/audit"><span>☰</span><b>Audit log</b><small>Who flew, who changed what</small></a>
<a href="/reports"><span>🗎</span><b>Reports</b><small>Daily, weekly, monthly</small></a>
</nav>
<section class="panel"><div class="panel-head"><div class="panel-title">🔎 Patterns</div></div><div class="panel-body">
<div class="hud-row"><div><b>Casing warnings</b><div class="muted">The same unknown plate coming by several times: burglars often check a place before they come back.</div></div><input class="toggle" type="checkbox" data-key="casing_alerts" onchange="save()"></div>
<div class="hud-row"><div><b>Warn after this many visits</b></div><input id="casingVisits" type="number" min="2" max="20" style="width:120px" onchange="save()"></div>
<div class="hud-row"><div><b>…within this many hours</b></div><input id="casingHours" type="number" min="1" max="336" style="width:120px" onchange="save()"></div>
<div class="hud-row"><div><b>Unusual activity warnings</b><div class="muted">Far more people or vehicles at a camera than usual for that hour and weekday (learns for two weeks first).</div></div><input class="toggle" type="checkbox" data-key="unusual_alerts" onchange="save()"></div>
</div></section>
<section class="panel" id="updPanel"><div class="panel-head"><div class="panel-title">⟳ Updates</div><div class="live" id="updVer"></div></div><div class="panel-body">
<div class="hud-row"><div><b>Updates</b><div class="muted">On: when a new version is published, this PC downloads it, checks it and installs it by itself (the program restarts in about a minute; it waits while a drone or dock is flying). Off: nothing is installed. Admins only.</div></div><input class="toggle" type="checkbox" id="updAuto" onchange="updToggle(this.checked)"></div>
<div class="hud-row"><div><b id="updState">Checking for updates…</b><div class="muted" id="updSub"></div></div><span><button class="hud-btn" id="updCheck" onclick="updCheckNow()">Check now</button> <button class="hud-btn primary" id="updInstallBtn" onclick="updInstall()" hidden>Install now</button></span></div>
<div id="updAsk" class="hud-msg" hidden></div><div id="updMsg" class="hud-msg"></div>
</div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">⏻ System</div></div><div class="panel-body">
<div class="hud-row" id="cloudRow"><div><b>Phone access</b><div class="muted">Off: nothing leaves this PC. On: incidents (unknown faces and plates, drone responses) with one snapshot each go to your portal account, and the portal can ask for live pictures of a camera while you watch on your phone. Cloud edition only.</div><div class="muted" id="cloudState"></div></div><input class="toggle" type="checkbox" data-key="cloud_incidents" onchange="save()"></div>
<div class="hud-row"><div><b>Telegram: intruder warnings only</b><div class="muted">On: Telegram gets only a warning when an intruder is detected (unknown person or vehicle, a confirmed intrusion, an unknown drone), questions that need your answer, and replies to what you ask the bot. Off: also known faces and plates, drone, route and patrol updates, reports and system notices.</div></div><input class="toggle" type="checkbox" data-key="telegram_intruders_only" onchange="save()"></div>
<div class="hud-row"><div><b>Stop the system when the browser closes</b><div class="muted">Off (recommended): cameras, alerts and drones keep guarding after you close the browser; the program starts by itself when you sign in to Windows.</div></div><input class="toggle" type="checkbox" data-key="stop_with_browser" onchange="save()"></div>
<div class="hud-row"><div><b>Shut down</b><div class="muted">Stops the dashboard, cameras' AI and drone services until the program is started again. Admins only.</div></div><button class="hud-btn danger" id="offBtn" onclick="shutdown()">Shut down system</button></div>
<div class="hud-row"><div><b>Log out and turn off</b><div class="muted">Signs you out and stops everything on this PC, Docker Desktop included, until you sign in to Windows again (or open the program from the desktop icon): then Docker and the system start by themselves. Admins only.</div></div><button class="hud-btn danger" id="logoutBtn" onclick="logoutOff()">Log out and turn off</button></div>
<div id="offMsg" class="hud-msg"></div>
</div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">▦ Tabs</div><div class="live">LICENCE + SWITCH</div></div><div class="panel-body">
<div class="hud-row"><div><b>Satellite tab</b><div class="muted">NASA satellite pictures of your places, fire alerts and public live cameras. <span id="licSat"></span></div></div><input class="toggle" type="checkbox" data-key="satellite_tab" onchange="save()"></div>
<div class="hud-row"><div><b>Detector drones tab</b><div class="muted">Drone detectors with a range, and the alarm when a drone that isn't yours comes near. <span id="licDet"></span></div></div><input class="toggle" type="checkbox" data-key="detector_tab" onchange="save()"></div>
</div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">⌂ Dashboard</div></div><div class="panel-body">
<div class="hud-row"><div><b>Camera live feed on the dashboard</b><div class="muted">Off: the main camera's live video is not shown (or streamed) on the dashboard.</div></div><input class="toggle" type="checkbox" data-key="dashboard_camera_feed" onchange="save()"></div>
</div></section>
<section class="panel"><div class="panel-head"><div class="panel-title">◎ AI &amp; devices</div><div class="live">LIVE</div></div><div class="panel-body">
<p class="muted" style="margin-top:0">The same switches as on the Dashboard. Face recognition and number-plate reading are part of the camera AI.</p>
<div class="hud-row"><div><b>Camera AI</b><div class="muted">People and vehicles, faces and number plates on the cameras. <span id="aiCamState"></span></div></div><input class="toggle" type="checkbox" id="aiCam" onchange="aiSet('cam',this)"></div>
<div class="hud-row"><div><b>Drone AI</b><div class="muted">The same detection on the drones' video. <span id="aiDroneState"></span></div></div><input class="toggle" type="checkbox" id="aiDrone" onchange="aiSet('drone',this)"></div>
<div class="hud-row"><div><b>Drone tracking assist</b><div class="muted">Helps keep a chosen person or vehicle in the middle of the drone's picture while you fly. <span id="aiTrackState"></span></div></div><input class="toggle" type="checkbox" id="aiTrack" onchange="aiSet('track',this)"></div>
<div class="hud-row"><div><b>Other objects list</b><div class="muted">Shows other things the AI sees (animals, bags, bicycles…) in a list on the Dashboard.</div></div><input class="toggle" type="checkbox" id="aiObj" onchange="aiSet('obj',this)"></div>
<div id="aiMsg" class="hud-msg"></div>
<div id="msg" class="hud-msg" style="display:none"></div>
</div></section>
</main>
<script>let cfg={};async function load(){cfg=await fetch('/api/customer/settings').then(r=>r.json());document.querySelectorAll('[data-key]').forEach(x=>x.checked=!!cfg[x.dataset.key]);casingVisits.value=cfg.casing_visits??3;casingHours.value=cfg.casing_hours??24;
  const lic=cfg._licensed||{};[['licSat','satellite','satellite_tab'],['licDet','drone_detector','detector_tab']].forEach(([id,k,key])=>{const on=!!lic[k],box=document.querySelector(`[data-key="${key}"]`);
    document.getElementById(id).innerHTML=on?'<span style="color:#7dffc1">Included in this licence.</span>':'<span style="color:#ff9ea8">Not in this licence: ask your provider to switch it on.</span>';if(box)box.disabled=!on})}async function save(){document.querySelectorAll('[data-key]').forEach(x=>cfg[x.dataset.key]=x.checked);cfg.casing_visits=Number(casingVisits.value||3);cfg.casing_hours=Number(casingHours.value||24);let d=await fetch('/api/customer/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)}).then(r=>r.json());if(!d.ok){msg.style.display='';msg.textContent=d.message||'Could not save.'}
  if(d.ok&&('satellite_tab' in cfg))document.querySelectorAll('a[href="/satellite"],a[href="/drone-detector"]').forEach(a=>{const k=a.getAttribute('href')==='/satellite'?'satellite_tab':'detector_tab';a.style.setProperty('display',cfg[k]&&(cfg._licensed||{})[k==='satellite_tab'?'satellite':'drone_detector']?'':'none','important')})}
fetch('/api/cloud/sync').then(r=>r.json()).then(c=>{if(c.onprem){cloudRow.style.display='none';return}
  cloudState.textContent=!c.paired?'This PC is not paired with the portal yet.':c.synced===false?'Last sync failed: '+c.error:c.synced?`Synced ${new Date(c.last*1000).toLocaleTimeString()} · ${c.incidents_sent} incident updates sent`+(c.watching?` · ${c.watching} watching live`:''):''});
let upd={};
async function updLoad(check){try{upd=await fetch('/api/updates'+(check?'?check=1':''),{cache:'no-store'}).then(r=>r.json())}catch(e){return}updShow()}
function updShow(){updAuto.checked=!!upd.auto;updVer.textContent=(upd.current||'')+' · '+(upd.edition==='onprem'?'ON-PREM':'ONLINE');
  const ib=document.getElementById('updInstallBtn');ib.hidden=!upd.available||!!upd.installing;ib.textContent=upd.available?'Install '+upd.available+' now':'Install now';
  updState.textContent=upd.installing?'Installing '+upd.installing+'…':upd.available?'New version '+upd.available+' is available.':upd.checked_at?'This PC has the newest version ('+upd.current+').':'Not checked yet.';
  updSub.textContent=['Channel: '+(upd.channel_name||'')+(upd.channel==='pinned'&&upd.target?' '+upd.target:'')+(upd.channel==='normal'&&upd.target?' ('+upd.target+')':'')+'.',
    upd.target_older?'That is older than this PC, so it stays on '+upd.current+'.':'',upd.waiting?'Waiting: '+upd.waiting:'',upd.available&&!upd.auto?'Updates are off: it will not install by itself.':'',
    upd.available&&upd.auto&&upd.skipped===upd.available?'You chose not to install this version automatically.':'',
    upd.error||'',upd.checked_at?'Last checked '+new Date(upd.checked_at*1000).toLocaleString()+'.':''].filter(Boolean).join(' ')}
function updAskShow(){updAsk.hidden=false;updAsk.className='hud-msg';
  updAsk.innerHTML=`Version <b>${upd.available}</b> is ready. Install it now? <button class="hud-btn primary" onclick="updInstall()">Install now</button> <button class="hud-btn" onclick="updSkip()">Not now</button>`}
async function updPost(path,body){const r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body||{})});
  const d=await r.json().catch(()=>({ok:false,error:'No answer.'}));if(r.status===403)d.error='Only an admin can change updates.';return d}
async function updToggle(on){const d=await updPost('/api/updates',{auto:on});if(!d.ok){updMsg.className='hud-msg bad';updMsg.textContent=d.error;updAuto.checked=!on;return}
  upd=d;updShow();updMsg.className='hud-msg';updMsg.textContent=on?'Updates on.':'Updates off: new versions will not be installed.';updAsk.hidden=true;if(d.ask)updAskShow()}
async function updInstall(){if(!await uiConfirm('Install '+(upd.available||'the new version')+' now? The program closes and starts again in about a minute.'))return;
  updAsk.hidden=true;const d=await updPost('/api/updates/install');updMsg.className='hud-msg'+(d.ok?'':' bad');updMsg.textContent=d.ok?d.message:d.error;updLoad()}
async function updSkip(){const d=await updPost('/api/updates/skip',{version:upd.available});updAsk.hidden=true;
  updMsg.className='hud-msg';updMsg.textContent=d.ok?'Not installed. Newer versions will install by themselves.':d.error;updLoad()}
async function updCheckNow(){updState.textContent='Checking…';await updLoad(true)}
updLoad();setInterval(updLoad,60000);
async function logoutOff(){const b=logoutBtn;if(!b.dataset.arm){b.dataset.arm=1;b.textContent='Click again to log out and turn off';setTimeout(()=>{delete b.dataset.arm;b.textContent='Log out and turn off'},4000);return}
  b.disabled=true;offMsg.className='hud-msg';offMsg.textContent='Turning off…';
  const r=await fetch('/api/system/logout',{method:'POST'}).catch(()=>null);const d=r?await r.json().catch(()=>({ok:false})):{ok:false,error:'No answer.'};
  if(r&&r.status===403)d.error='Only an admin can turn the system off.';
  if(d.ok){document.body.innerHTML='<main class="hud-main narrow"><h1 class="page-title">Logged out</h1><p class="muted">The system and Docker Desktop are turning off. Cameras and drones are no longer guarded. Everything starts again by itself when you sign in to Windows, or from the desktop icon. You can close this window.</p></main>'}
  else{b.disabled=false;offMsg.className='hud-msg bad';offMsg.textContent=d.error||'Could not turn off.'}}
async function shutdown(){const b=offBtn;if(!b.dataset.arm){b.dataset.arm=1;b.textContent='Click again to shut down';setTimeout(()=>{delete b.dataset.arm;b.textContent='Shut down system'},4000);return}
  b.disabled=true;offMsg.className='hud-msg';offMsg.textContent='Shutting down…';
  const d=await fetch('/api/system/shutdown',{method:'POST'}).then(r=>r.json()).catch(()=>({ok:false,error:'No answer.'}));
  if(d.ok){document.body.innerHTML='<main class="hud-main narrow"><h1 class="page-title">System stopped</h1><p class="muted">Cameras and drones are no longer guarded. Start the program again from the desktop icon. You can close this window.</p></main>'}
  else{b.disabled=false;offMsg.className='hud-msg bad';offMsg.textContent=d.error||'Could not shut down.'}}
load()</script><script>
const AI={cam:['/api/camera/status','/api/camera/toggle','aiCam','aiCamState'],drone:['/api/drone/status','/api/drone/toggle','aiDrone','aiDroneState'],
  track:['/api/drone/tracking/status','/api/drone/tracking/toggle','aiTrack','aiTrackState'],obj:['/api/object_ai/status','/api/object_ai/toggle','aiObj','']};
async function aiLoad(){for(const [k,[st,,box,lab]] of Object.entries(AI)){try{const d=await fetch(st,{cache:'no-store'}).then(r=>r.json());
  const b=document.getElementById(box);if(document.activeElement!==b)b.checked=!!d.enabled;
  if(lab)document.getElementById(lab).textContent=d.mqtt===false?'(the AI service is not answering: is Docker running?)':''}catch(e){}}}
async function aiSet(k,box){const [,tg]=AI[k];box.disabled=true;
  try{const r=await fetch(tg,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({enabled:box.checked})});const d=await r.json().catch(()=>({}));
    const m=document.getElementById('aiMsg');m.className='hud-msg '+(r.ok&&d.ok!==false?'ok':'bad');
    m.textContent=r.ok&&d.ok!==false?'Done.':(r.status===403&&!d.error?'Only admins can change this.':d.error||'Not changed.');if(!(r.ok&&d.ok!==false))box.checked=!box.checked}
  finally{box.disabled=false}}
aiLoad();setInterval(aiLoad,10000);
</script>""", active="settings")
@app.route("/settings")
def customer_settings_page():return Response(SETTINGS_PAGE,mimetype="text/html")
@app.route("/api/customer/settings",methods=["GET","POST"])
def customer_settings_api():
    global camera_ai_enabled,drone_enabled_runtime,drone_ai_enabled
    if request.method=="GET":return jsonify({**_load_customer_settings(),"_licensed":{k:feature_licensed(k) for k in TAB_FEATURES}})
    cfg=_save_customer_settings(request.get_json(silent=True) or {})
    try:camera_ai_enabled=bool(cfg["camera_ai"])
    except Exception:pass
    try:drone_enabled_runtime=bool(cfg["drone_runtime"])
    except Exception:pass
    try:drone_ai_enabled=bool(cfg["drone_ai"])
    except Exception:pass
    return jsonify({"ok":True,"settings":cfg})

# ============================================================
# MAPS THAT WORK OFFLINE
# Leaflet ships with the app, and every map tile the dashboard shows is kept on disk, so a site that
# looked at its map once while online still has it without internet.
# ============================================================
import sys as _sys
VENDOR_DIR = os.path.join(getattr(_sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "static")
TILE_DIR = os.path.join(os.environ.get("AI_SECURITY_DATA") or os.path.dirname(BASE_FOLDER), "map_tiles")
TILE_SOURCES = {"osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", "png", "image/png"),
                "sat": ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", "jpg", "image/jpeg")}
TILE_REFRESH_DAYS = 30
_tile_stats = {"at": 0.0, "tiles": 0, "mb": 0.0}


@app.route("/vendor/leaflet/<path:filename>")
def vendor_leaflet(filename):
    return send_from_directory(os.path.join(VENDOR_DIR, "leaflet"), filename, max_age=7 * 86400)


@app.route("/tiles/<layer>/<int:z>/<int:x>/<int:y>")
def map_tile(layer, z, x, y):
    """A map tile from the local cache, fetched (and kept) when online. Old tiles are refreshed when possible."""
    src = TILE_SOURCES.get(layer)
    if not src or not (0 <= z <= 20 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return Response(status=404)
    path = os.path.join(TILE_DIR, layer, str(z), str(x), f"{y}.{src[1]}")
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > TILE_REFRESH_DAYS * 86400:
        try:
            r = requests.get(src[0].format(z=z, x=x, y=y), timeout=6,
                             headers={"User-Agent": f"AI-Security-Command-Center/{APP_VERSION}"})
            if r.ok and len(r.content) > 50:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path + ".tmp", "wb") as f:
                    f.write(r.content)
                _replace_file(path + ".tmp", path)
        except Exception:
            pass  # offline: use the saved tile if there is one
    if not os.path.exists(path):
        return Response(status=404)
    return send_from_directory(os.path.dirname(path), os.path.basename(path), mimetype=src[2], max_age=86400)


def map_cache_stats():
    if time.time() - _tile_stats["at"] > 60:
        n = size = 0
        for root, _, files in os.walk(TILE_DIR):
            for f in files:
                if not f.endswith(".tmp"):
                    n += 1
                    size += os.path.getsize(os.path.join(root, f))
        _tile_stats.update(at=time.time(), tiles=n, mb=round(size / 1e6, 1))
    return {"tiles": _tile_stats["tiles"], "mb": _tile_stats["mb"]}

# ============================================================
# SIGN-IN, USERS, AUDIT LOG, INCIDENTS, SHUTDOWN (web_access.py, web_records.py)
# ============================================================
app.secret_key = user_accounts.secret_key(os.path.join(DATA_FOLDER, "session.key"))
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=12 * 3600)
web_access.setup(app, DATA_FOLDER, hud_page)
web_records.setup(app, STORE, INCIDENTS, hud_page, _load_customer_settings,
                  data_folder=DATA_FOLDER, event_folder=EVENT_FOLDER, version=APP_VERSION)
USERS_FILE = web_access.USERS_FILE
current_user = web_access.current_user
html_escape = web_access.html_escape
audit_record = web_records.audit_record
_audit_actor = web_records._audit_actor
_browser_pages = web_records._browser_pages
_login_fails = web_access._login_fails


# ============================================================
# WEB ROUTES
# ============================================================

def _dashboard_context():
    events = get_events(8)
    history_events = get_events(None)
    def decorate_event_images(items):
        for event in items:
            snapshot = event.get("Snapshot", "")
            if snapshot:
                snapshot = snapshot.replace("\\", "/")
                event["image_file"] = os.path.basename(snapshot)
            else:
                event["image_file"] = ""
            # A drone response keeps the drone's own view and video beside the camera snapshot.
            stem = os.path.splitext(event["image_file"])[0]
            for key, ext in (("drone_image", "_drone.jpg"), ("drone_clip", "_drone.mp4")):
                event[key] = stem + ext if stem and os.path.exists(os.path.join(EVENT_FOLDER, stem + ext)) else ""
    decorate_event_images(events)
    decorate_event_images(history_events)
    for event in events + history_events:
        event["event_key"] = event_key(event)
    return events, history_events

@app.route("/")
def dashboard():
    if not onprem_mode():
        if edition.EDITION == "onprem":
            return redirect("/license")  # on-prem edition: a license file, never cloud pairing
        edge_cfg = load_edge_agent_config()
        if not str(edge_cfg.get("device_token") or "").strip():
            return Response(PAIRING_PAGE, mimetype="text/html")
    events, history_events = _dashboard_context()
    page = PAGE
    if not _load_customer_settings().get("dashboard_camera_feed"):
        # Settings → Dashboard → "Camera live feed": off hides the panel and its switch, so nothing is streamed.
        page = (page.replace('<div id="cameraFeedPanel">', '<div id="cameraFeedPanel" hidden style="display:none">', 1)
                .replace(CAMERA_FEED_SWITCH, "", 1))
    return render_template_string(page, events=events, history_events=history_events)

@app.route("/settings/<section>")
def settings_section_page(section):
    if section not in SECTION_PAGES:
        return redirect("/settings")
    if not onprem_mode() and not str(load_edge_agent_config().get("device_token") or "").strip():
        return redirect("/")  # not paired yet: the dashboard shows the pairing page
    events, history_events = _dashboard_context()
    return render_template_string(SECTION_PAGES[section], events=events, history_events=history_events)


@app.route("/api/license", methods=["GET", "POST"])
def api_license():
    """On-prem licence status (with this PC's Machine ID) and licence installation."""
    if request.method == "POST":
        raw = request.get_data(as_text=True) or ""
        try:
            doc = json.loads(raw)
        except Exception:
            return jsonify({"ok": False, "error": "That is not a licence file."}), 400
        ok, reason, payload = licensing.verify(doc)
        if not ok:
            return jsonify({"ok": False, "error": reason}), 400
        tmp = LICENSE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        _replace_file(tmp, LICENSE_FILE)
        check_offline_license()
        with cloud_lock:
            cloud_state["usage"] = local_source_usage()
        return jsonify({"ok": True, "message": "Licence installed.", "license": offline_license["payload"]})
    payload = offline_license.get("payload") or {}
    return jsonify({"ok": True, "machine_id": licensing.machine_id(), "edition": edition.EDITION,
                    "product": edition.PRODUCT_NAME, "valid": onprem_mode(),
                    "reason": offline_license.get("reason"), "customer": payload.get("customer"),
                    "plan": payload.get("plan"), "expires": payload.get("expires"), "license_id": payload.get("license_id"),
                    "features": payload.get("features") or [], "limits": payload.get("limits") or {},
                    "usage": local_source_usage(), "online": _online_licence()})


def _online_licence():
    """An online-edition PC paired with the portal: its licence comes from the portal account (no file)."""
    if onprem_mode() or edition.EDITION == "onprem" or not str(load_edge_agent_config().get("device_token") or "").strip():
        return None
    with cloud_lock:
        c = dict(cloud_state)
    return {"licensed": bool(c.get("licensed")), "plan": c.get("plan_code") or "", "status": c.get("organization_status") or "",
            "features": sorted(k for k, v in (c.get("features") or {}).items() if (v or {}).get("enabled")),
            "limits": c.get("limits") or {}, "usage": c.get("usage") or {}, "trial_ends_at": c.get("trial_ends_at") or None,
            "connected": bool(c.get("connected"))}


@app.route("/license")
def license_page():
    return Response(LICENSE_PAGE, mimetype="text/html")


@app.route("/legacy")
def legacy_dashboard():
    # Old address of the full dashboard, which is now the main page.
    return redirect("/", code=301)


@app.route(
    "/video_feed"
)
def video_feed():
    return Response(
        generate_frames(),
        mimetype=(
            "multipart/"
            "x-mixed-replace;"
            " boundary=frame"
        ),
    )


@app.route(
    "/drone_video_feed"
)
def drone_video_feed():
    if not cloud_feature_enabled("drone_live"):
        return Response("Drone Live is disabled by the SaaS subscription.", status=403)
    return Response(
        generate_drone_frames(),
        mimetype=(
            "multipart/"
            "x-mixed-replace;"
            " boundary=frame"
        ),
    )


@app.route(
    "/events/<path:filename>"
)
def event_image(filename):
    return send_from_directory(
        EVENT_FOLDER,
        filename
    )


# ============================================================
# START
# ============================================================


# ---------------- V10.5 LOCAL CAMERA AUTO-RECOVERY ----------------
# This subsystem is intentionally local-only: camera credentials never leave this PC.
RECOVERY_STATE_PATH = os.path.join(BASE_FOLDER, "camera_recovery_v11.json")
# The live config first; C:\frigate only for PCs still running a pre-V11.1 Frigate container.
FRIGATE_CONFIG_CANDIDATES = [
    LIVE_FRIGATE_CONFIG,
    r"C:\frigate\config\config.yaml",
    r"C:\frigate\config\config.yml",
]
RECOVERY_INTERVAL_SECONDS = 10
_recovery_stop = threading.Event()
_recovery_lock = threading.Lock()

def _active_windows_ipv4():
    """Prefer an adapter with a real default gateway; ignore WSL/Docker/APIPA/loopback."""
    ps = r"""$x=Get-NetIPConfiguration | Where-Object {$_.IPv4DefaultGateway -and $_.IPv4Address};
$x | ForEach-Object {[PSCustomObject]@{Alias=$_.InterfaceAlias;IP=$_.IPv4Address.IPAddress;Gateway=$_.IPv4DefaultGateway.NextHop}} | ConvertTo-Json -Compress"""
    try:
        p=run_background_command(["powershell","-NoProfile","-Command",ps],capture_output=True,text=True,timeout=5)
        raw=(p.stdout or "").strip()
        if raw:
            items=json.loads(raw)
            if isinstance(items,dict): items=[items]
            for x in items:
                ip=x.get("IP","")
                alias=(x.get("Alias") or "").lower()
                if ipaddress.ip_address(ip).is_private and not ip.startswith("169.254.") and not any(v in alias for v in ("wsl","docker","vethernet")):
                    return x
    except Exception:
        pass
    return {"Alias":"","IP":_lan_ip(),"Gateway":""}

def _network_signature():
    """Stable identity for the active LAN. Changes when Windows moves to another Wi-Fi/router."""
    a=_active_windows_ipv4()
    ip=str(a.get("IP") or "")
    gw=str(a.get("Gateway") or "")
    alias=str(a.get("Alias") or "")
    try:
        net=str(ipaddress.ip_network(ip+"/24",strict=False).network_address)+"/24"
    except Exception:
        net=""
    return {"alias":alias,"ip":ip,"gateway":gw,"network":net}

def _ip_on_active_lan(ip):
    a=_active_windows_ipv4()
    local=str(a.get("IP") or "")
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(local+"/24",strict=False)
    except Exception:
        return False

def _neighbor_mac(ip):
    """Read the MAC Windows currently associates with an IP, without touching RTSP."""
    try:
        p=run_background_command(["arp","-a"],capture_output=True,text=True,timeout=3)
        for line in (p.stdout or "").splitlines():
            m=re.search(r"^\s*"+re.escape(str(ip))+r"\s+([0-9a-fA-F-]{17})\s+",line)
            if m:return m.group(1).lower()
    except Exception:
        pass
    return None

def _frigate_config_path():
    for p in FRIGATE_CONFIG_CANDIDATES:
        if os.path.exists(p): return p
    return None

def _load_recovery_state():
    try:
        with open(RECOVERY_STATE_PATH,"r",encoding="utf-8") as f:return json.load(f)
    except Exception:return {"cameras":{}}

def _save_recovery_state(s):
    os.makedirs(os.path.dirname(RECOVERY_STATE_PATH),exist_ok=True)
    tmp=RECOVERY_STATE_PATH+".tmp"
    with open(tmp,"w",encoding="utf-8") as f:
        json.dump(s,f,indent=2)
        f.flush(); os.fsync(f.fileno())
    _replace_file(tmp,RECOVERY_STATE_PATH)

def _camera_source_parts(url):
    # Do not log returned user/password.
    from urllib.parse import urlsplit, unquote
    u=urlsplit(url)
    # urlsplit leaves %-escapes in place: decode them so rebuilding the URL (which quotes them) keeps the password right.
    return unquote(u.username or ""),unquote(u.password or ""),u.hostname or "",u.port or 554,u.path or "/stream1"

def _rtsp_auth_probe(url, timeout=4):
    """Use OpenCV only as a last-mile stream check; URL is never logged."""
    result={"ok":False}
    def run():
        cap=None
        try:
            cap=cv2.VideoCapture(url,cv2.CAP_FFMPEG)
            ok,frame=cap.read()
            result["ok"]=bool(ok and frame is not None)
        except Exception:pass
        finally:
            try:
                if cap:cap.release()
            except Exception:pass
    t=threading.Thread(target=run,daemon=True);t.start();t.join(timeout)
    return bool(result["ok"])

def _arp_neighbors_on_active_lan():
    a=_active_windows_ipv4(); ip=a.get("IP","")
    if not ip:return a,{}
    try:net=ipaddress.ip_network(ip+"/24",strict=False)
    except Exception:return a,{}
    # Brief parallel ping sweep populates ARP, but never probes application ports on all 254 hosts.
    hosts=[str(h) for h in net.hosts() if str(h)!=ip]
    def ping(h):
        try:run_background_command(["ping","-n","1","-w","60",h],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=.5)
        except Exception:pass
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
        list(ex.map(ping,hosts))
    found={}
    try:
        p=run_background_command(["arp","-a"],capture_output=True,text=True,timeout=3)
        for line in (p.stdout or "").splitlines():
            m=re.search(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17})\s+",line)
            if m and ipaddress.ip_address(m.group(1)) in net:
                found[m.group(1)]=m.group(2).lower()
    except Exception:pass
    return a,found

def _backup_file(path):
    stamp=time.strftime("%Y%m%d-%H%M%S")
    dst=path+".backup-"+stamp
    shutil.copy2(path,dst)
    return dst

def _docker_restart_frigate():
    try:
        p=run_background_command(["docker","restart","frigate"],capture_output=True,text=True,timeout=35)
        if p.returncode==0:return True
    except Exception:pass
    # Frigate's documented MQTT restart command; the container must auto-restart.
    try:
        import paho.mqtt.publish as publish
        publish.single("frigate/restart",payload="",qos=1,retain=False,hostname=MQTT_HOST,port=MQTT_PORT)
        time.sleep(3)
        return True
    except Exception:return False

def _wait_for_frigate(timeout=45):
    """Wait for Frigate HTTP to return after a controlled restart."""
    deadline=time.time()+timeout
    while time.time()<deadline:
        try:
            import urllib.request
            ctx=ssl._create_unverified_context()
            with urllib.request.urlopen("https://127.0.0.1:8971/api/version",timeout=2,context=ctx) as r:
                if 200 <= r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (401,403):return True
        except Exception:
            pass
        time.sleep(2)
    return False

def _discover_same_camera(camera_name, expected_mac, old_url):
    user,pw,old_ip,port,old_stream=_camera_source_parts(old_url)
    if not user or pw is None:return None
    adapter,neighbors=_arp_neighbors_on_active_lan()
    candidates=[]
    # V10.9: camera identity follows the physical MAC across Wi-Fi/router changes.
    if expected_mac:
        candidates=[ip for ip,mac in neighbors.items() if mac.lower()==expected_mac.lower()]
        # Do not immediately fall back to a random RTSP device when we know the camera identity.
        # A second ARP population pass handles Windows changing adapters/networks.
        if not candidates:
            adapter,neighbors=_arp_neighbors_on_active_lan()
            candidates=[ip for ip,mac in neighbors.items() if mac.lower()==expected_mac.lower()]
    # Enroll identity explicitly instead of sending saved credentials to unknown devices.
    if not expected_mac:return None
    # Prefer the previously working stream (main quality first), then the other Tapo stream.
    paths=[]
    for p in (old_stream,"/stream1","/stream2"):
        if p not in paths:paths.append(p)
    from urllib.parse import quote
    for ip in candidates:
        if not _port(ip,port,.5):
            return {"ip":ip,"mac":neighbors.get(ip),"stream":old_stream,"adapter":adapter,"stream_ready":False}
        for pth in paths:
            url=f"rtsp://{quote(user,safe='')}:{quote(pw,safe='')}@{ip}:{port}{pth}"
            # Give the stream the user had more time before falling back to another one.
            if _rtsp_auth_probe(url,8 if pth==old_stream else 4):
                return {"ip":ip,"mac":neighbors.get(ip),"stream":pth,"adapter":adapter,"stream_ready":True}
        return {"ip":ip,"mac":neighbors.get(ip),"stream":old_stream,"adapter":adapter,"stream_ready":False}
    return None

def _rtsp_entry(src):
    """(index, url) of a go2rtc stream's RTSP source, or (None, None)."""
    items = src if isinstance(src, list) else [src]
    for i, u in enumerate(items):
        if isinstance(u, str) and u.lower().startswith("rtsp://"):
            return i, u
    return None, None


def _lan_cameras(cfg):
    """{name: (index, url)}: every camera and recorder channel fed straight from a device on the local network
    (drones and this PC's own relays are left out)."""
    out = {}
    for name, src in ((cfg.get("go2rtc") or {}).get("streams") or {}).items():
        name = str(name)
        if _is_drone_name(name) or name.startswith(VIRTUAL_PREFIX):
            continue
        i, url = _rtsp_entry(src)
        if url is None:
            continue
        try:
            ip = ipaddress.ip_address(_camera_source_parts(url)[2])
        except ValueError:
            continue
        if ip.is_private and not ip.is_loopback:
            out[name] = (i, url)
    return out


def _safe_update_camera_hosts(updates):
    """Point cameras at new addresses: updates = {name: (new_ip, new_path or None)}. Only the source host (and path)
    change; one config write, one Frigate restart, and everything is put back if Frigate doesn't come back."""
    path = _frigate_config_path()
    if not path:
        return False, "Frigate config not found"
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    from urllib.parse import quote
    candidate = copy.deepcopy(cfg)
    streams = (candidate.get("go2rtc") or {}).get("streams") or {}
    for name, (new_ip, new_path) in updates.items():
        i, old = _rtsp_entry(streams.get(name))
        if old is None:
            return False, f"Camera source not found: {name}"
        user, pw, _host, port, stream = _camera_source_parts(old)
        query = old.split("?", 1)[1] if "?" in old else ""  # recorder channels keep e.g. ?channel=2&subtype=0
        auth = f"{quote(user, safe='')}:{quote(pw, safe='')}@" if user else ""
        new = f"rtsp://{auth}{new_ip}:{port}{new_path or stream}" + (f"?{query}" if query and "?" not in (new_path or "") else "")
        if isinstance(streams[name], list):
            streams[name][i] = new
        else:
            streams[name] = new
    rendered = yaml.safe_dump(candidate, sort_keys=False, allow_unicode=True)
    yaml.safe_load(rendered)
    backup = _backup_file(path)
    tmp = path + ".recovery.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(rendered)
        _replace_file(tmp, path)
        if not _docker_restart_frigate() or not _wait_for_frigate():
            shutil.copy2(backup, path)
            _docker_restart_frigate()
            _wait_for_frigate(30)
            return False, "Frigate did not recover after the update; the previous configuration was restored"
        return True, backup
    except Exception:
        try:
            shutil.copy2(backup, path)
            _docker_restart_frigate()
        except Exception:
            pass
        return False, "Update failed; the previous configuration was restored"


def _safe_update_camera_host(camera_name, new_ip, new_stream=None):
    return _safe_update_camera_hosts({camera_name: (new_ip, new_stream)})


def _recover_all(only=None):
    """One pass over every camera and recorder on the local network.

    A device still at its address is marked online and its MAC (the network card's fixed id) is learned. A device that
    moved (new Wi-Fi or router, new DHCP address) is found again by that MAC with one shared network sweep, checked,
    and all moves are written in one config update with one Frigate restart. A device whose MAC was never learned is
    not searched for: its password is never sent to unknown devices. Recorder channels share one address and move
    together.
    """
    path = _frigate_config_path()
    if not path:
        return {"ok": False, "state": "config_missing", "message": "Frigate config.yaml/config.yml was not found", "cameras": {}}
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cams = _lan_cameras(cfg)
    if only:
        cams = {n: v for n, v in cams.items() if n in only}
    state = _load_recovery_state()
    recs = state.setdefault("cameras", {})
    now, net = int(time.time()), _network_signature()
    groups = {}
    for name, (_i, url) in cams.items():
        groups.setdefault(_camera_source_parts(url)[2], []).append(name)
    neighbors, sweeps, updates, results = None, 0, {}, {}

    def mark(names, **fields):
        for n in names:
            recs.setdefault(n, {}).update(last_check=now, **fields)
            results[n] = fields.get("status")

    for ip, names in groups.items():
        group = [recs.setdefault(n, {}) for n in names]
        prev = next((r.get("network") for r in group if r.get("network")), None) or {}
        changed = any(prev.get(k) and net.get(k) and prev[k] != net[k] for k in ("gateway", "network"))
        mac = next((r.get("mac") for r in group if r.get("mac")), "").lower()
        url = cams[names[0]][1]
        _user, _pw, _h, port, stream = _camera_source_parts(url)
        on_lan, cur_mac = _ip_on_active_lan(ip), None
        if on_lan:
            try:
                run_background_command(["ping", "-n", "1", "-w", "120", ip], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
            except Exception:
                pass
            cur_mac = (_neighbor_mac(ip) or "").lower()
        same_device = (not mac) or cur_mac == mac
        if not changed and on_lan and same_device and _port(ip, port, .5) and \
                (any(frigate_camera_online(n) for n in names) or _rtsp_auth_probe(url, 6)):
            mark(names, status="online", last_ip=ip, last_ok=now, network=net, **({"mac": cur_mac} if cur_mac else {}))
            continue
        if not mac:
            mark(names, status="offline", network=net,
                 note="Not seen online on this network yet, so it can't be found again automatically. Add it again in Devices.")
            continue
        new_ip = next((a for a, m in (neighbors or {}).items() if m.lower() == mac), None)
        while new_ip is None and sweeps < 2:  # one shared sweep; a second one if Windows is still switching networks
            neighbors = _arp_neighbors_on_active_lan()[1]
            sweeps += 1
            new_ip = next((a for a, m in neighbors.items() if m.lower() == mac), None)
        if new_ip is None:
            mark(names, status="offline", network=net)
            continue
        if new_ip == ip:  # same device, same address: a check just timed out (busy PC or network blip)
            mark(names, status="online", last_ip=ip, last_ok=now, network=net)
            continue
        if not _port(new_ip, port, .5):
            mark(names, status="stream_unavailable", last_ip=new_ip, network=net)
            continue
        from urllib.parse import quote
        u, p = _camera_source_parts(url)[:2]
        auth = f"{quote(u, safe='')}:{quote(p, safe='')}@" if u else ""
        query = ("?" + url.split("?", 1)[1]) if "?" in url else ""
        paths = [stream] + ([q for q in ("/stream1", "/stream2") if q != stream] if len(names) == 1 else [])
        good = next((q for q in paths if _rtsp_auth_probe(f"rtsp://{auth}{new_ip}:{port}{q}{query}", 8 if q == stream else 4)), None)
        if good is None:
            mark(names, status="stream_unavailable", last_ip=new_ip, network=net,
                 note="Found at its new address, but its video didn't answer. Check RTSP is on and the camera account.")
            continue
        for n in names:
            updates[n] = (new_ip, good if len(names) == 1 else None)
        mark(names, status="moving", last_ip=new_ip, network=net)
    if updates:
        ok, msg = _safe_update_camera_hosts(updates)
        for n, (new_ip, _p) in updates.items():
            recs[n].update(status="reconnected" if ok else "rollback", **({"last_ok": now} if ok else {"note": msg}))
            results[n] = recs[n]["status"]
    _save_recovery_state(state)
    return {"ok": all(v in ("online", "reconnected") for v in results.values()), "state": "checked",
            "cameras": results, "moved": sorted(updates)}


def _recover_camera(camera_name):
    """One camera (the older API and the Settings check); the recovery loop handles them all."""
    r = _recover_all(only=[camera_name])
    st = r.get("cameras", {}).get(camera_name)
    if st is None:
        return {"ok": False, "state": r.get("state") if not r.get("cameras") else "source_missing"}
    rec = (_load_recovery_state().get("cameras") or {}).get(camera_name) or {}
    return {"ok": st in ("online", "reconnected"), "state": st, "ip": rec.get("last_ip"), **({"message": rec["note"]} if rec.get("note") else {})}


def _recovery_loop():
    # Delay startup so Flask/Frigate can settle.
    _recovery_stop.wait(20)
    while not _recovery_stop.is_set():
        try:
            if _recovery_lock.acquire(blocking=False):
                try:
                    _recover_all()
                finally:
                    _recovery_lock.release()
        except Exception as e:
            print("Camera recovery error:", type(e).__name__)
        _recovery_stop.wait(RECOVERY_INTERVAL_SECONDS)

@app.route("/api/recovery/status")
def recovery_status():
    # Never return RTSP URLs or credentials.
    s=_load_recovery_state()
    return jsonify({"ok":True,"cameras":s.get("cameras",{}),
                    "adapter":_active_windows_ipv4()})


@app.route("/api/recovery/test-discovery",methods=["POST"])
def recovery_test_discovery():
    """Exercise identity/discovery against the live camera without editing Frigate."""
    path=_frigate_config_path()
    if not path:return jsonify({"ok":False,"state":"config_missing"}),404
    try:
        cfg=yaml.safe_load(open(path,encoding="utf-8")) or {}
        source=((cfg.get("go2rtc") or {}).get("streams") or {}).get(CAMERA_NAME)
        url=source[0] if isinstance(source,list) and source else source
        if not url:return jsonify({"ok":False,"state":"source_missing"}),404
        st=_load_recovery_state(); rec=(st.get("cameras") or {}).get(CAMERA_NAME) or {}
        found=_discover_same_camera(CAMERA_NAME,rec.get("mac"),url)
        if not found:return jsonify({"ok":False,"state":"not_found"}),404
        return jsonify({"ok":True,"state":"identified","ip":found["ip"],"mac":found.get("mac"),"stream":found["stream"],
                        "adapter":found.get("adapter")})
    except Exception as e:
        return jsonify({"ok":False,"state":"error","error_type":type(e).__name__,"message":str(e)[:160]}),500


@app.route("/api/recovery/simulate-ip-change",methods=["POST"])
def recovery_simulate_ip_change():
    """Dry-run the recovery pipeline. Never writes config and never restarts Frigate."""
    path=_frigate_config_path()
    if not path:
        return jsonify({"ok":False,"state":"config_missing"}),404
    try:
        with open(path,"r",encoding="utf-8") as f:
            cfg=yaml.safe_load(f) or {}
        source=((cfg.get("go2rtc") or {}).get("streams") or {}).get(CAMERA_NAME)
        old=source[0] if isinstance(source,list) and source else source
        if not old:
            return jsonify({"ok":False,"state":"source_missing"}),404
        user,pw,old_ip,port,old_stream=_camera_source_parts(old)
        st=_load_recovery_state()
        rec=(st.get("cameras") or {}).get(CAMERA_NAME) or {}
        found=_discover_same_camera(CAMERA_NAME,rec.get("mac"),old)
        if not found:
            return jsonify({"ok":False,"state":"camera_not_identified"}),404
        from urllib.parse import quote
        simulated_ip="192.0.2.10"  # RFC 5737 documentation-only address; never contacted.
        candidate=copy.deepcopy(cfg)
        fake=f"rtsp://{quote(user,safe='')}:{quote(pw,safe='')}@{simulated_ip}:{port}{found['stream']}"
        if isinstance(source,list):
            candidate["go2rtc"]["streams"][CAMERA_NAME][0]=fake
        else:
            candidate["go2rtc"]["streams"][CAMERA_NAME]=fake
        rendered=yaml.safe_dump(candidate,sort_keys=False,allow_unicode=True)
        yaml.safe_load(rendered)
        # Verify rollback source remains intact in memory. No disk write occurs.
        assert old != fake
        return jsonify({
            "ok":True,
            "state":"simulation_passed",
            "camera_identified":True,
            "current_ip":found["ip"],
            "mac":found.get("mac"),
            "stream":found["stream"],
            "candidate_yaml_valid":True,
            "backup_plan_ready":True,
            "rollback_plan_ready":True,
            "config_written":False,
            "frigate_restarted":False
        })
    except Exception as e:
        msg=re.sub(r"rtsp://[^\\s]+","rtsp://[REDACTED]",str(e),flags=re.I)
        return jsonify({"ok":False,"state":"simulation_error","error_type":type(e).__name__,"message":msg[:180]}),500

@app.route("/api/recovery/run",methods=["POST"])
def recovery_run():
    if not _recovery_lock.acquire(blocking=False):
        return jsonify({"ok":True,"state":"already_running","message":"Automatic recovery is already checking the camera."}),200
    try:
        return jsonify(_recover_all()),200
    finally:
        _recovery_lock.release()

def _start_v105_recovery():
    t=threading.Thread(target=_recovery_loop,name="camera-auto-recovery",daemon=True)
    t.start()
    return t
# ---------------- END V10.5 LOCAL CAMERA AUTO-RECOVERY ----------------

# ---------------- Phone access through the cloud (cloud_sync.py) ----------------
import cloud_sync as _cloud_sync_mod
EDGE_SYNC_URL = CLOUD_CONTROL_URL.rsplit("/", 1)[0] + "/edge-sync"
# One sign-in: portal accounts of this PC's company can sign in to this dashboard (web_access.portal_signin).
web_access.portal_link(EDGE_SYNC_URL, lambda: str(load_edge_agent_config().get("device_token") or "").strip(),
                       lambda: edition.EDITION != "onprem" and not onprem_mode())


def _cloud_sync_enabled():
    return (edition.EDITION != "onprem" and not onprem_mode() and bool(_load_customer_settings().get("cloud_incidents"))
            and premium_allowed("phone_access"))


def _event_file(snapshot):
    path = os.path.join(EVENT_FOLDER, os.path.basename(str(snapshot or "").replace("\\", "/")))
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


CLOUD_SYNC = _cloud_sync_mod.CloudSync(
    EDGE_SYNC_URL, lambda: str(load_edge_agent_config().get("device_token") or "").strip(), _cloud_sync_enabled, INCIDENTS,
    _event_file, lambda cam: _camera_snapshot(cam), lambda: [n for n in _frigate_camera_names() if not _is_drone_name(n)])


@app.route("/api/cloud/sync")
def api_cloud_sync():
    st = dict(CLOUD_SYNC.state)
    return jsonify({**st, "ok": True, "synced": st.pop("ok", None), "enabled": _cloud_sync_enabled(),
                    "onprem": edition.EDITION == "onprem" or onprem_mode(),
                    "paired": bool(str(load_edge_agent_config().get("device_token") or "").strip()),
                    "watching": len(CLOUD_SYNC.live)})


def main():
    """Start the dashboard web server. Called by `python dashboard.py` and by the packaged
    launcher (which imports this module, also when it is compiled to native code)."""
    _start_v105_recovery()
    start_drone_link()
    start_virtual_drones()
    start_robots()
    start_mavlink_drones()
    start_docks()
    threading.Thread(target=_enforce_source_limits_worker, daemon=True).start()
    start_assistant()
    CLOUD_SYNC.start()
    if updater_lib.frozen():
        UPDATER.start()  # checks for new versions (and installs them when Updates is on)
    print()
    print(
        "======================================"
    )
    print(
        "       " + edition.PRODUCT_NAME.upper()
    )
    print(
        "======================================"
    )
    print()
    print(
        "Dashboard:"
        f" http://localhost:{PORT}"
    )
    print(f"{APP_VERSION} CUSTOMER PLATFORM")
    print()

    # The browser polls several endpoints every second; logging each request
    # grew dashboard.log to hundreds of MB. Keep warnings and errors only.
    import logging
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    app.run(
        host="127.0.0.1",
        port=PORT,
        debug=False,
        threaded=True,
    )


if __name__ == "__main__":
    main()
