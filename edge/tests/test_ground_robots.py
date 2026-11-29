"""Ground robots (robots.py): map placement, a virtual robot walking through the API, no-go zones, the Devices tabs,
and the Spot / Unitree drivers against stand-in SDK modules that record what is called."""
import math
import os
import sys
import time
import types

from conftest import offset, wait_until

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import robots as R  # noqa: E402


def test_placement_turns_odometry_into_map_positions():
    p = R.Placement(33.89, 35.50, heading=90, ox=2.0, oy=1.0, oyaw=0.0)  # placed facing east, odometry +x = east
    lat, lon, hd = p.to_map(12.0, 1.0, 0.0)  # 10 m forward
    x, y = R.ll_to_xy(33.89, 35.50, lat, lon)
    assert round(x, 2) == 10.0 and round(y, 2) == 0.0 and round(hd) == 90
    p2 = R.Placement(33.89, 35.50, heading=0, ox=0, oy=0, oyaw=0.0)  # facing north: odometry +x = north
    lat, lon, hd = p2.to_map(5.0, 0.0, 0.0)
    assert [round(v, 2) for v in R.ll_to_xy(33.89, 35.50, lat, lon)] == [0.0, 5.0] and round(hd) == 0
    # map -> odometry -> map gives the same point back
    lat0, lon0 = R.xy_to_ll(33.89, 35.50, -7, 13)
    ox, oy = p.to_odom(lat0, lon0)
    back = p.to_map(ox, oy, 0)
    assert abs(back[0] - lat0) < 1e-9 and abs(back[1] - lon0) < 1e-9
    assert R.Placement.from_dict(p.as_dict()).as_dict() == p.as_dict() and R.Placement.from_dict({}) is None


def _virtual(d, client, name="Rex"):
    home = offset(0, 0)
    r = client.post("/api/robots", json={"kind": "virtual", "name": name, "lat": home["lat"], "lon": home["lon"], "heading": 90}).get_json()
    assert r["ok"], r
    bot = d.ground_robots[r["slot"]]
    bot.driver.speedup = 12.0
    assert wait_until(lambda: bot.driver.state()["connected"], 5)
    return r["slot"], bot


def _here(client, slot):
    return next(x for x in client.get("/api/robots").get_json()["robots"] if x["slot"] == slot)


def test_virtual_robot_walks_patrols_and_comes_home(d, client):
    slot, bot = _virtual(d, client)
    try:
        t = _here(client, slot)
        assert t["placed"] and t["connected"] and t["heading"] == 90 and not t["standing"]
        dest = offset(0, 15)  # 15 m east
        r = client.post(f"/api/robots/{slot}/command", json={"cmd": "goto", **dest}).get_json()
        assert r["ok"] and "walking there" in r["message"]
        assert wait_until(lambda: not bot.run["active"], 30)
        t = _here(client, slot)
        assert R.ll_to_xy(dest["lat"], dest["lon"], t["lat"], t["lon"]) and math.dist(R.ll_to_xy(dest["lat"], dest["lon"], t["lat"], t["lon"]), (0, 0)) < 1.0
        assert t["standing"]
        # A patrol that repeats: the robot reports the route and the stop it is walking to.
        pts = [offset(10, 0), offset(10, 10)]
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "patrol", "points": pts, "loop": True}).get_json()["ok"]
        assert wait_until(lambda: _here(client, slot)["route"] is not None, 5)
        t = _here(client, slot)
        assert t["job"] == "patrol" and t["route"]["loop"] and len(t["route"]["points"]) == 2
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "stop"}).get_json()["ok"]
        assert wait_until(lambda: _here(client, slot)["job"] == "", 5)
        # Home: back to where it was put on the map, then it sits down.
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "home"}).get_json()["ok"]
        assert wait_until(lambda: not bot.run["active"], 40)
        t = _here(client, slot)
        assert math.dist(R.ll_to_xy(t["home"]["lat"], t["home"]["lon"], t["lat"], t["lon"]), (0, 0)) < 1.0 and not t["standing"]
        # Its camera picture, and the E-Stop.
        pic = client.get(f"/api/robots/{slot}/snapshot")
        assert pic.status_code == 200 and pic.data[:2] == b"\xff\xd8"
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "cut"}).get_json()["ok"]
    finally:
        client.delete(f"/api/robots/{slot}")
    assert slot not in d.ground_robots


