"""Import pipeline: parse → build candidate items → (optional AI refine) → match against the
previous revision → assign stable IDs → write items, history and suspect flags."""
from __future__ import annotations

import difflib
import hashlib
import re
import tempfile
import time
import uuid
from pathlib import Path

from .assets import convert_with_soffice, save_asset
from .blocks import Block
from .classify import Analyzer, quantities
from .db import Repo

REQ_TYPES = {"CRS", "SYS2", "SWE1", "HSI", "HWE1"}
META_RE = re.compile(r"^\s*(ASIL\s+\S+\s*·\s*)?(검증|근거|비고)\s*[:：]")


# ---------------------------------------------------------------- parsing
_OWN_ID_SPLIT = re.compile(r"\s*(?=\[[A-Z][A-Z0-9]{1,10}(?:[-_][A-Z0-9]{1,10}){0,3}[-_]\d{1,6}\])")


def parse_any(path: Path) -> list[Block]:
    return _normalize_blocks(_parse_raw(path))


def _normalize_blocks(blocks: list[Block]) -> list[Block]:
    """Repairs that PDF extraction typically needs (harmless for DOCX):
    * a paragraph that swallowed the next bracketed requirement ("검증: HIL[REQ-X-002] ...") is split
      so each "[ID] ..." statement is its own block;
    * empty leading table rows (a header lost at a page edge) are dropped so the header is found."""
    out: list[Block] = []
    for b in blocks:
        if b.kind == "para" and b.text and not b.meta:
            parts = [p for p in _OWN_ID_SPLIT.split(b.text) if p.strip()]
            if len(parts) > 1:
                for p in parts:
                    nb = Block(kind="para", text=p.strip(), loc=b.loc, style=b.style, list_level=b.list_level)
                    out.append(nb)
                continue
        if b.kind == "table" and b.grid:
            while len(b.grid) > 2 and all(not (c.get("t") or "").strip() for c in b.grid[0]):
                b.grid = b.grid[1:]
            _restore_lost_header(b)
        out.append(b)
    return out


_ID_CELL = re.compile(r"^[A-Z][A-Z0-9]{1,10}(?:[-_][A-Z0-9]{1,10}){0,3}[-_]\d{1,6}$")


def _restore_lost_header(b: Block) -> None:
    """A requirement table whose header row was lost (page break in a PDF) starts directly with data
    rows "REQ-X-001 | 문장 | ...". Put a synthetic header back so the table is still read row by row."""
    rows = [r for r in b.grid if any((c.get("t") or "").strip() for c in r)]
    if len(rows) < 2 or not _ID_CELL.match((b.grid[0][0].get("t") or "").strip()):
        return
    idlike = sum(1 for r in rows if _ID_CELL.match((r[0].get("t") or "").strip()))
    if idlike < 0.6 * len(rows):
        return
    ncol = len(b.grid[0])
    lens = [sum(len((r[k].get("t") or "")) for r in rows if k < len(r)) for k in range(ncol)]
    text_col = max(range(1, ncol), key=lambda k: lens[k]) if ncol > 1 else 0
    names = ["ID"] + [f"열{k + 1}" for k in range(1, ncol)]
    names[text_col] = "요구사항"
    b.grid = [[{"t": n, "rs": 1, "cs": 1} for n in names]] + b.grid


def _parse_raw(path: Path) -> list[Block]:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        from .parse_docx import parse_docx
        return parse_docx(path)
    if suffix == ".pdf":
        from .parse_pdf import parse_pdf
        return parse_pdf(path)
    if suffix in (".doc", ".rtf", ".odt", ".docm", ".dotx", ".dot"):
        with tempfile.TemporaryDirectory() as td:
            out = convert_with_soffice(path, "docx:MS Word 2007 XML", Path(td))
            if not out:
                raise RuntimeError(f"{path.name}: LibreOffice(soffice)로 DOCX 변환 실패")
            from .parse_docx import parse_docx
            return parse_docx(out)
    if suffix in (".md", ".txt"):
        return _parse_text(path.read_text(encoding="utf-8"))
    if suffix in (".reqif", ".reqifz"):
        from .reqif import to_blocks
        return to_blocks(path)
    raise RuntimeError(f"지원하지 않는 형식: {suffix} (docx, pdf, doc, rtf, odt, md, txt, reqif, reqifz)")


