"""SQLite time-series + alert state for lab telemetry."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class TelemetryStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS points (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  metric TEXT NOT NULL,
                  ts REAL NOT NULL,
                  value REAL NOT NULL,
                  tags TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_points_metric_ts ON points(metric, ts);

                CREATE TABLE IF NOT EXISTS alert_config (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alert_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts REAL NOT NULL,
                  kind TEXT NOT NULL,
                  message TEXT NOT NULL,
                  payload TEXT
                );

                CREATE TABLE IF NOT EXISTS edge_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts REAL NOT NULL,
                  camera_id TEXT,
                  kind TEXT,
                  score REAL,
                  path TEXT,
                  meta TEXT
                );

                CREATE TABLE IF NOT EXISTS locations (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts REAL NOT NULL,
                  source TEXT NOT NULL,
                  latitude REAL NOT NULL,
                  longitude REAL NOT NULL,
                  altitude_m REAL,
                  accuracy_m REAL,
                  fix_source TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_locations_ts ON locations(ts);

                CREATE TABLE IF NOT EXISTS map_features (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_ts REAL NOT NULL,
                  updated_ts REAL NOT NULL,
                  name TEXT NOT NULL,
                  description TEXT,
                  marker_type TEXT NOT NULL,
                  latitude REAL NOT NULL,
                  longitude REAL NOT NULL,
                  altitude_m REAL,
                  meta TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_map_features_type ON map_features(marker_type);

                CREATE TABLE IF NOT EXISTS station_meta (
                  station_id TEXT PRIMARY KEY,
                  updated_ts REAL NOT NULL,
                  latitude REAL,
                  longitude REAL,
                  altitude_m REAL,
                  location_mode TEXT,
                  meta TEXT
                );

                CREATE TABLE IF NOT EXISTS switches (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_ts REAL NOT NULL,
                  updated_ts REAL NOT NULL,
                  name TEXT NOT NULL,
                  description TEXT,
                  driver TEXT NOT NULL DEFAULT 'shelly_rpc',
                  host TEXT NOT NULL DEFAULT '',
                  channel INTEGER NOT NULL DEFAULT 0,
                  config_json TEXT,
                  latitude REAL,
                  longitude REAL,
                  altitude_m REAL,
                  state TEXT NOT NULL DEFAULT 'unknown',
                  reachable INTEGER NOT NULL DEFAULT 0,
                  power_w REAL,
                  last_seen_ts REAL,
                  last_checked_ts REAL,
                  last_error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_switches_name ON switches(name);

                CREATE TABLE IF NOT EXISTS stations (
                  id TEXT PRIMARY KEY,
                  created_ts REAL NOT NULL,
                  updated_ts REAL NOT NULL,
                  label TEXT NOT NULL,
                  platform TEXT NOT NULL DEFAULT 'generic',
                  role TEXT NOT NULL DEFAULT 'edge',
                  agent TEXT NOT NULL DEFAULT 'generic',
                  metric_prefix TEXT NOT NULL,
                  description TEXT,
                  capabilities_json TEXT,
                  location_mode TEXT NOT NULL DEFAULT 'fixed',
                  latitude REAL,
                  longitude REAL,
                  altitude_m REAL,
                  token_hash TEXT,
                  last_seen_ts REAL,
                  last_health_json TEXT,
                  sort_order INTEGER NOT NULL DEFAULT 100
                );
                CREATE INDEX IF NOT EXISTS idx_stations_sort ON stations(sort_order, label);
                """
            )
            # defaults
            cur = conn.execute("SELECT value FROM alert_config WHERE key='voltage_min_v'")
            if cur.fetchone() is None:
                conn.execute(
                    "INSERT INTO alert_config(key, value) VALUES (?, ?)",
                    ("voltage_min_v", "4.60"),
                )
                conn.execute(
                    "INSERT INTO alert_config(key, value) VALUES (?, ?)",
                    ("voltage_alert_cooldown_s", "300"),
                )

    def insert_points(self, points: list[dict]) -> int:
        with self._lock, self._connect() as conn:
            n = 0
            for p in points:
                conn.execute(
                    "INSERT INTO points(metric, ts, value, tags) VALUES (?, ?, ?, ?)",
                    (
                        p["metric"],
                        float(p.get("ts") or time.time()),
                        float(p["value"]),
                        json.dumps(p.get("tags") or {}),
                    ),
                )
                n += 1
            return n

    def query(self, metric: str, since_s: float = 3600, limit: int = 2000) -> list[dict]:
        cutoff = time.time() - since_s
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, value, tags FROM points
                WHERE metric=? AND ts>=?
                ORDER BY ts ASC
                LIMIT ?
                """,
                (metric, cutoff, limit),
            ).fetchall()
        return [
            {"ts": r["ts"], "value": r["value"], "tags": json.loads(r["tags"] or "{}")}
            for r in rows
        ]

    def latest_per_node(self, metrics: list[str], scan: int = 400) -> list[dict]:
        found: dict[str, dict] = {}
        with self._lock, self._connect() as conn:
            for metric in metrics:
                rows = conn.execute(
                    "SELECT ts, value, tags FROM points WHERE metric=? ORDER BY ts DESC LIMIT ?",
                    (metric, scan),
                ).fetchall()
                for row in rows:
                    tags = json.loads(row["tags"] or "{}")
                    node_id = str(tags.get("node_id") or "unknown")
                    slot = found.setdefault(
                        node_id, {"node_id": node_id, "tags": tags, "metrics": {}}
                    )
                    if metric not in slot["metrics"]:
                        slot["metrics"][metric] = {"ts": row["ts"], "value": row["value"]}
                        slot["tags"] = tags
        return list(found.values())

    def latest_per_gateway(self, scan: int = 400, online_s: float = 180.0) -> list[dict]:
        """Group recent gateway.* MQTT telemetry by tags.gateway_id."""
        metrics = ("gateway.rx", "gateway.rssi", "gateway.rx_total", "gateway.stats")
        found: dict[str, dict] = {}
        now = time.time()
        with self._lock, self._connect() as conn:
            for metric in metrics:
                rows = conn.execute(
                    "SELECT ts, value, tags FROM points WHERE metric=? ORDER BY ts DESC LIMIT ?",
                    (metric, scan),
                ).fetchall()
                for row in rows:
                    tags = json.loads(row["tags"] or "{}")
                    gw_id = str(tags.get("gateway_id") or "").strip().lower()
                    if not gw_id:
                        continue
                    slot = found.setdefault(
                        gw_id,
                        {
                            "gateway_id": gw_id,
                            "last_seen_ts": None,
                            "last_rx_ts": None,
                            "rssi": None,
                            "rx_total": None,
                            "location": None,
                        },
                    )
                    ts = float(row["ts"])
                    if slot["last_seen_ts"] is None or ts > slot["last_seen_ts"]:
                        slot["last_seen_ts"] = ts
                    if metric == "gateway.rx" and slot["last_rx_ts"] is None:
                        slot["last_rx_ts"] = ts
                    elif metric == "gateway.rssi" and slot["rssi"] is None:
                        slot["rssi"] = float(row["value"])
                    elif metric == "gateway.rx_total" and slot["rx_total"] is None:
                        slot["rx_total"] = float(row["value"])
                    loc = tags.get("location")
                    if isinstance(loc, dict) and slot["location"] is None:
                        if loc.get("source") in (gw_id, "gateway", None):
                            slot["location"] = loc
        out = []
        for slot in found.values():
            age = (now - slot["last_seen_ts"]) if slot["last_seen_ts"] is not None else None
            slot["age_s"] = round(age, 1) if age is not None else None
            slot["online"] = age is not None and age <= online_s
            out.append(slot)
        out.sort(key=lambda g: g["last_seen_ts"] or 0.0, reverse=True)
        return out

    def latest(self, metric: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT ts, value, tags FROM points WHERE metric=? ORDER BY ts DESC LIMIT 1",
                (metric,),
            ).fetchone()
        if not row:
            return None
        return {"ts": row["ts"], "value": row["value"], "tags": json.loads(row["tags"] or "{}")}

    def get_alert_config(self) -> dict:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM alert_config").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_alert_config(self, updates: dict) -> dict:
        with self._lock, self._connect() as conn:
            for k, v in updates.items():
                conn.execute(
                    "INSERT INTO alert_config(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, str(v)),
                )
        return self.get_alert_config()

    def recent_alert(self, kind: str, within_s: float) -> bool:
        cutoff = time.time() - within_s
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM alert_events WHERE kind=? AND ts>=? LIMIT 1",
                (kind, cutoff),
            ).fetchone()
        return row is not None

    def add_alert(self, kind: str, message: str, payload: dict | None = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO alert_events(ts, kind, message, payload) VALUES (?, ?, ?, ?)",
                (time.time(), kind, message, json.dumps(payload or {})),
            )

    def list_alerts(self, limit: int = 50) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, kind, message, payload FROM alert_events ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "ts": r["ts"],
                "kind": r["kind"],
                "message": r["message"],
                "payload": json.loads(r["payload"] or "{}"),
            }
            for r in rows
        ]

    def record_location(self, fix: dict) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO locations(ts, source, latitude, longitude, altitude_m, accuracy_m, fix_source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(fix.get("ts") or time.time()),
                    str(fix.get("source") or "gateway"),
                    float(fix["latitude"]),
                    float(fix["longitude"]),
                    fix.get("altitude_m"),
                    fix.get("accuracy_m"),
                    fix.get("fix_source"),
                ),
            )

    def latest_location(self) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT ts, source, latitude, longitude, altitude_m, accuracy_m, fix_source
                FROM locations ORDER BY ts DESC LIMIT 1
                """
            ).fetchone()
        if not row:
            return None
        fix = {
            "ts": row["ts"],
            "source": row["source"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "fix_source": row["fix_source"] or "GPS",
        }
        if row["altitude_m"] is not None:
            fix["altitude_m"] = row["altitude_m"]
        if row["accuracy_m"] is not None:
            fix["accuracy_m"] = row["accuracy_m"]
        return fix

    def list_locations(self, since_s: float = 86400 * 30, limit: int = 2000) -> list[dict]:
        cutoff = time.time() - since_s
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, source, latitude, longitude, altitude_m, accuracy_m, fix_source
                FROM locations WHERE ts>=?
                ORDER BY ts ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        out = []
        for row in rows:
            item = {
                "ts": row["ts"],
                "source": row["source"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "fix_source": row["fix_source"] or "GPS",
            }
            if row["altitude_m"] is not None:
                item["altitude_m"] = row["altitude_m"]
            if row["accuracy_m"] is not None:
                item["accuracy_m"] = row["accuracy_m"]
            out.append(item)
        return out

    def list_metrics(self) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT metric FROM points ORDER BY metric ASC"
            ).fetchall()
        return [r["metric"] for r in rows]

    def _feature_row(self, row: sqlite3.Row) -> dict:
        item = {
            "id": row["id"],
            "created_ts": row["created_ts"],
            "updated_ts": row["updated_ts"],
            "name": row["name"],
            "description": row["description"] or "",
            "marker_type": row["marker_type"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
        }
        if row["altitude_m"] is not None:
            item["altitude_m"] = row["altitude_m"]
        try:
            item["meta"] = json.loads(row["meta"] or "{}")
        except Exception:
            item["meta"] = {}
        return item

    def list_map_features(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_ts, updated_ts, name, description, marker_type,
                       latitude, longitude, altitude_m, meta
                FROM map_features ORDER BY name ASC, id ASC
                """
            ).fetchall()
        return [self._feature_row(r) for r in rows]

    def get_map_feature(self, feature_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, created_ts, updated_ts, name, description, marker_type,
                       latitude, longitude, altitude_m, meta
                FROM map_features WHERE id=?
                """,
                (feature_id,),
            ).fetchone()
        return self._feature_row(row) if row else None

    def add_map_feature(self, data: dict) -> dict:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO map_features(
                  created_ts, updated_ts, name, description, marker_type,
                  latitude, longitude, altitude_m, meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    now,
                    str(data["name"]).strip(),
                    (data.get("description") or "").strip(),
                    str(data.get("marker_type") or "interest").strip(),
                    float(data["latitude"]),
                    float(data["longitude"]),
                    data.get("altitude_m"),
                    json.dumps(data.get("meta") or {}),
                ),
            )
            feature_id = int(cur.lastrowid)
        found = self.get_map_feature(feature_id)
        assert found is not None
        return found

    def update_map_feature(self, feature_id: int, data: dict) -> dict | None:
        current = self.get_map_feature(feature_id)
        if not current:
            return None
        merged = dict(current)
        merged.update({k: v for k, v in data.items() if v is not None})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE map_features SET
                  updated_ts=?, name=?, description=?, marker_type=?,
                  latitude=?, longitude=?, altitude_m=?, meta=?
                WHERE id=?
                """,
                (
                    time.time(),
                    str(merged["name"]).strip(),
                    (merged.get("description") or "").strip(),
                    str(merged.get("marker_type") or "interest").strip(),
                    float(merged["latitude"]),
                    float(merged["longitude"]),
                    merged.get("altitude_m"),
                    json.dumps(merged.get("meta") or {}),
                    feature_id,
                ),
            )
        return self.get_map_feature(feature_id)

    def delete_map_feature(self, feature_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM map_features WHERE id=?", (feature_id,))
            return cur.rowcount > 0

    def _switch_row(self, row: sqlite3.Row) -> dict:
        try:
            config = json.loads(row["config_json"] or "{}")
            if not isinstance(config, dict):
                config = {}
        except Exception:
            config = {}
        lat = row["latitude"]
        lon = row["longitude"]
        return {
            "id": int(row["id"]),
            "created_ts": row["created_ts"],
            "updated_ts": row["updated_ts"],
            "name": row["name"],
            "description": row["description"] or "",
            "driver": row["driver"] or "shelly_rpc",
            "host": row["host"] or "",
            "channel": int(row["channel"] or 0),
            "config": config,
            "latitude": lat,
            "longitude": lon,
            "altitude_m": row["altitude_m"],
            "marker_type": "switch",
            "map_visible": lat is not None and lon is not None,
            "state": row["state"] or "unknown",
            "reachable": bool(row["reachable"]),
            "power_w": row["power_w"],
            "last_seen_ts": row["last_seen_ts"],
            "last_checked_ts": row["last_checked_ts"],
            "last_error": row["last_error"] or "",
        }

    def list_switches(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_ts, updated_ts, name, description, driver, host, channel,
                       config_json, latitude, longitude, altitude_m, state, reachable,
                       power_w, last_seen_ts, last_checked_ts, last_error
                FROM switches ORDER BY name ASC, id ASC
                """
            ).fetchall()
        return [self._switch_row(r) for r in rows]

    def get_switch(self, switch_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, created_ts, updated_ts, name, description, driver, host, channel,
                       config_json, latitude, longitude, altitude_m, state, reachable,
                       power_w, last_seen_ts, last_checked_ts, last_error
                FROM switches WHERE id=?
                """,
                (switch_id,),
            ).fetchone()
        return self._switch_row(row) if row else None

    def add_switch(self, data: dict) -> dict:
        now = time.time()
        driver = str(data.get("driver") or "shelly_rpc").strip()
        initial_state = "off" if driver == "mock" else "unknown"
        initial_reachable = 1 if driver == "mock" else 0
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO switches(
                  created_ts, updated_ts, name, description, driver, host, channel,
                  config_json, latitude, longitude, altitude_m, state, reachable,
                  power_w, last_seen_ts, last_checked_ts, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    now,
                    str(data["name"]).strip(),
                    (data.get("description") or "").strip(),
                    driver,
                    str(data.get("host") or "").strip(),
                    int(data.get("channel") or 0),
                    json.dumps(data.get("config") or {}),
                    float(data["latitude"]) if data.get("latitude") is not None else None,
                    float(data["longitude"]) if data.get("longitude") is not None else None,
                    float(data["altitude_m"]) if data.get("altitude_m") is not None else None,
                    initial_state,
                    initial_reachable,
                    None,
                    now if driver == "mock" else None,
                    now if driver == "mock" else None,
                    "",
                ),
            )
            switch_id = int(cur.lastrowid)
        found = self.get_switch(switch_id)
        assert found is not None
        return found

    def update_switch(self, switch_id: int, data: dict) -> dict | None:
        current = self.get_switch(switch_id)
        if not current:
            return None
        merged = dict(current)
        for key in ("name", "description", "driver", "host", "channel", "config"):
            if key in data and data[key] is not None:
                merged[key] = data[key]
        for key in ("latitude", "longitude", "altitude_m"):
            if key in data:
                merged[key] = float(data[key]) if data[key] is not None else None
        if data.get("clear_location"):
            merged["latitude"] = None
            merged["longitude"] = None
            merged["altitude_m"] = None
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE switches SET
                  updated_ts=?, name=?, description=?, driver=?, host=?, channel=?,
                  config_json=?, latitude=?, longitude=?, altitude_m=?
                WHERE id=?
                """,
                (
                    time.time(),
                    str(merged["name"]).strip(),
                    (merged.get("description") or "").strip(),
                    str(merged.get("driver") or "shelly_rpc").strip(),
                    str(merged.get("host") or "").strip(),
                    int(merged.get("channel") or 0),
                    json.dumps(merged.get("config") or {}),
                    merged.get("latitude"),
                    merged.get("longitude"),
                    merged.get("altitude_m"),
                    switch_id,
                ),
            )
        return self.get_switch(switch_id)

    def update_switch_status(
        self,
        switch_id: int,
        *,
        reachable: bool,
        state: str | None = None,
        power_w: float | None = None,
        error: str = "",
        checked_ts: float | None = None,
    ) -> dict | None:
        current = self.get_switch(switch_id)
        if not current:
            return None
        now = float(checked_ts if checked_ts is not None else time.time())
        next_state = state if state in ("on", "off", "unknown") else current["state"]
        next_seen = now if reachable else current["last_seen_ts"]
        next_power = power_w if reachable else current["power_w"]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE switches SET
                  updated_ts=?, state=?, reachable=?, power_w=?,
                  last_seen_ts=?, last_checked_ts=?, last_error=?
                WHERE id=?
                """,
                (
                    now,
                    next_state,
                    1 if reachable else 0,
                    next_power,
                    next_seen,
                    now,
                    str(error or "").strip()[:400],
                    switch_id,
                ),
            )
        return self.get_switch(switch_id)

    def delete_switch(self, switch_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM switches WHERE id=?", (switch_id,))
            return cur.rowcount > 0

    def _station_row(self, row: sqlite3.Row) -> dict:
        try:
            caps = json.loads(row["capabilities_json"] or "[]")
            if not isinstance(caps, list):
                caps = []
        except Exception:
            caps = []
        try:
            health = json.loads(row["last_health_json"] or "{}")
            if not isinstance(health, dict):
                health = {}
        except Exception:
            health = {}
        return {
            "id": str(row["id"]),
            "created_ts": row["created_ts"],
            "updated_ts": row["updated_ts"],
            "label": row["label"],
            "platform": row["platform"] or "generic",
            "role": row["role"] or "edge",
            "agent": row["agent"] or "generic",
            "metric_prefix": row["metric_prefix"] or str(row["id"]),
            "description": row["description"] or "",
            "capabilities": caps,
            "location_mode": row["location_mode"] or "fixed",
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "altitude_m": row["altitude_m"],
            "has_token": bool(row["token_hash"]),
            "last_seen_ts": row["last_seen_ts"],
            "last_health": health,
            "sort_order": int(row["sort_order"] or 100),
        }

    def seed_stations_if_empty(self, defs: list[dict]) -> int:
        if not defs:
            return 0
        overrides = self.get_station_overrides()
        now = time.time()
        inserted = 0
        with self._lock, self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM stations").fetchone()[0]
            if count > 0:
                return 0
            for idx, defn in enumerate(defs, start=1):
                sid = str(defn.get("id") or f"station{idx}").strip()
                ov = overrides.get(sid) or {}
                lat = ov["latitude"] if ov.get("latitude") is not None else defn.get("latitude")
                lon = ov["longitude"] if ov.get("longitude") is not None else defn.get("longitude")
                alt = ov["altitude_m"] if ov.get("altitude_m") is not None else defn.get("altitude_m")
                mode = ov.get("location_mode") or defn.get("location_mode") or "fixed"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO stations(
                      id, created_ts, updated_ts, label, platform, role, agent, metric_prefix,
                      description, capabilities_json, location_mode, latitude, longitude,
                      altitude_m, token_hash, last_seen_ts, last_health_json, sort_order
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        now,
                        now,
                        str(defn.get("label") or f"Station {idx}").strip(),
                        str(defn.get("platform") or "generic").strip(),
                        str(defn.get("role") or "edge").strip(),
                        str(defn.get("agent") or "generic").strip(),
                        str(defn.get("metric_prefix") or defn.get("agent") or sid).strip(),
                        str(defn.get("description") or "").strip(),
                        json.dumps(list(defn.get("capabilities") or [])),
                        str(mode).strip(),
                        float(lat) if lat is not None else None,
                        float(lon) if lon is not None else None,
                        float(alt) if alt is not None else None,
                        None,
                        None,
                        "{}",
                        idx * 10,
                    ),
                )
                inserted += 1
        return inserted

    def list_stations(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_ts, updated_ts, label, platform, role, agent, metric_prefix,
                       description, capabilities_json, location_mode, latitude, longitude,
                       altitude_m, token_hash, last_seen_ts, last_health_json, sort_order
                FROM stations ORDER BY sort_order ASC, created_ts ASC, id ASC
                """
            ).fetchall()
        return [self._station_row(r) for r in rows]

    def get_station(self, station_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, created_ts, updated_ts, label, platform, role, agent, metric_prefix,
                       description, capabilities_json, location_mode, latitude, longitude,
                       altitude_m, token_hash, last_seen_ts, last_health_json, sort_order
                FROM stations WHERE id=?
                """,
                (str(station_id).strip(),),
            ).fetchone()
        return self._station_row(row) if row else None

    def get_station_token_hash(self, station_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash FROM stations WHERE id=?",
                (str(station_id).strip(),),
            ).fetchone()
        if not row or not row["token_hash"]:
            return None
        return str(row["token_hash"])

    def add_station(self, data: dict, *, token_hash: str | None = None) -> dict:
        now = time.time()
        sid = str(data["id"]).strip()
        with self._lock, self._connect() as conn:
            max_sort = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM stations").fetchone()[0]
            conn.execute(
                """
                INSERT INTO stations(
                  id, created_ts, updated_ts, label, platform, role, agent, metric_prefix,
                  description, capabilities_json, location_mode, latitude, longitude,
                  altitude_m, token_hash, last_seen_ts, last_health_json, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    now,
                    now,
                    str(data["label"]).strip(),
                    str(data.get("platform") or "generic").strip(),
                    str(data.get("role") or "edge").strip(),
                    str(data.get("agent") or "generic").strip(),
                    str(data.get("metric_prefix") or sid).strip(),
                    (data.get("description") or "").strip(),
                    json.dumps(list(data.get("capabilities") or [])),
                    str(data.get("location_mode") or "fixed").strip(),
                    float(data["latitude"]) if data.get("latitude") is not None else None,
                    float(data["longitude"]) if data.get("longitude") is not None else None,
                    float(data["altitude_m"]) if data.get("altitude_m") is not None else None,
                    token_hash,
                    None,
                    "{}",
                    int(max_sort) + 10,
                ),
            )
        found = self.get_station(sid)
        assert found is not None
        return found

    def update_station(self, station_id: str, data: dict) -> dict | None:
        current = self.get_station(station_id)
        if not current:
            return None
        merged = dict(current)
        for key in ("label", "platform", "role", "agent", "metric_prefix", "description", "location_mode"):
            if key in data and data[key] is not None:
                merged[key] = data[key]
        if "capabilities" in data and data["capabilities"] is not None:
            merged["capabilities"] = list(data["capabilities"])
        for key in ("latitude", "longitude", "altitude_m"):
            if key in data:
                merged[key] = float(data[key]) if data[key] is not None else None
        if data.get("clear_location"):
            merged["latitude"] = None
            merged["longitude"] = None
            merged["altitude_m"] = None
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE stations SET
                  updated_ts=?, label=?, platform=?, role=?, agent=?, metric_prefix=?,
                  description=?, capabilities_json=?, location_mode=?, latitude=?,
                  longitude=?, altitude_m=?
                WHERE id=?
                """,
                (
                    time.time(),
                    str(merged["label"]).strip(),
                    str(merged["platform"]).strip(),
                    str(merged["role"]).strip(),
                    str(merged["agent"]).strip(),
                    str(merged["metric_prefix"]).strip(),
                    (merged.get("description") or "").strip(),
                    json.dumps(list(merged.get("capabilities") or [])),
                    str(merged["location_mode"]).strip(),
                    merged.get("latitude"),
                    merged.get("longitude"),
                    merged.get("altitude_m"),
                    current["id"],
                ),
            )
            if data.get("clear_location") or any(
                k in data for k in ("latitude", "longitude", "altitude_m", "location_mode")
            ):
                conn.execute("DELETE FROM station_meta WHERE station_id=?", (current["id"],))
        return self.get_station(current["id"])

    def set_station_token_hash(self, station_id: str, token_hash: str | None) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE stations SET updated_ts=?, token_hash=? WHERE id=?",
                (time.time(), token_hash, str(station_id).strip()),
            )
            return cur.rowcount > 0

    def record_station_heartbeat(
        self, station_id: str, health: dict, *, seen_ts: float | None = None
    ) -> dict | None:
        current = self.get_station(station_id)
        if not current:
            return None
        now = float(seen_ts if seen_ts is not None else time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE stations SET updated_ts=?, last_seen_ts=?, last_health_json=? WHERE id=?",
                (now, now, json.dumps(health or {}), current["id"]),
            )
        return self.get_station(current["id"])

    def delete_station(self, station_id: str) -> bool:
        sid = str(station_id).strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM stations WHERE id=?", (sid,))
            conn.execute("DELETE FROM station_meta WHERE station_id=?", (sid,))
            return cur.rowcount > 0

    def add_edge_event(self, meta: dict, path: str) -> int:
        loc = self.latest_location()
        if loc and "location" not in meta:
            meta = dict(meta)
            meta["location"] = loc
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO edge_events(ts, camera_id, kind, score, path, meta)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    float(meta.get("ts") or time.time()),
                    meta.get("camera_id"),
                    meta.get("kind"),
                    float(meta["score"]) if meta.get("score") is not None else None,
                    path,
                    json.dumps(meta),
                ),
            )
            return int(cur.lastrowid)

    def list_edge_events(self, limit: int = 50) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, camera_id, kind, score, path, meta FROM edge_events "
                "ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            try:
                item["meta"] = json.loads(item["meta"] or "{}")
            except Exception:
                item["meta"] = {}
            events.append(item)
        return events

    def get_station_overrides(self) -> dict[str, dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT station_id, updated_ts, latitude, longitude, altitude_m, location_mode, meta
                FROM station_meta
                """
            ).fetchall()
        out: dict[str, dict] = {}
        for row in rows:
            item = {
                "updated_ts": row["updated_ts"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "altitude_m": row["altitude_m"],
                "location_mode": row["location_mode"],
            }
            try:
                item["meta"] = json.loads(row["meta"] or "{}")
            except Exception:
                item["meta"] = {}
            out[str(row["station_id"])] = item
        return out

    def set_station_location(self, station_id: str, data: dict) -> dict:
        sid = str(station_id).strip()
        now = time.time()
        with self._lock, self._connect() as conn:
            current = conn.execute(
                """
                SELECT latitude, longitude, altitude_m, location_mode, meta
                FROM station_meta WHERE station_id=?
                """,
                (sid,),
            ).fetchone()
            meta = {}
            if current and current["meta"]:
                try:
                    meta = json.loads(current["meta"])
                except Exception:
                    meta = {}
            if data.get("meta") and isinstance(data["meta"], dict):
                meta.update(data["meta"])

            def _pick(key: str, cast=float):
                if key in data and data[key] is not None:
                    return cast(data[key]) if cast is not str else str(data[key]).strip()
                if current is not None and current[key] is not None:
                    return current[key]
                return None

            conn.execute(
                """
                INSERT INTO station_meta(
                  station_id, updated_ts, latitude, longitude, altitude_m, location_mode, meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(station_id) DO UPDATE SET
                  updated_ts=excluded.updated_ts,
                  latitude=excluded.latitude,
                  longitude=excluded.longitude,
                  altitude_m=excluded.altitude_m,
                  location_mode=excluded.location_mode,
                  meta=excluded.meta
                """,
                (
                    sid,
                    now,
                    _pick("latitude"),
                    _pick("longitude"),
                    _pick("altitude_m"),
                    _pick("location_mode", str),
                    json.dumps(meta),
                ),
            )
            conn.execute(
                """
                UPDATE stations SET
                  updated_ts=?,
                  latitude=COALESCE(?, latitude),
                  longitude=COALESCE(?, longitude),
                  altitude_m=COALESCE(?, altitude_m),
                  location_mode=COALESCE(?, location_mode)
                WHERE id=?
                """,
                (
                    now,
                    _pick("latitude"),
                    _pick("longitude"),
                    _pick("altitude_m"),
                    _pick("location_mode", str),
                    sid,
                ),
            )
        return self.get_station_overrides().get(sid) or {}

    def prune_points(self, keep_days: float = 14.0) -> int:
        cutoff = time.time() - keep_days * 86400
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM points WHERE ts < ?", (cutoff,))
            return cur.rowcount