def test_no_go_zones_and_placing_first(d, client, monkeypatch):
    import nofly
    slot, bot = _virtual(d, client, "Zone test")
    try:
        zone = nofly.clean_zone({"name": "Fuel store", "points": [offset(5, 5), offset(5, 15), offset(-5, 15), offset(-5, 5)]})
        monkeypatch.setattr(d, "nofly_zones", lambda: [zone])
        r = client.post(f"/api/robots/{slot}/command", json={"cmd": "goto", **offset(0, 30)})
        assert r.status_code == 409 and "Fuel store" in r.get_json()["error"]
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "goto", **offset(-20, 0)}).get_json()["ok"]
        client.post(f"/api/robots/{slot}/command", json={"cmd": "stop"})
        # A robot that was never put on the map can't be sent anywhere.
        bot.place = None
        r = client.post(f"/api/robots/{slot}/command", json={"cmd": "goto", **offset(-20, 0)})
        assert r.status_code == 400 and "map first" in r.get_json()["error"]
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "place", **offset(0, 0), "heading": 180}).get_json()["ok"]
        assert _here(client, slot)["heading"] == 180
        assert client.post(f"/api/robots/{slot}/command", json={"cmd": "dance"}).status_code == 400
    finally:
        client.delete(f"/api/robots/{slot}")


def test_adding_real_robots_is_checked(d, client):
    assert client.post("/api/robots", json={"kind": "spot", "address": "192.168.80.3"}).status_code == 400  # no login
    assert client.post("/api/robots", json={"kind": "toaster"}).status_code == 400
    r = client.post("/api/robots", json={"kind": "spot", "name": "Spot A", "address": "127.0.0.1", "user": "u", "password": "p"}).get_json()
    assert r["ok"]
    try:
        j = client.get("/api/robots").get_json()
        spot = next(x for x in j["robots"] if x["slot"] == r["slot"])
        assert spot["kind"] == "spot" and "password" not in spot and not spot["connected"]
        assert "spot" in j["sdk"] and "unitree" in j["sdk"]
        assert wait_until(lambda: d.ground_robots[r["slot"]].error != "", 10)  # no robot there (or no SDK): it says why
        c = client.post(f"/api/robots/{r['slot']}/command", json={"cmd": "stand"})
        assert c.status_code == 409 and "not connected" in c.get_json()["error"]
        import json as _json
        saved = _json.load(open(d.ROBOTS_FILE))
        assert any(x["slot"] == r["slot"] and x["address"] == "127.0.0.1" for x in saved)
    finally:
        client.delete(f"/api/robots/{r['slot']}")


def test_pages_devices_tabs_and_permissions(d, client):
    html = client.get("/robots").get_data(as_text=True)
    assert "Put on map" in html and "E-Stop" in html and 'href="/robots"' in html
    wiz = client.get("/setup/add").get_data(as_text=True)
    for t in ("Cameras", "Recorders", "Drones", "Robots"):
        assert f"</b><span>" in wiz and t in wiz
    assert 'data-src="/drone-add?embed=1"' in wiz and 'data-src="/robot-add?embed=1"' in wiz
    emb = client.get("/robot-add?embed=1").get_data(as_text=True)
    assert "embedHeight" in emb and "function addForm" in emb
    assert "embedHeight" in client.get("/drone-add?embed=1").get_data(as_text=True)
    assert "embedHeight" not in client.get("/robot-add").get_data(as_text=True)
    assert "Add device" not in client.get("/settings").get_data(as_text=True)
    kinds = {k["k"]: k for k in client.get("/api/robot/kinds").get_json()["kinds"]}
    assert kinds["spot"]["ready"] == "spot" and kinds["unitree_dog"]["ready"] == "unitree" and kinds["virtual_robot"]["ready"] == "virtual"
    assert kinds["digit"]["ready"] is None
    assert "robots" in client.get("/api/fleet").get_json()
    import users
    assert users.allowed("operator", "POST", "/api/robots/robot-v1/command") and not users.allowed("operator", "POST", "/api/robots")
    assert not users.allowed("operator", "DELETE", "/api/robots/robot-v1") and not users.allowed("viewer", "POST", "/api/robots/robot-v1/command")


# ---------------------------------------------------------------- Spot and Unitree against stand-in SDKs
class Rec:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append((name, a, k))
            return Rec()
        return f


def _mods(monkeypatch, tree):
    made = {}
    for name, attrs in tree.items():
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        made[name] = m
        monkeypatch.setitem(sys.modules, name, m)
    for name, m in made.items():  # as a real import does: a package knows its submodules
        parent, _, child = name.rpartition(".")
        if parent in made:
            setattr(made[parent], child, m)