def _parse_text(src: str) -> list[Block]:
    blocks, buf = [], []
    for i, line in enumerate(src.splitlines()):
        m = re.match(r"^(#{1,6})\s+(?:(\d+(?:\.\d+)*)\.?\s+)?(.*)", line)
        if m:
            if buf:
                blocks.append(Block(kind="para", text=" ".join(buf), loc=f"line {i}")); buf = []
            lvl = len(m.group(1))
            blocks.append(Block(kind="heading", text=m.group(3), number=m.group(2) or "", level=lvl, loc=f"line {i + 1}"))
        elif not line.strip():
            if buf:
                blocks.append(Block(kind="para", text=" ".join(buf), loc=f"line {i}")); buf = []
        else:
            buf.append(line.strip())
    if buf:
        blocks.append(Block(kind="para", text=" ".join(buf), loc="end"))
    return blocks


# ---------------------------------------------------------------- helpers
def normalize(s: str) -> str:
    s = s.lower()
    s = re.sub(r"[\s ]+", " ", s)
    s = re.sub(r"[^\w가-힣%.°µμ ]", "", s)
    return s.strip()


def fingerprint(s: str) -> str:
    return hashlib.sha1(normalize(s).encode("utf-8")).hexdigest()[:16]


def bigrams(s: str) -> set:
    s = normalize(s).replace(" ", "")
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, normalize(a), normalize(b), autojunk=False).ratio()


def _header_row(grid) -> list[str]:
    return [c["t"].strip().lower() for c in grid[0]] if grid else []


def _col_index(headers: list[str], words: list[str]) -> int:
    for i, h in enumerate(headers):
        hc = h.replace("\n", " ")
        for w in words:
            if hc == w or hc.startswith(w + " ") or w in hc.split() or (len(w) > 2 and w in hc):
                return i
    return -1


def table_kind(grid, cfg, an: "Analyzer | None" = None) -> str:
    if len(grid) < 2:
        return "plain"
    headers = _header_row(grid)
    ci = _col_index(headers, cfg["req_table_headers"])
    if ci >= 0:
        # a requirement table only when most rows of that column read like requirements
        rows = [r[ci]["t"] for r in grid[1:] if ci < len(r) and r[ci]["t"].strip()]
        if an is None or (rows and sum(1 for t in rows if an.is_requirement(t)) >= max(1, len(rows) * 0.5)):
            return "requirements"
    pins = sum(1 for h in headers if any(w in h for w in cfg["pin_table_headers"]))
    if pins >= 2:
        return "pinmap"
    return "plain"


def table_text(grid) -> str:
    return "\n".join(" | ".join(c["t"] for c in row) for row in grid)


# ---------------------------------------------------------------- candidates
def _tag(c: dict, b: Block) -> None:
    """Carry a structured source's object identity (ReqIF) onto a heading / table / figure item."""
    for k in ("reqif_id", "reqif_parent", "reqif_type", "native_id"):
        if b.meta.get(k) and not (k == "native_id" and c["kind"] != "req"):
            c["attrs"][k] = b.meta[k]
    if b.meta.get("fields"):
        c["attrs"].setdefault("fields", b.meta["fields"])


