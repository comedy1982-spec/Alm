"""Original documents next to the ALM items: page images, item locations, revision-to-revision compare.

Every real import keeps a copy of the source file (.alm/sources/<import_id>/<file>). PDF files are shown as page
images; DOC/DOCX/RTF/ODT are converted to PDF with LibreOffice when it is installed, otherwise a structural HTML
rendering of the parsed blocks is used. Each item of the document is located in the original: the text of the item
*as it was in that revision* is searched character by character (whitespace-insensitive) in the page text, in
document order, using the page hint from the import (p.11 / p.26-27) — so a requirement that wraps over lines,
table cells or a page break is still highlighted as a whole. Locations are cached per import.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_cache (import_id TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, at REAL NOT NULL,
                                         PRIMARY KEY (import_id, kind));
"""
OFFICE = {".doc", ".docx", ".rtf", ".odt"}
WS = re.compile(r"[\W_]+")      # compare letters and digits only: PDFs drop or move dashes, arrows, pipes


def init(repo):
    repo.con.executescript(SCHEMA)
    repo.con.commit()


def _dir(repo, iid: str) -> Path:
    if not re.match(r"^[0-9a-f]{6,32}$", iid or ""):
        raise KeyError("잘못된 import id")
    return repo.dir / "sources" / iid


def keep_source(repo, import_id: str, path: Path) -> None:
    """Called after a real import: keep the exact file that produced this revision."""
    try:
        d = _dir(repo, import_id)
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, d / Path(path).name)
    except OSError:
        pass


def _import(repo, iid: str) -> dict:
    for i in repo.imports():
        if i["import_id"] == iid:
            return i
    raise KeyError(f"임포트 {iid} 없음")


def source_file(repo, iid: str) -> Path | None:
    d = _dir(repo, iid)
    if d.exists():
        fs = sorted(f for f in d.iterdir() if f.is_file() and not f.name.startswith("_"))
        if fs:
            return fs[0]
    p = Path(_import(repo, iid)["path"] or "")
    return p if p.is_file() else None


def attach(repo, iid: str, name: str, data: bytes) -> dict:
    _import(repo, iid)
    ext = Path(name).suffix.lower()
    if ext not in OFFICE | {".pdf"}:
        raise ValueError("PDF·DOC·DOCX·RTF·ODT 만 올릴 수 있습니다")
    d = _dir(repo, iid)
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    (d / Path(name).name).write_bytes(data)
    repo.con.execute("DELETE FROM source_cache WHERE import_id=?", (iid,))
    repo.con.commit()
    return meta(repo, iid)


def _pdf(repo, iid: str) -> Path | None:
    """PDF to display: the source itself, or a LibreOffice conversion (cached)."""
    src = source_file(repo, iid)
    if not src:
        return None
    if src.suffix.lower() == ".pdf":
        return src
    if src.suffix.lower() in OFFICE:
        d = _dir(repo, iid)
        d.mkdir(parents=True, exist_ok=True)
        out = d / "_view.pdf"
        if out.exists():
            return out
        from .assets import convert_with_soffice
        tmp = convert_with_soffice(src, "pdf", d / "_conv")
        if tmp and tmp.exists():
            shutil.move(str(tmp), out)
            shutil.rmtree(d / "_conv", ignore_errors=True)
            return out
    return None


def meta(repo, iid: str) -> dict:
    imp = _import(repo, iid)
    src = source_file(repo, iid)
    out = {"import_id": iid, "doc": imp["doc"], "rev": imp["rev"], "at": imp["at"], "file": src.name if src else "",
           "kind": "none", "pages": []}
    if not src:
        out["note"] = "원문 파일이 보관되어 있지 않습니다 (이 기능 이전에 가져온 개정). 같은 파일을 올리면 대조할 수 있습니다."
        return out
    pdf = _pdf(repo, iid)
    if pdf:
        import pymupdf as fitz
        with fitz.open(pdf) as d:
            out["pages"] = [{"w": round(p.rect.width, 1), "h": round(p.rect.height, 1)} for p in d]
        out["kind"] = "pdf"
        if src.suffix.lower() != ".pdf":
            out["note"] = f"{src.suffix.upper()[1:]} 을 PDF 로 변환해 표시합니다 (LibreOffice)."
    elif src.suffix.lower() in (".reqif", ".reqifz"):
        out["kind"] = "html"
        out["note"] = "ReqIF 는 쪽(page)이 없는 교환 형식이라 객체 구조(제목·본문·표·그림) 순서대로 표시합니다."
    else:
        out["kind"] = "html"
        out["note"] = "LibreOffice 가 없어 원문을 구조 보기(문단·표)로 표시합니다. 쪽 모양 그대로 보려면 LibreOffice 를 설치하세요."
    return out


