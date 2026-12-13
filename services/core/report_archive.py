"""Markdown field reports with searchable index and PDF/Word export."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("rmlab.reports")

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_IMG_MD = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_PHOTO_URL = re.compile(r"/api/photos/(\d+)/file")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)([-*+]|\d+\.)\s+(.*)$")


def _safe_slug(title: str) -> str:
    cleaned = _SAFE.sub("-", (title or "report").strip().lower()).strip("-")
    return (cleaned or "report")[:60]


def _fmt_window(start_ts: float | None, end_ts: float | None) -> str:
    def _one(ts: float | None) -> str:
        if ts is None:
            return "—"
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M UTC"
        )

    return f"{_one(start_ts)} → {_one(end_ts)}"


class ReportArchive:
    def __init__(self, data_root: Path, photo_resolver: Callable[[int], Path | None] | None = None):
        self.data_root = Path(data_root)
        self.root = self.data_root / "reports"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.sqlite3"
        self.photo_resolver = photo_resolver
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
                CREATE TABLE IF NOT EXISTS reports (
                  id TEXT PRIMARY KEY,
                  created_ts REAL NOT NULL,
                  updated_ts REAL NOT NULL,
                  title TEXT NOT NULL,
                  start_ts REAL,
                  end_ts REAL,
                  slug TEXT NOT NULL,
                  rel_path TEXT NOT NULL,
                  summary TEXT,
                  meta TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_reports_updated ON reports(updated_ts);
                CREATE INDEX IF NOT EXISTS idx_reports_title ON reports(title);
                """
            )

    def _dir_for(self, report_id: str) -> Path:
        path = self.root / report_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _row_to_report(self, row: sqlite3.Row, *, include_body: bool = False) -> dict:
        item = dict(row)
        try:
            item["meta"] = json.loads(item.get("meta") or "{}")
        except Exception:
            item["meta"] = {}
        item["window"] = _fmt_window(item.get("start_ts"), item.get("end_ts"))
        if include_body:
            path = self.root / item["rel_path"]
            item["body"] = path.read_text(encoding="utf-8") if path.is_file() else ""
        return item

    def create(
        self,
        *,
        title: str,
        start_ts: float | None = None,
        end_ts: float | None = None,
        body: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        title = (title or "").strip() or "Untitled report"
        report_id = uuid.uuid4().hex[:12]
        slug = _safe_slug(title)
        now = time.time()
        rel_path = f"{report_id}/report.md"
        start = float(start_ts) if start_ts is not None else None
        end = float(end_ts) if end_ts is not None else None
        if body is None:
            body = self.default_body(title=title, start_ts=start, end_ts=end)
        path = self._dir_for(report_id) / "report.md"
        path.write_text(body, encoding="utf-8")
        summary = self._summary_from_body(body)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reports(
                  id, created_ts, updated_ts, title, start_ts, end_ts, slug, rel_path, summary, meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    now,
                    now,
                    title,
                    start,
                    end,
                    slug,
                    rel_path,
                    summary,
                    json.dumps(meta or {}),
                ),
            )
        return self.get(report_id) or {"id": report_id}

    @staticmethod
    def default_body(*, title: str, start_ts: float | None, end_ts: float | None) -> str:
        return (
            f"# {title}\n\n"
            f"**Timeline:** {_fmt_window(start_ts, end_ts)}\n\n"
            "## Summary\n\n"
            "_Add narrative here._\n\n"
            "## Selected events & images\n\n"
        )

    @staticmethod
    def _summary_from_body(body: str) -> str:
        lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
        for ln in lines:
            if ln.startswith("#"):
                continue
            if ln.startswith("**Timeline:**"):
                continue
            return ln[:240]
        return ""

    def get(self, report_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
            if not row:
                return None
            return self._row_to_report(row, include_body=True)

    def list_reports(self, *, q: str | None = None, limit: int = 100) -> list[dict]:
        clauses: list[str] = []
        args: list[Any] = []
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(title LIKE ? OR summary LIKE ? OR id LIKE ?)")
            args.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM reports
                {where}
                ORDER BY updated_ts DESC
                LIMIT ?
                """,
                [*args, int(limit)],
            ).fetchall()
        return [self._row_to_report(r, include_body=False) for r in rows]

    def update(
        self,
        report_id: str,
        *,
        title: str | None = None,
        start_ts: float | None = None,
        end_ts: float | None = None,
        body: str | None = None,
        meta: dict | None = None,
        replace_meta: bool = False,
    ) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
            if not row:
                return None
            current = dict(row)
            try:
                current_meta = json.loads(current.get("meta") or "{}")
            except Exception:
                current_meta = {}
            if not isinstance(current_meta, dict):
                current_meta = {}
            if meta is not None:
                current_meta = dict(meta) if replace_meta else {**current_meta, **meta}

            next_title = (title if title is not None else current["title"]).strip() or current["title"]
            next_start = current["start_ts"] if start_ts is None else float(start_ts)
            next_end = current["end_ts"] if end_ts is None else float(end_ts)
            rel_path = current["rel_path"]
            path = self.root / rel_path
            if body is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
                next_body = body
            else:
                next_body = path.read_text(encoding="utf-8") if path.is_file() else ""
            summary = self._summary_from_body(next_body)
            conn.execute(
                """
                UPDATE reports
                SET updated_ts=?, title=?, start_ts=?, end_ts=?, slug=?, summary=?, meta=?
                WHERE id=?
                """,
                (
                    time.time(),
                    next_title,
                    next_start,
                    next_end,
                    _safe_slug(next_title),
                    summary,
                    json.dumps(current_meta),
                    report_id,
                ),
            )
        return self.get(report_id)

    def delete(self, report_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT rel_path FROM reports WHERE id=?", (report_id,)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
        report_dir = self.root / report_id
        try:
            md = report_dir / "report.md"
            if md.is_file():
                md.unlink()
            if report_dir.is_dir():
                for child in report_dir.iterdir():
                    if child.is_file():
                        child.unlink()
                report_dir.rmdir()
        except OSError as exc:
            log.warning("report cleanup failed: %s", exc)
        return True

    def absolute_md(self, report: dict) -> Path:
        return self.root / report["rel_path"]

    def resolve_photo_path(self, photo_id: int) -> Path | None:
        if not self.photo_resolver:
            return None
        try:
            return self.photo_resolver(int(photo_id))
        except Exception:
            return None

    def export_markdown(self, report_id: str) -> tuple[str, str]:
        report = self.get(report_id)
        if not report:
            raise KeyError(report_id)
        filename = f"{report.get('slug') or report_id}.md"
        return filename, report.get("body") or ""

    def export_docx(self, report_id: str) -> tuple[str, bytes]:
        from docx import Document
        from docx.shared import Inches

        report = self.get(report_id)
        if not report:
            raise KeyError(report_id)
        doc = Document()
        doc.add_heading(report.get("title") or "Report", level=0)
        doc.add_paragraph(f"Timeline: {report.get('window') or '—'}")
        for raw in (report.get("body") or "").splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            img = _IMG_MD.match(line.strip())
            if img:
                alt, url = img.group(1), img.group(2)
                photo_id = None
                m = _PHOTO_URL.search(url)
                if m:
                    photo_id = int(m.group(1))
                path = self.resolve_photo_path(photo_id) if photo_id is not None else None
                if path and path.is_file():
                    try:
                        doc.add_picture(str(path), width=Inches(5.5))
                    except Exception as exc:
                        doc.add_paragraph(f"[image unavailable: {alt or path.name}] ({exc})")
                else:
                    doc.add_paragraph(f"[image: {alt or url}]")
                continue
            heading = _HEADING.match(line)
            if heading:
                level = min(len(heading.group(1)), 3)
                doc.add_heading(heading.group(2).strip(), level=level)
                continue
            bullet = _BULLET.match(line)
            if bullet:
                doc.add_paragraph(bullet.group(3).strip(), style="List Bullet")
                continue
            if line.startswith("> "):
                doc.add_paragraph(line[2:].strip())
                continue
            doc.add_paragraph(line)
        buf = BytesIO()
        doc.save(buf)
        filename = f"{report.get('slug') or report_id}.docx"
        return filename, buf.getvalue()

    def export_pdf(self, report_id: str) -> tuple[str, bytes]:
        from fpdf import FPDF

        report = self.get(report_id)
        if not report:
            raise KeyError(report_id)

        class ReportPdf(FPDF):
            def footer(self):
                self.set_y(-15)
                self.set_font("Helvetica", size=9)
                self.set_text_color(120)
                self.cell(0, 10, f"Page {self.page_no()}", align="C")

        pdf = ReportPdf(format="Letter")
        pdf.set_auto_page_break(auto=True, margin=18)
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 18)
        pdf.multi_cell(0, 10, self._pdf_text(report.get("title") or "Report"))
        pdf.ln(2)
        pdf.set_font("Helvetica", size=11)
        pdf.set_text_color(90)
        pdf.multi_cell(0, 6, self._pdf_text(f"Timeline: {report.get('window') or '—'}"))
        pdf.set_text_color(0)
        pdf.ln(4)

        for raw in (report.get("body") or "").splitlines():
            line = raw.rstrip()
            if not line.strip():
                pdf.ln(3)
                continue
            img = _IMG_MD.match(line.strip())
            if img:
                alt, url = img.group(1), img.group(2)
                photo_id = None
                m = _PHOTO_URL.search(url)
                if m:
                    photo_id = int(m.group(1))
                path = self.resolve_photo_path(photo_id) if photo_id is not None else None
                if path and path.is_file():
                    try:
                        pdf.image(str(path), w=min(170, pdf.epw))
                        pdf.ln(4)
                    except Exception:
                        pdf.set_font("Helvetica", "I", 10)
                        pdf.multi_cell(0, 5, self._pdf_text(f"[image unavailable: {alt or url}]"))
                        pdf.set_font("Helvetica", size=11)
                else:
                    pdf.set_font("Helvetica", "I", 10)
                    pdf.multi_cell(0, 5, self._pdf_text(f"[image: {alt or url}]"))
                    pdf.set_font("Helvetica", size=11)
                continue
            heading = _HEADING.match(line)
            if heading:
                level = len(heading.group(1))
                size = {1: 16, 2: 14, 3: 12}.get(level, 11)
                pdf.ln(2)
                pdf.set_font("Helvetica", "B", size)
                pdf.multi_cell(0, 7, self._pdf_text(heading.group(2).strip()))
                pdf.set_font("Helvetica", size=11)
                continue
            bullet = _BULLET.match(line)
            text = bullet.group(3).strip() if bullet else line
            if bullet:
                text = f"• {text}"
            pdf.multi_cell(0, 6, self._pdf_text(text))

        filename = f"{report.get('slug') or report_id}.pdf"
        return filename, bytes(pdf.output())

    @staticmethod
    def _pdf_text(value: str) -> str:
        # Helvetica core fonts are Latin-1; keep export resilient.
        return (
            str(value)
            .replace("—", "-")
            .replace("–", "-")
            .replace("“", '"')
            .replace("”", '"')
            .replace("’", "'")
            .replace("•", "-")
            .encode("latin-1", "replace")
            .decode("latin-1")
        )


def snippet_for_event(event: dict) -> str:
    ts = event.get("ts")
    when = (
        datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if ts is not None
        else "unknown time"
    )
    kind = event.get("kind") or "event"
    text = (event.get("text") or "").strip()
    return f"### {when} — {kind}\n\n{text}\n\n"


def snippet_for_photo(photo: dict) -> str:
    ts = photo.get("captured_ts") or photo.get("created_ts")
    when = (
        datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if ts is not None
        else "unknown time"
    )
    tags = []
    for t in photo.get("tags") or []:
        if isinstance(t, dict):
            if t.get("kind") == "system":
                continue
            if t.get("tag"):
                tags.append(str(t["tag"]))
        elif t:
            tags.append(str(t))
    note = (photo.get("note") or "").strip()
    caption = f"Photo {photo.get('id')} · {when}"
    if tags:
        caption += f" · {', '.join(tags[:8])}"
    url = photo.get("url") or f"/api/photos/{photo.get('id')}/file"
    lines = [f"![{caption}]({url})", "", f"*{caption}*"]
    if note:
        lines.append(f"*{note}*")
    lines.append("")
    return "\n".join(lines) + "\n"