def build_candidates(blocks: list[Block], cfg: dict, mode: str, repo: Repo, doc: str) -> list[dict]:
    an = Analyzer(cfg)
    cands: list[dict] = []
    path: list[tuple[int, str]] = []   # heading stack (level, "3.2 Title")

    def section() -> str:
        return path[-1][1] if path else ""

    def section_path() -> str:
        return " > ".join(p[1] for p in path)

    def req_item(text: str, loc: str, extra_attrs: dict | None = None, forced_type: str | None = None) -> dict:
        nid = an.native_id(text)
        body = an.strip_native_id(text, nid)
        if forced_type:
            typ, conf = forced_type, 1.0
            lv = ""
        elif mode == "crs":
            typ, conf = "CRS", 1.0
            lv = "고객 문서(CRS)로 가져옴 → 고객 요구사항"
        elif mode in ("sys2", "swe1"):
            typ, conf = mode.upper(), 1.0
            lv = f"{mode.upper()} 문서로 가져옴"
        else:
            typ, conf = an.level(body, section_path())
            lv = an.level_reason(body, section_path())
        attrs = {"level_confidence": conf, "quantities": quantities(body)}
        why = (extra_attrs or {}).pop("_why", None) or an.requirement_reason(body)[1]
        attrs["why"] = why + (f" · {lv}" if lv else "")
        if nid:
            attrs["native_id"] = nid
        if extra_attrs:
            attrs.update(extra_attrs)
        dom = "HSI" if typ == "HSI" else an.domain(body, section(), nid)
        return {"kind": "req", "type": typ, "domain": dom, "title": body[:80], "text": body,
                "attrs": attrs, "lint": an.lint(body, typ), "section": section_path(), "source_loc": loc}

    for b in blocks:
        if b.kind == "heading":
            while path and path[-1][0] >= b.level:
                path.pop()
            label = f"{b.number} {b.text}".strip()
            path.append((b.level, label))
            cands.append({"kind": "hdg", "type": "HDG", "domain": "GEN", "title": b.text, "text": label,
                          "attrs": {"level": b.level, "number": b.number, "why": f"{b.level}단계 제목"}, "section": section_path(),
                          "source_loc": b.loc})
            _tag(cands[-1], b)
        elif b.kind == "para" and b.meta.get("reqif"):
            # one ReqIF object = one item: never split, the exchange file decides what a requirement is
            m = b.meta
            kind = "info" if mode == "info" else (m.get("reqif_kind") or ("req" if an.is_requirement(b.text) else "info"))
            rwhy = ("정보 문서로 가져옴" if mode == "info" else
                    f"ReqIF 객체 유형 '{m.get('reqif_type') or m.get('reqif_kind')}'" if m.get("reqif_kind") else
                    an.requirement_reason(b.text)[1]) + " · ReqIF 객체 1개 = 항목 1개 (나누지 않음)"
            extra = {k: m[k] for k in ("reqif_id", "reqif_type", "reqif_category", "reqif_name", "reqif_supplier",
                                       "asil", "verification_method", "refs") if m.get(k)}
            extra["fields"] = dict(m.get("fields") or {})
            if kind == "req":
                it = req_item(b.text, b.loc, {**extra, "_why": rwhy})
            else:
                it = {"kind": "info", "type": "INFO", "domain": "GEN", "title": b.text[:80], "text": b.text,
                      "attrs": {**extra, "why": rwhy}, "section": section_path(), "source_loc": b.loc}
            if m.get("native_id"):
                it["attrs"]["native_id"] = m["native_id"]
            cands.append(it)
        elif b.kind == "para":
            meta = META_RE.match(b.text) if mode != "info" else None
            last_req = next((c for c in reversed(cands[-3:]) if c["kind"] == "req"), None)
            if meta and last_req is not None:
                # "ASIL B · 검증: HIL · 근거: REQ-PWR-009" style line right after a requirement
                a = last_req["attrs"]
                for key, val in re.findall(r"(ASIL|검증|근거|비고)\s*[:：]?\s*([^·]+)", b.text):
                    val = val.strip()
                    if key == "ASIL":
                        a["asil"] = val.split()[0]
                    elif key == "검증":
                        a["verification_method"] = val
                    elif key == "근거":
                        a["rationale"] = val
                    else:
                        a["note"] = val
                refs = [r for r in an.native_re.findall(b.text) if r != a.get("native_id")]
                if refs:
                    a["refs"] = sorted(set(a.get("refs", []) + refs))
                cands.append({"kind": "info", "type": "INFO", "domain": "GEN", "title": b.text[:80], "text": b.text,
                              "attrs": {"meta_of": True, "why": f"바로 앞 요구사항({a.get('native_id') or '직전 항목'})의 속성 줄 (ASIL·검증·근거) → 그 요구사항에 반영"},
                              "section": section_path(), "source_loc": b.loc})
                continue
            if mode != "info" and an.is_requirement(b.text):
                parts = an.split_atomic(b.text)
                for n, part in enumerate(parts, 1):
                    split = f" · 한 문단에 의무 문장이 {len(parts)}개라 나눔 ({n}/{len(parts)})" if len(parts) > 1 else ""
                    ok, r = an.requirement_reason(part)
                    if ok:
                        cands.append(req_item(part, b.loc, {"_why": r + split}))
                    else:
                        cands.append({"kind": "info", "type": "INFO", "domain": "GEN", "title": part[:80],
                                      "text": part, "attrs": {"why": r + split}, "section": section_path(), "source_loc": b.loc})
            else:
                at = {"list_level": b.list_level} if b.list_level >= 0 else {}
                at["why"] = "정보 문서로 가져옴" if mode == "info" else an.requirement_reason(b.text)[1]
                cands.append({"kind": "info", "type": "INFO", "domain": "GEN", "title": b.text[:80], "text": b.text,
                              "attrs": at, "section": section_path(), "source_loc": b.loc})
        elif b.kind == "table":
            kind = table_kind(b.grid, cfg, an) if mode != "info" else "plain"
            headers_raw = [c["t"] for c in b.grid[0]] if b.grid else []
            if kind == "requirements":
                headers = _header_row(b.grid)
                ci_text = _col_index(headers, cfg["req_table_headers"])
                ci_id = _col_index(headers, cfg["id_table_headers"])
                for r_i, row in enumerate(b.grid[1:], start=2):
                    vals = [c["t"] for c in row]
                    text = vals[ci_text].strip() if ci_text < len(vals) else ""
                    if not text or all(c.get("skip") for c in row) or not an.is_requirement(text):
                        continue
                    fields = {headers_raw[k]: v for k, v in enumerate(vals) if k not in (ci_text, ci_id) and v and k < len(headers_raw)}
                    extra = {"fields": fields, "table_caption": b.caption, "table_row": r_i,
                             "_why": f"요구사항 표의 {r_i}행 ('{headers[ci_text] if ci_text < len(headers) else '요구'}' 열) · " + an.requirement_reason(text)[1]}
                    it = req_item(text, f"{b.loc} row {r_i}", extra)
                    if ci_id >= 0 and vals[ci_id].strip():
                        it["attrs"]["native_id"] = vals[ci_id].strip()
                    cands.append(it)
            else:
                twhy = {"pinmap": "핀 배치 표 → 행마다 HSI 항목도 만듦",
                        "plain": "일반 표 — 머리행에 요구사항·ID 열이 없어 요구사항 표로 보지 않음"}.get(kind, f"표 ({kind})")
                tid = {"kind": "tbl", "type": "TBL", "domain": "GEN", "title": b.caption or "표",
                       "text": table_text(b.grid), "attrs": {"grid": b.grid, "caption": b.caption, "table_kind": kind, "why": twhy},
                       "section": section_path(), "source_loc": b.loc}
                cands.append(tid)
                _tag(tid, b)
                if kind == "pinmap":
                    for r_i, row in enumerate(b.grid[1:], start=2):
                        vals = [c["t"] for c in row]
                        if not any(vals):
                            continue
                        fields = {headers_raw[k]: v for k, v in enumerate(vals) if v and k < len(headers_raw)}
                        text = " / ".join(f"{k}: {v}" for k, v in fields.items())
                        it = req_item(text, f"{b.loc} row {r_i}",
                                      {"fields": fields, "table_caption": b.caption, "table_row": r_i,
                                       "_why": f"핀 배치 표의 {r_i}행 → HW/SW 인터페이스(HSI)"}, forced_type="HSI")
                        it["lint"] = []
                        it["attrs"].pop("native_id", None)
                        cands.append(it)
        elif b.kind == "figure":
            attrs = {"caption": b.caption, "labels": b.text, "render": b.style,
                     "why": {"chart": "차트 — 데이터가 내용", "smartart": "SmartArt 도형 — 안의 글자도 내용",
                             "vector-shapes": "도형 그림 — 안의 글자도 내용"}.get(b.style, "그림 — 이미지가 바뀌면 변경으로 봄")}
            text = b.caption or ""
            if b.image:
                attrs.update(save_asset(repo.assets, b.image, b.image_ext))
                fp_src = attrs["sha"]
            else:
                attrs["missing_image"] = True
                fp_src = b.text or b.caption
            if b.meta.get("chart"):
                # a native chart: its data is the content (the SVG is only our drawing of it)
                from .charts import data_text, grid as chart_grid
                ch = b.meta["chart"]
                attrs.update(chart=ch, grid=chart_grid(ch), render="chart")
                text = (text + "\n" + data_text(ch)).strip()
                fp_src = data_text(ch)
            elif b.text and b.style in ("smartart", "vector-shapes"):
                text = (text + "\n" + b.text).strip()
            cands.append({"kind": "fig", "type": "FIG", "domain": "GEN", "title": b.caption or "그림",
                          "text": text, "attrs": attrs, "section": section_path(),
                          "source_loc": b.loc, "fp_src": fp_src})
            _tag(cands[-1], b)
    for i, c in enumerate(cands):
        c["ord"] = (i + 1) * 10
        c["doc"] = doc
        c["fingerprint"] = fingerprint(c.pop("fp_src", None) or c["text"])
    return cands


