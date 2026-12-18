#!/usr/bin/env python3
"""Zero-dependency Remote Monitor Lab station agent (Python 3 stdlib only).

Pushes periodic heartbeats and system metrics (hostname, uptime, disk, load,
memory, CPU/board temperatures) to the hub over HTTP.

Environment variables:
  RMLAB_HUB_URL        Hub base URL, e.g. http://192.168.1.12:8080 (required)
  RMLAB_STATION_ID     Station ID configured on the hub (required)
  RMLAB_STATION_TOKEN  Optional per-station bearer token
  RMLAB_INTERVAL_S     Heartbeat interval in seconds (default: 15)
  RMLAB_DISK_PATH      Mount path for disk reporting (default: /)
  RMLAB_TIMEOUT_S      HTTP request timeout in seconds (default: 5)
"""

from __future__ import annotations

import argparse
import glob
import json
import os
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


def collect_payload(disk_path: str) -> dict:
    thermal = read_thermal()
    return {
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
    args = parser.parse_args()

    hub_url = os.environ.get("RMLAB_HUB_URL", "").strip()
    station_id = os.environ.get("RMLAB_STATION_ID", "").strip()
    token = os.environ.get("RMLAB_STATION_TOKEN", "").strip()
    interval_s = max(5.0, float(os.environ.get("RMLAB_INTERVAL_S", "15")))
    disk_path = os.environ.get("RMLAB_DISK_PATH", "/").strip() or "/"
    timeout_s = max(1.0, float(os.environ.get("RMLAB_TIMEOUT_S", "5")))

    if not hub_url or not station_id:
        print("error: RMLAB_HUB_URL and RMLAB_STATION_ID must be set", file=sys.stderr)
        return 2

    print(
        f"rmlab-station-agent starting: station={station_id} hub={hub_url} interval={interval_s:.0f}s",
        flush=True,
    )
    while True:
        payload = collect_payload(disk_path)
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
