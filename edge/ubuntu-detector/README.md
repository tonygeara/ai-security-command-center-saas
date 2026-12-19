# Ubuntu detector (development preview)

Receive decoded, public broadcast Remote ID observations and acoustic/RF sensor reports on Ubuntu and forward them to the existing Command Center. This receiver bridge works with the current V11.32.2 API and requires no Windows installer upgrade.

## Setup

1. On the Command Center, enable Detector drones and open its **Remote ID receivers** panel. Copy the receiver token and obtain the Command Center's LAN address. Use a trusted site network or an HTTPS endpoint. Never put the token in GitHub.
2. On Ubuntu, use Python 3.10 or newer. Copy the example configuration into a private file:
   ~~~sh
   mkdir -p ~/.config/ai-ubuntu-detector
   chmod 700 ~/.config/ai-ubuntu-detector
   cp config.example.json ~/.config/ai-ubuntu-detector/config.json
   chmod 600 ~/.config/ai-ubuntu-detector/config.json
   ~~~
   Edit command_center and receiver_token.
3. Start the bridge using:
   ~~~sh
   python3 receiver.py --config ~/.config/ai-ubuntu-detector/config.json
   ~~~
   It listens only on local UDP port 32001 by default. It also supports decoded JSON on USB serial if serial_devices is configured. Install python3-serial from Ubuntu's package repository for that input. Use stable device paths under /dev/serial/by-id and ensure your user can read the ports.
4. For Linux Wi-Fi/Bluetooth capture, use an independently installed and configured compatible decoder, such as [unix_rid_capture](https://github.com/sxjack/unix_rid_capture), whose JSON can be piped into the bridge:
   ~~~sh
   rid_capture | python3 receiver.py --config ~/.config/ai-ubuntu-detector/config.json --stdin
   ~~~
   Follow the decoder's own documentation for compatible radio hardware and permissions. The bridge only processes decoded reports and never sends radio transmissions.
5. USB receiver firmware must emit decoded live JSON lines. The bridge understands the documented unix_rid_capture format, a standard flat report, and the nested basic_id/loc format used by [Orecchino](https://github.com/isaacbentley/orecchino-esp32). Firmware and the ordered XIAO ESP32-S3 boards still require bench validation.

## Live report formats

A Remote ID record has id, lat and lon, with optional alt, speed and heading. Diagnostics and incomplete positions are ignored. The existing Command Center performs friendly/unknown classification and map display.

An external acoustic or RF classifier can send a JSON record with sensor (matching a configured detector name), kind (acoustic or rf), detected (explicit boolean) and confidence (0 to 1). Optional bearing, distance_m, freq_mhz and rssi_dbm must come from the classifier's real measurements. Native acoustic classification and raw RF processing are future hardware-dependent work.

Reports are sent using the existing authenticated HTTP endpoints. Stale queued measurements are dropped during outages; a fresh observation will update the display when the connection recovers. No synthetic detections are generated in normal operation. To verify the integration without producing live alerts use the offline automated tests; use your own drone during controlled field testing.

## Start automatically

From this directory:
~~~sh
mkdir -p ~/.local/share/ai-ubuntu-detector ~/.config/systemd/user
cp receiver.py ~/.local/share/ai-ubuntu-detector/
cp ai-ubuntu-detector.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ai-ubuntu-detector.service
journalctl --user -u ai-ubuntu-detector.service -f
~~~

The service runs under your Linux user and restarts after failures. On systems where it must run without a login, enable user lingering through your normal Ubuntu administration procedure.

## Tests

~~~sh
python3 -m venv .test-venv
.test-venv/bin/python -m pip install numpy
.test-venv/bin/python -m unittest discover -s tests -v
~~~

The tests use synthetic records and an isolated loopback HTTP endpoint. They verify schema conversion, token delivery and rejection of invalid inputs. Real over-the-air performance, firmware and acoustic models are pending the hardware.