# ---------------------------------------------------------------- matching
def match(cands: list[dict], olds: list[dict], threshold: float) -> dict[int, str]:
    """Map candidate index -> existing item id. Matching never crosses kinds."""
    kind_of = {"HDG": "hdg", "INFO": "info", "TBL": "tbl", "FIG": "fig"}
    result: dict[int, str] = {}
    used: set[str] = set()
    by_kind: dict[str, list[dict]] = {}
    for o in olds:
        by_kind.setdefault(kind_of.get(o["type"], "req"), []).append(o)

    # 0) object identity of a structured exchange file (ReqIF IDENTIFIER) — also restores withdrawn objects
    for i, c in enumerate(cands):
        rid = c["attrs"].get("reqif_id")
        if not rid:
            continue
        for o in sorted(by_kind.get(c["kind"], []), key=lambda o: o["status"] == "deleted"):
            if o["id"] not in used and o["attrs"].get("reqif_id") == rid:
                result[i] = o["id"]; used.add(o["id"]); break
    # 1) native IDs from the customer document
    for i, c in enumerate(cands):
        if i in result:
            continue
        nid = c["attrs"].get("native_id")
        if not nid:
            continue
        for o in by_kind.get(c["kind"], []):
            if o["id"] not in used and o["attrs"].get("native_id") == nid and o["status"] != "deleted":
                result[i] = o["id"]; used.add(o["id"]); break
    # 2) identical content (also restores items deleted in an earlier revision)
    for i, c in enumerate(cands):
        if i in result:
            continue
        for o in sorted(by_kind.get(c["kind"], []), key=lambda o: o["status"] == "deleted"):
            if o["id"] not in used and o["fingerprint"] == c["fingerprint"]:
                result[i] = o["id"]; used.add(o["id"]); break
    # 3) similar content: score all pairs on bigram Jaccard, verify top candidates with difflib
    pairs = []
    for i, c in enumerate(cands):
        if i in result or c["kind"] in ("fig",):
            continue
        cb = bigrams(c["text"])
        scored = []
        for o in by_kind.get(c["kind"], []):
            if o["id"] in used or o["status"] == "deleted":
                continue
            ob = bigrams(o["text"])
            j = len(cb & ob) / max(1, len(cb | ob))
            if j > 0.3:
                scored.append((j, o))
        scored.sort(key=lambda x: -x[0])
        for _, o in scored[:3]:
            s = similarity(c["text"], o["text"])
            if c["section"] and c["section"] == o["section"]:
                s += 0.05
            if s >= threshold:
                pairs.append((s, i, o["id"]))
    for s, i, oid in sorted(pairs, key=lambda p: -p[0]):
        if i not in result and oid not in used:
            result[i] = oid; used.add(oid)
    # 4) figures: same caption in the same section counts as the same figure with a new image
    for i, c in enumerate(cands):
        if i in result or c["kind"] != "fig" or not c["attrs"].get("caption"):
            continue
        for o in by_kind.get("fig", []):
            if o["id"] not in used and o["status"] != "deleted" and o["attrs"].get("caption") == c["attrs"]["caption"]:
                result[i] = o["id"]; used.add(o["id"]); break
    # 5) uncaptioned pictures: the same requirement's picture, else the k-th unmatched picture of the same section
    owner_of = {}
    for i, c in enumerate(cands):
        if c["kind"] == "req" and i in result:
            owner_of.setdefault(c["source_loc"], result[i])
    old_owner = {}
    for o in olds:
        if o["type"] not in kind_of:
            old_owner.setdefault(o["source_loc"], o["id"])
    by_loc_old = {}
    for o in by_kind.get("fig", []):
        if o["status"] != "deleted":
            by_loc_old.setdefault(old_owner.get(o["source_loc"]), []).append(o)
    left: dict = {}
    for i, c in enumerate(cands):
        if i in result or c["kind"] != "fig":
            continue
        own = owner_of.get(c["source_loc"])
        hit = next((o for o in by_loc_old.get(own, []) if own and o["id"] not in used), None)
        if hit:
            result[i] = hit["id"]; used.add(hit["id"]); continue
        left.setdefault(c["section"], []).append(i)
    for sec, idx in left.items():
        olds_here = [o for o in by_kind.get("fig", []) if o["id"] not in used and o["status"] != "deleted"
                     and o["section"] == sec and not o["attrs"].get("caption")]
        for i, o in zip([i for i in idx if not cands[i]["attrs"].get("caption")], olds_here):
            result[i] = o["id"]; used.add(o["id"])
    return result