def page_png(repo, iid: str, n: int, dpi: int = 110) -> bytes:
    dpi = max(60, min(200, int(dpi)))
    d = _dir(repo, iid) / "_pages"
    f = d / f"{n}_{dpi}.png"
    if f.exists():
        return f.read_bytes()
    pdf = _pdf(repo, iid)
    if not pdf:
        raise KeyError("PDF 원문 없음")
    import pymupdf as fitz
    with fitz.open(pdf) as doc:
        if not 0 <= n < len(doc):
            raise KeyError("페이지 없음")
        png = doc[n].get_pixmap(dpi=dpi).tobytes("png")
    d.mkdir(parents=True, exist_ok=True)
    f.write_bytes(png)
    return png


# ---------------------------------------------------------------- items as they were in a revision
def items_at(repo, iid: str, cfg: dict | None = None) -> list[dict]:
    """The document's items as they were right after import `iid` (text, image and status at that time)."""
    imp = _import(repo, iid)
    t = imp["at"] + 1e-6         # the import is recorded after all of its history rows; a later import must not leak in
    out = []
    an = None
    if cfg:
        from .classify import Analyzer
        an = Analyzer(cfg)
    for it in repo.items(doc=imp["doc"], include_deleted=True):
        if it["source_loc"] == "manual" or it["source_loc"].startswith("derived:"):
            continue
        h = repo.con.execute("SELECT version, text, attrs, status, import_id FROM history WHERE id=? AND at<=? ORDER BY version DESC LIMIT 1",
                             (it["id"], t)).fetchone()
        if not h or h["status"] == "deleted":
            continue
        changed = repo.con.execute("SELECT change FROM history WHERE id=? AND import_id=? ORDER BY version DESC LIMIT 1",
                                   (it["id"], iid)).fetchone()
        ha = json.loads(h["attrs"] or "{}")
        row = {"id": it["id"], "type": it["type"], "native_id": it["attrs"].get("native_id", ""), "text": h["text"],
               "version": h["version"], "status": h["status"], "loc": it["source_loc"], "ord": it["ord"],
               "section": it["section"], "change": changed["change"] if changed else "",
               "why": ha.get("why") or (an.explain({**it, "text": h["text"]}) + " (다시 계산)" if an else "")}
        if it["type"] in ("FIG", "TBL"):
            row.update(caption=ha.get("caption", ""), file=ha.get("file", ""), sha=ha.get("sha", ""),
                       render=ha.get("render", ""))
        if it["type"] == "TBL":
            row["grid"] = [[(c.get("t", "") if isinstance(c, dict) else str(c)) for c in r] for r in (ha.get("grid") or [])][:60]
        out.append(row)
    out.sort(key=lambda x: x["ord"])
    return out


# ---------------------------------------------------------------- locating items in the PDF
def _page_chars(page) -> tuple[str, list]:
    s, boxes = [], []
    raw = page.get_text("rawdict")
    for b in raw.get("blocks", []):
        for ln in b.get("lines", []):
            for sp in ln.get("spans", []):
                for ch in sp.get("chars", []):
                    c = ch["c"]
                    if c.strip() and not WS.fullmatch(c):
                        s.append(c); boxes.append(ch["bbox"])
    return "".join(s), boxes


def _norm(s: str) -> str:
    return WS.sub("", s or "")


