"""Ground robots: Boston Dynamics Spot, Unitree robot dogs (Go2, B2) and a virtual robot, driven from the PC.

Robots have no GPS. A robot is **placed on the map** (where it stands and which way it faces); from then on its position
is that point plus its own odometry (how far it has walked since), shown on the map in latitude / longitude. Routes and
"send to" points are turned back into the robot's odometry frame.

Each robot has a driver with the same small interface:
  connect(), close(), state() -> {"connected", "x", "y", "yaw", "battery", "standing", "error"}  (x east-ish, metres)
  stand(), sit(), stop(), goto(x, y) (start walking there, returns at once), snapshot() -> JPEG bytes or None
The SDKs (bosdyn-client for Spot, unitree_sdk2py for Unitree) are imported only when such a robot is added, like
pymavlink: a PC without them can still use virtual robots, and says which SDK is missing.
"""
import math
import threading
import time

KINDS = {"spot": "Boston Dynamics Spot", "unitree": "Unitree robot dog", "virtual": "Virtual robot"}
UNITREE_MODELS = {"go2": "Go2", "b2": "B2"}
ARRIVE_M = 0.6           # a stop is reached within this distance
STOP_TIMEOUT_S = 300     # give up walking to one stop after this
EARTH_M = 111320.0
MAX_FROM_PLACE_M = 2000  # a stop must be within this of where the robot was put on the map (odometry drifts)