# ---------------------------------------------------------------- figures / tables referenced by requirements
REF_RE = re.compile(r"(그림|Figure|Fig\.|Fig|표|Table|Tab\.)\s*(\d+(?:[-.‐–]\d+)*)", re.I)
CAP_NUM = re.compile(r"^\s*\[?(그림|Figure|Fig\.|Fig|표|Table|Tab\.)\s*(\d+(?:[-.‐–]\d+)*)", re.I)
AUTO_NOTE = ("원문 참조", "원문 위치")


def _media_key(word: str, num: str) -> tuple[str, str]:
    kind = "TBL" if word.lower().startswith(("표", "tab")) else "FIG"
    return kind, re.sub(r"[-‐–]", ".", num).rstrip(".")


def link_media(repo: Repo, cfg: dict, doc: str, cands: list[dict]) -> int:
    """Requirement --refers--> figure / table, from the document itself:
    * the text names it ("그림 3 참조", "표 4-2 에 따른다", "see Figure 5") and a caption with that number exists;
    * the picture / chart sits inside the requirement (same paragraph, same requirement-table row, same ReqIF object).
    Links made this way are kept in step with each revision; links a user drew by hand are never touched.
    A changed figure then makes the referring requirement's link Suspect, like any other upstream change."""
    from .audit import allowed_roles
    by_num: dict = {}
    for c in cands:
        if c["type"] in ("FIG", "TBL") and c.get("_id"):
            m = CAP_NUM.match(c["attrs"].get("caption") or "")
            if m:
                by_num.setdefault(_media_key(m.group(1), m.group(2)), c["_id"])
    want: dict = {}
    req_at: dict = {}
    for c in cands:
        if c["type"] in REQ_TYPES | {"INFO"} and c.get("_id"):     # explanatory text ("그림 3은 …") links too
            if c["type"] != "INFO":
                req_at.setdefault(c["source_loc"], c["_id"])
            for m in REF_RE.finditer(c["text"]):
                tid = by_num.get(_media_key(m.group(1), m.group(2)))
                if tid:
                    want.setdefault((c["_id"], tid), f"원문 참조: {m.group(0)}")
    for c in cands:
        loc = c["source_loc"]
        own = (c["type"] == "FIG" and loc.startswith("para ")) or (c["type"] in ("FIG", "TBL") and loc.startswith("obj "))
        if own and c.get("_id") and loc in req_at:
            want.setdefault((req_at[loc], c["_id"]), "원문 위치: 요구사항 안의 " + ("표" if c["type"] == "TBL" else "그림"))
    types = {i["id"]: i["type"] for i in repo.items(doc=doc, include_deleted=True)}
    for l in repo.links():
        if l["role"] == "refers" and l["src"] in types and (l["note"] or "").startswith(AUTO_NOTE) \
                and (l["src"], l["dst"]) not in want:
            repo.remove_link(l["src"], "refers", l["dst"])
    n = 0
    for (src, dst), note in want.items():
        if "refers" in allowed_roles(cfg, types.get(src, ""), types.get(dst, "")):
            repo.add_link(src, "refers", dst, state="confirmed", note=note)
            n += 1
    return n


