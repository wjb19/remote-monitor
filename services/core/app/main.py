from __future__ import annotations

import asyncio
import json
import logging
import shutil
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "packages"))
sys.path.insert(0, str(ROOT / "services"))

from camera.manager import CameraManager  # noqa: E402
from core.jetson_discover import JetsonLocator, primary_lan_ipv4  # noqa: E402
from core.mqtt_ingest import run_mqtt_ingest  # noqa: E402
from core.event_feed import build_event_feed  # noqa: E402
from core.photo_archive import (  # noqa: E402
    PhotoArchive,
    _parse_tag_list,
    object_tags_from_meta,
    should_archive_edge_frame,
)
from core.report_archive import (  # noqa: E402
    ReportArchive,
    snippet_for_event,
    snippet_for_photo,
)
from core.stations import (  # noqa: E402
    AGENT_TYPES,
    LOCATION_MODES,
    PLATFORM_LABELS,
    build_stations,
    default_stations_path,
    generate_station_token,
    hash_station_token,
    install_command,
    load_station_defs,
    setup_command,
    slugify_station_id,
    verify_station_token,
)
from core.station_provision import (  # noqa: E402
    ProvisionError,
    ensure_hub_ssh_pubkey,
    provision_station,
)
from core.switches import DRIVER_LABELS, SUPPORTED_DRIVERS, SwitchController  # noqa: E402
from core.telemetry_store import TelemetryStore  # noqa: E402
from rmlab_shared.settings import MainSettings  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("rmlab.core")

settings = MainSettings()
settings.data_root.mkdir(parents=True, exist_ok=True)

camera_manager = CameraManager(settings.data_root)
telemetry = TelemetryStore(settings.data_root / "telemetry.sqlite3")
photos = PhotoArchive(settings.data_root)
reports = ReportArchive(
    settings.data_root,
    photo_resolver=lambda pid: (
        photos.absolute_path(p) if (p := photos.get(pid)) else None
    ),
)
locator = JetsonLocator(settings, settings.data_root)
switches = SwitchController(telemetry)
STARTED = time.time()
WEB = ROOT / "web" / "public"
EDGE_DIR = settings.data_root / "edge_events"
EDGE_DIR.mkdir(parents=True, exist_ok=True)
STATION_AGENT_DIR = ROOT / "services" / "station_agent"
STATION_AGENT_FILE = STATION_AGENT_DIR / "agent.py"
STATION_AGENT_SERVICE = STATION_AGENT_DIR / "rmlab-station.service"
STATION_AGENT_INSTALL = STATION_AGENT_DIR / "install.sh"
telemetry.seed_stations_if_empty(load_station_defs(default_stations_path(ROOT)))


def _hub_base_url() -> str:
    return f"http://{advertise_host()}:{settings.port}"


def _build_all_stations(
    *,
    jetson: dict | None,
    tk1: dict | None,
    telemetry_latest: dict,
    gateway_fix: dict | None,
) -> list[dict]:
    return build_stations(
        telemetry.list_stations(),
        jetson=jetson,
        tk1=tk1,
        telemetry_latest=telemetry_latest,
        gateway_fix=gateway_fix,
        overrides=telemetry.get_station_overrides(),
        latest_fn=telemetry.latest,
    )


def _gateway_bridge_info() -> dict:
    host = advertise_host()
    cs_url = str(settings.chirpstack_url or f"http://{host}:8081")
    cs_url = cs_url.replace("://127.0.0.1", f"://{host}").replace("://localhost", f"://{host}")
    return {
        "host": host,
        "port": 1700,
        "region": settings.region,
        "chirpstack_url": cs_url,
    }


def _build_gateways(
    *,
    stations: list[dict],
    mqtt_gateways: list[dict],
    jetson_body: dict,
    gateway_fix: dict | None,
) -> list[dict]:
    """Merge LoRa gateways seen via MQTT/ChirpStack with hardware reported by stations."""
    by_eui: dict[str, dict] = {}
    out: list[dict] = []

    for mg in mqtt_gateways:
        eui = str(mg.get("gateway_id") or "").strip().lower()
        if not eui:
            continue
        entry = {
            "id": eui,
            "gateway_id": eui,
            "label": f"Gateway {eui[-6:]}",
            "station_id": None,
            "station_label": None,
            "source": "mqtt",
            "hardware": "ChirpStack / UDP :1700",
            "state": "online" if mg.get("online") else "offline",
            "ok": bool(mg.get("online")),
            "last_seen_ts": mg.get("last_seen_ts"),
            "last_rx_ts": mg.get("last_rx_ts"),
            "age_s": mg.get("age_s"),
            "rssi": mg.get("rssi"),
            "rx_total": mg.get("rx_total"),
            "location": mg.get("location"),
            "services": [],
            "modules": [],
            "server_address": None,
        }
        by_eui[eui] = entry
        out.append(entry)

    # Link Jetson SX1302 gateway when present.
    sx = jetson_body.get("sx1302") if isinstance(jetson_body, dict) else None
    jetson_station = next((s for s in stations if s.get("agent") == "jetson"), None)
    if sx is not None or jetson_station is not None:
        sx_eui = str((sx or {}).get("gateway_id") or "").strip().lower() or None
        target = by_eui.get(sx_eui) if sx_eui else None
        if target is None and len(out) == 1 and out[0]["station_id"] is None and sx and sx.get("ok"):
            # Only one MQTT gateway and Jetson SX1302 is up -> link them.
            target = out[0]
        if target is None:
            target = {
                "id": sx_eui or "jetson-sx1302",
                "gateway_id": sx_eui,
                "label": "Waveshare SX1302",
                "station_id": None,
                "station_label": None,
                "source": "jetson",
                "hardware": "Waveshare SX1302",
                "state": "online" if (sx and sx.get("ok")) else "offline",
                "ok": bool(sx and sx.get("ok")),
                "last_seen_ts": None,
                "last_rx_ts": None,
                "age_s": None,
                "rssi": None,
                "rx_total": None,
                "location": gateway_fix,
                "services": [],
                "modules": [],
                "server_address": None,
            }
            out.append(target)
        else:
            target["hardware"] = "Waveshare SX1302"
            if sx and sx.get("chip_version"):
                target["chip_version"] = sx.get("chip_version")
        if sx:
            target["note"] = sx.get("note")
            target["chip_version"] = sx.get("chip_version")
        if jetson_station:
            target["station_id"] = jetson_station["id"]
            target["station_label"] = jetson_station.get("label") or jetson_station["id"]
            if target["location"] is None:
                target["location"] = jetson_station.get("location") or gateway_fix

    # Merge LoRa hardware / packet forwarders reported by generic stations.
    for st in stations:
        if st.get("agent") != "generic":
            continue
        health = st.get("health") if isinstance(st.get("health"), dict) else {}
        devs = health.get("devices") if isinstance(health.get("devices"), dict) else {}
        lora = devs.get("lora") if isinstance(devs.get("lora"), dict) else None
        if not lora:
            continue
        services = lora.get("services") or []
        modules = lora.get("modules") or []
        eui = str(lora.get("gateway_id") or "").strip().lower() or None
        if not services and not modules and not eui:
            continue
        active_svc = next((s for s in services if s.get("active")), None)
        target = by_eui.get(eui) if eui else None
        if target is None:
            hw_parts = []
            if active_svc:
                hw_parts.append(f"{active_svc['name']} (active)")
            elif services:
                hw_parts.append(f"{services[0]['name']} ({services[0].get('state') or 'stopped'})")
            for m in modules:
                if m.get("name"):
                    hw_parts.append(m["name"])
            state = "configured" if active_svc else "detected"
            target = {
                "id": eui or f"station-{st['id']}-lora",
                "gateway_id": eui,
                "label": f"{st.get('label') or st['id']} LoRa",
                "station_id": st["id"],
                "station_label": st.get("label") or st["id"],
                "source": "station",
                "hardware": ", ".join(hw_parts) or "LoRa module",
                "state": state,
                "ok": bool(active_svc and st.get("ok")),
                "last_seen_ts": health.get("last_seen_ts"),
                "last_rx_ts": None,
                "age_s": health.get("age_s"),
                "rssi": None,
                "rx_total": None,
                "location": st.get("location"),
                "services": services,
                "modules": modules,
                "server_address": lora.get("server_address"),
            }
            if eui:
                by_eui[eui] = target
            out.append(target)
        else:
            target["station_id"] = st["id"]
            target["station_label"] = st.get("label") or st["id"]
            target["services"] = services
            target["modules"] = modules
            target["server_address"] = lora.get("server_address") or target.get("server_address")
            if target["location"] is None:
                target["location"] = st.get("location")
            if active_svc and target["hardware"] == "ChirpStack / UDP :1700":
                target["hardware"] = f"{active_svc['name']} (active)"

    return out


