# -*- mode: python ; coding: utf-8 -*-
# On-prem edition ("AI Command Centre Lebanon"). Built by build_onprem.ps1 from a staging
# folder that holds launcher.pyw plus dashboard / licensing / edition compiled to native
# .pyd modules by Nuitka; no readable source for those is shipped.
import os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

EDGE = os.path.abspath(os.path.join(SPECPATH, '..'))
STAGE = os.environ['AI_CC_STAGE']
SLUG = os.environ.get('AI_CC_SLUG', 'AI-Command-Centre-Lebanon')

# The compiled modules hide their imports from PyInstaller, so list what they use.
hidden = ['dashboard', 'browser_mode', 'docker_setup', 'audit', 'store', 'bus', 'incidents', 'web_access', 'web_records', 'evidence', 'patterns', 'coverage', 'handoff', 'cloud_sync', 'alarm_verify', 'sia_dc09', 'risk_patrol', 'licensing', 'edition', 'nofly', 'users', 'geo', 'virtual_drone', 'dock', 'dock_sim', 'dock_wayline', 'dock_media', 'updater', 'satview', 'dronedetect', 'weapon_detector', 'mavlink_bridge', 'reports', 'pdfmini', 'robotscan', 'robots', 'mapping', 'weather', 'airtraffic', 'airspace', 'rf', 'pages', 'werkzeug.security',
          'flask', 'werkzeug', 'jinja2', 'markupsafe', 'itsdangerous', 'click', 'blinker',
          'cv2', 'numpy', 'requests', 'urllib3', 'certifi', 'idna', 'charset_normalizer',
          'paho.mqtt.client', 'paho.mqtt.publish', 'pymavlink.mavutil', 'pymavlink.dialects.v20.common', 'pymavlink.dialects.v20.ardupilotmega', 'yaml', 'pyttsx3', 'comtypes', 'win32com.client',
          'cryptography.hazmat.primitives.asymmetric.ed25519', 'cryptography.hazmat.primitives.serialization',
          'segno', 'sqlite3', 'winreg', 'winsound', 'ipaddress', 'concurrent.futures', 'csv', 'hmac', 'ssl', 'uuid', 'logging']
hidden += collect_submodules('pyttsx3.drivers') + collect_submodules('flask') + collect_submodules('werkzeug')

a = Analysis(
    [os.path.join(STAGE, 'launcher.pyw')],
    pathex=[STAGE],
    datas=collect_data_files('cv2', includes=['data/*.xml']) + [(os.path.join(EDGE, 'app', 'models'), 'models')] + [(os.path.join(STAGE, 'static'), 'static')],
    hiddenimports=hidden,
    excludes=['matplotlib', 'tkinter.test'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=SLUG,
          icon=os.path.join(EDGE, 'assets', 'ai_security.ico'), console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name=SLUG, upx=False)