def _keep_promoted(cands: list[dict], olds: list[dict], cfg: dict) -> None:
    """Text a user turned into a requirement (INFO -> CRS ...) stays a requirement when the document is imported
    again, also when the customer reworded it."""
    import difflib
    promoted = [o for o in olds if o["attrs"].get("promoted") and o["status"] != "deleted" and o["type"] in REQ_TYPES]
    if not promoted:
        return
    an = Analyzer(cfg)
    infos = [c for c in cands if c["kind"] == "info"]
    for o in promoted:
        hit = next((c for c in infos if c["kind"] == "info" and c.get("fingerprint") == o["fingerprint"]), None)
        if not hit:
            best = max(((difflib.SequenceMatcher(None, o["text"], c["text"]).ratio(), k) for k, c in enumerate(infos)
                        if c["kind"] == "info"), default=(0, -1))
            hit = infos[best[1]] if best[0] >= cfg["match_threshold"] else None
        if hit:
            hit.update(kind="req", type=o["type"], domain=o["domain"], lint=an.lint(hit["text"], o["type"]))
            hit["attrs"] = {**hit["attrs"], "promoted": True, "former_id": o["attrs"].get("former_id", "")}


# ---------------------------------------------------------------- main entry
def _attr_sig(a: dict) -> dict:
    """Requirement attributes that matter for a revision compare (table columns such as ASIL / verification)."""
    f = {str(k).strip(): str(v).strip() for k, v in (a.get("fields") or {}).items() if str(v).strip()}
    for k in ("asil", "verification_method"):
        if a.get(k):
            f[k] = str(a[k]).strip()
    return f


def _doc_attrs_changed(old: dict, new: dict) -> bool:
    """Only what the document itself carries counts (values a user set in ALM are not a document change)."""
    norm = lambda a: {str(k).strip(): str(v).strip() for k, v in (a.get("fields") or {}).items() if str(v).strip()}
    if norm(old) != norm(new):
        return True
    return any(new.get(k) and str(new[k]).strip() != str(old.get(k, "")).strip() for k in ("asil", "verification_method"))