def advertise_host() -> str:
    """LAN address edge nodes should use; follows DHCP on this hub."""
    configured = str(settings.main_advertise_host or "").strip()
    if configured and configured.lower() not in ("auto", "discover", "dhcp"):
        # Still prefer a live LAN IP when the configured one is stale/missing.
        live = primary_lan_ipv4()
        if live and configured != live:
            return live
        return configured
    return primary_lan_ipv4() or socket.gethostname()


def hub_disk() -> dict:
    try:
        usage = shutil.disk_usage(str(settings.data_root.resolve()))
        total = float(usage.total)
        free = float(usage.free)
        used = float(usage.used)
        return {
            "ok": True,
            "path": str(settings.data_root.resolve()),
            "total_bytes": int(total),
            "free_bytes": int(free),
            "used_bytes": int(used),
            "used_pct": round((used / total) * 100.0, 1) if total else None,
            "free_gb": round(free / (1024.0**3), 2),
            "total_gb": round(total / (1024.0**3), 2),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def store_edge_jpeg(data: bytes, meta: dict) -> tuple[int, str]:
    stamp = float(meta.get("ts") or time.time())
    camera_id = meta.get("camera_id") or "hub"
    index = meta.get("frame_index")
    suffix = f"_{index}" if index is not None else ""
    name = f"{stamp:.6f}{suffix}_{camera_id}.jpg"
    path = EDGE_DIR / name
    path.write_bytes(data)
    eid = telemetry.add_edge_event(meta, str(path))
    if should_archive_edge_frame(meta):
        try:
            object_tags = object_tags_from_meta(meta)
            photos.ingest_bytes(
                data,
                source="camera",
                captured_ts=stamp,
                camera_id=camera_id,
                original_name=name,
                mime="image/jpeg",
                note=None,
                tags=object_tags,
                meta={
                    "edge_event_id": eid,
                    "kind": meta.get("kind"),
                    "window_id": meta.get("window_id"),
                    "detector": meta.get("detector"),
                    "objects": meta.get("objects") or [],
                    "score": meta.get("score"),
                },
                ext=".jpg",
            )
        except Exception as exc:
            log.warning("photo archive ingest failed: %s", exc)
    return eid, str(path)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    camera_manager.on_motion = store_edge_jpeg
    camera_manager.start()
    mqtt_task = asyncio.create_task(
        run_mqtt_ingest(telemetry, settings.mqtt_host, settings.mqtt_port)
    )
    discover_task = asyncio.create_task(locator.watch())
    switch_task = asyncio.create_task(switches.watch())
    try:
        yield
    finally:
        switch_task.cancel()
        discover_task.cancel()
        mqtt_task.cancel()
        for task in (switch_task, discover_task, mqtt_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
        camera_manager.stop()


app = FastAPI(title="Remote Monitor Lab", version="0.1.0", lifespan=lifespan)
if WEB.is_dir():
    app.mount("/static", StaticFiles(directory=WEB), name="static")


class CameraPatch(BaseModel):
    enabled: bool | None = None
    name: str | None = None
    device: str | None = None
    width: int | None = Field(default=None, ge=160, le=3840)
    height: int | None = Field(default=None, ge=120, le=2160)
    fps: int | None = Field(default=None, ge=1, le=60)
    jpeg_quality: int | None = Field(default=None, ge=30, le=95)
    buffer_seconds: int | None = Field(default=None, ge=10, le=86400)
    max_gb: float | None = Field(default=None, ge=0.05, le=500)
    ring_stride: int | None = Field(default=None, ge=1, le=60)


class IlluminatorBody(BaseModel):
    on: bool


class TelemetryPoints(BaseModel):
    points: list[dict]


class AlertConfigPatch(BaseModel):
    voltage_min_v: float | None = Field(default=None, ge=3.0, le=6.0)
    voltage_alert_cooldown_s: int | None = Field(default=None, ge=30, le=86400)
    notify_webhook_url: str | None = None
    notify_email: str | None = None


class MapFeatureBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default="", max_length=4000)
    marker_type: str = Field(default="interest", min_length=1, max_length=40)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    altitude_m: float | None = None
    meta: dict | None = None


class MapFeaturePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    marker_type: str | None = Field(default=None, min_length=1, max_length=40)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    meta: dict | None = None


class StationLocationPatch(BaseModel):
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    location_mode: str | None = Field(default=None, min_length=1, max_length=40)


class StationCreate(BaseModel):
    id: str | None = Field(default=None, max_length=60)
    label: str = Field(min_length=1, max_length=120)
    platform: str = Field(default="raspberry-pi", min_length=1, max_length=40)
    role: str = Field(default="edge", min_length=1, max_length=40)
    agent: str = Field(default="generic", min_length=1, max_length=40)
    metric_prefix: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default="", max_length=4000)
    capabilities: list[str] | None = None
    location_mode: str = Field(default="fixed", min_length=1, max_length=40)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None


class StationPatch(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    platform: str | None = Field(default=None, min_length=1, max_length=40)
    role: str | None = Field(default=None, min_length=1, max_length=40)
    agent: str | None = Field(default=None, min_length=1, max_length=40)
    metric_prefix: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=4000)
    capabilities: list[str] | None = None
    location_mode: str | None = Field(default=None, min_length=1, max_length=40)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    clear_location: bool | None = None


class StationHeartbeat(BaseModel):
    ts: float | None = None
    hostname: str | None = None
    uptime_s: float | None = None
    disk: dict | None = None
    load_avg: list[float] | None = None
    mem: dict | None = None
    thermal: dict | None = None
    voltage: dict | None = None
    supply: dict | None = None
    tcpu_c: float | None = None
    tboard_c: float | None = None
    voltage_in: float | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    devices: dict | None = None
    points: list[dict] | None = None


class StationProvision(BaseModel):
    target: str = Field(min_length=3, max_length=320)
    password: str | None = Field(default=None, max_length=256)
    copy_ssh_key: bool = True
    token: str | None = Field(default=None, max_length=256)


class SwitchCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default="", max_length=4000)
    driver: str = Field(default="shelly_rpc", min_length=1, max_length=40)
    host: str | None = Field(default="", max_length=255)
    channel: int = Field(default=0, ge=0, le=32)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    config: dict | None = None


class SwitchPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    driver: str | None = Field(default=None, min_length=1, max_length=40)
    host: str | None = Field(default=None, max_length=255)
    channel: int | None = Field(default=None, ge=0, le=32)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    altitude_m: float | None = None
    clear_location: bool | None = None
    config: dict | None = None


class SwitchStateBody(BaseModel):
    state: str | None = None
    on: bool | None = None
    toggle: bool | None = None


class MotionConfigPatch(BaseModel):
    pre_s: float | None = Field(default=None, ge=0, le=15)
    post_s: float | None = Field(default=None, ge=0.5, le=60)
    threshold: float | None = Field(default=None, ge=0.5, le=100)
    cooldown_s: float | None = Field(default=None, ge=1, le=600)
    fps: float | None = Field(default=None, ge=1, le=15)
    device: str | None = None


class PhotoPatch(BaseModel):
    note: str | None = None
    tags: Any = None
    add_tags: Any = None
    remove_tags: Any = None
    replace_tags: bool = False


class CameraArchiveBody(BaseModel):
    note: str | None = None
    tags: Any = None


class ReportCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    start_ts: float | None = None
    end_ts: float | None = None
    body: str | None = None
    meta: dict | None = None


class ReportPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    start_ts: float | None = None
    end_ts: float | None = None
    body: str | None = None
    meta: dict | None = None


def _evaluate_voltage_alerts(points: list[dict]) -> list[dict]:
    cfg = telemetry.get_alert_config()
    min_v = float(cfg.get("voltage_min_v", "4.60"))
    cooldown = float(cfg.get("voltage_alert_cooldown_s", "300"))
    fired: list[dict] = []
    for p in points:
        if p.get("metric") != "jetson.voltage_in":
            continue
        value = float(p["value"])
        if value >= min_v:
            continue
        if telemetry.recent_alert("voltage_low", cooldown):
            continue
        msg = f"Jetson supply voltage low: {value:.3f} V (threshold {min_v:.3f} V)"
        payload = {"value": value, "threshold": min_v, "tags": p.get("tags") or {}}
        telemetry.add_alert("voltage_low", msg, payload)
        log.warning(msg)
        fired.append({"kind": "voltage_low", "message": msg, "payload": payload})
    return fired


async def _probe(url: str, timeout: float = 2.0) -> dict:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url)
            body: Any
            try:
                body = r.json()
            except Exception:
                body = r.text[:200]
            return {"ok": r.is_success, "status_code": r.status_code, "body": body}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.get("/health")
async def health() -> dict:
    host = advertise_host()
    return {
        "ok": True,
        "service": "core",
        "hostname": socket.gethostname(),
        "advertise_host": host,
        "uptime_s": round(time.time() - STARTED, 1),
        "region": settings.region,
        "cameras": len(camera_manager.list()),
    }


@app.get("/api/status")
async def status() -> dict:
    jetson_health, chirpstack = await asyncio.gather(
        _probe(f"{locator.url.rstrip('/')}/health"),
        _probe(f"{settings.chirpstack_url.rstrip('/')}/"),
    )
    cams = camera_manager.list()
    host = advertise_host()
    jetson_payload = {
        "url": locator.url,
        "ssh": locator.ssh,
        "discovery": locator.snapshot(),
        **jetson_health,
    }
    tk1_payload = ((jetson_health.get("body") or {}) if isinstance(jetson_health, dict) else {}).get(
        "tk1"
    ) or {"ok": False, "error": "jetson offline"}
    telemetry_blob = {
        "jetson_voltage_in": telemetry.latest("jetson.voltage_in"),
        "jetson_tboard_c": telemetry.latest("jetson.tboard_c"),
        "jetson_tcpu_c": telemetry.latest("jetson.tcpu_c"),
        "tk1_supply_current_a": telemetry.latest("tk1.supply_current_a"),
        "tk1_supply_voltage_v": telemetry.latest("tk1.supply_voltage_v"),
        "tk1_supply_power_w": telemetry.latest("tk1.supply_power_w"),
        "tk1_tboard_c": telemetry.latest("tk1.tboard_c"),
        "tk1_tcpu_c": telemetry.latest("tk1.tcpu_c"),
        "lora_e5_temperature_c": telemetry.latest("lora_e5.temperature_c"),
        "lora_e5_vdd_v": telemetry.latest("lora_e5.vdd_v"),
        "nodes": telemetry.latest_per_node(
            [
                "node.temperature_c",
                "node.vdd_v",
                "node.humidity_pct",
                "node.mq2_mv",
                "node.mq8_mv",
                "node.mq135_mv",
                "node.mq5_mv",
                "node.uplink",
            ]
        ),
        "gateway_rx": telemetry.latest("gateway.rx"),
        "gateway_rssi": telemetry.latest("gateway.rssi"),
        "location": telemetry.latest_location(),
        "alert_config": telemetry.get_alert_config(),
        "recent_alerts": telemetry.list_alerts(limit=5),
    }
    stations = _build_all_stations(
        jetson=jetson_payload,
        tk1=tk1_payload,
        telemetry_latest=telemetry_blob,
        gateway_fix=telemetry_blob.get("location"),
    )
    jetson_body = jetson_payload.get("body") if isinstance(jetson_payload.get("body"), dict) else {}
    gateways = _build_gateways(
        stations=stations,
        mqtt_gateways=telemetry.latest_per_gateway(),
        jetson_body=jetson_body,
        gateway_fix=telemetry_blob.get("location"),
    )
    return {
        "main": {
            "ok": True,
            "hostname": socket.gethostname(),
            "advertise_host": host,
            "api": f"http://{host}:{settings.port}",
            "uptime_s": round(time.time() - STARTED, 1),
            "region": settings.region,
            "disk": hub_disk(),
        },
        "stations": stations,
        "gateways": gateways,
        "gateway_bridge": _gateway_bridge_info(),
        "jetson": jetson_payload,
        "tk1": tk1_payload,
        "chirpstack": {
            "url": settings.chirpstack_url,
            **chirpstack,
        },
        "mqtt": {
            "host": settings.mqtt_host,
            "port": settings.mqtt_port,
        },
        "cameras": [
            {
                "id": c["config"]["id"],
                "name": c["name"],
                "running": c["running"],
                "device": c["config"]["device"],
                "buffer_seconds": c["config"]["buffer_seconds"],
                "frame_count": c["buffer"]["frame_count"],
            }
            for c in cams
        ],
        "telemetry": telemetry_blob,
        "edge_events": telemetry.list_edge_events(limit=40),
    }


@app.post("/api/telemetry/points")
async def api_telemetry_points(body: TelemetryPoints) -> dict:
    n = telemetry.insert_points(body.points)
    alerts = _evaluate_voltage_alerts(body.points)
    return {"ok": True, "inserted": n, "alerts": alerts}


@app.get("/api/telemetry/series")
async def api_telemetry_series(
    metric: str = Query(default="jetson.voltage_in"),
    since_s: float = Query(default=3600, ge=60, le=86400 * 30),
    limit: int = Query(default=2000, ge=10, le=20000),
) -> dict:
    return {"metric": metric, "points": telemetry.query(metric, since_s=since_s, limit=limit)}


@app.get("/api/telemetry/metrics")
async def api_telemetry_metrics() -> dict:
    return {"metrics": telemetry.list_metrics()}


@app.get("/api/locations")
async def api_locations(
    since_s: float = Query(default=86400 * 30, ge=60, le=86400 * 365),
    limit: int = Query(default=2000, ge=10, le=20000),
) -> dict:
    return {
        "latest": telemetry.latest_location(),
        "points": telemetry.list_locations(since_s=since_s, limit=limit),
    }