def map_point(lat, lon):
    """(lat, lon) as floats, or ValueError when it is not a real position on the map (missing, NaN, infinite, out of
    range)."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise ValueError("That is not a position on the map.") from None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("That is not a position on the map.")
    return lat, lon


# ---------------------------------------------------------------- map <-> odometry
def ll_to_xy(lat0, lon0, lat, lon):
    """Metres east (x) and north (y) of (lat0, lon0)."""
    return (lon - lon0) * EARTH_M * math.cos(math.radians(lat0)), (lat - lat0) * EARTH_M


def xy_to_ll(lat0, lon0, x, y):
    return lat0 + y / EARTH_M, lon0 + x / (EARTH_M * math.cos(math.radians(lat0)))


def _rot(x, y, a):
    c, s = math.cos(a), math.sin(a)
    return x * c - y * s, x * s + y * c


def heading_to_yaw(heading_deg):
    """Compass heading (0 north, 90 east) -> math angle in the east/north plane (0 east, counter-clockwise)."""
    return math.radians(90.0 - heading_deg)


def yaw_to_heading(yaw):
    return (90.0 - math.degrees(yaw)) % 360.0


class Placement:
    """Where the robot's odometry frame sits on the map: when placed, the robot (odometry x, y, yaw) stood at lat, lon
    facing heading."""

    def __init__(self, lat, lon, heading, ox, oy, oyaw):
        self.lat, self.lon, self.heading, self.ox, self.oy, self.oyaw = lat, lon, heading, ox, oy, oyaw
        self.turn = heading_to_yaw(heading) - oyaw  # odometry frame -> east/north frame

    def to_map(self, x, y, yaw):
        ex, ny = _rot(x - self.ox, y - self.oy, self.turn)
        lat, lon = xy_to_ll(self.lat, self.lon, ex, ny)
        return lat, lon, yaw_to_heading(yaw + self.turn)

    def to_odom(self, lat, lon):
        ex, ny = ll_to_xy(self.lat, self.lon, lat, lon)
        dx, dy = _rot(ex, ny, -self.turn)
        return self.ox + dx, self.oy + dy

    def as_dict(self):
        return {"lat": self.lat, "lon": self.lon, "heading": self.heading, "ox": self.ox, "oy": self.oy, "oyaw": self.oyaw}

    @staticmethod
    def from_dict(d):
        try:
            vals = [float(d[k]) for k in ("heading", "ox", "oy", "oyaw")]
            if not all(math.isfinite(v) for v in vals):
                return None
            return Placement(*map_point(d["lat"], d["lon"]), *vals)
        except (KeyError, TypeError, ValueError):
            return None


# ---------------------------------------------------------------- drivers
class VelocityGoto:
    """Walk to a point with velocity commands (for robots whose SDK has no "go to"): turn towards it, then walk."""
    MAX_V, MAX_W, RATE = 0.8, 0.9, 10.0

    def _goto_start(self, x, y):
        self._goal = (x, y)
        if not getattr(self, "_goto_thread", None) or not self._goto_thread.is_alive():
            self._goto_thread = threading.Thread(target=self._goto_loop, daemon=True)
            self._goto_thread.start()

    def _goto_loop(self):
        while self._goal is not None:
            s = self.state()
            if not s.get("connected"):
                time.sleep(0.5)
                continue
            gx, gy = self._goal
            dx, dy = gx - s["x"], gy - s["y"]
            dist = math.hypot(dx, dy)
            if dist < ARRIVE_M * 0.6:
                self._goal = None
                self.move(0.0, 0.0, 0.0)
                break
            err = (math.atan2(dy, dx) - s["yaw"] + math.pi) % (2 * math.pi) - math.pi
            w = max(-self.MAX_W, min(self.MAX_W, 1.5 * err))
            v = max(0.0, min(self.MAX_V, 0.6 * dist)) * max(0.0, math.cos(err)) ** 2
            self.move(v, 0.0, w)
            time.sleep(1.0 / self.RATE)

    def _goto_cancel(self):
        self._goal = None


class VirtualDriver(VelocityGoto):
    """A simulated robot dog: walks at up to 1 m/s, battery drains while it stands or walks."""
    MAX_V = 1.0

    def __init__(self, cfg=None):
        self.x = self.y = self.yaw = 0.0
        self.v = self.w = 0.0
        self.standing, self.battery, self._goal, self._on = False, 100.0, None, False
        self.speedup = float((cfg or {}).get("speedup") or 1.0)  # tests walk faster

    def connect(self):
        self._on = True
        threading.Thread(target=self._sim, daemon=True).start()

    def close(self):
        self._on = False

    def _sim(self):
        last = time.time()
        while self._on:
            time.sleep(0.05)
            now = time.time()
            dt = (now - last) * self.speedup
            last = now
            if self.standing:
                self.yaw = (self.yaw + self.w * dt + math.pi) % (2 * math.pi) - math.pi
                self.x += self.v * math.cos(self.yaw) * dt
                self.y += self.v * math.sin(self.yaw) * dt
                self.battery = max(0.0, self.battery - dt * (0.004 + 0.01 * abs(self.v)))

    def state(self):
        return {"connected": self._on, "x": self.x, "y": self.y, "yaw": self.yaw, "battery": round(self.battery),
                "standing": self.standing, "error": ""}

    def move(self, v, vy, w):
        self.v, self.w = (v, w) if self.standing else (0.0, 0.0)

    def stand(self):
        self.standing = True

    def sit(self):
        self._goto_cancel()
        self.move(0, 0, 0)
        self.standing = False

    def stop(self):
        self._goto_cancel()
        self.move(0, 0, 0)

    def goto(self, x, y):
        if not self.standing:
            self.stand()
        self._goto_start(x, y)

    def snapshot(self):
        try:
            import cv2
            import numpy as np
            img = np.full((360, 640, 3), (40, 26, 8), np.uint8)
            cv2.putText(img, "VIRTUAL ROBOT CAMERA", (110, 170), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 210, 120), 2)
            cv2.putText(img, time.strftime("%H:%M:%S"), (250, 220), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (200, 200, 200), 2)
            ok, buf = cv2.imencode(".jpg", img)
            return buf.tobytes() if ok else None
        except Exception:  # noqa: BLE001
            return None


class SpotDriver:
    """Boston Dynamics Spot through the official Python SDK (bosdyn-client): the PC takes the lease, becomes a software
    E-Stop (Cut power on the page), powers the motors on and walks with trajectory commands in Spot's odometry frame."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.robot = self.cmd = self.state_client = self.image = None
        self._lease = self._estop = None
        self._last = {"connected": False, "x": 0.0, "y": 0.0, "yaw": 0.0, "battery": None, "standing": False, "error": ""}
        self._t = 0.0

    def connect(self):
        try:
            import bosdyn.client
            from bosdyn.client.estop import EstopClient, EstopEndpoint, EstopKeepAlive
            from bosdyn.client.image import ImageClient
            from bosdyn.client.lease import LeaseClient, LeaseKeepAlive
            from bosdyn.client.robot_command import RobotCommandClient
            from bosdyn.client.robot_state import RobotStateClient
        except ImportError as e:
            raise RuntimeError("The Spot SDK (bosdyn-client) is not installed on this PC.") from e
        sdk = bosdyn.client.create_standard_sdk("AISecurityCommandCenter")
        robot = sdk.create_robot(self.cfg["address"])
        robot.authenticate(self.cfg.get("user") or "", self.cfg.get("password") or "")
        robot.time_sync.wait_for_sync()
        estop_client = robot.ensure_client(EstopClient.default_service_name)
        endpoint = EstopEndpoint(estop_client, "AI Security Command Center", 9.0)
        endpoint.force_simple_setup()
        self._estop = EstopKeepAlive(endpoint)
        self._lease = LeaseKeepAlive(robot.ensure_client(LeaseClient.default_service_name), must_acquire=True, return_at_exit=True)
        self.cmd = robot.ensure_client(RobotCommandClient.default_service_name)
        self.state_client = robot.ensure_client(RobotStateClient.default_service_name)
        self.image = robot.ensure_client(ImageClient.default_service_name)
        self.robot = robot

    def close(self):
        for k in (self._lease, self._estop):
            try:
                k and k.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self.robot = None

    def state(self):
        if not self.robot:
            return {**self._last, "connected": False}
        if time.time() - self._t < 0.4:
            return self._last
        try:
            from bosdyn.client.frame_helpers import get_odom_tform_body
            s = self.state_client.get_robot_state()
            pose = get_odom_tform_body(s.kinematic_state.transforms_snapshot)
            batt = s.power_state.locomotion_charge_percentage.value if s.power_state.HasField("locomotion_charge_percentage") else None
            self._last = {"connected": True, "x": pose.x, "y": pose.y, "yaw": pose.rot.to_yaw(),
                          "battery": round(batt) if batt is not None else None,
                          "standing": s.power_state.motor_power_state == 2, "error": ""}  # MOTOR_POWER_STATE_ON
        except Exception as e:  # noqa: BLE001
            self._last = {**self._last, "connected": False, "error": str(e)[:200]}
        self._t = time.time()
        return self._last

    def stand(self):
        from bosdyn.client.robot_command import blocking_stand
        self.robot.power_on(timeout_sec=20)
        blocking_stand(self.cmd, timeout_sec=15)

    def sit(self):
        from bosdyn.client.robot_command import RobotCommandBuilder
        self.cmd.robot_command(RobotCommandBuilder.synchro_sit_command())

    def stop(self):
        from bosdyn.client.robot_command import RobotCommandBuilder
        self.cmd.robot_command(RobotCommandBuilder.stop_command())

    def goto(self, x, y):
        from bosdyn.client.frame_helpers import ODOM_FRAME_NAME
        from bosdyn.client.robot_command import RobotCommandBuilder
        s = self.state()
        heading = math.atan2(y - s["y"], x - s["x"])
        cmd = RobotCommandBuilder.synchro_se2_trajectory_point_command(goal_x=x, goal_y=y, goal_heading=heading, frame_name=ODOM_FRAME_NAME)
        self.cmd.robot_command(cmd, end_time_secs=time.time() + STOP_TIMEOUT_S)

    def cut_power(self):
        """The software E-Stop: the motors stop at once (Spot settles first, then cuts power)."""
        if self._estop:
            self._estop.settle_then_cut()

    def snapshot(self):
        try:
            r = self.image.get_image_from_sources(["frontleft_fisheye_image"])
            return r[0].shot.image.data if r else None
        except Exception:  # noqa: BLE001
            return None


