"""Multi-camera manager with JSON config persistence."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from .worker import CameraConfig, CameraWorker

log = logging.getLogger("rmlab.camera")

HUB_CAMERA_SLOTS = (
    ("cam0", "Arducam 1"),
    ("cam1", "Arducam 2"),
)


def list_capture_devices() -> list[dict[str, str]]:
    """Return one stable capture path per attached USB camera.

    Arducam units often share the same serial, so bind by USB path rather
    than by-id. Index 0 is the capture node; later indexes are metadata.
    """
    sysfs = Path("/sys/class/video4linux")
    by_path = Path("/dev/v4l/by-path")
    if not sysfs.is_dir():
        return []
    found: list[dict[str, str]] = []
    for node in sysfs.iterdir():
        try:
            index = int((node / "index").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if index != 0:
            continue
        dev = Path("/dev") / node.name
        if not dev.exists():
            continue
        chosen = str(dev)
        if by_path.is_dir():
            for link in sorted(by_path.iterdir()):
                if "usbv2" in link.name or not link.name.endswith("-video-index0"):
                    continue
                try:
                    if link.resolve() == dev.resolve():
                        chosen = str(link)
                        break
                except OSError:
                    continue
        try:
            name = (node / "name").read_text(encoding="utf-8").strip()
        except OSError:
            name = node.name
        found.append({"device": chosen, "node": str(dev), "name": name})
    found.sort(key=lambda item: item["device"])
    return found


def discover_devices(max_index: int = 8) -> list[str]:
    found = [item["device"] for item in list_capture_devices()]
    if found:
        return found
    import cv2

    opened: list[str] = []
    for i in range(max_index):
        cap = cv2.VideoCapture(i, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            continue
        ok, _ = cap.read()
        cap.release()
        if ok:
            opened.append(f"/dev/video{i}")
    return opened


def _device_present(device: str) -> bool:
    if not device:
        return False
    path = Path(device)
    try:
        return path.exists()
    except OSError:
        return False


def _device_key(device: str) -> str:
    path = Path(device)
    try:
        return str(path.resolve())
    except OSError:
        return device


class CameraManager:
    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_root / "cameras.json"
        self._workers: dict[str, CameraWorker] = {}
        self._lock = threading.Lock()
        self.on_motion = None
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None

    def start(self) -> None:
        configs = self._load_or_init()
        with self._lock:
            for cfg in configs:
                w = CameraWorker(cfg, self.data_root, on_motion=self.on_motion)
                self._workers[cfg.id] = w
                if cfg.enabled:
                    w.start()
            self._save_unlocked()
        self._watch_stop.clear()
        self._watch_thread = threading.Thread(
            target=self._watch_devices, name="cam-watch", daemon=True
        )
        self._watch_thread.start()
        log.info("camera manager started with %d camera(s)", len(self._workers))

    def stop(self) -> None:
        self._watch_stop.set()
        if self._watch_thread:
            self._watch_thread.join(timeout=2.0)
            self._watch_thread = None
        with self._lock:
            for w in self._workers.values():
                w.stop()
            self._workers.clear()

    def list(self) -> list[dict]:
        with self._lock:
            return [w.status() for w in self._workers.values()]

    def get(self, camera_id: str) -> CameraWorker | None:
        with self._lock:
            return self._workers.get(camera_id)

    def update(self, camera_id: str, patch: dict[str, Any]) -> dict:
        with self._lock:
            w = self._workers.get(camera_id)
            if not w:
                raise KeyError(camera_id)
            # device / enabled changes may need restart
            needs_restart = any(k in patch for k in ("device", "enabled", "width", "height", "fps"))
            was_enabled = w.config.enabled
            cfg = w.update_config(**{k: patch[k] for k in patch if hasattr(w.config, k)})
            if needs_restart:
                w.stop()
                if cfg.enabled:
                    w.start()
            elif cfg.enabled and not was_enabled:
                w.start()
            elif not cfg.enabled and was_enabled:
                w.stop()
            self._save_unlocked()
            return w.status()

    def set_illuminator(self, camera_id: str, on: bool) -> dict:
        w = self.get(camera_id)
        if not w:
            raise KeyError(camera_id)
        return w.illuminator.set(on)

    def _profile_template(self, source: CameraConfig | None) -> dict[str, Any]:
        if source is None:
            return {
                "enabled": True,
                "width": 640,
                "height": 480,
                "fps": 5,
                "jpeg_quality": 80,
                "buffer_seconds": 120,
                "max_gb": 0.5,
                "ring_stride": 1,
            }
        return {
            "enabled": True,
            "width": source.width,
            "height": source.height,
            "fps": source.fps,
            "jpeg_quality": source.jpeg_quality,
            "buffer_seconds": source.buffer_seconds,
            "max_gb": source.max_gb,
            "ring_stride": source.ring_stride,
        }

    def _ensure_hub_slots(self, configs: list[CameraConfig]) -> list[CameraConfig]:
        by_id = {cfg.id: cfg for cfg in configs}
        template = by_id.get("cam0") or (configs[0] if configs else None)
        profile = self._profile_template(template)
        ordered: list[CameraConfig] = []
        for slot_id, slot_name in HUB_CAMERA_SLOTS:
            existing = by_id.pop(slot_id, None)
            if existing is None:
                existing = CameraConfig(id=slot_id, device="", name=slot_name, **profile)
            elif not existing.name or existing.name in {"Camera 0", "Camera 1"}:
                existing.name = slot_name
            ordered.append(existing)
        ordered.extend(by_id.values())
        return self._assign_devices(ordered)

    def _assign_devices(self, configs: list[CameraConfig]) -> list[CameraConfig]:
        found = list_capture_devices()
        claimed: set[str] = set()
        for cfg in configs:
            if cfg.device.startswith("rtsp://") or cfg.device.startswith("http"):
                claimed.add(cfg.device)
                continue
            if _device_present(cfg.device):
                claimed.add(_device_key(cfg.device))
            else:
                cfg.device = ""
        unused = [item for item in found if _device_key(item["device"]) not in claimed]
        for cfg in configs:
            if cfg.device:
                continue
            if not unused:
                break
            cfg.device = unused.pop(0)["device"]
        return configs

    def _watch_devices(self) -> None:
        while not self._watch_stop.wait(3.0):
            try:
                self._rebind_missing()
            except Exception:
                log.exception("camera device watch failed")

    def _rebind_missing(self) -> None:
        with self._lock:
            configs = [w.config for w in self._workers.values()]
            before = {cfg.id: cfg.device for cfg in configs}
            self._assign_devices(configs)
            changed = [cfg.id for cfg in configs if before.get(cfg.id) != cfg.device]
            workers = [self._workers[cid] for cid in changed if cid in self._workers]
            if changed:
                self._save_unlocked()
        for worker in workers:
            worker.stop()
            if worker.config.enabled:
                worker.start()
            log.info("camera %s rebound to %s", worker.config.id, worker.config.device or "(none)")

    def _load_or_init(self) -> list[CameraConfig]:
        configs: list[CameraConfig] = []
        if self.config_path.is_file():
            raw = json.loads(self.config_path.read_text())
            configs = [CameraConfig(**item) for item in raw.get("cameras", [])]
        if not configs:
            devices = discover_devices()
            profile = self._profile_template(None)
            for i, (slot_id, slot_name) in enumerate(HUB_CAMERA_SLOTS):
                configs.append(
                    CameraConfig(
                        id=slot_id,
                        device=devices[i] if i < len(devices) else "",
                        name=slot_name,
                        **profile,
                    )
                )
        configs = self._ensure_hub_slots(configs)
        self.config_path.write_text(
            json.dumps({"cameras": [c.__dict__ for c in configs]}, indent=2) + "\n"
        )
        return configs

    def _save_unlocked(self) -> None:
        cameras = [w.config.__dict__ for w in self._workers.values()]
        self.config_path.write_text(json.dumps({"cameras": cameras}, indent=2) + "\n")
