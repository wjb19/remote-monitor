"""Software-controlled local network switches (Shelly Gen2+/Gen4 RPC, Tasmota, mock)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote

import httpx

from core.telemetry_store import TelemetryStore

log = logging.getLogger("rmlab.switches")

SUPPORTED_DRIVERS = ("shelly_rpc", "tasmota", "mock")

DRIVER_LABELS = {
    "shelly_rpc": "Shelly (Gen2/3/4 local RPC)",
    "tasmota": "Tasmota (HTTP)",
    "mock": "Mock (local test)",
}


def _normalize_base_url(host: str) -> str:
    raw = str(host or "").strip().rstrip("/")
    if not raw:
        raise ValueError("switch host is empty")
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    return raw


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


async def poll_switch(sw: dict, *, timeout_s: float = 4.0) -> dict:
    """Query live state from a switch without altering the database."""
    driver = str(sw.get("driver") or "shelly_rpc")
    now = time.time()
    if driver == "mock":
        state = sw.get("state") if sw.get("state") in ("on", "off") else "off"
        return {
            "ok": True,
            "state": state,
            "power_w": 12.4 if state == "on" else 0.0,
            "error": "",
            "ts": now,
        }

    try:
        base = _normalize_base_url(sw.get("host") or "")
        channel = int(sw.get("channel") or 0)
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            if driver == "shelly_rpc":
                resp = await client.get(f"{base}/rpc/Switch.GetStatus", params={"id": channel})
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict) or "output" not in body:
                    raise ValueError(f"unexpected Shelly response: {body!r}")
                state = "on" if bool(body["output"]) else "off"
                power_w = _parse_float(body.get("apower"))
                return {"ok": True, "state": state, "power_w": power_w, "error": "", "ts": now}

            if driver == "tasmota":
                idx = channel + 1 if channel >= 1 else ""
                resp = await client.get(f"{base}/cm", params={"cmnd": f"Power{idx}"})
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    raise ValueError(f"unexpected Tasmota response: {body!r}")
                val = None
                for key, item in body.items():
                    if str(key).upper().startswith("POWER"):
                        val = str(item).strip().upper()
                        break
                if val not in ("ON", "OFF"):
                    raise ValueError(f"unexpected Tasmota state: {body!r}")
                return {
                    "ok": True,
                    "state": val.lower(),
                    "power_w": None,
                    "error": "",
                    "ts": now,
                }

        raise ValueError(f"unsupported driver: {driver}")
    except Exception as exc:
        return {"ok": False, "state": None, "power_w": None, "error": str(exc), "ts": now}


async def command_switch(sw: dict, on: bool, *, timeout_s: float = 4.0) -> dict:
    """Send an on/off command to a switch and return confirmed status."""
    driver = str(sw.get("driver") or "shelly_rpc")
    now = time.time()
    target = "on" if on else "off"
    if driver == "mock":
        return {
            "ok": True,
            "state": target,
            "power_w": 12.4 if on else 0.0,
            "error": "",
            "ts": now,
        }

    try:
        base = _normalize_base_url(sw.get("host") or "")
        channel = int(sw.get("channel") or 0)
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            if driver == "shelly_rpc":
                resp = await client.get(
                    f"{base}/rpc/Switch.Set",
                    params={"id": channel, "on": "true" if on else "false"},
                )
                resp.raise_for_status()
                body = resp.json()
                if isinstance(body, dict) and body.get("code") not in (None, 0):
                    raise ValueError(str(body.get("message") or body))
                power_w = None
                confirmed_state = target
                try:
                    status_resp = await client.get(
                        f"{base}/rpc/Switch.GetStatus", params={"id": channel}
                    )
                    if status_resp.is_success:
                        status_body = status_resp.json()
                        if isinstance(status_body, dict):
                            if "output" in status_body:
                                confirmed_state = "on" if bool(status_body["output"]) else "off"
                            power_w = _parse_float(status_body.get("apower"))
                except Exception:
                    pass
                return {
                    "ok": True,
                    "state": confirmed_state,
                    "power_w": power_w,
                    "error": "",
                    "ts": now,
                }

            if driver == "tasmota":
                idx = channel + 1 if channel >= 1 else ""
                cmnd = quote(f"Power{idx} {'On' if on else 'Off'}")
                resp = await client.get(f"{base}/cm?cmnd={cmnd}")
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    raise ValueError(f"unexpected Tasmota response: {body!r}")
                val = None
                for key, item in body.items():
                    if str(key).upper().startswith("POWER"):
                        val = str(item).strip().upper()
                        break
                if val not in ("ON", "OFF"):
                    raise ValueError(f"unexpected Tasmota response: {body!r}")
                return {
                    "ok": True,
                    "state": val.lower(),
                    "power_w": None,
                    "error": "",
                    "ts": now,
                }

        raise ValueError(f"unsupported driver: {driver}")
    except Exception as exc:
        return {"ok": False, "state": None, "power_w": None, "error": str(exc), "ts": now}


class SwitchController:
    def __init__(self, telemetry: TelemetryStore, *, poll_interval_s: float = 20.0):
        self.telemetry = telemetry
        self.poll_interval_s = max(5.0, float(poll_interval_s))

    async def refresh_one(self, switch_id: int) -> dict | None:
        sw = self.telemetry.get_switch(switch_id)
        if not sw:
            return None
        result = await poll_switch(sw)
        return self.telemetry.update_switch_status(
            switch_id,
            reachable=bool(result["ok"]),
            state=result["state"],
            power_w=result["power_w"],
            error=result["error"],
            checked_ts=result["ts"],
        )

    async def refresh_all(self) -> list[dict]:
        rows = self.telemetry.list_switches()
        if not rows:
            return []
        results = await asyncio.gather(*(poll_switch(sw) for sw in rows))
        updated: list[dict] = []
        for sw, result in zip(rows, results):
            item = self.telemetry.update_switch_status(
                sw["id"],
                reachable=bool(result["ok"]),
                state=result["state"],
                power_w=result["power_w"],
                error=result["error"],
                checked_ts=result["ts"],
            )
            if item:
                updated.append(item)
        return updated

    async def set_state(self, switch_id: int, on: bool) -> tuple[bool, dict | None, str]:
        sw = self.telemetry.get_switch(switch_id)
        if not sw:
            return False, None, "switch not found"
        result = await command_switch(sw, on)
        updated = self.telemetry.update_switch_status(
            switch_id,
            reachable=bool(result["ok"]),
            state=result["state"],
            power_w=result["power_w"],
            error=result["error"],
            checked_ts=result["ts"],
        )
        return bool(result["ok"]), updated, str(result["error"] or "")

    async def watch(self) -> None:
        while True:
            try:
                rows = [
                    sw
                    for sw in self.telemetry.list_switches()
                    if sw.get("driver") != "mock" and (sw.get("host") or "").strip()
                ]
                if rows:
                    results = await asyncio.gather(*(poll_switch(sw) for sw in rows))
                    for sw, result in zip(rows, results):
                        self.telemetry.update_switch_status(
                            sw["id"],
                            reachable=bool(result["ok"]),
                            state=result["state"],
                            power_w=result["power_w"],
                            error=result["error"],
                            checked_ts=result["ts"],
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("switch poll loop error: %s", exc)
            await asyncio.sleep(self.poll_interval_s)