class UnitreeDriver(VelocityGoto):
    """Unitree Go2 / B2 through Unitree's Python SDK (unitree_sdk2py, CycloneDDS): the sport-mode client (stand up, lie
    down, walk with velocities) and the robot's sport state (odometry) and battery topics."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.client = self._video = None
        self._goal = None
        self._s = {"connected": False, "x": 0.0, "y": 0.0, "yaw": 0.0, "battery": None, "standing": False, "error": ""}
        self._seen = 0.0

    def connect(self):
        model = self.cfg.get("model") or "go2"
        try:
            from unitree_sdk2py.core.channel import ChannelFactoryInitialize, ChannelSubscriber
            from unitree_sdk2py.idl.unitree_go.msg.dds_ import LowState_, SportModeState_
            if model == "b2":
                from unitree_sdk2py.b2.sport.sport_client import SportClient
            else:
                from unitree_sdk2py.go2.sport.sport_client import SportClient
        except ImportError as e:
            raise RuntimeError("The Unitree SDK (unitree_sdk2py with CycloneDDS) is not installed on this PC.") from e
        iface = (self.cfg.get("interface") or "").strip()
        ChannelFactoryInitialize(0, iface) if iface else ChannelFactoryInitialize(0)
        self.client = SportClient()
        self.client.SetTimeout(10.0)
        self.client.Init()
        self._sub = ChannelSubscriber("rt/sportmodestate", SportModeState_)
        self._sub.Init(self._on_state, 10)
        self._low = ChannelSubscriber("rt/lowstate", LowState_)
        self._low.Init(self._on_low, 10)
        if model == "go2":
            try:
                from unitree_sdk2py.go2.video.video_client import VideoClient
                self._video = VideoClient()
                self._video.SetTimeout(3.0)
                self._video.Init()
            except Exception:  # noqa: BLE001
                self._video = None

    def _on_state(self, msg):
        self._s.update(x=float(msg.position[0]), y=float(msg.position[1]), yaw=float(msg.imu_state.rpy[2]))
        self._seen = time.time()

    def _on_low(self, msg):
        try:
            self._s["battery"] = int(msg.bms_state.soc)
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        self._goto_cancel()
        self.client = None

    def state(self):
        return {**self._s, "connected": self.client is not None and time.time() - self._seen < 3.0}

    def move(self, v, vy, w):
        self.client.Move(float(v), float(vy), float(w))

    def stand(self):
        self.client.StandUp()
        time.sleep(1.0)
        self.client.BalanceStand()
        self._s["standing"] = True

    def sit(self):
        self._goto_cancel()
        self.client.StopMove()
        self.client.StandDown()
        self._s["standing"] = False

    def stop(self):
        self._goto_cancel()
        self.client.StopMove()

    def goto(self, x, y):
        self._goto_start(x, y)

    def cut_power(self):
        """Damp: the motors go limp at once (the robot drops where it stands)."""
        self._goto_cancel()
        self.client.Damp()
        self._s["standing"] = False

    def snapshot(self):
        if not self._video:
            return None
        try:
            code, data = self._video.GetImageSample()
            return bytes(data) if code == 0 and data else None
        except Exception:  # noqa: BLE001
            return None


DRIVERS = {"spot": SpotDriver, "unitree": UnitreeDriver, "virtual": VirtualDriver}


# ---------------------------------------------------------------- one robot
class Robot:
    """A robot on the map: its driver, where it was placed, and the route it is walking."""

    def __init__(self, cfg, save=None, driver=None):
        self.cfg = cfg
        self.slot, self.kind = cfg["slot"], cfg["kind"]
        self.driver = driver or DRIVERS[self.kind](cfg)
        self.place = Placement.from_dict(cfg.get("place") or {})
        self.save = save or (lambda: None)
        self.error, self.job, self.run = "", "", None
        self.lock = threading.Lock()
        self.connected_once = False

    @property
    def name(self):
        return self.cfg.get("name") or KINDS.get(self.kind, "Robot")

    def connect(self):
        try:
            self.driver.connect()
            self.error = ""
            self.connected_once = True
        except Exception as e:  # noqa: BLE001
            self.error = str(e)[:300]

    def close(self):
        self.stop_route()
        try:
            self.driver.close()
        except Exception:  # noqa: BLE001
            pass

    def telemetry(self):
        s = self.driver.state()
        out = {"slot": self.slot, "kind": self.kind, "kind_name": KINDS.get(self.kind, self.kind), "name": self.name,
               "model": UNITREE_MODELS.get(self.cfg.get("model") or "", ""), "address": self.cfg.get("address") or "",
               "connected": bool(s.get("connected")), "battery": s.get("battery"), "standing": bool(s.get("standing")),
               "error": self.error or s.get("error") or "", "job": self.job, "placed": self.place is not None,
               "lat": None, "lon": None, "heading": None, "route": None, "home": None}
        if self.place:
            lat, lon, hd = self.place.to_map(s["x"], s["y"], s["yaw"])
            out.update(lat=lat, lon=lon, heading=round(hd), home={"lat": self.place.lat, "lon": self.place.lon})
        r = self.run
        if r and r["active"]:
            out["route"] = {"name": r["name"], "points": r["points"], "index": r["index"], "loop": r["loop"]}
        return out

    def put_on_map(self, lat, lon, heading):
        lat, lon = map_point(lat, lon)
        try:
            heading = float(heading or 0)
        except (TypeError, ValueError):
            raise ValueError("The direction it faces must be a number of degrees.") from None
        if not math.isfinite(heading):
            raise ValueError("The direction it faces must be a number of degrees.")
        s = self.driver.state()
        self.place = Placement(lat, lon, heading % 360, s["x"], s["y"], s["yaw"])
        self.cfg["place"] = self.place.as_dict()
        self.save()

    def _need_place(self):
        if not self.place:
            raise ValueError("Put the robot on the map first (where it stands and which way it faces).")

    def stand(self):
        self.driver.stand()

    def sit(self):
        self.stop_route()
        self.driver.sit()
        self.job = ""

    def stop(self):
        self.stop_route()
        self.driver.stop()
        self.job = ""

    def cut_power(self):
        self.stop_route()
        if not hasattr(self.driver, "cut_power"):
            self.driver.stop()
            return
        self.driver.cut_power()
        self.job = ""

    def snapshot(self):
        return self.driver.snapshot()

    def walk(self, points, name="route", loop=False, end="stay"):
        """Walk to each point in turn (and round again if loop); end: "stay" where it ends, "home" back to where it was
        placed, "sit" sit down at the end."""
        self._need_place()
        if not points:
            raise ValueError("The route has no stops.")
        pts = []
        for p in points:
            if not isinstance(p, dict):
                raise ValueError("That is not a position on the map.")
            lat, lon = map_point(p.get("lat"), p.get("lon"))
            far = math.hypot(*ll_to_xy(self.place.lat, self.place.lon, lat, lon))
            if far > MAX_FROM_PLACE_M:
                raise ValueError(f"That stop is {far / 1000:.1f} km from where the robot was put on the map: "
                                 f"robots walk at most {MAX_FROM_PLACE_M / 1000:g} km from there.")
            pts.append({"lat": lat, "lon": lon})
        self.stop_route()
        run = {"active": True, "stop": False, "name": name, "points": pts,
               "index": 0, "loop": bool(loop), "end": end}
        self.run = run
        self.job = "patrol" if loop or len(points) > 1 else "going"
        threading.Thread(target=self._walk, args=(run,), daemon=True).start()

    def go_home(self):
        self._need_place()
        self.walk([{"lat": self.place.lat, "lon": self.place.lon}], name="Home", end="sit")
        self.job = "home"

    def stop_route(self):
        r = self.run
        if r and r["active"]:
            r["stop"] = True
            r["active"] = False
            try:
                self.driver.stop()
            except Exception:  # noqa: BLE001
                pass

    def _walk(self, run):
        try:
            if not self.driver.state().get("standing"):
                self.driver.stand()
            while not run["stop"]:
                for i, p in enumerate(run["points"]):
                    if run["stop"]:
                        return
                    run["index"] = i
                    x, y = self.place.to_odom(p["lat"], p["lon"])
                    self.driver.goto(x, y)
                    t0 = time.time()
                    while not run["stop"]:
                        s = self.driver.state()
                        if math.hypot(s["x"] - x, s["y"] - y) <= ARRIVE_M:
                            break
                        if time.time() - t0 > STOP_TIMEOUT_S:
                            self.error = f"Stop {i + 1} not reached in {STOP_TIMEOUT_S // 60} minutes: the route was stopped."
                            run["stop"] = True
                            return
                        time.sleep(0.2)
                if not run["loop"]:
                    break
            if not run["stop"]:
                self.driver.stop()
                if run["end"] == "home" and self.place:
                    run["points"] = [{"lat": self.place.lat, "lon": self.place.lon}]
                    run["end"], run["loop"] = "sit", False
                    return self._walk(run)
                if run["end"] == "sit":
                    self.driver.sit()
        except Exception as e:  # noqa: BLE001
            self.error = str(e)[:300]
        finally:
            if self.run is run:
                run["active"] = False
                self.job = ""