def _merge(boxes: list) -> list:
    """Character boxes -> one rectangle per text line."""
    lines = []
    for x0, y0, x1, y1 in boxes:
        for L in lines:
            if abs(L[1] - y0) < 3 and abs(L[3] - y1) < 3 and x0 - L[2] < 40:
                L[0], L[2] = min(L[0], x0), max(L[2], x1); L[1], L[3] = min(L[1], y0), max(L[3], y1)
                break
        else:
            lines.append([x0, y0, x1, y1])
    return [[round(v, 1) for v in L] for L in lines]


def _hint(loc: str) -> list[int]:
    m = re.match(r"p\.(\d+)(?:-(\d+))?", loc or "")
    if not m:
        return []
    a = int(m.group(1)) - 1
    b = int(m.group(2)) - 1 if m.group(2) else a
    return list(range(a, b + 1))


CACHE = "locs6"          # bump when what locate() returns changes, so old caches are rebuilt


def _figure_regions(page) -> list[list[float]]:
    """Where pictures sit on a page: placed images and clusters of vector drawing that are not tables."""
    W, H = page.rect.width, page.rect.height
    regs = []
    try:
        for im in page.get_image_info():
            x0, y0, x1, y1 = im["bbox"]
            if x1 - x0 > 24 and y1 - y0 > 24:
                regs.append([x0, y0, x1, y1])
    except Exception:
        pass
    try:
        tabs = [list(t.bbox) for t in page.find_tables().tables]
    except Exception:
        tabs = []
    try:
        for r in page.cluster_drawings():
            x0, y0, x1, y1 = r
            if x1 - x0 < 60 or y1 - y0 < 40 or (x1 - x0) * (y1 - y0) > 0.8 * W * H:
                continue
            if any(_overlap([x0, y0, x1, y1], t) > 0.5 for t in tabs):
                continue
            regs.append([x0, y0, x1, y1])
    except Exception:
        pass
    out = []                                              # one region per picture: drop ones inside another
    for r in sorted(regs, key=lambda r: -(r[2] - r[0]) * (r[3] - r[1])):
        if not any(_overlap(r, o) > 0.7 for o in out):
            out.append(r)
    return sorted(out, key=lambda r: (round(r[1]), r[0]))


def _overlap(a, b) -> float:
    """Share of the smaller box that the two boxes have in common."""
    w = min(a[2], b[2]) - max(a[0], b[0]); h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
    return w * h / small


def _order(items: list[dict], locs: dict) -> list[str]:
    """Item ids in the order they appear in the original: by page and height where an item was found,
    and right after the item before it (in import order) where it was not."""
    keyed, last = [], (-1, -1.0, 0)
    for it in sorted(items, key=lambda x: x["ord"]):
        L = locs.get(it["id"])
        if L:
            r = L[0]["rects"][0]
            k = (L[0]["page"], r[1], r[0])
            last = k
        else:
            k = (last[0], last[1], last[2] + 0.001)
            last = k
        keyed.append((k, it["ord"], it["id"]))
    return [i for _, _, i in sorted(keyed)]