@app.get("/api/map/features")
async def api_map_features() -> dict:
    return {
        "features": telemetry.list_map_features(),
        "marker_types": [
            "station",
            "gateway",
            "camera",
            "switch",
            "sensor",
            "spring",
            "tree",
            "water",
            "trail",
            "interest",
            "hazard",
            "camp",
            "other",
        ],
    }


@app.get("/api/gateways")
async def api_gateways() -> dict:
    jetson_health = await _probe(f"{locator.url.rstrip('/')}/health")
    jetson_payload = {"url": locator.url, "ssh": locator.ssh, **jetson_health}
    jetson_body = jetson_payload.get("body") if isinstance(jetson_payload.get("body"), dict) else {}
    tk1_payload = jetson_body.get("tk1") or {"ok": False}
    location = telemetry.latest_location()
    stations = _build_all_stations(
        jetson=jetson_payload,
        tk1=tk1_payload,
        telemetry_latest={},
        gateway_fix=location,
    )
    return {
        "gateways": _build_gateways(
            stations=stations,
            mqtt_gateways=telemetry.latest_per_gateway(),
            jetson_body=jetson_body,
            gateway_fix=location,
        ),
        "gateway_bridge": _gateway_bridge_info(),
    }


@app.get("/api/stations")
async def api_stations() -> dict:
    jetson_health = await _probe(f"{locator.url.rstrip('/')}/health")
    jetson_payload = {
        "url": locator.url,
        "ssh": locator.ssh,
        "discovery": locator.snapshot(),
        **jetson_health,
    }
    tk1_payload = ((jetson_health.get("body") or {}) if isinstance(jetson_health, dict) else {}).get(
        "tk1"
    ) or {"ok": False, "error": "jetson offline"}
    location = telemetry.latest_location()
    stations = _build_all_stations(
        jetson=jetson_payload,
        tk1=tk1_payload,
        telemetry_latest={
            "jetson_voltage_in": telemetry.latest("jetson.voltage_in"),
            "jetson_tboard_c": telemetry.latest("jetson.tboard_c"),
            "jetson_tcpu_c": telemetry.latest("jetson.tcpu_c"),
            "tk1_supply_current_a": telemetry.latest("tk1.supply_current_a"),
            "tk1_supply_voltage_v": telemetry.latest("tk1.supply_voltage_v"),
            "tk1_supply_power_w": telemetry.latest("tk1.supply_power_w"),
            "tk1_tboard_c": telemetry.latest("tk1.tboard_c"),
            "tk1_tcpu_c": telemetry.latest("tk1.tcpu_c"),
        },
        gateway_fix=location,
    )
    return {
        "stations": stations,
        "platforms": [{"id": k, "label": v} for k, v in PLATFORM_LABELS.items()],
        "agent_types": list(AGENT_TYPES),
        "location_modes": list(LOCATION_MODES),
    }


@app.get("/api/station-agent/agent.py", response_class=PlainTextResponse)
async def api_station_agent_script() -> PlainTextResponse:
    if not STATION_AGENT_FILE.is_file():
        raise HTTPException(404, "station agent script not found")
    return PlainTextResponse(
        STATION_AGENT_FILE.read_text(encoding="utf-8"),
        media_type="text/x-python",
    )


@app.get("/api/station-agent/service", response_class=PlainTextResponse)
async def api_station_agent_service() -> PlainTextResponse:
    if not STATION_AGENT_SERVICE.is_file():
        raise HTTPException(404, "station agent systemd unit not found")
    return PlainTextResponse(
        STATION_AGENT_SERVICE.read_text(encoding="utf-8"),
        media_type="text/plain",
    )


@app.get("/api/station-agent/install.sh", response_class=PlainTextResponse)
async def api_station_agent_install() -> PlainTextResponse:
    if not STATION_AGENT_INSTALL.is_file():
        raise HTTPException(404, "station agent installer not found")
    return PlainTextResponse(
        STATION_AGENT_INSTALL.read_text(encoding="utf-8"),
        media_type="text/x-shellscript",
    )


@app.get("/api/station-agent/ssh-key.pub", response_class=PlainTextResponse)
async def api_station_agent_ssh_pubkey() -> PlainTextResponse:
    try:
        _, pubkey = ensure_hub_ssh_pubkey()
    except ProvisionError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return PlainTextResponse(pubkey + "\n", media_type="text/plain")


def _next_station_id(existing: set[str], raw: str | None, label: str) -> str:
    base = slugify_station_id(raw or "")
    if not base:
        base = slugify_station_id(label) or "station"
    if base in ("series", "hub", "cameras", "switches", "photos", "events", "reports", "lora", "map", "config"):
        base = f"station-{base}"
    if base not in existing:
        return base
    if raw:
        raise HTTPException(409, f"station id '{base}' already exists")
    n = 2
    while f"{base}{n}" in existing:
        n += 1
    return f"{base}{n}"


@app.post("/api/stations")
async def api_stations_create(body: StationCreate) -> dict:
    if body.agent not in AGENT_TYPES:
        raise HTTPException(400, f"unsupported agent type: {body.agent}")
    if body.location_mode not in LOCATION_MODES:
        raise HTTPException(400, f"unsupported location_mode: {body.location_mode}")
    if (body.latitude is None) != (body.longitude is None):
        raise HTTPException(400, "provide both latitude and longitude, or leave both blank")
    existing = {s["id"] for s in telemetry.list_stations()}
    sid = _next_station_id(existing, body.id, body.label)
    prefix = slugify_station_id(body.metric_prefix or sid).replace("-", "_") or sid.replace("-", "_")
    token = generate_station_token() if body.agent == "generic" else None
    token_hash = hash_station_token(token) if token else None
    caps = body.capabilities if body.capabilities is not None else ["thermal"]
    created = telemetry.add_station(
        {
            "id": sid,
            "label": body.label,
            "platform": body.platform,
            "role": body.role,
            "agent": body.agent,
            "metric_prefix": prefix,
            "description": body.description or "",
            "capabilities": caps,
            "location_mode": body.location_mode,
            "latitude": body.latitude,
            "longitude": body.longitude,
            "altitude_m": body.altitude_m,
        },
        token_hash=token_hash,
    )
    resp: dict[str, Any] = {"ok": True, "station": created}
    if token:
        hub = _hub_base_url()
        resp["token"] = token
        resp["setup_command"] = setup_command(hub, sid, token)
        resp["install_command"] = install_command(hub, sid, token)
    return resp


@app.patch("/api/stations/{station_id}")
async def api_stations_patch(station_id: str, body: StationPatch) -> dict:
    current = telemetry.get_station(station_id)
    if not current:
        raise HTTPException(404, "station not found")
    updates = body.model_dump(exclude_unset=True)
    if "agent" in updates and updates["agent"] not in AGENT_TYPES:
        raise HTTPException(400, f"unsupported agent type: {updates['agent']}")
    if "location_mode" in updates and updates["location_mode"] not in LOCATION_MODES:
        raise HTTPException(400, f"unsupported location_mode: {updates['location_mode']}")
    if not updates.get("clear_location"):
        next_lat = updates["latitude"] if "latitude" in updates else current["latitude"]
        next_lon = updates["longitude"] if "longitude" in updates else current["longitude"]
        if (next_lat is None) != (next_lon is None):
            raise HTTPException(400, "provide both latitude and longitude, or leave both blank")
    if "metric_prefix" in updates and updates["metric_prefix"] is not None:
        cleaned = slugify_station_id(updates["metric_prefix"]).replace("-", "_")
        if not cleaned:
            raise HTTPException(400, "invalid metric_prefix")
        updates["metric_prefix"] = cleaned
    updated = telemetry.update_station(station_id, updates)
    if not updated:
        raise HTTPException(404, "station not found")
    return {"ok": True, "station": updated}