def test_spot_driver_uses_the_spot_sdk(monkeypatch):
    log = []
    robot = Rec()
    robot.time_sync = Rec()
    pose = types.SimpleNamespace(x=1.0, y=2.0, rot=types.SimpleNamespace(to_yaw=lambda: 0.5))
    power = types.SimpleNamespace(motor_power_state=2, locomotion_charge_percentage=types.SimpleNamespace(value=81.4),
                                  HasField=lambda f: True)
    state = types.SimpleNamespace(power_state=power, kinematic_state=types.SimpleNamespace(transforms_snapshot="snap"))
    clients = {"estop": Rec(), "lease": Rec(), "cmd": Rec(), "state": types.SimpleNamespace(get_robot_state=lambda: state), "image": Rec()}
    robot.ensure_client = lambda name: clients[name]
    keep = Rec()

    class Builder:
        @staticmethod
        def synchro_se2_trajectory_point_command(**k):
            log.append(("trajectory", k))
            return "TRAJ"

        @staticmethod
        def synchro_sit_command():
            return "SIT"

        @staticmethod
        def stop_command():
            return "STOP"
    _mods(monkeypatch, {
        "bosdyn": {}, "bosdyn.client": {"create_standard_sdk": lambda name: types.SimpleNamespace(create_robot=lambda addr: log.append(("addr", addr)) or robot)},
        "bosdyn.client.estop": {"EstopClient": types.SimpleNamespace(default_service_name="estop"),
                                "EstopEndpoint": lambda c, n, t: log.append(("estop", n, t)) or Rec(), "EstopKeepAlive": lambda ep: keep},
        "bosdyn.client.image": {"ImageClient": types.SimpleNamespace(default_service_name="image")},
        "bosdyn.client.lease": {"LeaseClient": types.SimpleNamespace(default_service_name="lease"),
                                "LeaseKeepAlive": lambda c, **k: log.append(("lease", k)) or Rec()},
        "bosdyn.client.robot_command": {"RobotCommandClient": types.SimpleNamespace(default_service_name="cmd"),
                                        "RobotCommandBuilder": Builder, "blocking_stand": lambda c, timeout_sec: log.append(("stand",))},
        "bosdyn.client.robot_state": {"RobotStateClient": types.SimpleNamespace(default_service_name="state")},
        "bosdyn.client.frame_helpers": {"get_odom_tform_body": lambda snap: pose, "ODOM_FRAME_NAME": "odom"},
    })
    drv = R.SpotDriver({"address": "192.168.80.3", "user": "admin", "password": "pw"})
    drv.connect()
    assert ("addr", "192.168.80.3") in log and robot.calls[0][0] == "authenticate" and robot.calls[0][1] == ("admin", "pw")
    assert any(x[0] == "estop" for x in log) and ("lease", {"must_acquire": True, "return_at_exit": True}) in log
    s = drv.state()
    assert s == {"connected": True, "x": 1.0, "y": 2.0, "yaw": 0.5, "battery": 81, "standing": True, "error": ""}
    drv.stand()
    assert ("power_on", (), {"timeout_sec": 20}) in robot.calls and ("stand",) in log
    drv.goto(5.0, 2.0)
    traj = next(x[1] for x in log if x[0] == "trajectory")
    assert traj["goal_x"] == 5.0 and traj["goal_y"] == 2.0 and traj["frame_name"] == "odom" and abs(traj["goal_heading"]) < 1e-9
    assert clients["cmd"].calls[-1][1] == ("TRAJ",)
    drv.sit()
    drv.stop()
    assert [c[1][0] for c in clients["cmd"].calls[-2:]] == ["SIT", "STOP"]
    drv.cut_power()
    assert keep.calls[-1][0] == "settle_then_cut"