def locate(repo, iid: str, force: bool = False, cfg: dict | None = None) -> dict:
    init(repo)
    if not force:
        r = repo.con.execute("SELECT data FROM source_cache WHERE import_id=? AND kind=?", (iid, CACHE)).fetchone()
        if r:
            return json.loads(r["data"])
    items = items_at(repo, iid, cfg)
    pdf = _pdf(repo, iid)
    out = {"items": items, "locs": {}, "missing": [], "order": [i["id"] for i in items]}
    if not pdf:
        return out
    import pymupdf as fitz
    with fitz.open(pdf) as doc:
        pages = [_page_chars(p) for p in doc]
        regions = [_figure_regions(p) for p in doc]
        heights = [p.rect.height for p in doc]
        tables = _table_regions(doc)
    used = set()
    # concatenated stream so a requirement may run over a page break
    stream, owner, offs = "", [], []
    for pi, (s, bx) in enumerate(pages):
        offs.append(len(stream))
        stream += s
        owner += [(pi, b) for b in bx]
    cursor = 0
    placed = _place_tables(items, tables, heights)             # tables by their grid on the page, not by text search
    for it in items:
        if it["id"] in placed:
            out["locs"][it["id"]] = placed[it["id"]]
            k = stream.find(_norm(it.get("caption") or "")[:20], cursor) if len(_norm(it.get("caption") or "")) >= 4 else -1
            if k >= 0:                                         # the caption line belongs to the table too
                cap = _norm(it["caption"])
                bx = [b for pi, b in owner[k:k + len(cap)] if pi == owner[k][0]]
                if abs(owner[k][0] - placed[it["id"]][0]["page"]) <= 1:
                    tgt = next((L for L in out["locs"][it["id"]] if L["page"] == owner[k][0]), None)
                    box = [[round(min(b[0] for b in bx), 1), round(min(b[1] for b in bx), 1), round(max(b[2] for b in bx), 1), round(max(b[3] for b in bx), 1)]]
                    if tgt:
                        tgt["rects"] += box
                    else:
                        out["locs"][it["id"]].insert(0, {"page": owner[k][0], "rects": box})
                    cursor = k
            continue
        if it["type"] == "TBL":                                # cells are joined with " | " in the item text
            rows = [_norm(r.replace("|", "")) for r in it["text"].split("\n") if r.strip()]
            t = "".join(rows)
            head, tail = rows[0][:24], rows[-1][-14:]
        else:
            t = _norm(it["text"])
            head, tail = t[:min(24, len(t))], t[-min(14, len(t)):]
        if it["type"] == "FIG":
            continue                                           # placed below, once the text around them is known
        if len(t) < 4:
            continue
        hint = _hint(it["loc"])
        starts = []
        for p in hint:
            if p < len(offs):
                lo = offs[p]; hi = offs[p + 1] if p + 1 < len(offs) else len(stream)
                k = stream.find(head, lo, hi)
                if k >= 0:
                    starts.append(k)
        if not starts:
            k = stream.find(head, cursor)
            if k < 0:
                k = stream.find(head)
            if k >= 0:
                starts.append(k)
        if not starts and it["type"] == "HDG":                 # Word auto-numbering is not in the rendered text
            t = _norm(re.sub(r"^[\d.\s]+", "", it["text"])); head, tail = t[:24], t[-14:]
            k = stream.find(head, cursor) if head else -1
            if k >= 0:
                starts.append(k)
        if not starts:
            out["missing"].append(it["id"]); continue
        k = starts[0]
        e = stream.find(tail, k + len(head) - 1, k + int(len(t) * 1.6) + 60)
        end = e + len(tail) if e >= 0 else min(len(stream), k + len(t))
        spans = {}
        for pi, b in owner[k:end]:
            spans.setdefault(pi, []).append(b)
        nid = _norm(it["native_id"])
        if nid:                                              # table rows: highlight the ID cell too
            j = stream.rfind(nid, max(0, k - 120), k + 1)
            if j >= 0:
                for pi, b in owner[j:j + len(nid)]:
                    spans.setdefault(pi, []).append(b)
        out["locs"][it["id"]] = [{"page": pi, "rects": _merge(bx)} for pi, bx in sorted(spans.items())]
        cursor = k
    _place_figures(items, out, regions, stream, owner, heights, used)
    out["order"] = _order(items, out["locs"])
    repo.con.execute("INSERT INTO source_cache VALUES(?,?,?,?) ON CONFLICT(import_id, kind) DO UPDATE SET data=excluded.data, at=excluded.at",
                     (iid, CACHE, json.dumps(out, ensure_ascii=False), time.time()))
    repo.con.commit()
    return out


