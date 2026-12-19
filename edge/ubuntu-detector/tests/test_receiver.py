import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from receiver import CommandCenter, decode_packet, normalize


class ReceiverTests(unittest.TestCase):
    def test_unix_receiver(self):
        raw = {"uav id": "TEST-MINI3", "uav latitude": 45.4, "uav longitude": -75.7,
               "uav altitude": 50, "uav heading": 90, "uav speed": 5}
        path, report = normalize(raw)
        self.assertEqual(path, "/api/remoteid/report")
        self.assertEqual(report, {"id": "TEST-MINI3", "lat": 45.4, "lon": -75.7,
                                  "alt": 50, "heading": 90, "speed": 5})

    def test_usb_receiver(self):
        path, report = normalize({"type": "rid", "basic_id": [{"uas_id": "TEST-RID"}],
                                  "loc": {"lat": 45.4, "lon": -75.7, "alt_geo": 40,
                                          "speed": 2, "dir": 100}})
        self.assertEqual(path, "/api/remoteid/report")
        self.assertEqual(report["id"], "TEST-RID")
        self.assertEqual(report["heading"], 100)

    def test_invalid_records(self):
        for raw in (b"garbage", b'{"debug":"reading"}',
                    b'{"id":"TEST","lat":0,"lon":0}',
                    b'{"id":"TEST","lat":NaN,"lon":4}',
                    b'{"sensor":"mic","kind":"acoustic","confidence":0.7}',
                    b'{"type":"dji_wifi","mac":"TEST"}'):
            with self.subTest(raw=raw):
                self.assertEqual(decode_packet(raw), [])

    def test_sensor_clear_and_batch(self):
        clear = {"sensor": "North mic", "kind": "acoustic", "detected": False, "confidence": 0.8}
        reports = decode_packet(json.dumps({"detections": [clear, {"debug": "ignore"}]}).encode())
        self.assertEqual(reports, [("/api/sensors/report", clear)])

    def test_command_center_parser_contract(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))
        from dronedetect import split_payload
        _, rid = normalize({"uav id": "TEST", "uav latitude": 45.4, "uav longitude": -75.7})
        _, sensor = normalize({"sensor": "Mic", "kind": "acoustic", "detected": False, "confidence": 0.7})
        sensors, drones = split_payload([rid, sensor])
        self.assertEqual(drones[0]["id"], "TEST")
        self.assertEqual(sensors[0]["sensor"], "Mic")
        self.assertFalse(sensors[0]["detected"])

    def test_delivery(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("X-RemoteID-Token"), payload))
                self.send_response(200 if self.headers.get("X-RemoteID-Token") == "test-token" else 401)
                self.end_headers()
                self.wfile.write(b'{"ok":true,"accepted":1}')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                address = "http://127.0.0.1:" + str(server.server_port)
                report = {"id": "TEST", "lat": 45.4, "lon": -75.7}
                CommandCenter(address, "test-token").send("/api/remoteid/report", report)
                self.assertEqual(received[0], ("/api/remoteid/report", "test-token", report))
                with self.assertRaises(HTTPError):
                    CommandCenter(address, "wrong-token").send("/api/remoteid/report", report)
            finally:
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    unittest.main()
