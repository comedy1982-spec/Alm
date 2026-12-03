"""PDF -> Word (.docx) that can be edited: real headings, paragraphs, tables and pictures.

Built on the same PDF analysis as the importer (headings by numbering and font, tables with merged cells,
figures rendered from the page), so the result is a clean, restructured document — not a pixel copy of the PDF
layout. Page headers/footers, columns and exact fonts are not reproduced.
"""
from __future__ import annotations

import io
import re
from pathlib import Path

NUM = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+\S")


def convert(pdf: Path, out: Path) -> dict:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt
    import pymupdf
    from .importer import parse_any

    pdf = Path(pdf)
    try:
        src = pymupdf.open(pdf)
    except Exception as e:
        raise ValueError(f"PDF 를 열 수 없습니다 ({e})")
    if src.needs_pass:
        raise ValueError("암호가 걸린 PDF 는 변환할 수 없습니다 — 암호를 푼 뒤 다시 시도하세요")
    pages = len(src)
    chars = sum(len(p.get_text("text").strip()) for p in src)
    src.close()
    if chars < 20 * max(1, pages) and chars < 200:
        raise ValueError("글자가 들어 있지 않은 PDF 입니다 (스캔 이미지). 문자 인식(OCR)을 거친 PDF 만 변환할 수 있습니다")

    blocks = parse_any(pdf)
    d = Document()
    for name in ("Normal", "Heading 1", "Heading 2", "Heading 3", "Heading 4", "Title"):
        st = d.styles[name]
        st.font.name = "Malgun Gothic"
        st.element.rPr.rFonts.set(qn("w:eastAsia"), "Malgun Gothic")
    d.styles["Normal"].font.size = Pt(10.5)
    sec = d.sections[0]
    sec.left_margin = sec.right_margin = Cm(2.2)
    width = sec.page_width - sec.left_margin - sec.right_margin
    stats = {"pages": pages, "headings": 0, "paragraphs": 0, "tables": 0, "figures": 0, "skipped_images": 0}

    def caption(text):
        if text:
            p = d.add_paragraph(text)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for r in p.runs:
                r.font.size = Pt(9.5); r.bold = True

    for b in blocks:
        if b.kind == "heading":
            lvl = b.level or (NUM.match(b.text).group(1).count(".") + 1 if NUM.match(b.text) else 1)
            text = b.text if not b.number or b.text.lstrip().startswith(b.number) else f"{b.number} {b.text}"
            d.add_heading(text, max(1, min(4, int(lvl))))
            stats["headings"] += 1
        elif b.kind == "para":
            if not b.text.strip():
                continue
            if b.list_level >= 0:
                p = d.add_paragraph(re.sub(r"^\s*[•·▪■◦\-–*]\s+", "", b.text), style="List Bullet")
                if b.list_level > 0:
                    p.paragraph_format.left_indent = Cm(0.63 * (b.list_level + 1))
            else:
                for line in b.text.split("\n"):
                    if line.strip():
                        d.add_paragraph(line)
            stats["paragraphs"] += 1
        elif b.kind == "table" and b.grid:
            caption(b.caption)
            rows, cols = len(b.grid), max(len(r) for r in b.grid)
            t = d.add_table(rows=rows, cols=cols)
            t.style = "Table Grid"
            t.alignment = WD_TABLE_ALIGNMENT.CENTER
            for ri, row in enumerate(b.grid):
                for ci, c in enumerate(row):
                    if c.get("skip"):
                        continue
                    cell = t.cell(ri, ci)
                    rs, cs = int(c.get("rs") or 1), int(c.get("cs") or 1)
                    if rs > 1 or cs > 1:
                        cell = cell.merge(t.cell(min(rows - 1, ri + rs - 1), min(cols - 1, ci + cs - 1)))
                    cell.text = c.get("t", "")
                    for p in cell.paragraphs:
                        for r in p.runs:
                            r.font.size = Pt(9.5)
                            r.bold = ri == 0
            # column widths follow the content (a requirement column gets more room than an ID column)
            wt = [min(60, max(4, max((sum(2 if ord(ch) > 0x2E80 else 1 for ch in (r[ci].get("t", "") if ci < len(r) else ""))
                                      for r in b.grid if not (ci < len(r) and int(r[ci].get("cs") or 1) > 1)), default=4)))
                  for ci in range(cols)]
            t.autofit = False
            for ci, wgt in enumerate(wt):
                for cell in t.columns[ci].cells:
                    cell.width = int(width * wgt / sum(wt))
            d.add_paragraph()
            stats["tables"] += 1
        elif b.kind == "figure":
            done = False
            if b.image:
                try:
                    from PIL import Image
                    im = Image.open(io.BytesIO(b.image))
                    w_emu = int(im.width / (im.info.get("dpi", (96, 96))[0] or 96) * 914400)
                    buf = io.BytesIO()
                    (im.convert("RGB") if im.mode in ("P", "CMYK") else im).save(buf, "PNG")
                    buf.seek(0)
                    d.add_picture(buf, width=min(width, max(Cm(4), w_emu)))
                    d.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                    done = True
                except Exception:
                    stats["skipped_images"] += 1
            if not done and b.text:
                d.add_paragraph(f"[그림 — 글자만 추출됨] {b.text}")
            caption(b.caption)
            stats["figures"] += 1
    d.core_properties.title = pdf.stem
    d.core_properties.comments = f"Converted from {pdf.name} by ECU-ALM"
    d.save(out)
    return stats


