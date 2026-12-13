"""Rolling timeline of lab events (alerts, photos, camera captures)."""

from __future__ import annotations

from typing import Any


def _photo_text(photo: dict) -> str:
    source = photo.get("source") or "photo"
    camera = photo.get("camera_id")
    tags = [
        t.get("tag") if isinstance(t, dict) else str(t)
        for t in (photo.get("tags") or [])
        if t
    ]
    # Prefer human/object tags in the summary; keep system tags quieter.
    visible = []
    for t in photo.get("tags") or []:
        if isinstance(t, dict) and t.get("kind") == "system":
            continue
        label = t.get("tag") if isinstance(t, dict) else str(t)
        if label:
            visible.append(label)
    if not visible:
        visible = tags[:6]
    note = (photo.get("note") or "").strip()
    if source == "upload":
        text = "Photo uploaded"
    elif source == "camera":
        text = f"Camera snapshot{f' · {camera}' if camera else ''}"
    else:
        text = f"Photo ({source})"
    if visible:
        text += f" · tagged {', '.join(visible[:8])}"
    if note:
        text += f" — {note}"
    return text


def _alert_text(alert: dict) -> str:
    kind = alert.get("kind") or "alert"
    message = (alert.get("message") or "").strip() or kind
    if kind and kind not in message:
        return f"Alert ({kind}): {message}"
    return f"Alert: {message}"


def _edge_text(event: dict) -> str | None:
    kind = (event.get("kind") or "").strip() or "motion"
    if kind == "audio":
        cam = event.get("camera_id") or "camera"
        return f"Audio capture · {cam}"
    meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
    objects = meta.get("objects") if isinstance(meta.get("objects"), list) else []
    labels = []
    for obj in objects:
        if isinstance(obj, dict) and obj.get("label"):
            conf = obj.get("confidence")
            if isinstance(conf, (int, float)):
                labels.append(f"{obj['label']} {round(conf * 100)}%")
            else:
                labels.append(str(obj["label"]))
    cam = event.get("camera_id") or meta.get("camera_id") or "camera"
    score = event.get("score")
    if kind == "object_still":
        text = f"Detected still · {cam}"
    else:
        text = f"Motion window · {cam}"
    if score is not None:
        try:
            text += f" · score {float(score):.1f}"
        except (TypeError, ValueError):
            pass
    if labels:
        text += f" · {', '.join(labels[:6])}"
    return text


def _should_keep_edge(event: dict, seen_windows: set[str]) -> bool:
    kind = (event.get("kind") or "").strip()
    if kind in {"audio", "object_still", "snapshot", "archive"}:
        return True
    if kind != "motion":
        return False
    meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
    window_id = str(meta.get("window_id") or f"single-{event.get('id')}")
    if window_id in seen_windows:
        return False
    # Prefer the trigger-adjacent frame as the window summary.
    offset = meta.get("offset_s")
    try:
        if offset is not None and abs(float(offset)) > 0.35:
            return False
    except (TypeError, ValueError):
        if meta.get("frame_index") not in (0, None):
            return False
    seen_windows.add(window_id)
    return True


def build_event_feed(
    *,
    alerts: list[dict],
    photos: list[dict],
    edge_events: list[dict],
    limit: int = 200,
) -> list[dict]:
    """Merge heterogeneous DB rows into a newest-first circular event list."""
    events: list[dict[str, Any]] = []

    for alert in alerts:
        ts = float(alert.get("ts") or 0)
        events.append(
            {
                "id": f"alert:{ts:.6f}:{alert.get('kind') or 'alert'}",
                "ts": ts,
                "kind": "alert",
                "source": "alerts",
                "text": _alert_text(alert),
                "ref": {"kind": alert.get("kind"), "payload": alert.get("payload")},
            }
        )

    for photo in photos:
        ts = float(photo.get("captured_ts") or photo.get("created_ts") or 0)
        events.append(
            {
                "id": f"photo:{photo.get('id')}",
                "ts": ts,
                "kind": "photo",
                "source": "photos",
                "text": _photo_text(photo),
                "ref": {
                    "photo_id": photo.get("id"),
                    "url": photo.get("url"),
                    "day": photo.get("day"),
                },
            }
        )

    seen_windows: set[str] = set()
    for edge in edge_events:
        if not _should_keep_edge(edge, seen_windows):
            continue
        text = _edge_text(edge)
        if not text:
            continue
        ts = float(edge.get("ts") or 0)
        events.append(
            {
                "id": f"edge:{edge.get('id')}",
                "ts": ts,
                "kind": edge.get("kind") or "motion",
                "source": "edge",
                "text": text,
                "ref": {
                    "edge_event_id": edge.get("id"),
                    "camera_id": edge.get("camera_id"),
                    "path": edge.get("path"),
                },
            }
        )

    events.sort(key=lambda e: (float(e.get("ts") or 0), e.get("id") or ""), reverse=True)
    return events[: max(1, int(limit))]
