"""Field stations — hardware-agnostic edge nodes (Jetson, TK1, Pi, …)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("rmlab.stations")

# All stations share one map glyph (dish / station).
STATION_MARKER_TYPE = "station"

PLATFORM_LABELS = {
    "jetson-nano": "Jetson Nano",
    "jetson-tk1": "Jetson TK1",
    "raspberry-pi": "Raspberry Pi",
    "generic": "Edge device",
}


def default_stations_path(root: Path) -> Path:
    return root / "configs" / "stations.json"


def load_station_defs(path: Path) -> list[dict]:
    if not path.is_file():
        log.warning("stations config missing: %s", path)
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("stations config unreadable: %s", exc)
        return []
    rows = data.get("stations") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    out = []
    for i, raw in enumerate(rows, start=1):
        if not isinstance(raw, dict):
            continue
        sid = str(raw.get("id") or f"station{i}").strip()
        out.append(
            {
                "id": sid,
                "label": str(raw.get("label") or f"Station {i}").strip(),
                "index": i,
                "platform": str(raw.get("platform") or "generic").strip(),
                "role": str(raw.get("role") or "edge").strip(),
                "agent": str(raw.get("agent") or "").strip(),
                "metric_prefix": str(raw.get("metric_prefix") or raw.get("agent") or sid).strip(),
                "description": str(raw.get("description") or "").strip(),
                "location_mode": str(raw.get("location_mode") or "fixed").strip(),
                "latitude": _num(raw.get("latitude")),
                "longitude": _num(raw.get("longitude")),
                "altitude_m": _num(raw.get("altitude_m")),
                "capabilities": list(raw.get("capabilities") or []),
            }
        )
    return out


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _metric_map(prefix: str, capabilities: list[str]) -> dict[str, str | None]:
    metrics: dict[str, str | None] = {
        "tboard_c": f"{prefix}.tboard_c",
        "tcpu_c": f"{prefix}.tcpu_c",
        "voltage_in": None,
        "supply_current_a": None,
        "supply_voltage_v": None,
        "supply_power_w": None,
    }
    caps = set(capabilities)
    if "voltage" in caps or prefix == "jetson":
        metrics["voltage_in"] = f"{prefix}.voltage_in"
    if "supply_current" in caps or prefix == "tk1":
        metrics["supply_current_a"] = f"{prefix}.supply_current_a"
        metrics["supply_voltage_v"] = f"{prefix}.supply_voltage_v"
        metrics["supply_power_w"] = f"{prefix}.supply_power_w"
    return metrics


def _resolve_location(defn: dict, gateway_fix: dict | None, override: dict | None) -> dict | None:
    ov = override or {}
    mode = str(ov.get("location_mode") or defn.get("location_mode") or "fixed")
    if mode == "gateway_gps" and gateway_fix:
        lat = gateway_fix.get("latitude")
        lon = gateway_fix.get("longitude")
        if lat is not None and lon is not None:
            return {
                "latitude": float(lat),
                "longitude": float(lon),
                "altitude_m": gateway_fix.get("altitude_m"),
                "source": "gateway_gps",
                "fix_source": gateway_fix.get("fix_source") or gateway_fix.get("source"),
                "ts": gateway_fix.get("ts"),
            }
    lat = _num(ov.get("latitude"))
    if lat is None:
        lat = defn.get("latitude")
    lon = _num(ov.get("longitude"))
    if lon is None:
        lon = defn.get("longitude")
    if lat is None or lon is None:
        return None
    alt = _num(ov.get("altitude_m"))
    if alt is None:
        alt = defn.get("altitude_m")
    return {
        "latitude": float(lat),
        "longitude": float(lon),
        "altitude_m": alt,
        "source": "configured",
        "fix_source": "station",
        "ts": ov.get("updated_ts"),
    }


def build_stations(
    defs: list[dict],
    *,
    jetson: dict | None,
    tk1: dict | None,
    telemetry_latest: dict,
    gateway_fix: dict | None,
    overrides: dict[str, dict] | None = None,
) -> list[dict]:
    """Merge static station defs with live agent health + GPS tags."""
    overrides = overrides or {}
    jetson = jetson or {}
    tk1 = tk1 or {}
    jetson_body = jetson.get("body") if isinstance(jetson.get("body"), dict) else {}
    stations = []
    for defn in defs:
        agent = defn.get("agent")
        if agent == "jetson":
            health = {
                "ok": bool(jetson.get("ok")),
                "url": jetson.get("url"),
                "ssh": jetson.get("ssh"),
                "discovery": jetson.get("discovery"),
                "hostname": jetson_body.get("hostname"),
                "uptime_s": jetson_body.get("uptime_s"),
                "disk": jetson_body.get("disk"),
                "hub": jetson_body.get("hub"),
                "thermal": jetson_body.get("thermal"),
                "voltage": jetson_body.get("voltage"),
                "motion_camera": jetson_body.get("motion_camera"),
                "error": jetson.get("error") or jetson_body.get("error"),
            }
        elif agent == "tk1":
            health = {
                "ok": bool(tk1.get("ok")),
                "hostname": tk1.get("hostname"),
                "uptime_s": tk1.get("uptime_s"),
                "disk": tk1.get("disk"),
                "hub": tk1.get("hub"),
                "thermal": tk1.get("thermal"),
                "supply": tk1.get("supply"),
                "motion_camera": tk1.get("motion_camera"),
                "main_url": tk1.get("main_url"),
                "error": tk1.get("error"),
            }
        else:
            health = {"ok": False, "error": "agent not connected"}

        prefix = defn["metric_prefix"]
        metrics = _metric_map(prefix, defn.get("capabilities") or [])
        latest = {}
        for key, metric in metrics.items():
            if not metric:
                latest[key] = None
                continue
            latest[key] = telemetry_latest.get(metric.replace(".", "_")) or telemetry_latest.get(
                metric
            )

        location = _resolve_location(defn, gateway_fix, overrides.get(defn["id"]))
        marker_type = STATION_MARKER_TYPE
        stations.append(
            {
                **defn,
                "platform_label": PLATFORM_LABELS.get(defn["platform"], defn["platform"]),
                "ok": bool(health.get("ok")),
                "health": health,
                "metrics": metrics,
                "latest": latest,
                "location": location,
                "marker_type": marker_type,
                "map_visible": location is not None,
            }
        )
    return stations