def import_document(repo: Repo, cfg: dict, path: str | Path, doc: str | None = None, rev: str = "",
                    mode: str = "srs", dry_run: bool = False, ai: bool = False, user: str = "import") -> dict:
    path = Path(path)
    doc = doc or path.stem
    rev = rev or time.strftime("%Y%m%d-%H%M")
    import_id = uuid.uuid4().hex[:12]
    blocks = parse_any(path)
    cands = build_candidates(blocks, cfg, mode, repo, doc)

    if ai:
        from .llm import refine_candidates, describe_figures
        cands = refine_candidates(cands, cfg)
        describe_figures(cands, cfg, repo.assets)

    # items added by hand (tests, architecture, notes) live in the doc view but are never matched/deleted by an import
    olds = [o for o in repo.items(doc=doc, include_deleted=True)
            if o["source_loc"] != "manual" and not o["source_loc"].startswith("derived:")]
    olds = [o for o in olds if not o["attrs"].get("moved_to")]        # retired IDs (reclassified) never come back
    _keep_promoted(cands, olds, cfg)
    matches = match(cands, olds, cfg["match_threshold"])
    old_by_id = {o["id"]: o for o in olds}
    id_fmt = cfg["id_format"]
    summary = {"doc": doc, "rev": rev, "import_id": import_id, "file": path.name, "blocks": len(blocks), "mode": mode,
               "new": [], "modified": [], "unchanged": 0, "deleted": [], "restored": [], "by_type": {}, "details": []}
    det = summary["details"]

    for i, c in enumerate(cands):
        typ = c["type"]
        summary["by_type"][typ] = summary["by_type"].get(typ, 0) + 1
        base = {"title": c["title"], "text": c["text"], "attrs": c["attrs"], "lint": c["lint"] if "lint" in c else [],
                "section": c["section"], "source_loc": c["source_loc"], "ord": c["ord"], "doc_rev": rev,
                "fingerprint": c["fingerprint"]}
        if i in matches:
            oid = matches[i]
            o = old_by_id[oid]
            # keep manual decisions: type/domain/status of the existing item stay, fields merge
            merged_attrs = {**o["attrs"], **c["attrs"]}
            for keep in ("custom",):
                if keep in o["attrs"]:
                    merged_attrs[keep] = o["attrs"][keep]
            c["_id"] = oid
            if o["status"] == "deleted":
                repo.update(oid, {**base, "attrs": merged_attrs, "status": "draft"}, change="restored", import_id=import_id, by=user)
                summary["restored"].append(oid)
                det.append({"id": oid, "change": "restored", "type": o["type"], "text": c["text"], "section": c["section"],
                            "ord": c["ord"], "why": c["attrs"].get("why", "")})
            elif o["fingerprint"] == c["fingerprint"] and o["text"] == c["text"] and not _doc_attrs_changed(o["attrs"], c["attrs"]):
                repo.update(oid, {"ord": c["ord"], "section": c["section"], "source_loc": c["source_loc"],
                                  "doc_rev": rev, "attrs": merged_attrs, "lint": base["lint"]},
                            bump_version=False)
                summary["unchanged"] += 1
            else:
                status = "draft" if o["status"] == "approved" else o["status"]
                prev = {"prev_text": o["text"]}
                if c["kind"] == "fig" and o["attrs"].get("file") != c["attrs"].get("file"):
                    prev["prev_file"] = o["attrs"].get("file")
                changes = {**base, "attrs": {**merged_attrs, **prev}, "status": status}
                repo.update(oid, changes, change="modified", import_id=import_id, by=user)
                summary["modified"].append(oid)
                det.append({"id": oid, "change": "modified", "type": o["type"], "text": c["text"], "prev_text": o["text"],
                            "section": c["section"], "was_approved": o["status"] == "approved", "ord": c["ord"],
                            "why": c["attrs"].get("why", ""), "file": c["attrs"].get("file", ""),
                            "prev_file": o["attrs"].get("file", ""), "caption": c["attrs"].get("caption", ""),
                            "native_id": c["attrs"].get("native_id") or o["attrs"].get("native_id", ""),
                            "attrs_before": _attr_sig(o["attrs"]), "attrs_after": _attr_sig(c["attrs"]),
                            "dependents": [l["src"] for l in repo.links(oid) if l["dst"] == oid],
                            "image_changed": "prev_file" in prev and c["attrs"].get("render") != "chart",
                            "ref_reqs": [l["src"] for l in repo.links(oid) if l["dst"] == oid and l["role"] == "refers"
                                         and (repo.get(l["src"]) or {}).get("type") in REQ_TYPES]})
        else:
            tdef = cfg["types"][typ]
            fmt = id_fmt if ((typ in REQ_TYPES or typ.endswith("_TC")) and c["domain"] != typ) else cfg["id_format_no_domain"]
            new_id = repo.next_id(fmt, tdef["prefix"], c["domain"], cfg)
            c["_id"] = new_id
            repo.insert({"id": new_id, "type": typ, "domain": c["domain"], "doc": doc, **base},
                        import_id=import_id, by=user)
            summary["new"].append(new_id)
            if typ not in ("HDG", "INFO"):
                det.append({"id": new_id, "change": "new", "type": typ, "text": c["text"], "section": c["section"],
                            "native_id": c["attrs"].get("native_id", ""), "attrs_after": _attr_sig(c["attrs"]),
                            "ord": c["ord"], "why": c["attrs"].get("why", ""), "file": c["attrs"].get("file", ""),
                            "caption": c["attrs"].get("caption", "")})

    # references the author wrote ("근거: REQ-PWR-009") become trace links inside this document
    ref_links = 0
    from .audit import allowed_roles
    by_native = {}
    for it in repo.items(doc=doc):
        if it["attrs"].get("native_id") and it["type"] in REQ_TYPES:
            by_native.setdefault(it["attrs"]["native_id"], it)
    for it in repo.items(doc=doc):
        for ref in it["attrs"].get("refs", []):
            tgt = by_native.get(ref)
            if not tgt or tgt["id"] == it["id"]:
                continue
            roles = [r for r in allowed_roles(cfg, it["type"], tgt["type"]) if r != "relates"]
            if roles:
                repo.add_link(it["id"], roles[0], tgt["id"], state="confirmed", note="원문 참조"); ref_links += 1
            elif it["type"] == tgt["type"]:
                repo.add_link(it["id"], "relates", tgt["id"], state="confirmed", note="원문 참조"); ref_links += 1
    summary["ref_links"] = ref_links
    summary["media_links"] = link_media(repo, cfg, doc, cands)

    matched_ids = set(matches.values())
    # deleted items are listed where they stood in the old revision: right after the old neighbour that is still there
    new_ord = {c["_id"]: c["ord"] for c in cands if c.get("_id")}
    old_sorted = sorted(olds, key=lambda o: o["ord"])
    del_pos, last = {}, 0
    for o in old_sorted:
        if o["id"] in matched_ids:
            last = new_ord.get(o["id"], last)
        else:
            last = last + 0.01
            del_pos[o["id"]] = last
    # where a withdrawn requirement's ID still appears in the new revision (e.g. "shall" softened to "should",
    # so the sentence is no longer captured as a requirement), keep that text for the change analysis
    mention = {}
    for b in blocks:
        rows = [" | ".join(x.get("t", "") for x in r if not x.get("skip")) for r in (b.grid or [])] or [b.text or ""]
        for row in rows:
            for nid in re.findall(r"[A-Z][A-Z0-9]*-[A-Z0-9]+-\d{2,4}", row):
                mention.setdefault(nid, row[:600])
    for o in olds:
        if o["id"] not in matched_ids and o["status"] != "deleted":
            repo.update(o["id"], {"status": "deleted", "doc_rev": rev}, change="deleted", import_id=import_id, by=user)
            summary["deleted"].append(o["id"])
            det.append({"id": o["id"], "change": "deleted", "type": o["type"], "prev_text": o["text"], "section": o["section"],
                        "ord": del_pos.get(o["id"], 0), "why": o["attrs"].get("why", ""),
                        "prev_file": o["attrs"].get("file", ""), "caption": o["attrs"].get("caption", ""),
                        "native_id": o["attrs"].get("native_id", ""), "attrs_before": _attr_sig(o["attrs"]),
                        "still_in_doc": mention.get(o["attrs"].get("native_id") or "\0", ""),
                        "dependents": [l["src"] for l in repo.links(o["id"]) if l["dst"] == o["id"]]})

    # pictures and tables: which requirements refer to them (links made from "그림 3 참조" and from position)
    for d in det:
        if d["type"] in ("FIG", "TBL") and d["change"] != "deleted" and "ref_reqs" not in d:
            d["ref_reqs"] = [l["src"] for l in repo.links(d["id"]) if l["dst"] == d["id"] and l["role"] == "refers"
                             and (repo.get(l["src"]) or {}).get("type") in REQ_TYPES]
    det.sort(key=lambda d: d.get("ord", 0))               # in the order of the document
    summary["suspect_links"] = repo.con.execute("SELECT COUNT(*) FROM links WHERE suspect=1").fetchone()[0]
    if dry_run:
        repo.con.rollback()
        summary["dry_run"] = True
    else:
        repo.record_import(import_id, doc, rev, path, {k: (len(v) if isinstance(v, list) else v)
                                                      for k, v in summary.items() if k != "details"})
        repo.commit()
        from .sources import keep_source
        keep_source(repo, import_id, path)
    return summary