@app.delete("/api/stations/{station_id}")
async def api_stations_delete(station_id: str) -> dict:
    if not telemetry.delete_station(station_id):
        raise HTTPException(404, "station not found")
    return {"ok": True}


@app.post("/api/stations/{station_id}/token")
async def api_stations_rotate_token(station_id: str) -> dict:
    current = telemetry.get_station(station_id)
    if not current:
        raise HTTPException(404, "station not found")
    token = generate_station_token()
    telemetry.set_station_token_hash(station_id, hash_station_token(token))
    hub = _hub_base_url()
    return {
        "ok": True,
        "station_id": current["id"],
        "token": token,
        "setup_command": setup_command(hub, current["id"], token),
        "install_command": install_command(hub, current["id"], token),
    }


@app.post("/api/stations/{station_id}/provision")
async def api_stations_provision(station_id: str, body: StationProvision) -> dict:
    current = telemetry.get_station(station_id)
    if not current:
        raise HTTPException(404, "station not found")
    if current.get("agent") != "generic":
        raise HTTPException(400, "remote provisioning is only supported for generic stations")

    hub = _hub_base_url()
    token = (body.token or "").strip()
    token_hash = telemetry.get_station_token_hash(station_id)
    token_rotated = False
    if token and token_hash and verify_station_token(token, token_hash):
        pass
    elif token and not token_hash:
        telemetry.set_station_token_hash(station_id, hash_station_token(token))
        token_rotated = True
    else:
        token = generate_station_token()
        telemetry.set_station_token_hash(station_id, hash_station_token(token))
        token_rotated = True

    try:
        result = await asyncio.to_thread(
            provision_station,
            root=ROOT,
            target=body.target,
            station_id=current["id"],
            hub_url=hub,
            token=token,
            password=body.password,
            copy_ssh_key=body.copy_ssh_key,
        )
    except ProvisionError as exc:
        if token_rotated and token_hash:
            telemetry.set_station_token_hash(station_id, token_hash)
        detail = str(exc)
        if exc.output:
            detail = f"{detail}\n\n{exc.output}"
        raise HTTPException(exc.status_code, detail) from exc

    resp: dict[str, Any] = {
        "ok": True,
        "station_id": current["id"],
        "target": result["target"],
        "ssh_key_installed": result["ssh_key_installed"],
        "token_rotated": token_rotated,
        "output": result["output"],
    }
    if token_rotated:
        resp["token"] = token
        resp["setup_command"] = setup_command(hub, current["id"], token)
        resp["install_command"] = install_command(hub, current["id"], token)
    return resp


@app.post("/api/stations/{station_id}/heartbeat")
async def api_stations_heartbeat(
    station_id: str, body: StationHeartbeat, request: Request
) -> dict:
    station = telemetry.get_station(station_id)
    if not station:
        raise HTTPException(404, "station not found")
    token_hash = telemetry.get_station_token_hash(station_id)
    if token_hash:
        auth = request.headers.get("authorization") or ""
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided:
            provided = (request.headers.get("x-station-token") or "").strip()
        if not verify_station_token(provided, token_hash):
            raise HTTPException(401, "invalid or missing station token")

    now = float(body.ts or time.time())
    client_ip = request.client.host if request.client else None
    prev_health = station.get("last_health") if isinstance(station.get("last_health"), dict) else {}
    devices = body.devices if body.devices is not None else prev_health.get("devices")
    health = {
        "hostname": body.hostname,
        "ip": client_ip,
        "uptime_s": body.uptime_s,
        "disk": body.disk,
        "load_avg": body.load_avg,
        "mem": body.mem,
        "thermal": body.thermal,
        "voltage": body.voltage,
        "supply": body.supply,
        "devices": devices,
    }
    telemetry.record_station_heartbeat(station_id, health, seen_ts=now)

    prefix = station["metric_prefix"]
    pts: list[dict] = []
    if body.tcpu_c is not None:
        pts.append({"metric": f"{prefix}.tcpu_c", "ts": now, "value": float(body.tcpu_c)})
    if body.tboard_c is not None:
        pts.append({"metric": f"{prefix}.tboard_c", "ts": now, "value": float(body.tboard_c)})
    if body.voltage_in is not None:
        pts.append({"metric": f"{prefix}.voltage_in", "ts": now, "value": float(body.voltage_in)})
    if body.points:
        for p in body.points:
            if isinstance(p, dict) and p.get("metric") and p.get("value") is not None:
                pts.append(
                    {
                        "metric": str(p["metric"]),
                        "ts": float(p.get("ts") or now),
                        "value": float(p["value"]),
                        "tags": p.get("tags") or {"station": station_id},
                    }
                )
    if pts:
        telemetry.insert_points(pts)

    if (
        station.get("location_mode") == "agent_gps"
        and body.latitude is not None
        and body.longitude is not None
    ):
        telemetry.set_station_location(
            station_id,
            {
                "latitude": body.latitude,
                "longitude": body.longitude,
                "altitude_m": body.altitude_m,
                "location_mode": "agent_gps",
            },
        )
    return {"ok": True, "station_id": station_id, "points_stored": len(pts)}


@app.patch("/api/stations/{station_id}/location")
async def api_station_location_patch(station_id: str, body: StationLocationPatch) -> dict:
    if not telemetry.get_station(station_id):
        raise HTTPException(404, "station not found")
    override = telemetry.set_station_location(station_id, body.model_dump(exclude_none=True))
    return {"ok": True, "station_id": station_id, "location": override}


@app.post("/api/map/features")
async def api_map_features_create(body: MapFeatureBody) -> dict:
    feature = telemetry.add_map_feature(body.model_dump())
    return {"ok": True, "feature": feature}


@app.patch("/api/map/features/{feature_id}")
async def api_map_features_patch(feature_id: int, body: MapFeaturePatch) -> dict:
    feature = telemetry.update_map_feature(feature_id, body.model_dump(exclude_none=True))
    if not feature:
        raise HTTPException(404, "feature not found")
    return {"ok": True, "feature": feature}


@app.delete("/api/map/features/{feature_id}")
async def api_map_features_delete(feature_id: int) -> dict:
    if not telemetry.delete_map_feature(feature_id):
        raise HTTPException(404, "feature not found")
    return {"ok": True}


@app.get("/api/switches")
async def api_switches_list() -> dict:
    return {
        "switches": telemetry.list_switches(),
        "drivers": [{"id": d, "label": DRIVER_LABELS.get(d, d)} for d in SUPPORTED_DRIVERS],
    }


@app.post("/api/switches")
async def api_switches_create(body: SwitchCreate) -> dict:
    if body.driver not in SUPPORTED_DRIVERS:
        raise HTTPException(400, f"unsupported driver: {body.driver}")
    if body.driver != "mock" and not (body.host or "").strip():
        raise HTTPException(400, "host / IP is required for network switches")
    if (body.latitude is None) != (body.longitude is None):
        raise HTTPException(400, "provide both latitude and longitude, or leave both blank")
    created = telemetry.add_switch(body.model_dump())
    if created["driver"] != "mock" and created["host"]:
        refreshed = await switches.refresh_one(created["id"])
        if refreshed:
            created = refreshed
    return {"ok": True, "switch": created}


