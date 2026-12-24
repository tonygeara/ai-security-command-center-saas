"""Weapon inference geometry, suppression and the real admin-only configuration entry point."""
import numpy as np
import pytest


def test_raw_yolox_coordinates(d):
    from weapon_detector import SIZE, decode_output
    anchors = sum((SIZE // s) ** 2 for s in (8, 16, 32))
    output = np.zeros((1, anchors, 6), np.float32)
    # stride 8 cell at (10, 5), centre (84, 44), size (16, 16).
    output[0, 5 * (SIZE // 8) + 10] = [0.5, 0.5, np.log(2), np.log(2), 0.9, 0.9]
    found = decode_output(output, 0.5, 832, 500)
    assert len(found) == 1
    assert found[0]["box"] == [152, 72, 32, 32]
    assert found[0]["score"] == pytest.approx(0.81)
    assert not decode_output(output, 0.5, 832, 500, min_score=0.95)
    with pytest.raises(ValueError):
        decode_output(np.zeros((1, 10, 8)), 1, 400, 400)


def test_enabled_default_persistence_and_review_only(d, tmp_path):
    from weapon_detector import WeaponMonitor

    class Model:
        def status(self):
            return {"available": True, "loaded": True, "error": ""}

        def find(self, jpeg):
            return [] if jpeg.startswith(b"clear") else [{"label": "suspected weapon", "score": .8, "box": [2, 3, 4, 5]}]

    path = str(tmp_path / "settings.json")
    alerts = []
    frame = [b"frame1"]
    clock = [1]
    monitor = WeaponMonitor(path, Model(), lambda _: frame[0], lambda: ["front"],
                            lambda *args: alerts.append(args), clock=lambda: clock[0])
    assert monitor.status()["enabled"]
    monitor.tick()
    monitor.tick()  # cached image does not count twice
    assert not alerts
    frame[0] = b"frame2"
    monitor.tick()
    assert len(alerts) == 1
    frame[0] = b"frame3"
    monitor.tick()
    assert len(alerts) == 1
    clock[0] = 40
    frame[0] = b"clear1"
    monitor.tick()
    frame[0] = b"frame4"
    monitor.tick()
    frame[0] = b"frame5"
    monitor.tick()
    assert len(alerts) == 2
    monitor.set_enabled(False)
    monitor.tick()
    assert monitor.status()["cameras"] == {}
    restarted = WeaponMonitor(path, Model(), lambda _: b"frame", lambda: ["front"],
                              lambda *args: alerts.append(args))
    assert not restarted.status()["enabled"]
    restarted.set_enabled(True)
    assert restarted.status()["enabled"]
    with pytest.raises(ValueError):
        restarted.set_enabled("false")


def test_weapon_settings_endpoint_and_admin_roles(d, client, monkeypatch, tmp_path):
    from weapon_detector import WeaponMonitor
    monitor = WeaponMonitor(str(tmp_path / "settings.json"), d.WEAPON_MONITOR.model,
                            lambda _: None, lambda: [], lambda *args: None)
    monkeypatch.setattr(d, "WEAPON_MONITOR", monitor)
    assert client.get("/weapon-detector").status_code == 200
    assert client.get("/api/weapons").get_json()["enabled"] is True
    assert client.post("/api/weapons/settings", json={"enabled": False}).get_json()["enabled"] is False
    assert client.post("/api/weapons/settings", json={"enabled": "true"}).status_code == 400
    assert client.post("/api/weapons/settings", json=[True]).status_code == 400

    import users
    path = str(tmp_path / "users.json")
    monkeypatch.setattr(d.web_access, "USERS_FILE", path)
    users.add(path, "admin", "password for admin", "admin")
    users.add(path, "operator", "password for operator", "operator")
    users.add(path, "viewer", "password for viewer", "viewer")
    for role in ("operator", "viewer", "admin"):
        c = d.app.test_client()
        c.post("/login", data={"username": role, "password": "password for " + role})
        assert c.get("/api/weapons").get_json()["can_manage"] is (role == "admin")
        r = c.post("/api/weapons/settings", json={"enabled": True})
        assert r.status_code == (200 if role == "admin" else 403)


def test_weapon_alert_persists_evidence_and_incident(d, client, monkeypatch, tmp_path):
    import cv2
    from weapon_detector import EVENT_TYPE
    monkeypatch.setattr(d, "EVENT_FOLDER", str(tmp_path))
    spoken = []
    monkeypatch.setattr(d, "speak", lambda *args: spoken.append(args))
    image = np.full((100, 100, 3), 100, dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    d._weapon_alert("weapon-test", [{"label": "suspected weapon", "score": .91, "box": [10, 10, 20, 20]}],
                    encoded.tobytes())
    rows = d.STORE.q("SELECT id FROM events WHERE type=? ORDER BY id DESC", (EVENT_TYPE,))
    event = d.STORE.event(rows[0]["id"])
    try:
        assert event["Camera"] == "weapon-test"
        assert event["Identifier"] == "91%"
        assert d.INCIDENTS.get(event["incident"])["severity"] >= 2
        assert spoken and "review" in spoken[0][0].lower()
        assert client.get("/api/weapons").get_json()["events"][0]["id"] == event["id"]
        assert client.post("/api/incidents/" + str(event["incident"]),
                           json={"status": "reviewed"}).get_json()["ok"]
    finally:
        d.STORE.delete_event(event["id"])
        d.STORE.x("DELETE FROM incident_items WHERE incident=?", (event["incident"],))
        d.STORE.x("DELETE FROM incidents WHERE id=?", (event["incident"],))


def test_bundled_weapon_model_runs_in_opencv(d):
    import cv2
    from weapon_detector import WeaponModel
    model = WeaponModel(d.WEAPON_MODEL)
    assert model.status()["available"]
    ok, jpeg = cv2.imencode(".jpg", np.full((720, 1280, 3), 114, dtype=np.uint8))
    assert ok
    detections = model.find(jpeg.tobytes())
    assert model.status()["loaded"] and not model.error
    assert isinstance(detections, list)


def test_laptop_camera_test_endpoint(d, client, monkeypatch, tmp_path):
    import cv2
    from weapon_detector import WeaponMonitor, WeaponModel
    monitor = WeaponMonitor(str(tmp_path / "settings.json"), WeaponModel(d.WEAPON_MODEL),
                            lambda _: None, lambda: [], lambda *args: pytest.fail("Test frames must not alert"))
    monkeypatch.setattr(d, "WEAPON_MONITOR", monitor)
    response = client.get("/weapon-detector")
    assert b"Laptop camera" in response.data
    assert client.post("/api/weapons/laptop-test", data=b"bad", content_type="image/jpeg").status_code == 400
    ok, jpeg = cv2.imencode(".jpg", np.full((480, 640, 3), 114, dtype=np.uint8))
    assert ok
    response = client.post("/api/weapons/laptop-test", data=jpeg.tobytes(), content_type="image/jpeg")
    assert response.status_code == 200
    assert isinstance(response.get_json()["detections"], list)
    assert monitor.model.status()["loaded"]
    monitor.set_enabled(False)
    assert client.post("/api/weapons/laptop-test", data=jpeg.tobytes(), content_type="image/jpeg").status_code == 409
