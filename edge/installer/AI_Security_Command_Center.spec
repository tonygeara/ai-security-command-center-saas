# -*- mode: python ; coding: utf-8 -*-
# One program: AI-Security-Command-Center.exe opens the launcher window, and
# "AI-Security-Command-Center.exe --dashboard" runs the dashboard web server.
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

EDGE = os.path.abspath(os.path.join(SPECPATH, '..'))
APP = os.path.join(EDGE, 'app')

def _optional(pkg):
    """The robot SDKs are optional (requirements-robots.txt): bundled when the build could install them."""
    try:
        return collect_submodules(pkg)
    except Exception:  # noqa: BLE001
        return []


robot_sdks = _optional('bosdyn') + _optional('cyclonedds') + _optional('unitree_sdk2py')
robot_data = []
for _pkg in ('bosdyn', 'cyclonedds', 'unitree_sdk2py'):
    try:
        robot_data += collect_data_files(_pkg)
    except Exception:  # noqa: BLE001
        pass

a = Analysis(
    [os.path.join(APP, 'launcher.pyw')],
    pathex=[APP],
    # cv2/data holds the Haar face detector used by face enrollment.
    # static/leaflet + static/three: the map and 3D-viewer libraries, bundled so they work without internet.
    datas=collect_data_files('cv2', includes=['data/*.xml']) + [(os.path.join(EDGE, 'app', 'models'), 'models')] + [(os.path.join(APP, 'static'), 'static')] + robot_data,
    hiddenimports=['dashboard', 'browser_mode', 'docker_setup', 'audit', 'store', 'bus', 'incidents', 'web_access', 'web_records', 'evidence', 'patterns', 'coverage', 'handoff', 'cloud_sync', 'alarm_verify', 'sia_dc09', 'risk_patrol', 'nofly', 'users', 'geo', 'virtual_drone', 'dock', 'dock_sim', 'dock_wayline', 'dock_media', 'updater', 'satview', 'dronedetect', 'weapon_detector', 'mavlink_bridge', 'reports', 'pdfmini', 'robotscan', 'robots', 'mapping', 'weather', 'airtraffic', 'airspace', 'rf', 'pymavlink.mavutil', 'pymavlink.dialects.v20.common', 'pymavlink.dialects.v20.ardupilotmega', 'paho.mqtt.client', 'yaml', 'requests', 'cv2']
                  + collect_submodules('pages', filter=lambda n: True)
                  + collect_submodules('pyttsx3.drivers') + ['comtypes', 'win32com.client'] + robot_sdks,
    excludes=['matplotlib', 'tkinter.test'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='AI-Security-Command-Center',
    icon=os.path.join(EDGE, 'assets', 'ai_security.ico'),
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name='AI-Security-Command-Center', upx=False)
