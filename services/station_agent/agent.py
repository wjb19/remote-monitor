#!/usr/bin/env python3
"""Zero-dependency Remote Monitor Lab station agent (Python 3 stdlib only).

Pushes periodic heartbeats and system metrics (hostname, uptime, disk, load,
memory, CPU/board temperatures) to the hub over HTTP.

Environment variables:
  RMLAB_HUB_URL        Hub base URL, e.g. http://192.168.1.12:8080 (required)
  RMLAB_STATION_ID     Station ID configured on the hub (required)
  RMLAB_STATION_TOKEN  Optional per-station bearer token
  RMLAB_INTERVAL_S     Heartbeat interval in seconds (default: 15)
  RMLAB_DEVICE_POLL_S  Hardware discovery interval in seconds (default: 60)
  RMLAB_DISK_PATH      Mount path for disk reporting (default: /)
  RMLAB_TIMEOUT_S      HTTP request timeout in seconds (default: 5)
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def read_uptime() -> float | None:
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            return round(float(fh.read().split()[0]), 1)
    except Exception:
        return None


def read_disk(path: str = "/") -> dict:
    try:
        usage = shutil.disk_usage(path)
        total = float(usage.total)
        free = float(usage.free)
        used = float(usage.used)
        return {
            "ok": True,
            "path": path,
            "total_bytes": int(total),
            "free_bytes": int(free),
            "used_bytes": int(used),
            "used_pct": round((used / total) * 100.0, 1) if total else None,
            "free_gb": round(free / (1024.0**3), 2),
            "total_gb": round(total / (1024.0**3), 2),
        }
    except Exception as exc:
        return {"ok": False, "path": path, "error": str(exc)}


def read_load() -> list[float] | None:
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except Exception:
        return None


def read_mem() -> dict | None:
    try:
        vals: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                    vals[parts[0].rstrip(":")] = int(parts[1]) * 1024
        total = vals.get("MemTotal")
        avail = vals.get("MemAvailable")
        if not total:
            return None
        used = total - (avail or 0)
        return {
            "total_mb": round(total / (1024.0**2), 1),
            "available_mb": round((avail or 0) / (1024.0**2), 1),
            "used_pct": round((used / total) * 100.0, 1),
        }
    except Exception:
        return None


def read_thermal() -> dict:
    cpu_c: float | None = None
    board_c: float | None = None
    cpu_sensor = None
    board_sensor = None
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        try:
            with open(os.path.join(zone, "type"), "r", encoding="utf-8") as fh:
                ztype = fh.read().strip()
            with open(os.path.join(zone, "temp"), "r", encoding="utf-8") as fh:
                raw = float(fh.read().strip())
        except Exception:
            continue
        temp_c = raw / 1000.0 if raw > 200.0 else raw
        if temp_c < -40.0 or temp_c > 150.0:
            continue
        low = ztype.lower()
        if cpu_c is None and any(k in low for k in ("cpu", "soc", "x86_pkg", "core", "bcm")):
            cpu_c = round(temp_c, 2)
            cpu_sensor = ztype
        elif board_c is None and any(k in low for k in ("board", "ao", "ambient", "acpitz", "pch", "pmic")):
            board_c = round(temp_c, 2)
            board_sensor = ztype
    if cpu_c is None:
        vcgencmd = shutil.which("vcgencmd")
        if vcgencmd:
            try:
                out = subprocess.check_output([vcgencmd, "measure_temp"], timeout=2.0).decode("utf-8", "replace")
                if "=" in out:
                    val = out.split("=", 1)[1].split("'", 1)[0].strip()
                    cpu_c = round(float(val), 2)
                    cpu_sensor = "vcgencmd"
            except Exception:
                pass
    return {
        "ok": cpu_c is not None or board_c is not None,
        "tcpu_c": cpu_c,
        "tboard_c": board_c,
        "cpu_sensor": cpu_sensor,
        "board_sensor": board_sensor,
        "ts": time.time(),
    }


_V4L2_SKIP_PREFIXES = (
    "bcm2835-codec",
    "bcm2835-isp",
    "rpi-hevc-dec",
    "pispbe",
    "fe_",
)


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _discover_cameras() -> list[dict]:
    cameras: list[dict] = []
    seen_paths: set[str] = set()
    v4l_dirs = sorted(glob.glob("/sys/class/video4linux/video*"))
    for vdir in v4l_dirs:
        dev_name = os.path.basename(vdir)
        dev_path = f"/dev/{dev_name}"
        if not os.path.exists(dev_path):
            continue
        name = _read_text(os.path.join(vdir, "name"))
        low = name.lower()
        if any(low.startswith(p) for p in _V4L2_SKIP_PREFIXES):
            continue
        idx = _read_text(os.path.join(vdir, "index"))
        # Skip secondary metadata/output sub-nodes (usually index 1+).
        if idx and idx != "0":
            continue
        cameras.append({"path": dev_path, "name": name or dev_name, "kind": "v4l2"})
        seen_paths.add(dev_path)

    for tool in ("rpicam-hello", "libcamera-hello"):
        exe = shutil.which(tool)
        if not exe:
            continue
        try:
            out = subprocess.check_output(
                [exe, "--list-cameras"], stderr=subprocess.STDOUT, timeout=3.0
            ).decode("utf-8", "replace")
        except Exception:
            break
        for line in out.splitlines():
            m = re.match(r"^\s*(\d+)\s*:\s*([^\(\[]+)", line)
            if m:
                cidx = m.group(1)
                cname = m.group(2).strip()
                cpath = f"csi:{cidx}"
                if cpath not in seen_paths:
                    cameras.append({"path": cpath, "name": cname, "kind": "libcamera"})
                    seen_paths.add(cpath)
        break
    return cameras


def _discover_serial() -> list[dict]:
    by_id_map: dict[str, str] = {}
    for link in sorted(glob.glob("/dev/serial/by-id/*")):
        try:
            real = os.path.realpath(link)
            by_id_map[real] = os.path.basename(link)
        except Exception:
            continue
    paths = sorted(
        set(glob.glob("/dev/ttyUSB*"))
        | set(glob.glob("/dev/ttyACM*"))
        | set(by_id_map.keys())
    )
    out: list[dict] = []
    for p in paths:
        if not os.path.exists(p):
            continue
        entry: dict[str, str] = {"path": p}
        if p in by_id_map:
            entry["by_id"] = by_id_map[p]
        out.append(entry)
    return out


def _discover_i2c() -> list[dict]:
    out: list[dict] = []
    for dev in sorted(glob.glob("/dev/i2c-*")):
        base = os.path.basename(dev)
        name = _read_text(f"/sys/class/i2c-dev/{base}/name")
        out.append({"path": dev, "name": name or base})
    return out


def _discover_usb() -> list[dict]:
    out: list[dict] = []
    for udir in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vid = _read_text(os.path.join(udir, "idVendor"))
        pid = _read_text(os.path.join(udir, "idProduct"))
        if not vid or not pid:
            continue
        # Skip Linux Foundation root hubs (1d6b:0002 / 0003).
        if vid.lower() == "1d6b":
            continue
        prod = _read_text(os.path.join(udir, "product"))
        mfg = _read_text(os.path.join(udir, "manufacturer"))
        label = " ".join(p for p in (mfg, prod) if p).strip() or f"{vid}:{pid}"
        out.append({"vid_pid": f"{vid}:{pid}", "name": label})
    return out


def _discover_gps() -> list[dict]:
    out: list[dict] = []
    for dev in sorted(glob.glob("/dev/gps*")):
        out.append({"path": dev, "kind": "device"})
    try:
        with socket.create_connection(("127.0.0.1", 2947), timeout=0.2):
            out.append({"path": "127.0.0.1:2947", "name": "gpsd", "kind": "gpsd"})
    except OSError:
        pass
    return out


_LORA_SERVICES = (
    "rmlab-lora-pkt-fwd",
    "chirpstack-concentratord",
    "basicstation",
    "ttn-gateway",
    "lora-pkt-fwd",
    "packet-forwarder",
)

_LORA_CONF_PATHS = (
    "/etc/rmlab/global_conf.json",
    "/opt/ttn-gateway/packet_forwarder/lora_pkt_fwd/global_conf.json",
    "/opt/ttn-gateway/packet_forwarder/lora_pkt_fwd/local_conf.json",
    "/etc/chirpstack-concentratord/sx1301/global.toml",
    "/etc/chirpstack-concentratord/sx1302/global.toml",
    "/etc/chirpstack-concentratord/2g4/global.toml",
)

_LORA_KEYWORDS = ("lora", "sx1302", "sx1301", "sx1303", "sx1262", "wm1302", "wio-e5", "wio_e5", "rak2245", "rak2287", "rak5146", "concentrator")


def _discover_lora(usb: list[dict], serial: list[dict]) -> dict:
    spidev = sorted(glob.glob("/dev/spidev*"))
    services: list[dict] = []
    systemctl = shutil.which("systemctl")
    if systemctl:
        for svc in _LORA_SERVICES:
            try:
                res = subprocess.run(
                    [systemctl, "is-active", svc],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                )
                state = (res.stdout or "").strip()
                if state in ("active", "activating", "reloading"):
                    services.append({"name": svc, "state": state, "active": True})
                elif state in ("failed", "inactive"):
                    # Only include if unit actually exists on disk.
                    load = subprocess.run(
                        [systemctl, "show", "-p", "LoadState", "--value", svc],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                    )
                    if (load.stdout or "").strip() == "loaded":
                        services.append({"name": svc, "state": state, "active": False})
            except Exception:
                continue

    gateway_id = os.environ.get("RMLAB_LORA_EUI", "").strip() or None
    server_address = None
    conf_path = None
    for path in _LORA_CONF_PATHS:
        if not os.path.isfile(path):
            continue
        txt = _read_text(path)
        if not txt:
            continue
        conf_path = path
        if path.endswith(".json"):
            try:
                cfg = json.loads(txt)
                gcfg = cfg.get("gateway_conf") if isinstance(cfg, dict) else None
                if isinstance(gcfg, dict):
                    if not gateway_id and gcfg.get("gateway_ID"):
                        gateway_id = str(gcfg["gateway_ID"]).strip().lower()
                    if not server_address and gcfg.get("server_address"):
                        server_address = str(gcfg["server_address"]).strip()
            except Exception:
                pass
        else:
            if not gateway_id:
                m = re.search(r'gateway_id\s*=\s*"([0-9a-fA-F]+)"', txt)
                if m:
                    gateway_id = m.group(1).lower()
        if gateway_id:
            break

    modules: list[dict] = []
    for u in usb:
        low = (u.get("name") or "").lower()
        if any(k in low for k in _LORA_KEYWORDS):
            modules.append({"kind": "usb", "vid_pid": u.get("vid_pid"), "name": u.get("name")})
    for s in serial:
        low = (s.get("by_id") or "").lower()
        if any(k in low for k in _LORA_KEYWORDS):
            modules.append({"kind": "serial", "path": s.get("path"), "name": s.get("by_id")})

    return {
        "gateway_id": gateway_id,
        "server_address": server_address,
        "config_path": conf_path,
        "services": services,
        "modules": modules,
        "spidev": spidev,
    }


def discover_devices() -> dict:
    usb = _discover_usb()
    serial = _discover_serial()
    return {
        "ts": time.time(),
        "cameras": _discover_cameras(),
        "serial": serial,
        "i2c": _discover_i2c(),
        "usb": usb,
        "gps": _discover_gps(),
        "lora": _discover_lora(usb, serial),
    }


def collect_payload(disk_path: str, devices: dict | None = None) -> dict:
    thermal = read_thermal()
    payload = {
        "ts": time.time(),
        "hostname": socket.gethostname(),
        "uptime_s": read_uptime(),
        "disk": read_disk(disk_path),
        "load_avg": read_load(),
        "mem": read_mem(),
        "thermal": thermal,
        "tcpu_c": thermal.get("tcpu_c"),
        "tboard_c": thermal.get("tboard_c"),
    }
    if devices is not None:
        payload["devices"] = devices
    return payload


def send_heartbeat(hub_url: str, station_id: str, token: str, payload: dict, timeout_s: float) -> dict:
    url = f"{hub_url.rstrip('/')}/api/stations/{station_id}/heartbeat"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, headers=headers, method="POST")
    with urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": True, "raw": raw[:200]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Remote Monitor Lab generic station agent")
    parser.add_argument("--once", action="store_true", help="Send one heartbeat and exit")
    parser.add_argument("--devices", action="store_true", help="Print discovered devices as JSON and exit")
    args = parser.parse_args()

    if args.devices:
        print(json.dumps(discover_devices(), indent=2), flush=True)
        return 0

    hub_url = os.environ.get("RMLAB_HUB_URL", "").strip()
    station_id = os.environ.get("RMLAB_STATION_ID", "").strip()
    token = os.environ.get("RMLAB_STATION_TOKEN", "").strip()
    interval_s = max(5.0, float(os.environ.get("RMLAB_INTERVAL_S", "15")))
    device_poll_s = max(15.0, float(os.environ.get("RMLAB_DEVICE_POLL_S", "60")))
    disk_path = os.environ.get("RMLAB_DISK_PATH", "/").strip() or "/"
    timeout_s = max(1.0, float(os.environ.get("RMLAB_TIMEOUT_S", "5")))

    if not hub_url or not station_id:
        print("error: RMLAB_HUB_URL and RMLAB_STATION_ID must be set", file=sys.stderr)
        return 2

    print(
        f"rmlab-station-agent starting: station={station_id} hub={hub_url} interval={interval_s:.0f}s",
        flush=True,
    )
    last_dev_scan = 0.0
    while True:
        now = time.monotonic()
        devices = None
        if args.once or last_dev_scan == 0.0 or (now - last_dev_scan) >= device_poll_s:
            try:
                devices = discover_devices()
            except Exception as exc:
                print(f"device scan error: {exc}", file=sys.stderr, flush=True)
            last_dev_scan = now
        payload = collect_payload(disk_path, devices=devices)
        try:
            res = send_heartbeat(hub_url, station_id, token, payload, timeout_s)
            if args.once:
                print(json.dumps(res), flush=True)
                return 0
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            print(f"heartbeat HTTP {exc.code}: {body}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        except (URLError, OSError) as exc:
            print(f"heartbeat failed: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        except Exception as exc:
            print(f"heartbeat error: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(interval_s)


if __name__ == "__main__":
    raise SystemExit(main())