def test_unitree_driver_uses_the_unitree_sdk(monkeypatch):
    sport, subs = Rec(), {}

    class Sub:
        def __init__(self, topic, typ):
            self.topic = topic

        def Init(self, handler, depth):
            subs[self.topic] = handler
    inits = []
    _mods(monkeypatch, {
        "unitree_sdk2py": {}, "unitree_sdk2py.core": {}, "unitree_sdk2py.idl": {}, "unitree_sdk2py.idl.unitree_go": {},
        "unitree_sdk2py.idl.unitree_go.msg": {}, "unitree_sdk2py.go2": {}, "unitree_sdk2py.go2.sport": {}, "unitree_sdk2py.go2.video": {},
        "unitree_sdk2py.core.channel": {"ChannelFactoryInitialize": lambda *a: inits.append(a), "ChannelSubscriber": Sub},
        "unitree_sdk2py.idl.unitree_go.msg.dds_": {"LowState_": object, "SportModeState_": object},
        "unitree_sdk2py.go2.sport.sport_client": {"SportClient": lambda: sport},
        "unitree_sdk2py.go2.video.video_client": {"VideoClient": lambda: types.SimpleNamespace(SetTimeout=lambda t: None, Init=lambda: None,
                                                                                              GetImageSample=lambda: (0, [0xFF, 0xD8, 1]))},
    })
    drv = R.UnitreeDriver({"model": "go2", "interface": "Ethernet"})
    drv.connect()
    assert inits == [(0, "Ethernet")] and set(subs) == {"rt/sportmodestate", "rt/lowstate"}
    assert not drv.state()["connected"]  # no state from the robot yet
    subs["rt/sportmodestate"](types.SimpleNamespace(position=[1.0, 0.0, 0.3], imu_state=types.SimpleNamespace(rpy=[0, 0, 0.0])))
    subs["rt/lowstate"](types.SimpleNamespace(bms_state=types.SimpleNamespace(soc=64)))
    s = drv.state()
    assert s["connected"] and s["x"] == 1.0 and s["battery"] == 64
    monkeypatch.setattr(time, "sleep", lambda t: None)
    drv.stand()
    assert [c[0] for c in sport.calls[-2:]] == ["StandUp", "BalanceStand"]
    drv.move(0.5, 0.0, 0.2)
    assert sport.calls[-1] == ("Move", (0.5, 0.0, 0.2), {})
    assert drv.snapshot() == bytes([0xFF, 0xD8, 1])
    drv.cut_power()
    assert sport.calls[-1][0] == "Damp"


def test_missing_sdk_is_explained(monkeypatch):
    monkeypatch.setitem(sys.modules, "bosdyn", None)
    monkeypatch.setitem(sys.modules, "unitree_sdk2py", None)
    bot = R.Robot({"slot": "robot-s9", "kind": "spot", "address": "x", "user": "u", "password": "p"})
    bot.connect()
    assert "Spot SDK" in bot.error and not bot.telemetry()["connected"]
    bot = R.Robot({"slot": "robot-u9", "kind": "unitree"})
    bot.connect()
    assert "Unitree SDK" in bot.error


def test_positions_must_be_real_places(d, client):
    """NaN / Infinity / out-of-range positions are refused everywhere (a NaN slipped past every distance check and, once
    saved, made /api/robots and /api/fleet unreadable), and a robot walks at most 2 km from where it was put on the map."""
    slot, bot = _virtual(d, client, "Tony's robot")
    url = f"/api/robots/{slot}/command"
    try:
        for body in ({"cmd": "place", "lat": "NaN", "lon": 1}, {"cmd": "place", "lat": 95, "lon": 1},
                     {"cmd": "goto", "lat": "inf", "lon": 0}, {"cmd": "patrol", "points": "abc"},
                     {"cmd": "patrol", "points": [{"lat": 1, "lon": 1}, "x"]}, {"cmd": "place", "lat": 1, "lon": 1, "heading": "abc"}):
            r = client.post(url, json=body)
            assert r.status_code == 400 and r.get_json()["error"], body
        far = client.post(url, json={"cmd": "goto", **offset(0, 2500)}).get_json()
        assert not far["ok"] and "2 km" in far["error"]
        # NaN written as a JSON number is refused as a whole request.
        r = client.post(url, data='{"cmd": "place", "lat": NaN, "lon": 1}', content_type="application/json")
        assert r.status_code == 400
        import json
        json.loads(client.get("/api/robots").get_data(as_text=True), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        json.loads(client.get("/api/fleet").get_data(as_text=True), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        # A placement saved before the fix with NaN is dropped on load (the robot asks to be put on the map again).
        assert R.Placement.from_dict({"lat": float("nan"), "lon": 1, "heading": 0, "ox": 0, "oy": 0, "oyaw": 0}) is None
    finally:
        client.delete(f"/api/robots/{slot}")
    assert client.post("/api/coverage/send", json={"lat": "NaN", "lon": 0}).status_code == 400
    assert client.post("/api/safety/settings", json={"site": {"lat": "inf", "lon": 0}}).status_code == 400


def test_names_with_quotes_do_not_break_buttons(client):
    """Names reach onclick="…" attributes as JSON strings (jq), so "Tony's dock" or a crafted name can't break out."""
    for page in ("/robot-add", "/robots", "/fleet", "/dock-setup", "/drone-control", "/drone-add", "/drone-detector", "/coverage", "/safety", "/users"):
        html = client.get(page).get_data(as_text=True)
        assert "'${esc(" not in html, page
    assert "const jq=v=>esc(JSON.stringify(String(v??\"\")))" in client.get("/robot-add").get_data(as_text=True)
