"""Forward decoded Remote ID and sensor measurements to the Command Center."""
import argparse
import json
import logging
import math
import queue
import re
import socket
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

LOG = logging.getLogger("ubuntu-detector")
MAX_PACKET = 65536
MAX_AGE_SECONDS = 5


def number(value, minimum, maximum):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and minimum <= result <= maximum else None


def normalize(message):
    """Convert live receiver records to the existing detector API schema."""
    if not isinstance(message, dict):
        return None
    if "sensor" in message:
        name = message["sensor"]
        detected = message.get("detected")
        confidence = number(message.get("confidence"), 0, 1)
        if not isinstance(name, str) or not name.strip() or not isinstance(detected, bool) or confidence is None:
            return None
        if message.get("kind") not in ("acoustic", "rf"):
            return None
        report = {"sensor": name.strip()[:40], "kind": message["kind"],
                  "detected": detected, "confidence": confidence}
        for key, bounds in {"bearing": (0, 360), "distance_m": (0.1, 20000),
                            "freq_mhz": (1, 100000), "rssi_dbm": (-150, 30)}.items():
            value = number(message.get(key), *bounds)
            if value is not None:
                report[key] = value
        return "/api/sensors/report", report

    # unix_rid_capture uses spaced field names; USB receivers may send
    # the OpenDroneID basic ID and location in separate nested structures.
    if message.get("type") not in (None, "rid", "remote_id"):
        return None
    if "uav latitude" in message:
        message = {"id": message.get("uav id"), "lat": message.get("uav latitude"),
                   "lon": message.get("uav longitude"), "alt": message.get("uav altitude"),
                   "speed": message.get("uav speed"), "heading": message.get("uav heading")}
        if message["alt"] == -1000:
            message["alt"] = None
        if message["speed"] == 255:
            message["speed"] = None
    elif isinstance(message.get("loc"), dict):
        basic = message.get("basic_id")
        ids = basic if isinstance(basic, list) else [basic]
        aircraft_id = next((entry.get("uas_id") for entry in ids
                            if isinstance(entry, dict) and entry.get("uas_id")), None)
        loc = message["loc"]
        message = {"id": aircraft_id, "lat": loc.get("lat"), "lon": loc.get("lon"),
                   "alt": loc.get("alt_geo"), "speed": loc.get("speed"), "heading": loc.get("dir")}
    ident = message.get("id") or message.get("uas_id")
    lat = number(message.get("lat"), -90, 90)
    lon = number(message.get("lon"), -180, 180)
    if not isinstance(ident, str) or not re.fullmatch(r"[\w.\-:]{1,40}", ident):
        return None
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    report = {"id": ident, "lat": lat, "lon": lon}
    for key, bounds in {"alt": (-999, 20000), "speed": (0, 254.9), "heading": (0, 360)}.items():
        value = number(message.get(key), *bounds)
        if value is not None:
            report[key] = value
    return "/api/remoteid/report", report


def decode_packet(raw):
    """Accept one JSON object, an array or an existing API batch envelope."""
    if len(raw) > MAX_PACKET:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        return []
    if isinstance(data, dict):
        for key in ("drones", "reports", "messages", "detections", "sensors", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    items = data if isinstance(data, list) else [data]
    return [report for item in items[:200] if (report := normalize(item)) is not None]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CommandCenter:
    def __init__(self, address, token):
        parsed = urlsplit(address)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("command_center must be an HTTP(S) base URL")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("command_center must be a base URL without a path or query")
        if not token or token == "REPLACE_ME" or any(c in token for c in "\r\n"):
            raise ValueError("Set a valid receiver_token in the private config file")
        self.address = address.rstrip("/")
        self.token = token
        self.opener = build_opener(NoRedirect())

    def send(self, path, report):
        request = Request(self.address + path, data=json.dumps(report, allow_nan=False).encode(),
                          headers={"Content-Type": "application/json", "X-RemoteID-Token": self.token},
                          method="POST")
        with self.opener.open(request, timeout=4) as response:
            result = json.loads(response.read(65536))
        if not isinstance(result, dict) or result.get("ok") is not True or result.get("accepted") != 1:
            raise ValueError("Command Center did not accept the report")


def enqueue(raw, pending):
    for report in decode_packet(raw):
        try:
            pending.put_nowait((time.monotonic(), report))
        except queue.Full:
            LOG.warning("Input queue is full; dropped a live report")
            return


def udp_input(port, pending, stop):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", port))
        listener.settimeout(1)
        LOG.info("Listening for local decoded UDP reports on port %d", port)
        while not stop.is_set():
            try:
                raw, _ = listener.recvfrom(MAX_PACKET)
            except socket.timeout:
                continue
            enqueue(raw, pending)


def serial_input(device, baud, pending, stop):
    import serial
    while not stop.is_set():
        try:
            with serial.Serial(device, baud, timeout=1) as source:
                LOG.info("Connected to USB receiver %s", device)
                buffer = bytearray()
                dropping = False
                while not stop.is_set():
                    chunk = source.read(source.in_waiting or 1)
                    for byte in chunk:
                        if byte == 10:
                            if not dropping:
                                enqueue(bytes(buffer), pending)
                            buffer.clear()
                            dropping = False
                        elif not dropping:
                            buffer.append(byte)
                            if len(buffer) > MAX_PACKET:
                                buffer.clear()
                                dropping = True
        except (OSError, serial.SerialException):
            LOG.warning("USB receiver %s unavailable; retrying in 3 seconds", device)
            stop.wait(3)


def run(config, use_stdin=False):
    center = CommandCenter(config["command_center"], config["receiver_token"])
    if use_stdin:
        for raw in sys.stdin.buffer:
            for path, report in decode_packet(raw):
                center.send(path, report)
                LOG.info("Command Center accepted a report")
        return
    pending = queue.Queue(maxsize=100)
    stop = threading.Event()
    port = int(config.get("local_udp_port", 32001))
    devices = config.get("serial_devices", [])
    if devices:
        import serial  # fail at startup if optional dependency is missing
    workers = [threading.Thread(target=udp_input, args=(port, pending, stop), daemon=True)]
    for device in devices:
        workers.append(threading.Thread(target=serial_input,
                                       args=(device, int(config.get("serial_baud", 115200)), pending, stop),
                                       daemon=True))
    for worker in workers:
        worker.start()
    try:
        while True:
            if not all(worker.is_alive() for worker in workers):
                raise RuntimeError("A receiver worker stopped")
            try:
                received, (path, report) = pending.get(timeout=1)
            except queue.Empty:
                continue
            if time.monotonic() - received > MAX_AGE_SECONDS:
                continue
            try:
                center.send(path, report)
            except (OSError, HTTPError, URLError, ValueError) as exc:
                LOG.warning("Report delivery failed (%s); waiting for fresh measurements", type(exc).__name__)
                stop.wait(1)
    finally:
        stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="Private JSON configuration file")
    parser.add_argument("--stdin", action="store_true", help="Read decoded JSON lines from standard input")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(args.config, encoding="utf-8") as source:
        config = json.load(source)
    try:
        run(config, args.stdin)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, RuntimeError, KeyError, ImportError) as exc:
        LOG.error("Detector stopped: %s", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