def _table_regions(doc) -> list[dict]:
    """Every table found on the pages: where it is and what its cells say."""
    out = []
    for pi, page in enumerate(doc):
        try:
            tabs = page.find_tables().tables
        except Exception:
            continue
        try:
            rules = [g["rect"] for g in page.get_drawings() if g["rect"].width > 30 or g["rect"].height > 12]
        except Exception:
            rules = []
        for t in sorted(tabs, key=lambda t: t.bbox[1]):
            try:
                cells = [_norm(c or "") for row in t.extract() for c in row]
            except Exception:
                continue
            cells = [c for c in cells if c]
            if not cells:
                continue
            x0, y0, x1, y1 = t.bbox
            # the detected box hugs the text; the drawn borders and shading show how far the table really goes
            for r in rules:
                if r.y0 >= y0 - 6 and r.y1 <= y1 + 6 and r.x1 > x0 and r.x0 < x1 and r.width < 0.98 * page.rect.width:
                    x0, x1 = min(x0, r.x0), max(x1, r.x1)
                    y0, y1 = min(y0, r.y0), max(y1, r.y1)
            out.append({"page": pi, "box": [round(v, 1) for v in (x0, y0, x1, y1)], "cells": cells, "text": "".join(cells)})
    return out


def _place_tables(items, tables, heights) -> dict:
    """Table item -> its region(s). Regions are taken in document order; a table that continues on the
    next page takes the following region too when that region holds the rest of its cells."""
    top = [0.0]
    for h in heights:
        top.append(top[-1] + h)
    out, nxt = {}, 0
    tbls = [i for i in sorted(items, key=lambda x: x["ord"]) if i["type"] == "TBL"]
    for it in tbls:
        cells = [_norm(c) for row in (it.get("grid") or []) for c in ([x.get("t", "") for x in row] if row and isinstance(row[0], dict) else row)]
        if not cells:
            cells = [_norm(c) for r in it["text"].split("\n") for c in r.split("|")]
        cells = [c for c in cells if c]
        if not cells:
            continue
        want = set(cells)

        def score(reg):            # share of the region's cells that are cells of this table
            hit = sum(1 for c in reg["cells"] if c in want or any(c in w or w in c for w in want if len(c) >= 6 and len(w) >= 6))
            return hit / len(reg["cells"])
        best = None
        for k in range(nxt, min(len(tables), nxt + 12)):         # look a little ahead: a region may belong to no item
            sc = score(tables[k])
            cover = sum(1 for c in want if c in tables[k]["text"]) / len(want)
            val = sc * 0.6 + cover * 0.4 - (k - nxt) * 0.03
            if sc >= 0.6 and (best is None or val > best[0]):
                best = (val, k)
        if best is None:
            continue
        k = best[1]
        locs = [{"page": tables[k]["page"], "rects": [tables[k]["box"]]}]
        got = set(c for c in want if c in tables[k]["text"])
        k += 1
        while k < len(tables) and len(got) < len(want):          # continued on the next page
            reg = tables[k]
            more = set(c for c in want - got if c in reg["text"])
            if reg["page"] != locs[-1]["page"] + 1 or reg["box"][1] > 0.35 * heights[reg["page"]] or score(reg) < 0.6 or len(more) < 0.5 * len(reg["cells"]):
                break
            locs.append({"page": reg["page"], "rects": [reg["box"]]}); got |= more; k += 1
        nxt = k
        out[it["id"]] = locs
    return out


