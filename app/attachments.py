"""Streaming chunked attachment storage, SHA-256 fingerprint reuse, and deterministic large-file parsing."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import mimetypes
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable, List, Optional, Tuple

from app.events import EventBus
from app.storage import atomic_write_json, new_id, now_iso

# PDFium calls must be serialized across attachment workers.
_PDFIUM_LOCK = threading.Lock()

SUPPORTED_EXTENSIONS = {
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".pdf": "pdf",
    ".txt": "text",
    ".md": "text",
    ".markdown": "text",
    ".csv": "csv",
    ".tsv": "tsv",
    ".docx": "docx",
    ".xlsx": "xlsx",
}

SMALL_TEXT_FULL_LIMIT_CHARS = 18_000
MAX_EXCERPT_CHARS_PER_FILE = 14_000
INDEX_STRIDE_LINES = 500


def detect_file_kind(filename: str) -> Optional[str]:
    ext = Path(filename or "").suffix.lower()
    return SUPPORTED_EXTENSIONS.get(ext)


def sanitize_filename(filename: str) -> str:
    base = Path(filename or "unnamed").name
    cleaned = re.sub(r"[^\w.\-\u4e00-\u9fff ]+", "_", base).strip()
    return cleaned or "unnamed"


class ParseCancelledError(RuntimeError):
    """Raised when the user cancels attachment parsing mid-stream."""


class AttachmentManager:
    """Content-addressed, chunked, cancelable attachment parser and range/query extractor."""

    def __init__(self, store_dir: Path, event_bus: EventBus):
        self.store_dir = store_dir.resolve()
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.event_bus = event_bus
        self._lock = threading.RLock()
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._active_parses: Dict[str, threading.Thread] = {}

    def blob_dir(self, sha256: str) -> Path:
        if not re.match(r"^[0-9a-f]{64}$", sha256):
            raise ValueError("Invalid sha256")
        return self.store_dir / sha256

    def raw_file_path(self, sha256: str, ext: str) -> Path:
        safe_ext = ext if ext.startswith(".") and re.match(r"^\.[a-z0-9]{1,10}$", ext.lower()) else ".bin"
        return self.blob_dir(sha256) / f"raw{safe_ext.lower()}"

    def meta_path(self, sha256: str) -> Path:
        return self.blob_dir(sha256) / "parsed_meta.json"

    def ingest_stream(
        self,
        meeting_id: str,
        filename: str,
        chunks: Iterable[bytes],
        content_type: Optional[str] = None,
        on_ready_cb=None,
    ) -> Dict[str, Any]:
        """Stream-write an uploaded file to disk in 64KiB chunks, hash by SHA-256, and start/reuse parsing."""
        safe_name = sanitize_filename(filename)
        kind = detect_file_kind(safe_name)
        ext = Path(safe_name).suffix.lower()
        att_id = new_id("att")

        if not kind:
            return {
                "id": att_id,
                "meeting_id": meeting_id,
                "filename": safe_name,
                "kind": "unsupported",
                "media_type": content_type or "application/octet-stream",
                "size_bytes": 0,
                "sha256": None,
                "status": "failed",
                "progress": 0,
                "error": f"暂不支持该文件格式（{ext or '无后缀'}）。支持 PNG/JPEG/WebP、PDF、TXT/MD、CSV/TSV、DOCX、XLSX。",
                "reused_cache": False,
                "created_at": now_iso(),
                "summary": {},
                "range_override": None,
                "pdf_render_pages": [],
            }

        # Stream to temp file while computing SHA-256 (supports >=100 MiB without RAM blowup)
        tmp_dir = self.store_dir / ".incoming"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / f"{att_id}{ext}"
        hasher = hashlib.sha256()
        total_bytes = 0
        try:
            with tmp_file.open("wb") as f:
                for chunk in chunks:
                    if not chunk:
                        continue
                    f.write(chunk)
                    hasher.update(chunk)
                    total_bytes += len(chunk)
        except Exception:
            tmp_file.unlink(missing_ok=True)
            raise

        digest = hasher.hexdigest()
        bdir = self.blob_dir(digest)
        bdir.mkdir(parents=True, exist_ok=True)
        raw_path = self.raw_file_path(digest, ext)
        if not raw_path.exists():
            tmp_file.replace(raw_path)
        else:
            tmp_file.unlink(missing_ok=True)

        mime = content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        meta_fp = self.meta_path(digest)

        # Check content-addressed parsed cache for instant reuse!
        if meta_fp.exists():
            try:
                cached = json.loads(meta_fp.read_text(encoding="utf-8"))
                if cached.get("parse_version") == 2 and cached.get("status") == "ready":
                    rec = {
                        "id": att_id,
                        "meeting_id": meeting_id,
                        "filename": safe_name,
                        "ext": ext,
                        "kind": kind,
                        "media_type": mime,
                        "size_bytes": total_bytes,
                        "sha256": digest,
                        "status": "ready",
                        "progress": 100,
                        "error": None,
                        "reused_cache": True,
                        "created_at": now_iso(),
                        "summary": cached.get("summary") or {},
                        "range_override": None,
                        "pdf_render_pages": [],
                    }
                    if on_ready_cb:
                        on_ready_cb(rec)
                    return rec
            except Exception:
                pass

        rec = {
            "id": att_id,
            "meeting_id": meeting_id,
            "filename": safe_name,
            "ext": ext,
            "kind": kind,
            "media_type": mime,
            "size_bytes": total_bytes,
            "sha256": digest,
            "status": "parsing",
            "progress": 5,
            "error": None,
            "reused_cache": False,
            "created_at": now_iso(),
            "summary": {"stage": "开始后台解析"},
            "range_override": None,
            "pdf_render_pages": [],
        }

        cancel_ev = threading.Event()
        with self._lock:
            self._cancel_flags[att_id] = cancel_ev

        def _bg_parse() -> None:
            try:
                summary = self._parse_file(
                    att_id=att_id,
                    meeting_id=meeting_id,
                    raw_path=raw_path,
                    bdir=bdir,
                    kind=kind,
                    size_bytes=total_bytes,
                    cancel_ev=cancel_ev,
                )
                atomic_write_json(meta_fp, {
                    "parse_version": 2,
                    "status": "ready",
                    "sha256": digest,
                    "kind": kind,
                    "size_bytes": total_bytes,
                    "parsed_at": now_iso(),
                    "summary": summary,
                })
                rec["status"] = "ready"
                rec["progress"] = 100
                rec["summary"] = summary
                if on_ready_cb:
                    on_ready_cb(rec)
                self.event_bus.publish(meeting_id, "attachment_progress", {
                    "meeting_id": meeting_id,
                    "attachment_id": att_id,
                    "status": "ready",
                    "progress": 100,
                    "summary": summary,
                })
            except ParseCancelledError:
                rec["status"] = "cancelled"
                rec["error"] = "解析已由用户取消"
                if on_ready_cb:
                    on_ready_cb(rec)
                self.event_bus.publish(meeting_id, "attachment_progress", {
                    "meeting_id": meeting_id,
                    "attachment_id": att_id,
                    "status": "cancelled",
                    "progress": rec["progress"],
                    "error": rec["error"],
                })
            except Exception as exc:
                rec["status"] = "failed"
                rec["error"] = f"解析失败：{exc}"
                if on_ready_cb:
                    on_ready_cb(rec)
                self.event_bus.publish(meeting_id, "attachment_progress", {
                    "meeting_id": meeting_id,
                    "attachment_id": att_id,
                    "status": "failed",
                    "progress": rec["progress"],
                    "error": rec["error"],
                })
            finally:
                with self._lock:
                    self._cancel_flags.pop(att_id, None)
                    self._active_parses.pop(att_id, None)

        th = threading.Thread(target=_bg_parse, daemon=True, name=f"parse-{att_id}")
        with self._lock:
            self._active_parses[att_id] = th
        th.start()
        return rec

    def cancel_parse(self, att_id: str) -> bool:
        with self._lock:
            ev = self._cancel_flags.get(att_id)
            if ev:
                ev.set()
                return True
        return False

    def wait_for_parse(self, att_id: str, timeout_s: float = 30.0) -> None:
        with self._lock:
            th = self._active_parses.get(att_id)
        if th:
            th.join(timeout=timeout_s)

    def _emit_progress(self, meeting_id: str, att_id: str, progress: int, stage: str) -> None:
        self.event_bus.publish(meeting_id, "attachment_progress", {
            "meeting_id": meeting_id,
            "attachment_id": att_id,
            "status": "parsing",
            "progress": progress,
            "stage": stage,
        })

    def _parse_file(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        kind: str,
        size_bytes: int,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        if cancel_ev.is_set():
            raise ParseCancelledError()

        if kind == "image":
            return self._parse_image(raw_path)
        if kind == "text":
            return self._parse_text(att_id, meeting_id, raw_path, bdir, size_bytes, cancel_ev)
        if kind in ("csv", "tsv"):
            return self._parse_csv_tsv(att_id, meeting_id, raw_path, bdir, kind, size_bytes, cancel_ev)
        if kind == "pdf":
            return self._parse_pdf(att_id, meeting_id, raw_path, bdir, cancel_ev)
        if kind == "docx":
            return self._parse_docx(att_id, meeting_id, raw_path, bdir, cancel_ev)
        if kind == "xlsx":
            return self._parse_xlsx(att_id, meeting_id, raw_path, bdir, cancel_ev)
        raise ValueError(f"Unsupported kind: {kind}")

    def _parse_image(self, raw_path: Path) -> Dict[str, Any]:
        from PIL import Image
        with Image.open(raw_path) as im:
            w, h = im.size
            fmt = im.format or raw_path.suffix.lstrip(".").upper()
            mode = im.mode
        return {
            "kind": "image",
            "width": w,
            "height": h,
            "format": fmt,
            "color_mode": mode,
            "description": f"图像 {w}×{h} ({fmt}) · 保留原色 · 将走真实视觉通道",
            "fits_full": True,
        }

    def _parse_text(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        size_bytes: int,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        line_offsets: List[int] = [0]
        headings: List[Dict[str, Any]] = []
        total_lines = 0
        total_chars = 0
        bytes_read = 0
        last_pct = 5

        with raw_path.open("rb") as f:
            while True:
                if cancel_ev.is_set():
                    raise ParseCancelledError()
                raw_line = f.readline()
                if not raw_line:
                    break
                total_lines += 1
                bytes_read += len(raw_line)
                txt = raw_line.decode("utf-8", errors="replace")
                total_chars += len(txt)
                if txt.lstrip().startswith("#") and len(headings) < 200:
                    headings.append({"line": total_lines, "title": txt.strip()[:120]})
                if total_lines % INDEX_STRIDE_LINES == 0:
                    line_offsets.append(f.tell())
                    pct = min(95, 5 + int(90 * bytes_read / max(1, size_bytes)))
                    if pct >= last_pct + 10:
                        last_pct = pct
                        self._emit_progress(meeting_id, att_id, pct, f"已索引 {total_lines} 行")

        atomic_write_json(bdir / "line_index.json", {
            "stride": INDEX_STRIDE_LINES,
            "offsets": line_offsets,
            "total_lines": total_lines,
            "headings": headings,
        })
        return {
            "kind": "text",
            "total_lines": total_lines,
            "total_chars": total_chars,
            "headings_count": len(headings),
            "headings_preview": headings[:12],
            "fits_full": total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS,
            "description": f"文本 {total_lines} 行（{total_chars:,} 字）" + (" · 可完整提交" if total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS else " · 按问题检索相关片段"),
        }

    def _parse_csv_tsv(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        kind: str,
        size_bytes: int,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        delimiter = "\t" if kind == "tsv" else ","
        offsets: List[int] = [0]
        header: List[str] = []
        total_data_rows = 0
        bytes_read = 0
        last_emit = time.monotonic()

        # Deterministic streaming full-table stats per column
        col_stats: List[Dict[str, Any]] = []

        with raw_path.open("rb") as f:
            first_raw = f.readline()
            bytes_read += len(first_raw)
            if first_raw:
                first_line = first_raw.decode("utf-8-sig", errors="replace").rstrip("\r\n")
                try:
                    header = next(csv.reader([first_line], delimiter=delimiter))
                except Exception:
                    header = first_line.split(delimiter)
                col_stats = [
                    {
                        "name": h,
                        "non_empty": 0,
                        "numeric_count": 0,
                        "sum": 0.0,
                        "min": None,
                        "max": None,
                    }
                    for h in header
                ]

            while True:
                if cancel_ev.is_set():
                    raise ParseCancelledError()
                pos_before = f.tell()
                raw_line = f.readline()
                if not raw_line:
                    break
                bytes_read += len(raw_line)
                total_data_rows += 1
                if total_data_rows % INDEX_STRIDE_LINES == 0:
                    offsets.append(pos_before)

                # Fast split for unquoted common CSV rows, fallback to csv.reader if quotes present
                decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if '"' in decoded:
                    try:
                        cols = next(csv.reader([decoded], delimiter=delimiter))
                    except Exception:
                        cols = decoded.split(delimiter)
                else:
                    cols = decoded.split(delimiter)

                for i in range(min(len(cols), len(col_stats))):
                    val = cols[i].strip()
                    if not val:
                        continue
                    cs = col_stats[i]
                    cs["non_empty"] += 1
                    try:
                        num = float(val)
                        if math.isfinite(num):
                            cs["numeric_count"] += 1
                            cs["sum"] += num
                            if cs["min"] is None or num < cs["min"]:
                                cs["min"] = num
                            if cs["max"] is None or num > cs["max"]:
                                cs["max"] = num
                    except ValueError:
                        pass

                now_t = time.monotonic()
                if total_data_rows % 25_000 == 0 or (now_t - last_emit >= 0.45):
                    last_emit = now_t
                    pct = min(96, 5 + int(91 * bytes_read / max(1, size_bytes)))
                    self._emit_progress(meeting_id, att_id, pct, f"流式索引与全量统计中：已处理 {total_data_rows:,} 行")

        finalized_stats = []
        for cs in col_stats:
            entry: Dict[str, Any] = {
                "name": cs["name"],
                "non_empty": cs["non_empty"],
                "numeric_count": cs["numeric_count"],
            }
            if cs["numeric_count"] > 0:
                entry["min"] = cs["min"]
                entry["max"] = cs["max"]
                entry["sum"] = round(cs["sum"], 6)
                entry["mean"] = round(cs["sum"] / cs["numeric_count"], 6)
            finalized_stats.append(entry)

        atomic_write_json(bdir / "csv_index.json", {
            "delimiter": delimiter,
            "header": header,
            "total_data_rows": total_data_rows,
            "total_lines": total_data_rows + (1 if header else 0),
            "stride": INDEX_STRIDE_LINES,
            "offsets": offsets,
            "full_table_stats": finalized_stats,
        })
        fits_full = size_bytes <= 24_000 and total_data_rows <= 250
        return {
            "kind": kind,
            "delimiter": delimiter,
            "columns": header,
            "column_count": len(header),
            "total_data_rows": total_data_rows,
            "total_lines": total_data_rows + (1 if header else 0),
            "fits_full": fits_full,
            "full_table_stats_ready": True,
            "description": (
                f"{kind.upper()} {total_data_rows:,} 行 × {len(header)} 列"
                + (" · 可完整提交" if fits_full else " · 已建行索引与 100% 全量统计，按问题精准检索行号")
            ),
        }

    def _parse_pdf(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        import pypdfium2 as pdfium
        from pypdfium2 import raw as pdfium_raw

        pages_data: List[Dict[str, Any]] = []
        total_chars = 0
        scanned_pages: List[int] = []
        graphic_pages: List[int] = []

        with _PDFIUM_LOCK, pdfium.PdfDocument(raw_path) as doc:
            total_pages = len(doc)
            for idx in range(total_pages):
                if cancel_ev.is_set():
                    raise ParseCancelledError()
                page = doc[idx]
                try:
                    text_page = page.get_textpage()
                    try:
                        txt = text_page.get_text_bounded().strip()
                    finally:
                        text_page.close()
                    img_count = drawing_count = 0
                    for obj in page.get_objects():
                        img_count += obj.type == pdfium_raw.FPDF_PAGEOBJ_IMAGE
                        drawing_count += obj.type == pdfium_raw.FPDF_PAGEOBJ_PATH
                finally:
                    page.close()

                char_len = len(txt)
                total_chars += char_len

                if char_len < 40 and (img_count > 0 or drawing_count > 5):
                    page_type = "scanned_or_image"
                    scanned_pages.append(idx + 1)
                elif img_count > 0 or drawing_count > 20:
                    page_type = "text_and_graphics"
                    graphic_pages.append(idx + 1)
                else:
                    page_type = "text"

                pages_data.append({
                    "page": idx + 1,
                    "page_type": page_type,
                    "char_count": char_len,
                    "image_count": img_count,
                    "drawing_count": drawing_count,
                    "text": txt,
                })
                if (idx + 1) % 5 == 0 or idx + 1 == total_pages:
                    pct = min(96, 5 + int(91 * (idx + 1) / max(1, total_pages)))
                    self._emit_progress(meeting_id, att_id, pct, f"已解析 PDF 第 {idx + 1}/{total_pages} 页")

        atomic_write_json(bdir / "pdf_pages.json", {"total_pages": total_pages, "pages": pages_data})
        fits_full = total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS and not scanned_pages
        type_parts = [f"PDF 共 {total_pages} 页"]
        if scanned_pages:
            type_parts.append(f"含疑似扫描/纯图页 {scanned_pages[:8]}（可转页图送视觉通道）")
        if graphic_pages:
            type_parts.append(f"含图文/图表页 {graphic_pages[:8]}")
        if not scanned_pages and not graphic_pages:
            type_parts.append("纯文本页")
        return {
            "kind": "pdf",
            "total_pages": total_pages,
            "total_chars": total_chars,
            "scanned_pages": scanned_pages,
            "graphic_pages": graphic_pages,
            "fits_full": fits_full,
            "description": " · ".join(type_parts),
        }

    def render_pdf_pages_to_images(self, sha256: str, pages: List[int]) -> List[Dict[str, Any]]:
        """Render requested PDF pages (1-based) to PNG images with explicit conversion provenance."""
        import pypdfium2 as pdfium

        bdir = self.blob_dir(sha256)
        raw_path = self.raw_file_path(sha256, ".pdf")
        out_dir = bdir / "rendered_pages"
        out_dir.mkdir(parents=True, exist_ok=True)
        rendered: List[Dict[str, Any]] = []
        with _PDFIUM_LOCK, pdfium.PdfDocument(raw_path) as doc:
            for pno in sorted(set(pages)):
                if pno < 1 or pno > len(doc):
                    continue
                img_path = out_dir / f"page_{pno:04d}.png"
                if not img_path.exists():
                    page = doc[pno - 1]
                    try:
                        bitmap = page.render(scale=150 / 72)
                        try:
                            bitmap.to_pil().save(img_path, format="PNG")
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                rendered.append({
                    "page": pno,
                    "path": str(img_path),
                    "source_label": f"由 PDF 第 {pno} 页渲染转页图（150 DPI）",
                })
        return rendered

    def _parse_docx(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        import docx

        d = docx.Document(str(raw_path))
        blocks: List[Dict[str, Any]] = []
        total_chars = 0
        current_section = "正文"

        for idx, para in enumerate(d.paragraphs):
            if cancel_ev.is_set():
                raise ParseCancelledError()
            txt = para.text.strip()
            if not txt:
                continue
            style = (para.style.name if para.style else "") or ""
            if "Heading" in style or "标题" in style:
                current_section = txt[:80]
            blocks.append({
                "index": len(blocks) + 1,
                "type": "heading" if ("Heading" in style or "标题" in style) else "paragraph",
                "section": current_section,
                "text": txt,
            })
            total_chars += len(txt)

        for tidx, tbl in enumerate(d.tables):
            if cancel_ev.is_set():
                raise ParseCancelledError()
            rows_txt = []
            for row in tbl.rows:
                rows_txt.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
            ttext = "\n".join(rows_txt)
            blocks.append({
                "index": len(blocks) + 1,
                "type": "table",
                "section": f"表格 {tidx + 1}",
                "text": ttext,
            })
            total_chars += len(ttext)

        atomic_write_json(bdir / "docx_blocks.json", {"blocks": blocks})
        return {
            "kind": "docx",
            "block_count": len(blocks),
            "table_count": len(d.tables),
            "total_chars": total_chars,
            "fits_full": total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS,
            "description": f"DOCX {len(blocks)} 段/表（{total_chars:,} 字）",
        }

    def _parse_xlsx(
        self,
        att_id: str,
        meeting_id: str,
        raw_path: Path,
        bdir: Path,
        cancel_ev: threading.Event,
    ) -> Dict[str, Any]:
        import openpyxl

        wb = openpyxl.load_workbook(str(raw_path), read_only=True, data_only=True)
        sheets_info: List[Dict[str, Any]] = []
        sheets_content: Dict[str, List[Dict[str, Any]]] = {}
        total_rows = 0
        total_chars = 0

        try:
            sheet_names = list(wb.sheetnames)
            for sidx, sname in enumerate(sheet_names):
                if cancel_ev.is_set():
                    raise ParseCancelledError()
                ws = wb[sname]
                rows_out: List[Dict[str, Any]] = []
                header: List[str] = []
                row_count = 0
                for rnum, row in enumerate(ws.iter_rows(values_only=True), start=1):
                    if cancel_ev.is_set():
                        raise ParseCancelledError()
                    vals = ["" if v is None else str(v) for v in row]
                    if not any(v.strip() for v in vals):
                        continue
                    row_count += 1
                    total_rows += 1
                    if not header:
                        header = vals
                    line_txt = " | ".join(vals)
                    total_chars += len(line_txt)
                    # Store up to 5000 rows per sheet directly in JSON cache; larger sheets can still be streamed
                    if len(rows_out) < 5000:
                        rows_out.append({"row": rnum, "values": vals})
                sheets_info.append({
                    "name": sname,
                    "row_count": row_count,
                    "columns": header[:40],
                })
                sheets_content[sname] = rows_out
                pct = min(96, 10 + int(85 * (sidx + 1) / max(1, len(sheet_names))))
                self._emit_progress(meeting_id, att_id, pct, f"已解析工作表 {sname}（{row_count} 行）")
        finally:
            wb.close()

        atomic_write_json(bdir / "xlsx_sheets.json", {"sheets": sheets_info, "content": sheets_content})
        return {
            "kind": "xlsx",
            "sheet_count": len(sheets_info),
            "sheets": sheets_info,
            "total_rows": total_rows,
            "total_chars": total_chars,
            "fits_full": total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS and total_rows <= 300,
            "description": f"XLSX {len(sheets_info)} 个工作表，共 {total_rows:,} 行",
        }

    # ------------------------------------------------------------------
    # Material bundle preparation (identical numbered excerpts for BOTH models)
    # ------------------------------------------------------------------

    def prepare_material_bundle(
        self,
        attachments: List[Dict[str, Any]],
        query: str,
        isolated_dir: Path,
        gpt_supports_image: bool = True,
        gemini_supports_image: bool = True,
    ) -> Dict[str, Any]:
        """Build ONE shared numbered material bundle for both models, plus isolated image paths."""
        isolated_dir.mkdir(parents=True, exist_ok=True)
        excerpts: List[str] = []
        manifest: List[Dict[str, Any]] = []
        staged_images: List[Path] = []
        warnings: List[str] = []

        ready_atts = [a for a in attachments if a.get("status") == "ready" and a.get("sha256")]
        not_ready = [a for a in attachments if a.get("status") != "ready"]
        for nr in not_ready:
            warnings.append(f"附件「{nr.get('filename')}」当前状态为 {nr.get('status')}，未包含在本次输入中。")

        for idx, att in enumerate(ready_atts, start=1):
            code = f"A{idx}"
            kind = att["kind"]
            sha = att["sha256"]
            ext = att.get("ext") or Path(att["filename"]).suffix.lower()
            raw_path = self.raw_file_path(sha, ext)
            bdir = self.blob_dir(sha)
            range_override = (att.get("range_override") or "").strip()

            if kind == "image":
                dst = isolated_dir / f"{code}_{sanitize_filename(att['filename'])}"
                shutil.copy2(raw_path, dst)
                staged_images.append(dst)
                vision_note = []
                if not gpt_supports_image:
                    vision_note.append("当前所选 GPT 型号未声明图像输入能力")
                if not gemini_supports_image:
                    vision_note.append("当前所选 Gemini 型号未声明图像输入能力")
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": "image",
                    "delivery": "visual_channel",
                    "staged_name": dst.name,
                    "scope": f"原图直传（{(att.get('summary') or {}).get('width', '?')}×{(att.get('summary') or {}).get('height', '?')}）",
                    "warnings": vision_note,
                })
                excerpts.append(
                    f"### [{code}] 图像附件：{att['filename']}\n"
                    f"- 传递方式：真实视觉通道原图（文件名 {dst.name}）\n"
                    f"- 注意：请直接基于图像像素作答，切勿依赖文件名推测。\n"
                )
                continue

            if kind in ("csv", "tsv"):
                ex_text, scope_desc, locators = self._extract_csv_bundle(
                    code=code,
                    filename=att["filename"],
                    raw_path=raw_path,
                    bdir=bdir,
                    query=query,
                    range_override=range_override,
                )
                excerpts.append(ex_text)
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": kind,
                    "delivery": "shared_excerpt",
                    "scope": scope_desc,
                    "locators": locators,
                })
                continue

            if kind == "pdf":
                ex_text, scope_desc, locators, extra_imgs = self._extract_pdf_bundle(
                    code=code,
                    filename=att["filename"],
                    sha=sha,
                    bdir=bdir,
                    query=query,
                    range_override=range_override,
                    pdf_render_pages=att.get("pdf_render_pages") or [],
                    isolated_dir=isolated_dir,
                )
                staged_images.extend(extra_imgs)
                excerpts.append(ex_text)
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": "pdf",
                    "delivery": "shared_excerpt_and_pages" if extra_imgs else "shared_excerpt",
                    "scope": scope_desc,
                    "locators": locators,
                })
                continue

            if kind == "text":
                ex_text, scope_desc, locators = self._extract_text_bundle(
                    code=code,
                    filename=att["filename"],
                    raw_path=raw_path,
                    bdir=bdir,
                    query=query,
                    range_override=range_override,
                )
                excerpts.append(ex_text)
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": "text",
                    "delivery": "shared_excerpt",
                    "scope": scope_desc,
                    "locators": locators,
                })
                continue

            if kind == "docx":
                ex_text, scope_desc, locators = self._extract_docx_bundle(
                    code=code,
                    filename=att["filename"],
                    bdir=bdir,
                    query=query,
                    range_override=range_override,
                )
                excerpts.append(ex_text)
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": "docx",
                    "delivery": "shared_excerpt",
                    "scope": scope_desc,
                    "locators": locators,
                })
                continue

            if kind == "xlsx":
                ex_text, scope_desc, locators = self._extract_xlsx_bundle(
                    code=code,
                    filename=att["filename"],
                    bdir=bdir,
                    query=query,
                    range_override=range_override,
                )
                excerpts.append(ex_text)
                manifest.append({
                    "code": code,
                    "attachment_id": att["id"],
                    "filename": att["filename"],
                    "kind": "xlsx",
                    "delivery": "shared_excerpt",
                    "scope": scope_desc,
                    "locators": locators,
                })

        return {
            "shared_text": "\n\n".join(excerpts),
            "manifest": manifest,
            "staged_images": staged_images,
            "warnings": warnings,
        }

    def _extract_query_tokens(self, query: str) -> List[str]:
        """Extract high-signal search tokens (IDs, alphanumeric codes, quoted terms, Chinese keywords)."""
        tokens: List[str] = []
        # Quoted strings first
        for m in re.findall(r'[「『"\']([^「『"\']{2,64})[」』"\']', query):
            tokens.append(m.strip())
        # Alphanumeric tokens (e.g. random markers, IDs like MK-8492A, RND_991)
        for m in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-:.]{2,64}", query):
            if m.lower() not in {"the", "and", "for", "with", "csv", "tsv", "pdf", "row", "line", "gpt", "gemini"}:
                tokens.append(m)
        # Chinese 2-6 char phrases (split on punctuation/common stopwords)
        for seg in re.findall(r"[\u4e00-\u9fff]{2,12}", query):
            if seg not in {"请帮我", "请问", "查找", "找出", "对应", "行号", "分别", "是什么", "统计", "全部", "所有", "文件", "表格"}:
                tokens.append(seg)
        # Deduplicate preserving order, prefer longer tokens
        dedup = list(dict.fromkeys(tokens))
        dedup.sort(key=len, reverse=True)
        return dedup[:16]

    def _parse_int_range(self, spec: str) -> Optional[Tuple[int, int]]:
        m = re.search(r"(\d+)\s*[-~至到:]\s*(\d+)", spec)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return (min(a, b), max(a, b))
        m2 = re.search(r"\b(\d+)\b", spec)
        if m2:
            v = int(m2.group(1))
            return (v, v)
        return None

    def _extract_csv_bundle(
        self,
        code: str,
        filename: str,
        raw_path: Path,
        bdir: Path,
        query: str,
        range_override: str,
    ) -> Tuple[str, str, List[str]]:
        idx_meta = json.loads((bdir / "csv_index.json").read_text(encoding="utf-8"))
        header = idx_meta.get("header") or []
        total_rows = int(idx_meta.get("total_data_rows") or 0)
        total_lines = int(idx_meta.get("total_lines") or 0)
        stats = idx_meta.get("full_table_stats") or []

        lines_out: List[str] = [
            f"### [{code}] 表格附件：{filename}",
            f"- 规模：表头第 1 行，数据第 2–{total_lines} 行（共 {total_rows:,} 条数据记录，{len(header)} 列）",
            f"- 列名：{', '.join(header[:30])}",
        ]
        locators: List[str] = []
        scope_parts: List[str] = []

        # 1. Small CSV -> submit completely!
        if raw_path.stat().st_size <= 24_000 and total_rows <= 250 and not range_override:
            all_lines = []
            with raw_path.open("r", encoding="utf-8-sig", errors="replace") as f:
                for lno, ln in enumerate(f, start=1):
                    all_lines.append(f"[{code}:L{lno}] {ln.rstrip()}")
            lines_out.append("- 范围：完整内容（小文件全量提交）")
            lines_out.append("```text\n" + "\n".join(all_lines) + "\n```")
            return "\n".join(lines_out), f"完整提交（1–{total_lines} 行）", [f"{code}:L1-L{total_lines}"]

        # 2. Explicit user range override
        if range_override:
            rng = self._parse_int_range(range_override)
            if rng:
                start_l, end_l = max(1, rng[0]), min(total_lines, rng[0] + 150 if rng[1] - rng[0] > 150 else rng[1])
                excerpt_rows = self._read_lines_by_number(raw_path, start_l, end_l)
                lines_out.append(f"- 用户指定范围：第 {start_l}–{end_l} 行（共 {len(excerpt_rows)} 行）")
                lines_out.append("```text\n" + "\n".join(f"[{code}:L{n}] {t}" for n, t in excerpt_rows) + "\n```")
                scope_parts.append(f"指定第 {start_l}–{end_l} 行")
                locators.append(f"{code}:L{start_l}-L{end_l}")

        # 3. Deterministic full-table statistics if query asks for aggregation/stats (or always include compact summary!)
        wants_stats = any(k in query.lower() for k in ("统计", "总计", "合计", "均值", "平均", "最大", "最小", "全表", "行数", "总数", "sum", "mean", "avg", "count", "total", "max", "min"))
        if wants_stats and stats:
            lines_out.append(f"- 本机确定性全量统计（覆盖范围：全部数据行第 2–{total_lines} 行，共 {total_rows:,} 行，100% 全表计算，非抽样）：")
            for st in stats[:20]:
                if st.get("numeric_count", 0) > 0:
                    lines_out.append(
                        f"  - 列 `{st['name']}`：非空 {st['non_empty']:,}，数值 {st['numeric_count']:,}，"
                        f"min={st['min']}，max={st['max']}，mean={st['mean']}，sum={st['sum']}"
                    )
                else:
                    lines_out.append(f"  - 列 `{st['name']}`：非空 {st['non_empty']:,}（非数值列）")
            scope_parts.append(f"全量统计(100% 覆盖 {total_rows:,} 行)")

        # 4. Full-file deterministic streaming search for query tokens (finds head, middle, AND tail accurately!)
        tokens = self._extract_query_tokens(query)
        matched_rows: List[Tuple[int, str]] = []
        if tokens:
            byte_tokens = [t.encode("utf-8").lower() for t in tokens if len(t) >= 2]
            if byte_tokens:
                matched_rows = self._scan_csv_for_tokens(raw_path, byte_tokens, max_matches=60)

        if matched_rows:
            lines_out.append(f"- 按问题全文件精准检索命中（共返回 {len(matched_rows)} 条，行号为原文件 1-based 行号，表头为第 1 行）：")
            lines_out.append("```text\n" + "\n".join(f"[{code}:L{n}] {t}" for n, t in matched_rows) + "\n```")
            scope_parts.append(f"全表检索命中 {len(matched_rows)} 行")
            for n, _ in matched_rows[:12]:
                locators.append(f"{code}:L{n}")
        elif not range_override:
            # Provide transparent head & tail preview and explicitly disclose it is a preview, NOT full data!
            head_rows = self._read_lines_by_number(raw_path, 1, min(total_lines, 16))
            tail_start = max(17, total_lines - 4)
            tail_rows = self._read_lines_by_number(raw_path, tail_start, total_lines) if tail_start <= total_lines else []
            lines_out.append(f"- 未在问题中检测到特定检索词，提供首尾结构样本（明确声明：仅展示前 {len(head_rows)} 行与末 {len(tail_rows)} 行，未覆盖中间行，如需指定行或关键词请直接提问）：")
            block = [f"[{code}:L{n}] {t}" for n, t in head_rows]
            if tail_rows:
                block.append("... [中间行已省略] ...")
                block.extend(f"[{code}:L{n}] {t}" for n, t in tail_rows)
            lines_out.append("```text\n" + "\n".join(block) + "\n```")
            scope_parts.append(f"结构样本(L1-L{len(head_rows)} & 末尾 {len(tail_rows)} 行)")
            locators.append(f"{code}:L1-L{len(head_rows)}")

        return "\n".join(lines_out), " + ".join(scope_parts) or "表结构与统计", locators

    def _scan_csv_for_tokens(
        self,
        raw_path: Path,
        byte_tokens: List[bytes],
        max_matches: int = 60,
    ) -> List[Tuple[int, str]]:
        """Fast streaming full-file scan for tokens across head, middle, and tail of >=100 MiB files."""
        # Collect up to per_token_cap matches per token so every distinct token in head/mid/tail is captured!
        per_token_cap = max(5, max_matches // max(1, len(byte_tokens)))
        counts = {t: 0 for t in byte_tokens}
        hits: Dict[int, str] = {}
        with raw_path.open("rb") as f:
            for lno, raw_line in enumerate(f, start=1):
                if lno == 1:
                    continue
                low = raw_line.lower()
                matched_any = False
                for tok in byte_tokens:
                    if counts[tok] < per_token_cap and tok in low:
                        counts[tok] += 1
                        matched_any = True
                if matched_any:
                    hits[lno] = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")[:600]
                    if len(hits) >= max_matches and all(c > 0 for c in counts.values()):
                        break
        return sorted(hits.items(), key=lambda x: x[0])

    def _read_lines_by_number(self, raw_path: Path, start_line: int, end_line: int) -> List[Tuple[int, str]]:
        rows: List[Tuple[int, str]] = []
        with raw_path.open("rb") as f:
            for lno, raw_line in enumerate(f, start=1):
                if lno < start_line:
                    continue
                if lno > end_line:
                    break
                rows.append((lno, raw_line.decode("utf-8-sig" if lno == 1 else "utf-8", errors="replace").rstrip("\r\n")[:600]))
        return rows

    def _extract_text_bundle(
        self,
        code: str,
        filename: str,
        raw_path: Path,
        bdir: Path,
        query: str,
        range_override: str,
    ) -> Tuple[str, str, List[str]]:
        idx_meta = json.loads((bdir / "line_index.json").read_text(encoding="utf-8"))
        total_lines = int(idx_meta.get("total_lines") or 0)
        full_text = raw_path.read_text(encoding="utf-8", errors="replace")
        all_lines = full_text.splitlines()

        if len(full_text) <= SMALL_TEXT_FULL_LIMIT_CHARS and not range_override:
            numbered = "\n".join(f"[{code}:L{i}] {ln}" for i, ln in enumerate(all_lines, start=1))
            return (
                f"### [{code}] 文本附件：{filename}（完整提交，共 {total_lines} 行）\n```text\n{numbered}\n```",
                f"完整提交（L1–L{total_lines}）",
                [f"{code}:L1-L{total_lines}"],
            )

        selected: List[Tuple[int, str]] = []
        locators: List[str] = []
        if range_override:
            rng = self._parse_int_range(range_override)
            if rng:
                s, e = max(1, rng[0]), min(total_lines, rng[1])
                for ln_no in range(s, min(e, s + 250) + 1):
                    selected.append((ln_no, all_lines[ln_no - 1]))
                locators.append(f"{code}:L{s}-L{min(e, s + 250)}")

        if not selected:
            tokens = [t.lower() for t in self._extract_query_tokens(query)]
            hit_lines = set()
            for i, ln in enumerate(all_lines, start=1):
                low = ln.lower()
                if any(t in low for t in tokens):
                    for ctx in range(max(1, i - 2), min(total_lines, i + 2) + 1):
                        hit_lines.add(ctx)
                if len(hit_lines) >= 160:
                    break
            if hit_lines:
                for ln_no in sorted(hit_lines):
                    selected.append((ln_no, all_lines[ln_no - 1]))
                locators.append(f"{code}:L{min(hit_lines)}-L{max(hit_lines)}")
            else:
                for ln_no in range(1, min(total_lines, 120) + 1):
                    selected.append((ln_no, all_lines[ln_no - 1]))
                locators.append(f"{code}:L1-L{min(total_lines, 120)}")

        numbered = "\n".join(f"[{code}:L{n}] {t}" for n, t in selected)[:MAX_EXCERPT_CHARS_PER_FILE]
        scope = f"片段摘录（共 {len(selected)}/{total_lines} 行）"
        return f"### [{code}] 文本附件：{filename}（{scope}）\n```text\n{numbered}\n```", scope, locators

    def _extract_pdf_bundle(
        self,
        code: str,
        filename: str,
        sha: str,
        bdir: Path,
        query: str,
        range_override: str,
        pdf_render_pages: List[int],
        isolated_dir: Path,
    ) -> Tuple[str, str, List[str], List[Path]]:
        data = json.loads((bdir / "pdf_pages.json").read_text(encoding="utf-8"))
        pages = data.get("pages") or []
        total_pages = int(data.get("total_pages") or len(pages))

        selected_pages: List[Dict[str, Any]] = []
        if range_override:
            rng = self._parse_int_range(range_override)
            if rng:
                selected_pages = [p for p in pages if rng[0] <= p["page"] <= rng[1]]

        total_chars = sum(p.get("char_count", 0) for p in pages)
        if not selected_pages:
            if total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS:
                selected_pages = pages
            else:
                tokens = [t.lower() for t in self._extract_query_tokens(query)]
                scored = []
                for p in pages:
                    low = (p.get("text") or "").lower()
                    score = sum(low.count(t) for t in tokens)
                    scored.append((score, p))
                scored.sort(key=lambda x: (-x[0], x[1]["page"]))
                picked = [p for sc, p in scored[:8] if sc > 0] or pages[:6]
                picked.sort(key=lambda x: x["page"])
                selected_pages = picked

        out = [f"### [{code}] PDF 附件：{filename}（共 {total_pages} 页）"]
        locators = []
        char_acc = 0
        for p in selected_pages:
            pno = p["page"]
            ptype_zh = {
                "text": "纯文本页",
                "text_and_graphics": "图文/图表页",
                "scanned_or_image": "扫描/纯图页（文本提取受限）",
            }.get(p.get("page_type", "text"), "普通页")
            txt = (p.get("text") or "").strip()
            if char_acc + len(txt) > MAX_EXCERPT_CHARS_PER_FILE:
                txt = txt[: max(200, MAX_EXCERPT_CHARS_PER_FILE - char_acc)] + "\n... [本页后续已截断]"
            char_acc += len(txt)
            out.append(f"#### [{code}:P{pno}] 第 {pno} 页（{ptype_zh}）\n{txt or '（无可提取纯文本，建议勾选转页图走视觉通道）'}")
            locators.append(f"{code}:P{pno}")
            if char_acc >= MAX_EXCERPT_CHARS_PER_FILE:
                break

        # Render user-selected or scanned pages if requested
        extra_imgs: List[Path] = []
        if pdf_render_pages:
            rendered = self.render_pdf_pages_to_images(sha, pdf_render_pages[:4])
            for r in rendered:
                dst = isolated_dir / f"{code}_P{r['page']}.png"
                shutil.copy2(r["path"], dst)
                extra_imgs.append(dst)
                out.append(f"- 视觉转页图：[{code}:P{r['page']}] → {dst.name}（来源：{r['source_label']}）")

        scope = f"第 {','.join(str(p['page']) for p in selected_pages)}/{total_pages} 页" + (f" + 转页图 {len(extra_imgs)} 张" if extra_imgs else "")
        return "\n\n".join(out), scope, locators, extra_imgs

    def _extract_docx_bundle(
        self,
        code: str,
        filename: str,
        bdir: Path,
        query: str,
        range_override: str,
    ) -> Tuple[str, str, List[str]]:
        blocks = (json.loads((bdir / "docx_blocks.json").read_text(encoding="utf-8"))).get("blocks") or []
        total_chars = sum(len(b.get("text") or "") for b in blocks)
        if total_chars <= SMALL_TEXT_FULL_LIMIT_CHARS and not range_override:
            picked = blocks
        elif range_override:
            rng = self._parse_int_range(range_override)
            picked = [b for b in blocks if rng and rng[0] <= b["index"] <= rng[1]] or blocks[:40]
        else:
            tokens = [t.lower() for t in self._extract_query_tokens(query)]
            picked = [b for b in blocks if any(t in (b.get("text") or "").lower() for t in tokens)][:40] or blocks[:40]

        lines = [f"### [{code}] DOCX 附件：{filename}（展示 {len(picked)}/{len(blocks)} 节）"]
        locators = []
        acc = 0
        for b in picked:
            seg = f"[{code}:S{b['index']}|{b.get('section', '正文')}] {b['text']}"
            if acc + len(seg) > MAX_EXCERPT_CHARS_PER_FILE:
                break
            lines.append(seg)
            locators.append(f"{code}:S{b['index']}")
            acc += len(seg)
        return "\n".join(lines), f"DOCX {len(picked)}/{len(blocks)} 节", locators[:12]

    def _extract_xlsx_bundle(
        self,
        code: str,
        filename: str,
        bdir: Path,
        query: str,
        range_override: str,
    ) -> Tuple[str, str, List[str]]:
        data = json.loads((bdir / "xlsx_sheets.json").read_text(encoding="utf-8"))
        sheets = data.get("sheets") or []
        content = data.get("content") or {}
        tokens = [t.lower() for t in self._extract_query_tokens(query)]

        lines = [f"### [{code}] XLSX 附件：{filename}（共 {len(sheets)} 个工作表）"]
        locators = []
        acc = 0
        for s in sheets:
            sname = s["name"]
            if range_override and sname.lower() not in range_override.lower() and not re.search(r"\d+", range_override):
                continue
            rows = content.get(sname) or []
            lines.append(f"#### 工作表：{sname}（共 {s['row_count']} 行）")
            if len(rows) <= 80 and not tokens:
                picked = rows
            else:
                picked = [r for r in rows if any(t in " ".join(r["values"]).lower() for t in tokens)][:50]
                if not picked:
                    picked = rows[:40]
            for r in picked:
                seg = f"[{code}:{sname}!R{r['row']}] " + " | ".join(r["values"])
                if acc + len(seg) > MAX_EXCERPT_CHARS_PER_FILE:
                    break
                lines.append(seg)
                locators.append(f"{code}:{sname}!R{r['row']}")
                acc += len(seg)
        return "\n".join(lines), f"XLSX {len(sheets)} 表摘录", locators[:12]

    def read_source_excerpt(self, att: Dict[str, Any], locator: str = "") -> Dict[str, Any]:
        """Allow user to click a citation locator and view the exact original lines/page/section."""
        sha = att.get("sha256")
        if not sha:
            raise FileNotFoundError("附件尚未就绪")
        kind = att.get("kind")
        bdir = self.blob_dir(sha)
        ext = att.get("ext") or Path(att["filename"]).suffix.lower()
        raw_path = self.raw_file_path(sha, ext)

        if kind in ("csv", "tsv", "text"):
            rng = self._parse_int_range(locator) if locator else None
            if rng:
                start_l = max(1, rng[0] - 3)
                end_l = rng[1] + 3
            else:
                start_l, end_l = 1, 50
            rows = self._read_lines_by_number(raw_path, start_l, min(end_l, start_l + 120))
            return {
                "filename": att["filename"],
                "locator": locator or f"L{start_l}-L{end_l}",
                "lines": [{"line": n, "text": t} for n, t in rows],
            }

        if kind == "pdf":
            pages = (json.loads((bdir / "pdf_pages.json").read_text(encoding="utf-8"))).get("pages") or []
            m = re.search(r"P(\d+)", locator, re.I)
            pno = int(m.group(1)) if m else 1
            page_obj = next((p for p in pages if p["page"] == pno), pages[0] if pages else None)
            return {
                "filename": att["filename"],
                "locator": f"P{pno}",
                "page": page_obj,
            }

        if kind == "docx":
            blocks = (json.loads((bdir / "docx_blocks.json").read_text(encoding="utf-8"))).get("blocks") or []
            m = re.search(r"S(\d+)", locator, re.I)
            idx = int(m.group(1)) if m else 1
            sub = [b for b in blocks if max(1, idx - 2) <= b["index"] <= idx + 5]
            return {"filename": att["filename"], "locator": locator or "S1", "blocks": sub}

        if kind == "xlsx":
            data = json.loads((bdir / "xlsx_sheets.json").read_text(encoding="utf-8"))
            return {"filename": att["filename"], "locator": locator, "sheets": data.get("sheets"), "preview": {k: v[:40] for k, v in (data.get("content") or {}).items()}}

        return {"filename": att["filename"], "locator": locator, "summary": att.get("summary")}