@app.post("/api/switches/refresh")
async def api_switches_refresh_all() -> dict:
    return {"ok": True, "switches": await switches.refresh_all()}


@app.get("/api/switches/{switch_id}")
async def api_switches_get(switch_id: int) -> dict:
    sw = telemetry.get_switch(switch_id)
    if not sw:
        raise HTTPException(404, "switch not found")
    return {"switch": sw}


@app.patch("/api/switches/{switch_id}")
async def api_switches_patch(switch_id: int, body: SwitchPatch) -> dict:
    current = telemetry.get_switch(switch_id)
    if not current:
        raise HTTPException(404, "switch not found")
    updates = body.model_dump(exclude_unset=True)
    next_driver = updates.get("driver") or current["driver"]
    if next_driver not in SUPPORTED_DRIVERS:
        raise HTTPException(400, f"unsupported driver: {next_driver}")
    next_host = updates["host"] if "host" in updates and updates["host"] is not None else current["host"]
    if next_driver != "mock" and not str(next_host or "").strip():
        raise HTTPException(400, "host / IP is required for network switches")
    if not updates.get("clear_location"):
        next_lat = updates["latitude"] if "latitude" in updates else current["latitude"]
        next_lon = updates["longitude"] if "longitude" in updates else current["longitude"]
        if (next_lat is None) != (next_lon is None):
            raise HTTPException(400, "provide both latitude and longitude, or leave both blank")
    updated = telemetry.update_switch(switch_id, updates)
    if not updated:
        raise HTTPException(404, "switch not found")
    if updated["driver"] != "mock" and any(k in updates for k in ("driver", "host", "channel")):
        refreshed = await switches.refresh_one(switch_id)
        if refreshed:
            updated = refreshed
    return {"ok": True, "switch": updated}


@app.delete("/api/switches/{switch_id}")
async def api_switches_delete(switch_id: int) -> dict:
    if not telemetry.delete_switch(switch_id):
        raise HTTPException(404, "switch not found")
    return {"ok": True}


@app.post("/api/switches/{switch_id}/refresh")
async def api_switches_refresh_one(switch_id: int) -> dict:
    updated = await switches.refresh_one(switch_id)
    if not updated:
        raise HTTPException(404, "switch not found")
    return {"ok": True, "switch": updated}


@app.post("/api/switches/{switch_id}/state")
async def api_switches_set_state(switch_id: int, body: SwitchStateBody) -> dict:
    current = telemetry.get_switch(switch_id)
    if not current:
        raise HTTPException(404, "switch not found")
    if body.toggle:
        target_on = current["state"] != "on"
    elif body.on is not None:
        target_on = bool(body.on)
    elif body.state in ("on", "off"):
        target_on = body.state == "on"
    else:
        raise HTTPException(400, "specify state ('on'/'off'), on (bool), or toggle (true)")
    ok, updated, err = await switches.set_state(switch_id, target_on)
    if not ok:
        raise HTTPException(
            502,
            detail={
                "message": err or "switch did not respond",
                "switch": updated,
            },
        )
    return {"ok": True, "switch": updated}


@app.get("/api/alerts/config")
async def api_alerts_config_get() -> dict:
    return telemetry.get_alert_config()


@app.patch("/api/alerts/config")
async def api_alerts_config_patch(body: AlertConfigPatch) -> dict:
    updates = body.model_dump(exclude_none=True)
    return telemetry.set_alert_config(updates)


@app.get("/api/alerts")
async def api_alerts(limit: int = Query(default=50, ge=1, le=500)) -> dict:
    return {"alerts": telemetry.list_alerts(limit=limit)}


@app.get("/api/events")
async def api_events(
    limit: int = Query(default=200, ge=1, le=1000),
    since_s: float | None = Query(default=None, ge=60, le=86400 * 365),
    start_ts: float | None = Query(default=None),
    end_ts: float | None = Query(default=None),
) -> dict:
    """Newest-first circular buffer of alerts, photos, and camera captures."""
    fetch_n = min(max(limit * 3, limit), 1000)
    alerts = telemetry.list_alerts(limit=fetch_n)
    photo_rows = photos.list_photos(
        limit=fetch_n,
        since_ts=start_ts,
        until_ts=end_ts,
    ).get("photos") or []
    edge_rows = telemetry.list_edge_events(limit=fetch_n)
    if since_s is not None and start_ts is None:
        cutoff = time.time() - float(since_s)
        alerts = [a for a in alerts if float(a.get("ts") or 0) >= cutoff]
        photo_rows = [
            p
            for p in photo_rows
            if float(p.get("captured_ts") or p.get("created_ts") or 0) >= cutoff
        ]
        edge_rows = [e for e in edge_rows if float(e.get("ts") or 0) >= cutoff]
    if start_ts is not None:
        alerts = [a for a in alerts if float(a.get("ts") or 0) >= float(start_ts)]
        edge_rows = [e for e in edge_rows if float(e.get("ts") or 0) >= float(start_ts)]
    if end_ts is not None:
        alerts = [a for a in alerts if float(a.get("ts") or 0) <= float(end_ts)]
        edge_rows = [e for e in edge_rows if float(e.get("ts") or 0) <= float(end_ts)]
    events = build_event_feed(
        alerts=alerts,
        photos=photo_rows,
        edge_events=edge_rows,
        limit=limit,
    )
    return {"events": events, "limit": limit, "count": len(events)}


@app.get("/api/reports/pool")
async def api_reports_pool(
    start_ts: float = Query(...),
    end_ts: float = Query(...),
    limit: int = Query(default=300, ge=1, le=1000),
) -> dict:
    """Events + tagged images gated to a report timeline window."""
    if end_ts < start_ts:
        raise HTTPException(400, "end_ts must be >= start_ts")
    fetch_n = min(max(limit * 2, limit), 1000)
    alerts = [
        a
        for a in telemetry.list_alerts(limit=fetch_n)
        if float(start_ts) <= float(a.get("ts") or 0) <= float(end_ts)
    ]
    photo_rows = photos.list_photos(
        since_ts=start_ts, until_ts=end_ts, limit=fetch_n
    ).get("photos") or []
    edge_rows = [
        e
        for e in telemetry.list_edge_events(limit=fetch_n)
        if float(start_ts) <= float(e.get("ts") or 0) <= float(end_ts)
    ]
    events = build_event_feed(
        alerts=alerts,
        photos=[],  # photos listed separately for image picking
        edge_events=edge_rows,
        limit=limit,
    )
    return {
        "start_ts": start_ts,
        "end_ts": end_ts,
        "events": events,
        "photos": photo_rows[:limit],
        "snippets": {
            "events": {e["id"]: snippet_for_event(e) for e in events},
            "photos": {str(p["id"]): snippet_for_photo(p) for p in photo_rows[:limit]},
        },
    }