def _place_figures(items, out, regions, stream, owner, heights, used) -> None:
    """Give each figure item a picture region on the pages.

    Positions are measured along the document flow (pages stacked), and figures keep their order: a figure
    only takes a region after the one the figure before it took. With a caption, the region that ends just
    before the caption wins (captions sit under pictures, also when the caption was pushed onto the next
    page); a region just after the caption comes second. Without a caption, the first free region after
    the text before the figure is taken."""
    top = [0.0]
    for h in heights:
        top.append(top[-1] + h)
    flow = lambda pg, y: top[pg] + y
    regs = [(flow(pg, r[1]), flow(pg, r[3]), pg, n, r) for pg, rs in enumerate(regions) for n, r in enumerate(rs)]
    regs.sort()
    last_fig, after = -1.0, 0.0                           # flow end of the previous figure / of the previous item
    for it in sorted(items, key=lambda x: x["ord"]):
        L = out["locs"].get(it["id"])
        if L:
            after = flow(L[-1]["page"], max(r[3] for r in L[-1]["rects"]))
        if it["type"] != "FIG":
            continue
        cap = _norm(it.get("caption") or "")
        cap_page, cap_box = None, None
        if len(cap) >= 3:
            k = stream.find(cap[:20])
            if k >= 0:
                pi = owner[k][0]
                bx = [b for p, b in owner[k:k + min(len(cap), 40)] if p == pi]
                cap_page, cap_box = pi, [min(b[0] for b in bx), min(b[1] for b in bx), max(b[2] for b in bx), max(b[3] for b in bx)]
        free = [g for g in regs if (g[2], g[3]) not in used and g[0] > last_fig - 1]
        best = None
        if cap_box:
            c0, c1 = flow(cap_page, cap_box[1]), flow(cap_page, cap_box[3])
            for g in free:
                if g[1] <= c0 + 4:                        # picture above the caption
                    d = c0 - g[1]
                elif g[0] >= c1 - 4:                      # picture below the caption
                    d = g[0] - c1 + 60
                else:
                    d = 0
                if d < 900 and (best is None or d < best[0]):
                    best = (d, g)
        else:
            nxt = [g for g in free if g[0] >= after - 4]
            if nxt:
                best = (0, nxt[0])
        if not best:
            out["missing"].append(it["id"]); continue
        _, (f0, f1, pg, n, r) = best
        used.add((pg, n))
        last_fig = f1
        L = [{"page": pg, "rects": [[round(v, 1) for v in r]]}]
        if cap_box:
            if cap_page == pg:
                L[0]["rects"].append([round(v, 1) for v in cap_box])
            else:
                L.append({"page": cap_page, "rects": [[round(v, 1) for v in cap_box]]})
        out["locs"][it["id"]] = L
        after = max(f1, flow(cap_page, cap_box[3]) if cap_box else 0)


# ---------------------------------------------------------------- structural HTML when no PDF can be made
def html(repo, iid: str, cfg: dict | None = None) -> dict:
    from .importer import parse_any
    src = source_file(repo, iid)
    if not src:
        raise KeyError("원문 없음")
    blocks = parse_any(src)
    items = items_at(repo, iid, cfg)
    by_loc = {}
    for it in items:
        base = it["loc"].split(" row")[0]
        row = re.search(r"row (\d+)", it["loc"])
        by_loc.setdefault(base, []).append((it["id"], int(row.group(1)) if row else None))
    esc = lambda s: (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    parts = []
    for b in blocks:
        ids = by_loc.get(b.loc, [])
        whole = [i for i, r in ids if r is None]
        attr = f' data-items="{" ".join(whole)}"' if whole else ""
        if b.kind == "heading":
            parts.append(f'<h{min(4, b.level + 1)} class="sh"{attr}>{esc(b.text)}</h{min(4, b.level + 1)}>')
        elif b.kind == "table":
            rows = []
            rowmap = {r: i for i, r in ids if r is not None}
            for ri, r in enumerate(b.grid):
                rid = rowmap.get(ri) or rowmap.get(ri + 1)
                cells = "".join(f'<td{" rowspan=%d" % c["rs"] if c.get("rs", 1) > 1 else ""}{" colspan=%d" % c["cs"] if c.get("cs", 1) > 1 else ""}>{esc(c["t"])}</td>'
                                for c in r if not c.get("skip"))
                rows.append(f'<tr{f" data-items={chr(34)}{rid}{chr(34)}" if rid else ""}>{cells}</tr>')
            parts.append(f'<table class="g"{attr}>{"".join(rows)}</table>')
        elif b.kind == "figure":
            parts.append(f'<div class="sfig muted">[그림] {esc(b.caption)}</div>')
        else:
            parts.append(f'<p class="sp"{attr}>{esc(b.text)}</p>')
    return {"html": "".join(parts), "items": items}


def sources_for(repo, doc: str) -> list[dict]:
    out = []
    for i in repo.imports():
        if i["doc"] != doc:
            continue
        src = source_file(repo, i["import_id"])
        out.append({"import_id": i["import_id"], "rev": i["rev"], "at": i["at"], "file": src.name if src else Path(i["path"] or "").name,
                    "available": bool(src)})
    return sorted(out, key=lambda x: x["at"], reverse=True)
