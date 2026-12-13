# Wyze Cam v3

A Wyze Cam v3 is sitting in setup. Get it onto `NETGEAR41`, then add it to this hub. The camera is not on the LAN yet.

## Where things are

| | |
|---|---|
| Hub | this repo on `192.168.1.12` (`bill-GB-BXBT-1900`), dashboard `:8080` |
| Screen next to the camera | `192.168.1.47` (the laptop that has been showing the setup code) |
| Setup program | `scripts/wyze_join.py` |
| Camera config | `data/cameras.json`, loaded only when the core process starts |

The camera’s micro-USB plug is power only. It does not show up in `lsusb` as a video device and it creates no `/dev/video` node. This hub currently has no `/dev/video*` nodes. `data/cameras.json` has one entry, `cam0`, aimed at `/dev/video0`.

## What already happened

The camera was flashing red and blue. It read a setup code for **NETGEAR41** and then said it cannot connect to the local network. That prompt means it did not get an address from the router.

Checked from `192.168.1.47` on 2026-12-13:

- `NETGEAR41` is 2.4 GHz, channel 7 (2442 MHz), WPA2, BSSID `54:07:7D:1F:2B:F5`, signal about 100 next to the laptop.
- `NETGEAR41-5G` is the same router, channel 44, BSSID `54:07:7D:1F:2B:F7`. The laptop normally stays on that SSID at `192.168.1.47`. Both bands are the same `192.168.1.0/24` LAN, so the hub does not have to leave 5 GHz to see a camera that joined the 2.4 GHz name.
- Both NetworkManager profiles store the same 12-character alphanumeric passphrase. Do not copy that passphrase into the repo, a log, or this file.
- The laptop joined `NETGEAR41`, kept `192.168.1.47`, reached `192.168.1.1`, and was switched back to `NETGEAR41-5G`.

The remaining likely cause is the router refusing a new client. On the Netgear admin page (`http://192.168.1.1`), check Advanced → Security → Access Control. The laptop is already allowed; a new camera MAC may not be. Turn that list off or allow the camera, then run the setup code again.

## Showing the setup code

Run the script on a machine whose screen the lens can see. That has been `192.168.1.47`. This hub has the `NETGEAR41` profile, Pillow, and GTK 3, but it does not have `libqrencode` or `libzbar`, and an SSH session has no `DISPLAY`.

```bash
python3 scripts/wyze_join.py --ssid NETGEAR41
```

If that machine has no saved profile, add `--ask` and type the passphrase. It is not written to disk. Escape closes the window.

Press SETUP on the camera until it says it is ready to connect, then hold the lens so the whole square is in frame. The script watches the local `/24` for these Wyze Labs MAC prefixes: `2C:AA:8E`, `7C:78:B2`, `80:48:2C`, `D0:3F:27`, `F0:C8:8B`.

`python3 scripts/wyze_join.py --self-test` checks the code format and does not use the network or the passphrase. It needs `libqrencode.so.4` and `libzbar.so.0`. That test passed on `192.168.1.47`.

On the hub, `sudo apt install libqrencode4 libzbar0t64` is required before the script can draw or self-test a code.

## After a Wyze MAC appears

Stock firmware does not serve a local picture. The script opens a stream only when one of these answers with no credentials:

- `rtsp://<ip>:554/live`
- `rtsp://<ip>:8554/unicast`
- `rtsp://<ip>:8554/video1_unicast`

A random binding token in the setup code is not a finished Wyze-account pairing. The phone app still does that. Do not invent a stream URL if those ports are closed.

## Import into this hub

`CameraManager` (`services/camera/manager.py`) reads `data/cameras.json` at startup. There is no API to create a camera. `PATCH /api/cameras/{id}` only updates an id that is already loaded.

`CameraWorker._open_capture` tries `cv2.CAP_V4L2` first, then `cv2.VideoCapture(url)` with the default backend. This hub’s OpenCV 5.0.0 is built with FFmpeg, so an `rtsp://` value in `device` is the path that can work.

Add a new object. Leave `cam0` in place.

```json
{
  "id": "wyze-v3",
  "device": "rtsp://<camera-ip>:554/live",
  "enabled": true,
  "name": "Wyze Cam v3",
  "width": 1280,
  "height": 720,
  "fps": 10,
  "jpeg_quality": 80,
  "buffer_seconds": 300,
  "max_gb": 2.0,
  "ring_stride": 1
}
```

Restart with `./scripts/start-core.sh`. Frames land in `data/cameras/wyze-v3/ring/`. Confirm `GET /api/cameras/wyze-v3` shows `running: true`, `frames_captured` increasing, and `last_error` empty.
