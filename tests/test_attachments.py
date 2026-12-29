"""Tests for all promised attachment formats + >=100 MiB synthetic CSV head/mid/tail & full stats."""
from __future__ import annotations

import io
import os
import time
from pathlib import Path

import docx
import openpyxl
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.attachments import AttachmentManager
from app.events import EventBus


def _chunks_from_bytes(b: bytes, chunk_size: int = 65536):
    for i in range(0, len(b), chunk_size):
        yield b[i : i + chunk_size]


def test_all_promised_small_formats(tmp_path: Path):
    bus = EventBus()
    mgr = AttachmentManager(tmp_path / "store", bus)
    iso = tmp_path / "iso"

    # 1. PNG / JPEG / WebP
    im = Image.new("RGB", (120, 80), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.rectangle([10, 10, 50, 70], fill=(37, 88, 184))
    for ext, fmt in [(".png", "PNG"), (".jpg", "JPEG"), (".webp", "WEBP")]:
        buf = io.BytesIO()
        im.save(buf, format=fmt)
        rec = mgr.ingest_stream("mtg_1", f"sample{ext}", _chunks_from_bytes(buf.getvalue()))
        mgr.wait_for_parse(rec["id"])
        assert rec["status"] == "ready"
        assert rec["kind"] == "image"

    # 2. TXT & Markdown
    md_bytes = "# 章节一\n第一行内容 ALPHA-991\n## 章节二\n第二行内容 BETA-204\n".encode("utf-8")
    rec_md = mgr.ingest_stream("mtg_1", "notes.md", _chunks_from_bytes(md_bytes))
    mgr.wait_for_parse(rec_md["id"])
    assert rec_md["status"] == "ready"
    assert rec_md["summary"]["total_lines"] == 4

    # 3. TSV
    tsv_bytes = "id\tvalue\n1\t10.5\n2\t20.5\n".encode("utf-8")
    rec_tsv = mgr.ingest_stream("mtg_1", "mini.tsv", _chunks_from_bytes(tsv_bytes))
    mgr.wait_for_parse(rec_tsv["id"])
    assert rec_tsv["status"] == "ready"
    assert rec_tsv["summary"]["total_data_rows"] == 2

    # 4. PDF (page 1 text, page 2 pure graphic/scanned)
    pdf_path = tmp_path / "sample.pdf"
    doc = canvas.Canvas(str(pdf_path))
    doc.drawString(72, 72, "Page One Marker PDF-TOK-771")
    doc.showPage()
    doc.drawImage(ImageReader(im), 50, 50, width=200, height=130)
    doc.save()

    rec_pdf = mgr.ingest_stream("mtg_1", "sample.pdf", _chunks_from_bytes(pdf_path.read_bytes()))
    mgr.wait_for_parse(rec_pdf["id"])
    assert rec_pdf["status"] == "ready"
    assert rec_pdf["summary"]["total_pages"] == 2
    assert 2 in rec_pdf["summary"]["scanned_pages"]

    # Render scanned page to image with provenance label
    rendered = mgr.render_pdf_pages_to_images(rec_pdf["sha256"], [2])
    assert len(rendered) == 1
    assert "PDF 第 2 页" in rendered[0]["source_label"]

    # 5. DOCX
    docx_path = tmp_path / "sample.docx"
    wdoc = docx.Document()
    wdoc.add_heading("标题一", level=1)
    wdoc.add_paragraph("正文内容 DOCX-KEY-512")
    tbl = wdoc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "列A"
    tbl.cell(0, 1).text = "列B"
    tbl.cell(1, 0).text = "值1"
    tbl.cell(1, 1).text = "值2"
    wdoc.save(str(docx_path))

    rec_docx = mgr.ingest_stream("mtg_1", "sample.docx", _chunks_from_bytes(docx_path.read_bytes()))
    mgr.wait_for_parse(rec_docx["id"])
    assert rec_docx["status"] == "ready"

    # 6. XLSX
    xlsx_path = tmp_path / "sample.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "指标表"
    ws.append(["项目", "数值"])
    ws.append(["XLSX-KEY-883", 42])
    wb.save(str(xlsx_path))

    rec_xlsx = mgr.ingest_stream("mtg_1", "sample.xlsx", _chunks_from_bytes(xlsx_path.read_bytes()))
    mgr.wait_for_parse(rec_xlsx["id"])
    assert rec_xlsx["status"] == "ready"

    # Prepare unified bundle and check all non-image excerpts appear with source codes
    bundle = mgr.prepare_material_bundle(
        [rec_md, rec_tsv, rec_pdf, rec_docx, rec_xlsx],
        query="查找 ALPHA-991 PDF-TOK-771 DOCX-KEY-512 XLSX-KEY-883",
        isolated_dir=iso,
    )
    txt = bundle["shared_text"]
    assert "ALPHA-991" in txt
    assert "PDF-TOK-771" in txt
    assert "DOCX-KEY-512" in txt
    assert "XLSX-KEY-883" in txt

    # Source back-lookup works
    src_md = mgr.read_source_excerpt(rec_md, "A1:L2")
    assert any("ALPHA-991" in ln["text"] for ln in src_md["lines"])


def test_large_100mib_synthetic_csv_head_mid_tail_and_reuse(tmp_path: Path):
    """Generates a real >=100 MiB synthetic CSV, tests streaming parse, head/mid/tail lookup, full stats, and cache reuse."""
    bus = EventBus()
    mgr = AttachmentManager(tmp_path / "store", bus)

    # Create >=102 MiB CSV with known head, middle, and tail random markers
    head_marker = "MK_HEAD_7391K"
    mid_marker = "MK_MID_4820Q"
    tail_marker = "MK_TAIL_9156Z"

    row_template = "row_{i:07d},cat_{c},12.50,payload_data_padding_0123456789abcdefghijklmnopqrstuvwxyz_abcdefghij\n"
    # ~93 bytes/row -> 1,160,000 rows ≈ 102.9 MiB (>= 100 MiB)
    total_rows = 1_160_000
    head_idx = 15
    mid_idx = total_rows // 2
    tail_idx = total_rows - 10

    def _csv_generator():
        yield b"row_id,category,score,note\n"
        buf = []
        for i in range(1, total_rows + 1):
            if i == head_idx:
                buf.append(f"row_{i:07d},cat_h,99.50,{head_marker}_padding_0123456789abcdefghijklmnopqrstuvwxyz\n")
            elif i == mid_idx:
                buf.append(f"row_{i:07d},cat_m,50.25,{mid_marker}_padding_0123456789abcdefghijklmnopqrstuvwxyz\n")
            elif i == tail_idx:
                buf.append(f"row_{i:07d},cat_t,10.75,{tail_marker}_padding_0123456789abcdefghijklmnopqrstuvwxyz\n")
            else:
                buf.append(row_template.format(i=i, c=i % 5))
            if len(buf) >= 2000:
                yield "".join(buf).encode("utf-8")
                buf.clear()
        if buf:
            yield "".join(buf).encode("utf-8")

    rec = mgr.ingest_stream("mtg_big", "synthetic_105mb.csv", _csv_generator())
    assert rec["size_bytes"] >= 100 * 1024 * 1024, f"Expected >=100 MiB, got {rec['size_bytes']}"
    mgr.wait_for_parse(rec["id"], timeout_s=120.0)
    assert rec["status"] == "ready", f"Failed: {rec}"
    assert rec["summary"]["total_data_rows"] == total_rows

    # Test head/mid/tail exact line number retrieval (1-based line = data_row + 1 for header)
    bundle = mgr.prepare_material_bundle(
        [rec],
        query=f"请精准找出 {head_marker}、{mid_marker} 和 {tail_marker} 所在的行号，并给出全表 score 统计",
        isolated_dir=tmp_path / "iso_big",
    )
    txt = bundle["shared_text"]
    assert f"[A1:L{head_idx + 1}]" in txt and head_marker in txt
    assert f"[A1:L{mid_idx + 1}]" in txt and mid_marker in txt
    assert f"[A1:L{tail_idx + 1}]" in txt and tail_marker in txt
    assert "100% 全表计算" in txt
    assert f"{total_rows:,}" in txt

    # Test SHA-256 fingerprint reuse on re-upload (instant!)
    raw_path = mgr.raw_file_path(rec["sha256"], ".csv")
    t0 = time.monotonic()

    def _reread():
        with raw_path.open("rb") as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    break
                yield b

    rec2 = mgr.ingest_stream("mtg_big2", "copy_of_big.csv", _reread())
    elapsed_reuse = time.monotonic() - t0
    assert rec2["reused_cache"] is True
    assert rec2["status"] == "ready"
    assert elapsed_reuse < 5.0