@app.get("/api/reports")
async def api_reports_list(
    q: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    return {"reports": reports.list_reports(q=q, limit=limit)}


@app.post("/api/reports")
async def api_reports_create(body: ReportCreate) -> dict:
    report = reports.create(
        title=body.title,
        start_ts=body.start_ts,
        end_ts=body.end_ts,
        body=body.body if body.body not in (None, "") else None,
        meta=body.meta,
    )
    return {"ok": True, "report": report}


@app.get("/api/reports/{report_id}")
async def api_reports_get(report_id: str) -> dict:
    report = reports.get(report_id)
    if not report:
        raise HTTPException(404, "report not found")
    return {"report": report}


@app.patch("/api/reports/{report_id}")
async def api_reports_patch(report_id: str, body: ReportPatch) -> dict:
    report = reports.update(
        report_id,
        title=body.title,
        start_ts=body.start_ts,
        end_ts=body.end_ts,
        body=body.body,
        meta=body.meta,
    )
    if not report:
        raise HTTPException(404, "report not found")
    return {"ok": True, "report": report}


@app.delete("/api/reports/{report_id}")
async def api_reports_delete(report_id: str) -> dict:
    if not reports.delete(report_id):
        raise HTTPException(404, "report not found")
    return {"ok": True}


@app.get("/api/reports/{report_id}/export.md")
async def api_reports_export_md(report_id: str) -> Response:
    try:
        filename, body = reports.export_markdown(report_id)
    except KeyError:
        raise HTTPException(404, "report not found") from None
    return Response(
        content=body.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/reports/{report_id}/export.pdf")
async def api_reports_export_pdf(report_id: str) -> Response:
    try:
        filename, data = reports.export_pdf(report_id)
    except KeyError:
        raise HTTPException(404, "report not found") from None
    except Exception as exc:
        raise HTTPException(500, f"PDF export failed: {exc}") from exc
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/reports/{report_id}/export.docx")
async def api_reports_export_docx(report_id: str) -> Response:
    try:
        filename, data = reports.export_docx(report_id)
    except KeyError:
        raise HTTPException(404, "report not found") from None
    except Exception as exc:
        raise HTTPException(500, f"Word export failed: {exc}") from exc
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/edge/events")
async def api_edge_events(
    frame: UploadFile = File(...),
    ts: str | None = Form(default=None),
    score: str | None = Form(default=None),
    device: str | None = Form(default=None),
    camera_id: str | None = Form(default="jetson-cam0"),
    kind: str | None = Form(default="motion"),
    window_id: str | None = Form(default=None),
    frame_index: str | None = Form(default=None),
    frame_count: str | None = Form(default=None),
    offset_s: str | None = Form(default=None),
    pre_s: str | None = Form(default=None),
    post_s: str | None = Form(default=None),
    objects: str | None = Form(default=None),
    detector: str | None = Form(default=None),
    label: str | None = Form(default=None),
    aspect: str | None = Form(default=None),
) -> dict:
    data = await frame.read()
    if not data:
        raise HTTPException(400, "empty frame")
    stamp = float(ts) if ts else time.time()
    parsed_objects = None
    if objects:
        try:
            loaded = json.loads(objects)
            if isinstance(loaded, list):
                parsed_objects = loaded
        except (TypeError, ValueError):
            parsed_objects = None
    meta = {
        "ts": stamp,
        "score": float(score) if score is not None else None,
        "device": device,
        "camera_id": camera_id,
        "kind": kind,
        "window_id": window_id,
        "frame_index": int(frame_index) if frame_index not in (None, "") else None,
        "frame_count": int(frame_count) if frame_count not in (None, "") else None,
        "offset_s": float(offset_s) if offset_s not in (None, "") else None,
        "pre_s": float(pre_s) if pre_s not in (None, "") else None,
        "post_s": float(post_s) if post_s not in (None, "") else None,
        "objects": parsed_objects,
        "detector": detector,
        "label": label,
        "aspect": aspect,
    }
    eid, path = store_edge_jpeg(data, meta)
    return {"ok": True, "id": eid, "path": path, "meta": meta}


@app.post("/api/edge/audio")
async def api_edge_audio(
    audio: UploadFile = File(...),
    ts: str | None = Form(default=None),
    score: str | None = Form(default=None),
    device: str | None = Form(default=None),
    camera_id: str | None = Form(default="tk1-cam0"),
    kind: str | None = Form(default="audio"),
    window_id: str | None = Form(default=None),
    pre_s: str | None = Form(default=None),
    post_s: str | None = Form(default=None),
    duration_s: str | None = Form(default=None),
) -> dict:
    data = await audio.read()
    if not data:
        raise HTTPException(400, "empty audio")
    stamp = float(ts) if ts else time.time()
    name = f"{stamp:.6f}_{camera_id}.wav"
    path = EDGE_DIR / name
    path.write_bytes(data)
    meta = {
        "ts": stamp,
        "score": float(score) if score is not None else None,
        "device": device,
        "camera_id": camera_id,
        "kind": kind or "audio",
        "window_id": window_id,
        "pre_s": float(pre_s) if pre_s not in (None, "") else None,
        "post_s": float(post_s) if post_s not in (None, "") else None,
        "duration_s": float(duration_s) if duration_s not in (None, "") else None,
    }
    eid = telemetry.add_edge_event(meta, str(path))
    return {"ok": True, "id": eid, "path": str(path), "meta": meta}


@app.get("/api/edge/events")
async def api_edge_events_list(limit: int = Query(default=50, ge=1, le=200)) -> dict:
    return {"events": telemetry.list_edge_events(limit=limit)}


@app.get("/api/edge/events/{event_id}/frame")
async def api_edge_event_frame(event_id: int) -> Response:
    events = telemetry.list_edge_events(limit=500)
    match = next((e for e in events if e["id"] == event_id), None)
    if not match or not match.get("path"):
        raise HTTPException(404, "event not found")
    path = Path(match["path"])
    if not path.is_file():
        raise HTTPException(404, "frame missing on disk")
    media = "audio/wav" if path.suffix.lower() == ".wav" else "image/jpeg"
    return Response(content=path.read_bytes(), media_type=media)


@app.get("/api/edge/events/{event_id}/audio")
async def api_edge_event_audio(event_id: int) -> Response:
    events = telemetry.list_edge_events(limit=500)
    match = next((e for e in events if e["id"] == event_id), None)
    if not match or not match.get("path"):
        raise HTTPException(404, "event not found")
    path = Path(match["path"])
    if not path.is_file() or path.suffix.lower() != ".wav":
        raise HTTPException(404, "audio missing on disk")
    return Response(content=path.read_bytes(), media_type="audio/wav")


@app.get("/api/photos")
async def api_photos_list(
    day: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    source: str | None = Query(default=None),
    q: str | None = Query(default=None),
    since_ts: float | None = Query(default=None),
    until_ts: float | None = Query(default=None),
    limit: int = Query(default=60, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    return photos.list_photos(
        day=day,
        tag=tag,
        source=source,
        q=q,
        since_ts=since_ts,
        until_ts=until_ts,
        limit=limit,
        offset=offset,
    )


@app.get("/api/photos/days")
async def api_photos_days(limit: int = Query(default=90, ge=1, le=366)) -> dict:
    return {"days": photos.list_days(limit=limit)}


@app.get("/api/photos/tags")
async def api_photos_tags(limit: int = Query(default=200, ge=1, le=1000)) -> dict:
    return {"tags": photos.list_tags(limit=limit)}


@app.post("/api/photos")
async def api_photos_upload(
    file: UploadFile = File(...),
    tags: str | None = Form(default=None),
    note: str | None = Form(default=None),
    captured_ts: str | None = Form(default=None),
    source: str | None = Form(default="upload"),
    camera_id: str | None = Form(default=None),
    latitude: float | None = Form(default=None),
    longitude: float | None = Form(default=None),
    altitude_m: float | None = Form(default=None),
    accuracy_m: float | None = Form(default=None),
    create_feature: bool = Form(default=False),
    feature_name: str | None = Form(default=None),
) -> dict:
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    if (latitude is None) != (longitude is None):
        raise HTTPException(400, "provide both latitude and longitude, or omit both")
    if latitude is not None and (latitude < -90.0 or latitude > 90.0):
        raise HTTPException(400, "latitude must be between -90 and 90")
    if longitude is not None and (longitude < -180.0 or longitude > 180.0):
        raise HTTPException(400, "longitude must be between -180 and 180")
    stamp = float(captured_ts) if captured_ts else time.time()
    meta: dict[str, Any] = {"upload_filename": file.filename}
    if latitude is not None and longitude is not None:
        loc: dict[str, Any] = {
            "latitude": float(latitude),
            "longitude": float(longitude),
            "source": (source or "upload").strip() or "upload",
            "ts": stamp,
        }
        if altitude_m is not None:
            loc["altitude_m"] = float(altitude_m)
        if accuracy_m is not None:
            loc["accuracy_m"] = float(accuracy_m)
        meta["location"] = loc
    try:
        photo = photos.ingest_bytes(
            data,
            source=(source or "upload").strip() or "upload",
            captured_ts=stamp,
            camera_id=camera_id,
            original_name=file.filename,
            mime=file.content_type,
            note=note,
            tags=tags,
            meta=meta,
            ext=Path(file.filename or "").suffix or None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    resp: dict[str, Any] = {"ok": True, "photo": photo}
    if create_feature and latitude is not None and longitude is not None:
        clean_note = (note or "").strip()
        fname = (feature_name or "").strip() or (clean_note[:60] if clean_note else f"Photo #{photo['id']}")
        feature = telemetry.add_map_feature(
            {
                "name": fname,
                "description": clean_note,
                "marker_type": "camera",
                "latitude": float(latitude),
                "longitude": float(longitude),
                "altitude_m": float(altitude_m) if altitude_m is not None else None,
                "meta": {"photo_id": photo["id"], "photo_url": photo.get("url")},
            }
        )
        resp["feature"] = feature
    return resp


@app.get("/api/photos/{photo_id}")
async def api_photos_get(photo_id: int) -> dict:
    photo = photos.get(photo_id)
    if not photo:
        raise HTTPException(404, "photo not found")
    return {"photo": photo}


@app.get("/api/photos/{photo_id}/file")
async def api_photos_file(photo_id: int) -> Response:
    photo = photos.get(photo_id)
    if not photo:
        raise HTTPException(404, "photo not found")
    path = photos.absolute_path(photo)
    if not path.is_file():
        raise HTTPException(404, "photo file missing on disk")
    mime = photo.get("mime") or "image/jpeg"
    return Response(content=path.read_bytes(), media_type=mime)


@app.patch("/api/photos/{photo_id}")
async def api_photos_patch(photo_id: int, body: PhotoPatch) -> dict:
    photo = photos.update_photo(
        photo_id,
        note=body.note,
        tags=body.tags,
        replace_tags=body.replace_tags or body.tags is not None,
        add_tags=body.add_tags,
        remove_tags=body.remove_tags,
    )
    if not photo:
        raise HTTPException(404, "photo not found")
    return {"ok": True, "photo": photo}


@app.delete("/api/photos/{photo_id}")
async def api_photos_delete(photo_id: int) -> dict:
    if not photos.delete_photo(photo_id):
        raise HTTPException(404, "photo not found")
    return {"ok": True}


@app.get("/api/cameras")
async def api_cameras() -> dict:
    return {"cameras": camera_manager.list()}


@app.get("/api/cameras/{camera_id}")
async def api_camera(camera_id: str) -> dict:
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")
    return w.status()


@app.patch("/api/cameras/{camera_id}")
async def api_camera_patch(camera_id: str, body: CameraPatch) -> dict:
    patch = body.model_dump(exclude_none=True)
    try:
        return camera_manager.update(camera_id, patch)
    except KeyError:
        raise HTTPException(404, "camera not found") from None


@app.get("/api/cameras/{camera_id}/snapshot")
async def api_snapshot(camera_id: str) -> Response:
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")
    jpeg = w.latest_jpeg()
    if not jpeg:
        raise HTTPException(503, "no frame yet")
    return Response(content=jpeg, media_type="image/jpeg")


@app.post("/api/cameras/{camera_id}/archive-snapshot")
async def api_camera_archive_snapshot(
    camera_id: str, body: CameraArchiveBody | None = None
) -> dict:
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")
    jpeg = w.latest_jpeg()
    if not jpeg:
        raise HTTPException(503, "no frame yet")
    status = w.status()
    meta = {
        "kind": "snapshot",
        "camera_id": camera_id,
        "detector": status.get("detector"),
        "objects": status.get("last_objects") or [],
    }
    combined = object_tags_from_meta(meta)
    if body and body.tags is not None:
        combined = combined + _parse_tag_list(body.tags)
    photo = photos.ingest_bytes(
        jpeg,
        source="camera",
        captured_ts=time.time(),
        camera_id=camera_id,
        original_name=f"{camera_id}_snapshot.jpg",
        mime="image/jpeg",
        note=(body.note if body else None),
        tags=combined,
        meta=meta,
        ext=".jpg",
    )
    return {"ok": True, "photo": photo}


@app.get("/api/cameras/{camera_id}/stream")
async def api_stream(camera_id: str):
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")

    boundary = b"frame"

    async def gen():
        while True:
            jpeg = w.latest_jpeg()
            if jpeg:
                yield (
                    b"--" + boundary + b"\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: "
                    + str(len(jpeg)).encode()
                    + b"\r\n\r\n"
                    + jpeg
                    + b"\r\n"
                )
            await asyncio.sleep(0.1)

    return StreamingResponse(
        gen(),
        media_type=f"multipart/x-mixed-replace; boundary={boundary.decode()}",
    )


@app.get("/api/cameras/{camera_id}/buffer")
async def api_buffer(
    camera_id: str,
    limit: int = Query(default=120, ge=1, le=2000),
) -> dict:
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")
    return {"stats": w.ring.stats(), "frames": w.ring.list_frames(limit=limit)}


@app.get("/api/cameras/{camera_id}/buffer/frame")
async def api_buffer_frame(
    camera_id: str,
    ts: float = Query(..., description="Unix timestamp to seek near"),
) -> Response:
    w = camera_manager.get(camera_id)
    if not w:
        raise HTTPException(404, "camera not found")
    path = w.ring.frame_near(ts)
    if not path or not path.is_file():
        raise HTTPException(404, "no frame near timestamp")
    return Response(content=path.read_bytes(), media_type="image/jpeg")


@app.post("/api/cameras/{camera_id}/illuminator")
async def api_illuminator(camera_id: str, body: IlluminatorBody) -> dict:
    try:
        return camera_manager.set_illuminator(camera_id, body.on)
    except KeyError:
        raise HTTPException(404, "camera not found") from None


@app.get("/api/jetson/motion")
async def api_jetson_motion_get() -> dict:
    result = await _probe(f"{locator.url.rstrip('/')}/api/motion", timeout=4.0)
    if not result.get("ok"):
        raise HTTPException(502, result.get("error") or "jetson motion config unavailable")
    return result["body"]


@app.post("/api/jetson/motion")
async def api_jetson_motion_post(body: MotionConfigPatch) -> dict:
    payload = body.model_dump(exclude_none=True)
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.post(
                f"{locator.url.rstrip('/')}/api/motion",
                json=payload,
            )
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text[:200])
    return r.json()


@app.post("/api/jetson/discover")
async def api_jetson_discover() -> dict:
    return await locator.scan()


@app.get("/", response_class=HTMLResponse)
async def dashboard() -> str:
    html_path = WEB / "index.html"
    if html_path.is_file():
        return html_path.read_text(encoding="utf-8")
    return "<h1>Remote Monitor Lab</h1><p>Missing web/public/index.html</p>"