def _rebuild_lines(block) -> list:
    """Characters of a text block regrouped by baseline and ordered left to right.

    PDFs written from justified text place words by position: space glyphs come as separate
    out-of-order pieces or not at all. Spaces are put back where the gap between characters says so.
    """
    rows = []          # [baseline, [(x0, x1, char, span)]]
    for l in block["lines"]:
        for sp in l["spans"]:
            for ch in sp.get("chars", []):
                y = ch["origin"][1]
                row = next((r for r in rows if abs(r[0] - y) < 2.5), None)
                if row is None:
                    row = [y, []]; rows.append(row)
                row[1].append((ch["bbox"][0], ch["bbox"][2], ch["c"], sp, ch["bbox"][1], ch["bbox"][3]))
    out = []
    for y, chars in sorted(rows, key=lambda r: r[0]):
        chars.sort(key=lambda c: c[0])
        chars = [c for c in chars if c[2] != " "] or chars          # spaces are re-derived from the gaps
        spans, prev_x1, cur = [], None, None
        for x0, x1, c, sp, _, _ in chars:
            key = (round(sp["size"] * 2), sp["flags"] & 18, sp["color"], "Bold" in sp["font"])
            gap = prev_x1 is not None and x0 - prev_x1 > 0.22 * sp["size"]
            wide = prev_x1 is not None and x0 - prev_x1 > 2.5 * sp["size"]
            if cur is None or cur["_k"] != key or wide:
                cur = {"text": "", "size": sp["size"], "flags": sp["flags"], "font": sp["font"], "color": sp["color"], "_k": key, "origin": (x0, y), "_c": []}
                spans.append(cur)
                if gap and len(spans) > 1 and not spans[-2]["text"].endswith(" "):
                    spans[-2]["text"] += "   " if wide else " "
            elif gap and not cur["text"].endswith(" "):
                cur["text"] += "   " if wide else " "
            cur["text"] += c; cur["_c"].append((x0, x1, c)); prev_x1 = x1
        if spans and any(s["text"].strip() for s in spans):
            out.append({"spans": spans, "bbox": (min(c[0] for c in chars), min(c[4] for c in chars), max(c[1] for c in chars), max(c[5] for c in chars))})
    return out


def _table_text(tab, data) -> list:
    """Cell texts from the regrouped lines (the library's own extraction scrambles position-set text)."""
    try:
        grid = [[c for c in row.cells] for row in tab.rows]
    except Exception:
        return []
    lines = [l for b in data["blocks"] if b["type"] == 0 for l in b["lines"]]
    out = []
    for row in grid:
        vals = []
        for cell in row:
            if not cell:
                vals.append(""); continue
            x0, y0, x1, y1 = cell
            parts = []
            for l in lines:
                cy = (l["bbox"][1] + l["bbox"][3]) / 2
                if not y0 - 1 <= cy <= y1 + 1:
                    continue
                seg, last = "", None
                for sp in l["spans"]:
                    for cx, cx1, ch in sp["_c"]:
                        if x0 - 1 <= cx < x1 - 1:
                            if last is not None and cx - last > 0.22 * sp["size"] and not seg.endswith(" "):
                                seg += " "
                            seg += ch; last = cx1
                if seg.strip():
                    parts.append(seg.strip())
            vals.append(" ".join(parts))
        out.append(vals)
    return out if any(any(v for v in r) for r in out) else []


