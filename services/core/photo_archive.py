"""Field photo archive — daily folders, tags, camera snapshots."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("rmlab.photos")

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff"}


def _utc_parts(ts: float) -> tuple[str, str]:
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    day = dt.strftime("%Y-%m-%d")
    stamp = dt.strftime("%H%M%S") + f"_{dt.microsecond:06d}"
    return day, stamp


def _safe_stem(name: str | None, fallback: str = "photo") -> str:
    raw = (name or fallback).strip() or fallback
    stem = Path(raw).stem
    cleaned = _SAFE_NAME.sub("_", stem).strip("._")[:80]
    return cleaned or fallback


def _normalize_tag(tag: str) -> str:
    return " ".join(str(tag).strip().split())


def _parse_tag_list(raw: Any) -> list[dict]:
    """Accept strings, comma-separated text, or {tag, kind, confidence} dicts."""
    if raw is None:
        return []
    items: list[Any]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                items = loaded if isinstance(loaded, list) else [text]
            except (TypeError, ValueError):
                items = [p.strip() for p in text.split(",")]
        else:
            items = [p.strip() for p in text.split(",")]
    elif isinstance(raw, list):
        items = raw
    else:
        items = [raw]

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if item is None:
            continue
        if isinstance(item, str):
            tag = _normalize_tag(item)
            kind = "user"
            confidence = None
            label = tag
        elif isinstance(item, dict):
            label = item.get("tag") or item.get("label") or item.get("name")
            if not label:
                continue
            tag = _normalize_tag(str(label))
            kind = str(item.get("kind") or ("object" if item.get("confidence") is not None else "user"))
            confidence = item.get("confidence")
            try:
                confidence = float(confidence) if confidence is not None else None
            except (TypeError, ValueError):
                confidence = None
        else:
            continue
        if not tag:
            continue
        key = (tag.lower(), kind)
        if key in seen:
            continue
        seen.add(key)
        out.append({"tag": tag, "kind": kind, "confidence": confidence})
    return out


class PhotoArchive:
    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)
        self.root = self.data_root / "photos"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.sqlite3"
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
                CREATE TABLE IF NOT EXISTS photos (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_ts REAL NOT NULL,
                  captured_ts REAL NOT NULL,
                  day TEXT NOT NULL,
                  source TEXT NOT NULL,
                  camera_id TEXT,
                  filename TEXT NOT NULL,
                  rel_path TEXT NOT NULL,
                  original_name TEXT,
                  mime TEXT,
                  bytes INTEGER,
                  note TEXT,
                  meta TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_photos_day ON photos(day);
                CREATE INDEX IF NOT EXISTS idx_photos_captured ON photos(captured_ts);
                CREATE INDEX IF NOT EXISTS idx_photos_source ON photos(source);

                CREATE TABLE IF NOT EXISTS photo_tags (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  photo_id INTEGER NOT NULL,
                  tag TEXT NOT NULL,
                  kind TEXT NOT NULL DEFAULT 'user',
                  confidence REAL,
                  created_ts REAL NOT NULL,
                  UNIQUE(photo_id, tag, kind),
                  FOREIGN KEY(photo_id) REFERENCES photos(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_photo_tags_tag ON photo_tags(tag);
                CREATE INDEX IF NOT EXISTS idx_photo_tags_photo ON photo_tags(photo_id);
                """
            )

    def day_dir(self, day: str) -> Path:
        path = self.root / day
        path.mkdir(parents=True, exist_ok=True)
        return path

    def ingest_bytes(
        self,
        data: bytes,
        *,
        source: str = "upload",
        captured_ts: float | None = None,
        camera_id: str | None = None,
        original_name: str | None = None,
        mime: str | None = None,
        note: str | None = None,
        tags: Any = None,
        meta: dict | None = None,
        ext: str | None = None,
    ) -> dict:
        if not data:
            raise ValueError("empty image")
        stamp = float(captured_ts if captured_ts is not None else time.time())
        day, tod = _utc_parts(stamp)
        suffix = (ext or Path(original_name or "").suffix or ".jpg").lower()
        if suffix not in _IMAGE_EXTS:
            suffix = ".jpg"
        stem = _safe_stem(original_name, fallback=source or "photo")
        filename = f"{tod}_{source}_{stem}_{uuid.uuid4().hex[:6]}{suffix}"
        rel_path = f"{day}/{filename}"
        dest = self.day_dir(day) / filename
        dest.write_bytes(data)

        tag_rows = _parse_tag_list(tags)
        meta_blob = dict(meta or {})
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO photos(
                  created_ts, captured_ts, day, source, camera_id, filename,
                  rel_path, original_name, mime, bytes, note, meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    stamp,
                    day,
                    str(source or "upload"),
                    camera_id,
                    filename,
                    rel_path,
                    original_name,
                    mime or f"image/{suffix.lstrip('.')}",
                    len(data),
                    (note or "").strip() or None,
                    json.dumps(meta_blob),
                ),
            )
            photo_id = int(cur.lastrowid)
            for row in tag_rows:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO photo_tags(photo_id, tag, kind, confidence, created_ts)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (photo_id, row["tag"], row["kind"], row["confidence"], now),
                )
        return self.get(photo_id) or {"id": photo_id, "rel_path": rel_path}

    def ingest_file(self, path: Path, **kwargs: Any) -> dict:
        data = Path(path).read_bytes()
        kwargs.setdefault("original_name", Path(path).name)
        kwargs.setdefault("ext", Path(path).suffix)
        return self.ingest_bytes(data, **kwargs)

    def _row_to_photo(self, row: sqlite3.Row, tags: list[dict] | None = None) -> dict:
        item = dict(row)
        try:
            item["meta"] = json.loads(item.get("meta") or "{}")
        except Exception:
            item["meta"] = {}
        item["tags"] = tags if tags is not None else []
        item["url"] = f"/api/photos/{item['id']}/file"
        return item

    def _tags_for(self, conn: sqlite3.Connection, photo_ids: list[int]) -> dict[int, list[dict]]:
        if not photo_ids:
            return {}
        placeholders = ",".join("?" for _ in photo_ids)
        rows = conn.execute(
            f"""
            SELECT id, photo_id, tag, kind, confidence, created_ts
            FROM photo_tags
            WHERE photo_id IN ({placeholders})
            ORDER BY kind ASC, tag COLLATE NOCASE ASC
            """,
            photo_ids,
        ).fetchall()
        out: dict[int, list[dict]] = {pid: [] for pid in photo_ids}
        for row in rows:
            out[int(row["photo_id"])].append(
                {
                    "id": row["id"],
                    "tag": row["tag"],
                    "kind": row["kind"],
                    "confidence": row["confidence"],
                    "created_ts": row["created_ts"],
                }
            )
        return out

    def get(self, photo_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
            if not row:
                return None
            tags = self._tags_for(conn, [photo_id]).get(photo_id, [])
            return self._row_to_photo(row, tags)

    def absolute_path(self, photo: dict) -> Path:
        return self.root / photo["rel_path"]

    def list_photos(
        self,
        *,
        day: str | None = None,
        tag: str | None = None,
        source: str | None = None,
        q: str | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
        limit: int = 60,
        offset: int = 0,
    ) -> dict:
        clauses: list[str] = []
        args: list[Any] = []
        if day:
            clauses.append("p.day = ?")
            args.append(day)
        if source:
            clauses.append("p.source = ?")
            args.append(source)
        if since_ts is not None:
            clauses.append("p.captured_ts >= ?")
            args.append(float(since_ts))
        if until_ts is not None:
            clauses.append("p.captured_ts <= ?")
            args.append(float(until_ts))
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM photo_tags t WHERE t.photo_id=p.id AND lower(t.tag)=lower(?))"
            )
            args.append(tag)
        if q:
            like = f"%{q.strip()}%"
            clauses.append(
                "(p.note LIKE ? OR p.original_name LIKE ? OR p.filename LIKE ? OR "
                "EXISTS (SELECT 1 FROM photo_tags t WHERE t.photo_id=p.id AND t.tag LIKE ?))"
            )
            args.extend([like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM photos p {where}", args
            ).fetchone()["n"]
            rows = conn.execute(
                f"""
                SELECT p.* FROM photos p
                {where}
                ORDER BY p.captured_ts DESC, p.id DESC
                LIMIT ? OFFSET ?
                """,
                [*args, int(limit), int(offset)],
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            tag_map = self._tags_for(conn, ids)
        photos = [self._row_to_photo(r, tag_map.get(int(r["id"]), [])) for r in rows]
        return {
            "photos": photos,
            "total": int(total),
            "limit": limit,
            "offset": offset,
        }

    def list_days(self, limit: int = 90) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT day, COUNT(*) AS count, MAX(captured_ts) AS latest_ts
                FROM photos
                GROUP BY day
                ORDER BY day DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_tags(self, limit: int = 200) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT tag, kind, COUNT(*) AS count, MAX(confidence) AS max_confidence
                FROM photo_tags
                GROUP BY tag, kind
                ORDER BY count DESC, tag COLLATE NOCASE ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_photo(
        self,
        photo_id: int,
        *,
        note: str | None = None,
        tags: Any = None,
        replace_tags: bool = False,
        add_tags: Any = None,
        remove_tags: Any = None,
        meta_patch: dict | None = None,
    ) -> dict | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
            if not row:
                return None
            if note is not None:
                conn.execute(
                    "UPDATE photos SET note=? WHERE id=?",
                    (note.strip() or None, photo_id),
                )
            if meta_patch:
                try:
                    meta = json.loads(row["meta"] or "{}")
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta.update(meta_patch)
                conn.execute(
                    "UPDATE photos SET meta=? WHERE id=?",
                    (json.dumps(meta), photo_id),
                )
            if tags is not None or replace_tags:
                conn.execute("DELETE FROM photo_tags WHERE photo_id=?", (photo_id,))
                for item in _parse_tag_list(tags):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO photo_tags(photo_id, tag, kind, confidence, created_ts)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (photo_id, item["tag"], item["kind"], item["confidence"], now),
                    )
            for item in _parse_tag_list(add_tags):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO photo_tags(photo_id, tag, kind, confidence, created_ts)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (photo_id, item["tag"], item["kind"], item["confidence"], now),
                )
            for item in _parse_tag_list(remove_tags):
                conn.execute(
                    "DELETE FROM photo_tags WHERE photo_id=? AND lower(tag)=lower(?) AND kind=?",
                    (photo_id, item["tag"], item["kind"]),
                )
        return self.get(photo_id)

    def delete_photo(self, photo_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT rel_path FROM photos WHERE id=?", (photo_id,)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM photo_tags WHERE photo_id=?", (photo_id,))
            conn.execute("DELETE FROM photos WHERE id=?", (photo_id,))
        path = self.root / row["rel_path"]
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            log.warning("photo file delete failed: %s", exc)
        return True


def should_archive_edge_frame(meta: dict) -> bool:
    """Keep motion floods out of the archive; keep detections + one tagged frame."""
    kind = str(meta.get("kind") or "")
    if kind in {"object_still", "snapshot", "archive"}:
        return True
    objects = meta.get("objects") or []
    if not objects:
        return False
    # One representative frame per motion window (trigger-adjacent).
    offset = meta.get("offset_s")
    if offset is not None:
        try:
            return abs(float(offset)) <= 0.25
        except (TypeError, ValueError):
            pass
    return meta.get("frame_index") in (0, None)


def object_tags_from_meta(meta: dict) -> list[dict]:
    tags: list[dict] = []
    for obj in meta.get("objects") or []:
        if not isinstance(obj, dict):
            continue
        label = obj.get("label") or obj.get("name") or obj.get("tag")
        if not label:
            continue
        tags.append(
            {
                "tag": str(label),
                "kind": "object",
                "confidence": obj.get("confidence"),
            }
        )
    if meta.get("label"):
        tags.append({"tag": str(meta["label"]), "kind": "object", "confidence": None})
    if meta.get("detector"):
        tags.append({"tag": f"detector:{meta['detector']}", "kind": "system", "confidence": None})
    return tags