def _area(r) -> float:
    return max(0.0, r.x1 - r.x0) * max(0.0, r.y1 - r.y0)


def _hf_key(t: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", "", t))


def convert_layout(pdf: Path, out: Path) -> dict:
    """Keep the look of the pages: page size and margins, font sizes, bold / italic / colour,
    indentation, centred and right-aligned lines, vertical gaps, tables and images in place.

    `convert` rebuilds the document structure (headings, numbering) and is the better input
    for requirement import; this one is for a Word file that should look like the PDF.
    Text is placed in reading order - text boxes and multi-column pages come out as one column.
    """
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
    import pymupdf

    pdf = Path(pdf)
    try:
        src = pymupdf.open(pdf)
    except Exception as e:
        raise ValueError(f"PDF 를 열 수 없습니다 ({e})")
    if src.needs_pass:
        raise ValueError("암호가 걸린 PDF 는 변환할 수 없습니다 — 암호를 푼 뒤 다시 시도하세요")
    if sum(len(p.get_text("text").strip()) for p in src) < 20:
        raise ValueError("글자가 들어 있지 않은 PDF 입니다 (스캔 이미지). 문자 인식(OCR)을 거친 PDF 만 변환할 수 있습니다")
    d = Document()
    for name in ("Normal",):
        st = d.styles[name]
        st.font.name = "Malgun Gothic"
        st.element.rPr.rFonts.set(qn("w:eastAsia"), "Malgun Gothic")
    d.styles["Normal"].paragraph_format.space_after = Pt(0)
    stats = {"pages": len(src), "headings": 0, "paragraphs": 0, "tables": 0, "figures": 0, "skipped_images": 0, "mode": "layout"}
    sec = d.sections[0]
    first = True
    seen = {}                                  # text near the page edge that repeats on most pages = header / footer
    for page in src:
        for b in page.get_text("blocks"):
            if b[6] == 0 and (b[3] < 0.08 * page.rect.height or b[1] > 0.92 * page.rect.height):
                k = _hf_key(b[4])
                if k:
                    seen.setdefault(k, [0, b[1] < page.rect.height / 2, b[4].strip()])[0] += 1
    repeated = {k: v for k, v in seen.items() if len(src) >= 3 and v[0] >= max(2, len(src) // 2)}
    for k, (_, is_top, text) in repeated.items():
        part = sec.header if is_top else sec.footer
        para = part.paragraphs[0] if not part.paragraphs[0].text else part.add_paragraph()
        para.text = re.sub(r"\s*\n\s*", " ", text)
        for run in para.runs:
            run.font.size = Pt(8)
    for page in src:
        W, H = page.rect.width, page.rect.height
        data = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_LIGATURES)
        for b in data["blocks"]:
            if b["type"] == 0:
                b["lines"] = _rebuild_lines(b)
        # words set with tab stops (tables of contents, label: value lines) arrive as separate blocks on one baseline
        tb_ = sorted((b for b in data["blocks"] if b["type"] == 0 and b["lines"]), key=lambda b: (round(b["lines"][0]["spans"][0]["origin"][1]), b["bbox"][0]))
        for prev, cur in zip(tb_, tb_[1:]):
            pl, cl = prev["lines"], cur["lines"]
            if (pl and cl and len(cl) == 1 and abs(pl[-1]["spans"][0]["origin"][1] - cl[0]["spans"][0]["origin"][1]) < 2.5
                    and cur["bbox"][0] >= pl[-1]["bbox"][2] - 1):
                if not pl[-1]["spans"][-1]["text"].endswith(" "):
                    pl[-1]["spans"][-1]["text"] += "  " if cur["bbox"][0] - pl[-1]["bbox"][2] > 12 else " "
                pl[-1]["spans"] += cl[0]["spans"]
                pl[-1]["bbox"] = (pl[-1]["bbox"][0], min(pl[-1]["bbox"][1], cl[0]["bbox"][1]), cl[0]["bbox"][2], max(pl[-1]["bbox"][3], cl[0]["bbox"][3]))
                prev["bbox"] = (min(prev["bbox"][0], cur["bbox"][0]), min(prev["bbox"][1], cur["bbox"][1]), max(prev["bbox"][2], cur["bbox"][2]), max(prev["bbox"][3], cur["bbox"][3]))
                cur["lines"] = []; cur["bbox"] = prev["bbox"]
                tb_[tb_.index(cur)] = prev
        try:
            tabs = list(page.find_tables().tables)
        except Exception:
            tabs = []
        tboxes = [pymupdf.Rect(t.bbox) for t in tabs]
        els = []
        figs = []          # vector drawings (block diagrams, charts) are kept as a picture of that part of the page
        try:
            for fr in page.cluster_drawings():
                fr = pymupdf.Rect(fr)
                if fr.width < 60 or fr.height < 40 or _area(fr) > 0.85 * W * H:
                    continue
                if any(_area(fr & tb) > 0.3 * min(_area(fr), _area(tb)) for tb in tboxes):
                    continue
                figs.append(fr)
        except Exception:
            figs = []
        for fr in figs:
            els.append((fr.y0, fr.x0, "figure", None, fr))
        for b in data["blocks"]:
            r = pymupdf.Rect(b["bbox"])
            if r.is_empty or any(_area(r & tb) > 0.6 * _area(r) for tb in tboxes + figs):
                continue
            if b["type"] == 0:
                txt = "".join(s["text"] for l in b["lines"] for s in l["spans"]).strip()
                if not txt or not b["lines"]:
                    continue
                if (r.y1 < 0.08 * H or r.y0 > 0.92 * H) and _hf_key(txt) in repeated:
                    continue                   # running header / footer: placed once in the section instead
                els.append((r.y0, r.x0, "text", b, r))
            elif b["type"] == 1 and b.get("image") and r.width > 12 and r.height > 12:
                els.append((r.y0, r.x0, "image", b, r))
        for t, tb in zip(tabs, tboxes):
            els.append((tb.y0, tb.x0, "table", t, tb))
        els.sort(key=lambda e: (round(e[0] / 4), e[1]))
        xs = [e[4].x0 for e in els] or [56]
        left = max(18.0, min(xs)); right = max(18.0, W - max((e[4].x1 for e in els), default=W - 56))
        top = max(18.0, min((e[4].y0 for e in els), default=56))
        if first:
            sec.page_width, sec.page_height = Pt(W), Pt(H)
            sec.left_margin, sec.right_margin, sec.top_margin, sec.bottom_margin = Pt(left), Pt(right), Pt(min(top, 90)), Pt(20)
            base_left, body_w = left, W - left - right
            first = False
            first_page = True
        new_page = not first_page
        first_page = False
        prev_bottom = top
        for y, x, kind, obj, r in els:
            gap = max(0.0, min(48.0, y - prev_bottom))
            if new_page and kind != "text":          # a page that starts with a table or picture
                bp = d.add_paragraph(); bp.paragraph_format.page_break_before = True; bp.paragraph_format.line_spacing = Pt(1)
                new_page = False
            if kind == "text":
                p = d.add_paragraph()
                pf = p.paragraph_format
                if new_page:
                    pf.page_break_before = True; new_page = False; gap = 0
                pf.space_before = Pt(round(gap, 1))
                mid = (r.x0 + r.x1) / 2
                lm, rm = r.x0 - left, (W - right) - r.x1
                if abs(mid - W / 2) < 6 and lm > 0.12 * body_w:
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                elif rm < 4 and lm > 0.4 * body_w:
                    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                elif lm > 2:
                    pf.left_indent = Pt(round(min(lm, body_w * 0.7), 1))
                lines = obj["lines"]
                big = 0.0
                tops = [l["spans"][0]["origin"][1] for l in lines]
                pitch = sorted(b - a for a, b in zip(tops, tops[1:]))[len(tops) // 2 - 1] if len(tops) > 1 else 0
                size0 = max((s["size"] for l in lines for s in l["spans"]), default=10)
                pf.line_spacing = Pt(round(pitch if size0 <= pitch <= 2.2 * size0 else 1.22 * size0, 1))
                for n, l in enumerate(lines):
                    for s in l["spans"]:
                        if not s["text"]:
                            continue
                        run = p.add_run(s["text"])
                        run.font.size = Pt(round(s["size"] * 2) / 2)
                        big = max(big, s["size"])
                        run.bold = bool(s["flags"] & 16) or "Bold" in s["font"]
                        run.italic = bool(s["flags"] & 2)
                        if s["color"]:
                            run.font.color.rgb = RGBColor((s["color"] >> 16) & 255, (s["color"] >> 8) & 255, s["color"] & 255)
                    if n < len(lines) - 1:
                        lx1 = l["bbox"][2]
                        nxt = "".join(s["text"] for s in lines[n + 1]["spans"])
                        if lx1 < r.x1 - 0.12 * r.width:
                            p.add_run().add_break()
                        elif not (p.runs and p.runs[-1].text.endswith((" ", "-"))) and not nxt.startswith(" "):
                            last = "".join(s["text"] for s in l["spans"])[-1:]
                            if last and (ord(last) < 0x2E80 or (nxt[:1] and ord(nxt[:1]) < 0x2E80)):
                                p.add_run(" ")
                stats["paragraphs"] += 1
                if big >= 13.5:
                    stats["headings"] += 1
            elif kind == "table":
                rows = _table_text(obj, data) or [[(c or "").strip() for c in row] for row in obj.extract()]
                rows = [row for row in rows if any(row)]
                if not rows:
                    continue
                if gap > 1:
                    sp = d.add_paragraph(); sp.paragraph_format.space_before = Pt(0); sp.paragraph_format.line_spacing = Pt(max(1, min(gap, 20)))
                ncol = max(len(x) for x in rows)
                t = d.add_table(rows=len(rows), cols=ncol); t.style = "Table Grid"
                # column widths and font size as on the page, so cells wrap where they did
                edges = []
                for x in sorted([c[0] for c in obj.cells if c] + [c[2] for c in obj.cells if c]):
                    if not edges or x - edges[-1] > 3:
                        edges.append(x)
                widths = [b - a for a, b in zip(edges, edges[1:])] if len(edges) == ncol + 1 else []
                sizes = sorted(sp["size"] for b in data["blocks"] if b["type"] == 0 and _area(pymupdf.Rect(b["bbox"]) & r) > 0
                               for l in b["lines"] for sp in l["spans"] if sp["text"].strip())
                fs = round((sizes[len(sizes) // 2] if sizes else 9) * 2) / 2
                if widths:
                    t.autofit = False
                    for j, w_ in enumerate(widths):
                        t.columns[j].width = Pt(w_)
                heights = []
                try:
                    heights = [max(c[3] for c in rw.cells if c) - min(c[1] for c in rw.cells if c) for rw in obj.rows if any(rw.cells)]
                except Exception:
                    pass
                for i, row in enumerate(rows):
                    if len(heights) == len(rows):
                        t.rows[i].height = Pt(max(8, heights[i] - 1))
                    for j, v in enumerate(row):
                        cell = t.cell(i, j); cell.text = v
                        cell.vertical_alignment = 1
                        if widths:
                            cell.width = Pt(widths[j])
                        for para in cell.paragraphs:
                            para.paragraph_format.line_spacing = Pt(round(fs * 1.2, 1))
                            for run in para.runs:
                                run.font.size = Pt(fs)
                stats["tables"] += 1
            else:
                try:
                    from PIL import Image
                    if kind == "figure":
                        raw = page.get_pixmap(clip=r + (-3, -3, 3, 3), dpi=160).tobytes("png")
                    else:
                        raw = obj["image"]
                        im = Image.open(io.BytesIO(raw))
                        if im.format not in ("PNG", "JPEG"):
                            buf = io.BytesIO(); im.convert("RGB").save(buf, "PNG"); raw = buf.getvalue()
                    p = d.add_paragraph(); p.paragraph_format.space_before = Pt(round(gap, 1))
                    lm = r.x0 - left
                    if abs((r.x0 + r.x1) / 2 - W / 2) < 8:
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    elif lm > 2:
                        p.paragraph_format.left_indent = Pt(round(lm, 1))
                    p.add_run().add_picture(io.BytesIO(raw), width=Pt(min(r.width, body_w)))
                    stats["figures"] += 1
                except Exception:
                    stats["skipped_images"] += 1
            prev_bottom = r.y1
    src.close()
    d.core_properties.title = pdf.stem
    d.core_properties.comments = f"Converted from {pdf.name} by ECU-ALM (layout mode)"
    d.save(out)
    return stats
