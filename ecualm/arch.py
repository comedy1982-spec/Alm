"""Architecture canvas (diagram-as-code), interfaces, test results and artifact JSON.

* A block on a canvas IS a work item (SYS3 / HWE2 / SWE2). Its position lives in attrs.canvas_layout
  and moving it never creates a new version (layout is not content).
* A line between two blocks IS a work item of type IF (its own ID, versioned, verifiable). It
  `connects` both blocks, so a change of either block marks the interface suspect.
* Test results (CI / HIL / bench) are attached to TC items without a version bump. Each result
  records the version of every item the TC verifies, so the audit can tell when a PASS is stale.
* export_arch / import_arch round-trip a canvas as plain JSON so it can live in Git next to the code.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import ops
from .db import Repo

CANVAS_TYPES = {"SYS3": "SYS3", "HWE2": "HWE2", "SWE2": "SWE2"}
RESULT_STATES = ("PASS", "FAIL", "BLOCKED", "NOT_RUN")
SAMPLE = Path(__file__).parent / "data" / "hw_arch_bldc.json"


def _block_type(canvas: str) -> str:
    if canvas not in CANVAS_TYPES:
        raise ValueError(f"블록도가 없는 단계: {canvas} (가능: {', '.join(CANVAS_TYPES)})")
    return CANVAS_TYPES[canvas]


# ------------------------------------------------------------------ layout / blocks / interfaces
def set_layout(repo: Repo, positions: dict) -> int:
    n = 0
    for iid, pos in positions.items():
        it = repo.get(iid)
        if not it:
            continue
        a = dict(it["attrs"])
        a["canvas_layout"] = {"x": round(float(pos["x"])), "y": round(float(pos["y"]))}
        repo.update(iid, {"attrs": a}, bump_version=False)
        n += 1
    repo.commit()
    return n


def create_block(repo: Repo, cfg: dict, canvas: str, title: str, text: str = "", domain: str = "GEN",
                 x: float = 40, y: float = 40, attrs: dict | None = None, user: str = "") -> dict:
    typ = _block_type(canvas)
    a = {"block_kind": {"HWE2": "HW block", "SYS3": "system element", "SWE2": "SW component"}[canvas],
         "asil": "QM", "canvas_layout": {"x": round(x), "y": round(y)}}
    if canvas == "HWE2":
        a["hw"] = {"part_number": "", "interfaces": "", "safety_mechanism": ""}
    a.update(attrs or {})
    return ops.create_item(repo, cfg, typ, text or title, domain=domain, title=title, attrs=a, user=user)


def create_interface(repo: Repo, cfg: dict, canvas: str, src: str, dst: str, name: str, signal_class: str = "digital",
                     signals: list | str | None = None, user: str = "") -> dict:
    a, b = repo.get(src), repo.get(dst)
    if not a or not b:
        raise KeyError(f"블록 없음: {src if not a else dst}")
    if src == dst:
        raise ValueError("같은 블록끼리는 연결할 수 없습니다")
    if signal_class not in cfg.get("signal_classes", {}):
        raise ValueError(f"알 수 없는 신호 분류: {signal_class}")
    if isinstance(signals, str):
        signals = [s.strip() for s in signals.replace(";", ",").split(",") if s.strip()]
    name = name.strip() or f"{a['title']} → {b['title']}"
    it = ops.create_item(repo, cfg, "IF", f"{name}: {a['title']} → {b['title']}", domain="GEN", title=name,
                         doc=a["doc"], attrs={"canvas": canvas, "from": src, "to": dst, "signal_class": signal_class,
                                              "signals": signals or []}, user=user)
    ops.link(repo, cfg, it["id"], "connects", src)
    ops.link(repo, cfg, it["id"], "connects", dst)
    return repo.get(it["id"])


# ------------------------------------------------------------------ test results
def _norm_status(s: str) -> str:
    s = str(s or "").strip().upper().replace("-", "_").replace(" ", "_")
    s = {"OK": "PASS", "PASSED": "PASS", "NG": "FAIL", "FAILED": "FAIL", "ERROR": "FAIL", "SKIP": "BLOCKED",
         "SKIPPED": "BLOCKED", "NOTRUN": "NOT_RUN"}.get(s, s)
    if s not in RESULT_STATES:
        raise ValueError(f"결과 상태는 {RESULT_STATES} 중 하나여야 합니다: {s}")
    return s


def ingest_results(repo: Repo, cfg: dict, payload, user: str = "ci") -> dict:
    """payload: {"results":[{tc, status, run_id?, tool?, at?, metrics?, note?, waveform?}]} or a bare list.
    `tc` is an ECU-ALM ID or the TC's native_id."""
    rows = payload.get("results", []) if isinstance(payload, dict) else payload
    by_native = {i["attrs"].get("native_id"): i for i in repo.items() if i["attrs"].get("native_id")}
    updated, unknown = [], []
    for r in rows:
        tc = repo.get(str(r.get("tc", ""))) or by_native.get(r.get("tc"))
        if not tc or not tc["type"].endswith("_TC"):
            unknown.append(r.get("tc")); continue
        verified = {l["dst"]: (repo.get(l["dst"]) or {}).get("version") for l in repo.links(tc["id"])
                    if l["src"] == tc["id"] and l["role"] == "verifies"}
        rec = {"status": _norm_status(r.get("status")), "run_id": str(r.get("run_id", "")), "tool": r.get("tool", ""),
               "at": r.get("at") or time.time(), "by": user, "metrics": r.get("metrics") or {}, "note": r.get("note", ""),
               "verified_versions": verified}
        if r.get("waveform"):
            rec["waveform"] = r["waveform"]
        a = dict(tc["attrs"])
        hist = [{k: v for k, v in x.items() if k != "waveform"} for x in a.get("results", [])]
        a["result"] = rec
        a["results"] = (hist + [{k: v for k, v in rec.items() if k != "waveform"}])[-20:]
        repo.update(tc["id"], {"attrs": a}, bump_version=False)
        updated.append(tc["id"])
    repo.commit()
    return {"updated": updated, "unknown": [u for u in unknown if u]}


# ------------------------------------------------------------------ artifact JSON (one item, all its trace)
def artifact_json(repo: Repo, cfg: dict, iid: str) -> dict:
    it = repo.get(iid)
    if not it:
        raise KeyError(iid)
    a = it["attrs"]
    t = cfg["types"].get(it["type"], {})
    up, sw, ver, ifs, other = [], [], [], [], []
    for l in repo.links(iid):
        if l["src"] == iid:
            d = repo.get(l["dst"]) or {}
            if it["type"] == "IF" and l["role"] == "connects":
                continue
            up.append({"role": l["role"], "id": l["dst"], "type": d.get("type"), "state": l["state"], "suspect": bool(l["suspect"])})
        else:
            s = repo.get(l["src"]) or {}
            if s.get("status") == "deleted":
                continue
            if l["role"] == "controls":
                sw.append({"id": l["src"], "type": s.get("type"), "title": s.get("title"), "suspect": bool(l["suspect"])})
            elif l["role"] == "verifies":
                res = (s.get("attrs") or {}).get("result") or {}
                ver.append({"tc_id": l["src"], "status": res.get("status", "NOT_RUN"), "run_id": res.get("run_id", ""),
                            "metrics": res.get("metrics", {}), "suspect": bool(l["suspect"])})
            elif l["role"] == "connects":
                sa = s.get("attrs") or {}
                ifs.append({"id": l["src"], "name": s.get("title"), "signal_class": sa.get("signal_class"),
                            "peer": sa.get("to") if sa.get("from") == iid else sa.get("from"),
                            "direction": "out" if sa.get("from") == iid else "in", "signals": sa.get("signals", [])})
            else:
                other.append({"role": l["role"], "id": l["src"], "type": s.get("type")})
    baseline = None
    for b in reversed(repo.baselines()):
        snap = repo.baseline(b["name"]) or {}
        hit = next((x for x in snap.get("items", []) if x["id"] == iid), None)
        if hit:
            baseline = {"name": b["name"], "version": hit["version"]}
            break
    out = {"artifact_id": iid, "aspice_process": t.get("aspice", ""), "artifact_type": t.get("name", it["type"]),
           "title": it["title"], "text": it["text"], "status": it["status"], "version": it["version"],
           "baseline": baseline, "safety_classification": a.get("asil") or "QM", "domain": it["domain"]}
    if a.get("hw"):
        out["hw_attributes"] = a["hw"]
    if it["type"] == "IF":
        out["interface"] = {k: a.get(k) for k in ("canvas", "from", "to", "signal_class", "signals")}
    if a.get("canvas_layout"):
        out["canvas_layout"] = {**a["canvas_layout"], "canvas": next((k for k, v in CANVAS_TYPES.items() if v == it["type"]), "")}
    if a.get("result"):
        out["latest_result"] = {k: v for k, v in a["result"].items() if k != "waveform"}
    out["traceability"] = {"upstream": up, "allocated_to_sw": sw, "verified_by_downstream": ver, "interfaces": ifs,
                           "other_downstream": other}
    return out


# ------------------------------------------------------------------ canvas as code (Git)
def export_arch(repo: Repo, cfg: dict, canvas: str) -> dict:
    typ = _block_type(canvas)
    blocks = [i for i in repo.items(type_=typ)]
    ids = {b["id"] for b in blocks}
    ifs = [i for i in repo.items(type_="IF") if i["attrs"].get("canvas") == canvas
           and i["attrs"].get("from") in ids and i["attrs"].get("to") in ids]
    return {"format": "ecualm-arch/1", "project": cfg["project"], "canvas": canvas, "exported_at": time.time(),
            "blocks": [{"id": b["id"], "title": b["title"], "text": b["text"], "domain": b["domain"], "status": b["status"],
                        "asil": b["attrs"].get("asil", "QM"), "hw": b["attrs"].get("hw"),
                        "layout": b["attrs"].get("canvas_layout")} for b in blocks],
            "interfaces": [{"id": i["id"], "name": i["title"], "from": i["attrs"]["from"], "to": i["attrs"]["to"],
                            "signal_class": i["attrs"].get("signal_class"), "signals": i["attrs"].get("signals", [])} for i in ifs]}


# ---------------------------------------------------------------- drawing exports: SVG and Enterprise Architect XMI
NODE_W, NODE_H = 220, 80
SC_COLOR = {"can": "#2a78d6", "pwm": "#eb6834", "analog": "#1baf7a", "power": "#b97d00", "digital": "#d2578a", "mech": "#008300", "spi": "#6250d6",
            "sw": "#66717d"}
SC_DASH = {"power": "", "pwm": "", "spi": "7 4", "can": "2 4", "analog": "10 4 2 4", "digital": "5 3", "mech": "", "sw": "3 3"}
LAYERS = {"ext": ("외부 환경 (ECU 경계 밖)", "외부", "#7a8794", "#eef1f4"), "hw": ("ECU 하드웨어", "HW", "#2a78d6", "#eef4fc"),
          "sw": ("ECU 소프트웨어", "SW", "#1baf7a", "#edf9f4")}
IF_KIND = {"ext": "외부 인터페이스", "hsi": "HSI (HW-SW)", "sw": "SW 내부", "hw": "HW 내부"}


def if_kind(a: dict, b: dict) -> str:
    """Category of an interface from the layers of its two ends: ext / hsi / sw / hw ('' when a layer is unknown)."""
    la, lb = a["attrs"].get("layer"), b["attrs"].get("layer")
    if not la or not lb:
        return ""
    return "ext" if "ext" in (la, lb) else "hsi" if la != lb else la


def _diagram(repo: Repo, cfg: dict, canvas: str) -> dict:
    """Blocks with a position (unplaced ones are put on a grid below) and the interfaces between them."""
    typ = _block_type(canvas)
    blocks = [i for i in repo.items(type_=typ) if i["status"] != "deleted"]
    ids = {b["id"] for b in blocks}
    ifs = [i for i in repo.items(type_="IF") if i["status"] != "deleted" and i["attrs"].get("canvas") == canvas
           and i["attrs"].get("from") in ids and i["attrs"].get("to") in ids]
    pos, free = {}, 0
    low = max([(b["attrs"].get("canvas_layout") or {}).get("y", 0) + NODE_H + 60 for b in blocks] or [40])
    for b in blocks:
        lay = b["attrs"].get("canvas_layout")
        if lay:
            pos[b["id"]] = (int(lay.get("x", 40)), int(lay.get("y", 40)))
        else:
            pos[b["id"]], free = (40 + (free % 4) * 280, low + (free // 4) * 140), free + 1
    st = next((x for x in cfg["stages"] if x["id"] == canvas), {})
    return {"blocks": blocks, "ifs": ifs, "pos": pos, "name": f"{st.get('aspice', canvas)} {st.get('name', '')}".strip()}


def _wrap(t: str, width: float = 196) -> list[str]:
    """Up to two lines that fit a block (Korean glyphs are about twice as wide as Latin ones)."""
    lines, cur, w = [], "", 0.0
    for ch in t:
        cw = 12.5 if ord(ch) > 0x1100 else 7.2
        if w + cw > width and cur:
            lines.append(cur); cur, w = "", 0.0
        cur += ch; w += cw
    lines.append(cur)
    if len(lines) > 2:
        lines = [lines[0], lines[1][:-1] + "…"]
    return lines


def export_svg(repo: Repo, cfg: dict, canvas: str) -> str:
    """The block diagram as a standalone SVG file (opens in a browser, Visio, PowerPoint, Inkscape, draw.io)."""
    from xml.sax.saxutils import escape as esc
    D = _diagram(repo, cfg, canvas)
    P, names = D["pos"], cfg.get("signal_classes", {})
    W = max([x + NODE_W for x, _ in P.values()] or [400]) + 60
    top = 56
    by_id = {b["id"]: b for b in D["blocks"]}
    crowded = len(D["ifs"]) > 12
    listing = sorted(D["ifs"], key=lambda e: e["id"]) if crowded else []
    rows_n = (len(listing) + 1) // 2
    Hh = max([y + NODE_H for _, y in P.values()] or [100]) + top + 70 + (rows_n * 18 + 34 if listing else 0)
    W = max(W, 1100) if listing else W
    box = {i: (x, y + top, x + NODE_W, y + top + NODE_H) for i, (x, y) in P.items()}
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{Hh}" viewBox="0 0 {W} {Hh}" role="img" '
           f'font-family="Segoe UI, Malgun Gothic, Apple SD Gothic Neo, Noto Sans KR, sans-serif">',
           f'<title>{esc(cfg["project"])} — {esc(D["name"])} 블록도</title>',
           f'<desc>블록 {len(D["blocks"])}개, 인터페이스 {len(D["ifs"])}개. ECU-ALM 에서 내보냄.</desc>',
           f'<rect width="{W}" height="{Hh}" fill="#ffffff"/>',
           f'<text x="24" y="32" font-size="17" font-weight="600" fill="#17212b">{esc(cfg["project"])} — {esc(D["name"])} 블록도</text>',
           '<defs>' + "".join(f'<marker id="ar-{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="11" markerHeight="11" markerUnits="userSpaceOnUse" orient="auto-start-reverse">'
                              f'<path d="M0 0L10 5L0 10z" fill="{c}"/></marker>' for k, c in SC_COLOR.items()) + '</defs>']
    hull: dict = {}
    for b in D["blocks"]:
        lay = b["attrs"].get("layer")
        if lay in LAYERS:
            x0, y0, x1, y1 = box[b["id"]]
            h = hull.setdefault(lay, [x0, y0, x1, y1])
            h[0], h[1], h[2], h[3] = min(h[0], x0), min(h[1], y0), max(h[2], x1), max(h[3], y1)
    if len(hull) > 1:                  # layer bands and the ECU boundary, behind everything
        L, Rr = min(h[0] for h in hull.values()) - 22, max(h[2] for h in hull.values()) + 22
        inner = [hull[k] for k in ("hw", "sw") if k in hull]
        if inner:
            t, bt = min(h[1] for h in inner) - 40, max(h[3] for h in inner) + 22
            out.append(f'<rect x="{L - 10}" y="{t}" width="{Rr - L + 20}" height="{bt - t}" rx="14" fill="none" stroke="#52616f" stroke-width="1.6" stroke-dasharray="9 6"/>'
                       f'<text x="{Rr + 6}" y="{t + 14}" font-size="12" font-weight="700" text-anchor="end" fill="#52616f">ECU 경계</text>')
        for k in ("ext", "hw", "sw"):
            if k in hull:
                h, (name, _, col, fill) = hull[k], LAYERS[k]
                out.append(f'<rect x="{L}" y="{h[1] - 30}" width="{Rr - L}" height="{h[3] - h[1] + 44}" rx="12" fill="{fill}" stroke="{col}" stroke-width="1.3"/>'
                           f'<text x="{L + 12}" y="{h[1] - 12}" font-size="12" font-weight="700" fill="#52616f">{esc(name)}</text>')
    # ---- routing: orthogonal lines that leave a block side at their own port and do not run through other blocks
    def crosses(pts, skip):
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            lo_x, hi_x, lo_y, hi_y = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
            for i, r in box.items():
                if i not in skip and lo_x < r[2] - 2 and hi_x > r[0] + 2 and lo_y < r[3] - 2 and hi_y > r[1] + 2:
                    return True
        return False

    def path(kind, a, b, pa=0.0, pb=0.0, lane=0):
        acx, acy, bcx, bcy = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2, (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if kind == "h":
            x1, x2 = (a[2], b[0]) if bcx > acx else (a[0], b[2])
            mx = (x1 + x2) / 2 + lane * 12
            return [(x1, acy + pa), (mx, acy + pa), (mx, bcy + pb), (x2, bcy + pb)]
        if kind == "v":
            y1, y2 = (a[3], b[1]) if bcy > acy else (a[1], b[3])
            my = (y1 + y2) / 2 + lane * 12
            return [(acx + pa, y1), (acx + pa, my), (bcx + pb, my), (bcx + pb, y2)]
        if kind == "top":
            y0 = min(a[1], b[1]) - 30 - lane * 14
            return [(acx + pa, a[1]), (acx + pa, y0), (bcx + pb, y0), (bcx + pb, b[1])]
        y0 = max(a[3], b[3]) + 30 + lane * 14
        return [(acx + pa, a[3]), (acx + pa, y0), (bcx + pb, y0), (bcx + pb, b[3])]

    def sides(kind, a, b):
        if kind == "h":
            return ("r", "l") if (b[0] + b[2]) > (a[0] + a[2]) else ("l", "r")
        if kind == "v":
            return ("b", "t") if (b[1] + b[3]) > (a[1] + a[3]) else ("t", "b")
        return ("t", "t") if kind == "top" else ("b", "b")

    plan, ports, lanes = [], {}, {"top": 0, "bot": 0}
    for e in D["ifs"]:
        fa, ta = e["attrs"]["from"], e["attrs"]["to"]
        a, b = box[fa], box[ta]
        dx, dy = (b[0] + b[2] - a[0] - a[2]) / 2, (b[1] + b[3] - a[1] - a[3]) / 2
        ok_h = (b[0] - a[2] if dx > 0 else a[0] - b[2]) >= 24
        ok_v = (b[1] - a[3] if dy > 0 else a[1] - b[3]) >= 24
        order = [k for k, ok in ((("h", ok_h), ("v", ok_v)) if abs(dx) >= abs(dy) * 0.8 else (("v", ok_v), ("h", ok_h))) if ok] + ["top", "bot"]
        kind = next((k for k in order if not crosses(path(k, a, b), (fa, ta))), order[0])
        lane = 0
        if kind in lanes:
            lane, lanes[kind] = lanes[kind], lanes[kind] + 1
        sa, sb = sides(kind, a, b)
        plan.append([e, kind, lane, sa, sb])
        ports.setdefault((fa, sa), []).append((((b[1] + b[3]) if sa in "lr" else (b[0] + b[2])), e["id"]))
        ports.setdefault((ta, sb), []).append((((a[1] + a[3]) if sb in "lr" else (a[0] + a[2])), e["id"]))

    def port(block, side, eid):
        lst = sorted(ports[(block, side)])
        n, i = len(lst), [x[1] for x in sorted(ports[(block, side)])].index(eid)
        span = (NODE_H if side in "lr" else NODE_W) - 28
        return (i - (n - 1) / 2) * min(22.0, span / max(1, n))

    edges, labels, used, taken = [], [], [], []
    seen_mid: dict = {}
    for e, kind, lane, sa, sb in plan:
            fa, ta = e["attrs"]["from"], e["attrs"]["to"]
            if kind in ("h", "v"):          # parallel lines between the same columns / rows get their own turning lane
                key = (kind, round(((box[fa][2] + box[ta][0]) if kind == "h" else (box[fa][3] + box[ta][1])) / 40))
                lane = seen_mid.get(key, 0)
                seen_mid[key] = lane + 1
                lane = (lane + 1) // 2 * (1 if lane % 2 else -1)
            pts = path(kind, box[fa], box[ta], port(fa, sa, e["id"]), port(ta, sb, e["id"]), lane)
            d = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts)
            k = e["attrs"].get("signal_class") or "digital"
            c = SC_COLOR.get(k, "#52616f")
            if k not in used:
                used.append(k)
            name = e["id"] if crowded else e["title"] + (" (가정)" if e["attrs"].get("assumed") else "")
            sig = ", ".join(e["attrs"].get("signals") or [])
            edges.append(f'<g data-id="{esc(e["id"])}"><title>{esc(e["id"])} {esc(e["title"])} · {esc(names.get(k, k))}{" · " + esc(sig) if sig else ""}</title>'
                         f'<path d="{d}" fill="none" stroke="{c}" stroke-width="2.2" stroke-linejoin="round"'
                         + (f' stroke-dasharray="{SC_DASH[k]}"' if SC_DASH.get(k) else "") + f' marker-end="url(#ar-{k if k in SC_COLOR else "digital"})"/></g>')
            tw = sum(12 if ord(ch) > 0x1100 else 6.6 for ch in name) + 14
            # the label sits on the longest stretch of the line, moved aside until it covers no block and no other label
            segs = sorted(zip(pts, pts[1:]), key=lambda sg: -(abs(sg[0][0] - sg[1][0]) + abs(sg[0][1] - sg[1][1])))
            cands = [((p0[0] + p1[0]) / 2 + ox, (p0[1] + p1[1]) / 2 + oy) for p0, p1 in segs
                     for ox, oy in ((0, 0), (0, -22), (0, 22), (0, -44), (0, 44), (-tw / 2 - 8, 0), (tw / 2 + 8, 0), (0, -66), (0, 66))]
            free = lambda cx, cy: not any(cx - tw / 2 < r[2] + 4 and cx + tw / 2 > r[0] - 4 and cy - 10 < r[3] + 4 and cy + 10 > r[1] - 4
                                          for r in list(box.values()) + taken)
            lx, ly = next(((cx, cy) for cx, cy in cands if free(cx, cy) and cx - tw / 2 > 4), cands[0])
            taken.append((lx - tw / 2, ly - 10, lx + tw / 2, ly + 10))
            labels.append(f'<g><rect x="{lx - tw / 2:.1f}" y="{ly - 10:.1f}" width="{tw:.1f}" height="20" rx="4" fill="#ffffff" stroke="{c}" stroke-width="1"/>'
                          f'<text x="{lx:.1f}" y="{ly + 4:.1f}" font-size="11.5" text-anchor="middle" fill="#17212b">{esc(name)}</text></g>')
    out += edges
    for b in D["blocks"]:
        x, y, _, _ = box[b["id"]]
        asil = b["attrs"].get("asil") or "QM"
        up = len([1 for lk in repo.links(b["id"]) if lk["src"] == b["id"] and lk["role"] in ("satisfies", "refines", "allocated_to")])
        out.append(f'<g data-id="{esc(b["id"])}"><title>{esc(b["id"])} {esc(b["title"])} · ASIL {esc(asil)} · {esc(b["status"])} · 상위 요구사항 {up}건</title>'
                   f'<rect x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="8" fill="#ffffff" stroke="#3b4a5a" stroke-width="1.5"/>'
                   f'<rect x="{x}" y="{y}" width="5" height="{NODE_H}" rx="2" fill="{LAYERS.get(b["attrs"].get("layer"), ("", "", "#7a4fbf"))[2]}"/>'
                   + (f'<text x="{x + 14 + len(b["id"]) * 7.4 + 8}" y="{y + 21}" font-size="10.5" font-weight="700" fill="#52616f">{LAYERS[b["attrs"]["layer"]][1]}</text>' if b["attrs"].get("layer") in LAYERS else "")
                   + f'<text x="{x + 14}" y="{y + 21}" font-size="11.5" font-family="Consolas, Menlo, monospace" font-weight="600" fill="#6a3fb0">{esc(b["id"])}</text>'
                   + (f'<text x="{x + NODE_W - 10}" y="{y + 21}" font-size="11" text-anchor="end" fill="#52616f">ASIL {esc(asil)}</text>' if asil != "QM" else "")
                   + "".join(f'<text x="{x + 14}" y="{y + 43 + 17 * n}" font-size="13.5" font-weight="600" fill="#17212b">{esc(t)}</text>'
                             for n, t in enumerate(_wrap(b["title"]))) + '</g>')
    out += labels
    if listing:                        # crowded diagram: lines carry IDs, the names are listed underneath
        y0 = Hh - 44 - rows_n * 18
        out.append(f'<text x="24" y="{y0 - 8}" font-size="12" font-weight="700" fill="#17212b">인터페이스</text>')
        for n, e in enumerate(listing):
            kind = IF_KIND.get(if_kind(by_id[e["attrs"]["from"]], by_id[e["attrs"]["to"]]), "")
            txt = f'{e["id"]}  {e["title"]}' + (f" · {kind}" if kind else "") + (" · 가정" if e["attrs"].get("assumed") else "")
            out.append(f'<text x="{24 + (n // rows_n) * (W - 48) // 2}" y="{y0 + 10 + (n % rows_n) * 18}" font-size="11.5" fill="#17212b">{esc(txt)}</text>')
    lx = 24
    for k in used:
        c = SC_COLOR.get(k, "#52616f")
        t = names.get(k, k)
        out.append(f'<line x1="{lx}" y1="{Hh - 26}" x2="{lx + 30}" y2="{Hh - 26}" stroke="{c}" stroke-width="2.2"'
                   + (f' stroke-dasharray="{SC_DASH[k]}"' if SC_DASH.get(k) else "") + f'/><text x="{lx + 36}" y="{Hh - 22}" font-size="11.5" fill="#52616f">{esc(t)}</text>')
        lx += 36 + sum(12 if ord(ch) > 0x1100 else 6.6 for ch in t) + 22
    out.append("</svg>")
    return "\n".join(out)


def export_ea_xmi(repo: Repo, cfg: dict, canvas: str) -> str:
    """The block diagram as UML 2.1 / XMI 2.1 in the dialect Sparx Enterprise Architect imports (Import Package from XMI):
    one package with a Component per block, an InformationFlow per interface, the ALM attributes as tagged values, and
    a component diagram with the block positions in EA's extension section. GUIDs derive from project and item ID, so
    exporting again updates the same elements instead of duplicating them."""
    import uuid
    from xml.sax.saxutils import quoteattr as q
    D = _diagram(repo, cfg, canvas)
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "ecu-alm/" + cfg["project"] + "/" + canvas)
    gid = lambda key, pre="EAID_": pre + str(uuid.uuid5(ns, key)).upper().replace("-", "_")
    pk, dg = gid("package", "EAPK_"), gid("diagram")
    names = cfg.get("signal_classes", {})
    title = f"{cfg['project']} — {D['name']}"
    o = ['<?xml version="1.0" encoding="UTF-8"?>',
         '<xmi:XMI xmi:version="2.1" xmlns:uml="http://schema.omg.org/spec/UML/2.1" xmlns:xmi="http://schema.omg.org/spec/XMI/2.1">',
         '<xmi:Documentation exporter="Enterprise Architect" exporterVersion="6.5"/>',
         '<uml:Model xmi:type="uml:Model" name="EA_Model" visibility="public">',
         f'<packagedElement xmi:type="uml:Package" xmi:id="{pk}" name={q(title)} visibility="public">']
    for b in D["blocks"]:
        o.append(f'<packagedElement xmi:type="uml:Component" xmi:id="{gid(b["id"])}" name={q(b["title"])} visibility="public">'
                 f'<ownedComment xmi:type="uml:Comment" xmi:id="{gid(b["id"] + "/c")}" body={q(b["text"] or b["title"])}/></packagedElement>')
    for e in D["ifs"]:
        o.append(f'<packagedElement xmi:type="uml:InformationFlow" xmi:id="{gid(e["id"])}" name={q(e["title"])} visibility="public">'
                 f'<informationSource xmi:idref="{gid(e["attrs"]["from"])}"/><informationTarget xmi:idref="{gid(e["attrs"]["to"])}"/></packagedElement>')
    o += ['</packagedElement>', '</uml:Model>', '<xmi:Extension extender="Enterprise Architect" extenderID="6.5">', '<elements>']
    for b in D["blocks"]:
        g = gid(b["id"])
        tags = {"ALM_ID": b["id"], "ASIL": b["attrs"].get("asil") or "QM", "ALM_Status": b["status"], "ALM_Version": str(b["version"]),
                "Domain": b["domain"]}
        o.append(f'<element xmi:idref="{g}" xmi:type="uml:Component" name={q(b["title"])} scope="public"><model package="{pk}" ea_eleType="element"/>'
                 f'<properties documentation={q(b["text"] or "")} isSpecification="false" sType="Component" nType="0" scope="public" alias={q(b["id"])} stereotype={q({"ext": "external", "hw": "hardware", "sw": "software"}.get(b["attrs"].get("layer"), "block"))}/>'
                 '<tags>' + "".join(f'<tag xmi:id="{gid(b["id"] + "/t/" + k)}" name={q(k)} value={q(v)} modelElement="{g}"/>' for k, v in tags.items())
                 + '</tags></element>')
    o += ['</elements>', '<connectors>']
    by = {b["id"]: b for b in D["blocks"]}
    for e in D["ifs"]:
        a, b = by[e["attrs"]["from"]], by[e["attrs"]["to"]]
        k = e["attrs"].get("signal_class") or ""
        sig = ", ".join(e["attrs"].get("signals") or [])
        g = gid(e["id"])
        notes = " · ".join(x for x in (e["id"], names.get(k, k), sig, "가정 인터페이스 — 검토 필요" if e["attrs"].get("assumed") else "") if x)
        o.append(f'<connector xmi:idref="{g}"><source xmi:idref="{gid(a["id"])}"><model type="Component" name={q(a["title"])}/></source>'
                 f'<target xmi:idref="{gid(b["id"])}"><model type="Component" name={q(b["title"])}/></target>'
                 f'<properties ea_type="InformationFlow" direction="Source -&gt; Destination" stereotype={q(k)}/>'
                 f'<documentation value={q(notes)}/><labels mt={q(e["title"])}/>'
                 '<tags>' + "".join(f'<tag xmi:id="{gid(e["id"] + "/t/" + n)}" name={q(n)} value={q(v)} modelElement="{g}"/>'
                                    for n, v in (("ALM_ID", e["id"]), ("SignalClass", k), ("Signals", sig)) if v) + '</tags></connector>')
    o += ['</connectors>', '<diagrams>',
          f'<diagram xmi:id="{dg}"><model package="{pk}" localID="1" owner="{pk}"/>'
          f'<properties name={q(D["name"] + " 블록도")} type="Component"/><project author="ECU-ALM" version="1.0"/><elements>']
    for n, b in enumerate(D["blocks"], 1):
        x, y = D["pos"][b["id"]]
        o.append(f'<element geometry="Left={x};Top={y};Right={x + NODE_W};Bottom={y + NODE_H};" subject="{gid(b["id"])}" seqno="{n}" style=""/>')
    o += ['</elements></diagram>', '</diagrams>', '</xmi:Extension>', '</xmi:XMI>']
    return "\n".join(o)


def import_arch(repo: Repo, cfg: dict, data: dict, user: str = "arch") -> dict:
    canvas = data.get("canvas", "HWE2")
    typ = _block_type(canvas)
    keymap: dict[str, str] = {}
    created, updated = [], []
    existing = repo.items(type_=typ)
    for b in data.get("blocks", []):
        key = b.get("key") or b.get("id") or b["title"]
        cur = repo.get(b["id"]) if b.get("id") and repo.get(b["id"]) and repo.get(b["id"])["type"] == typ else None
        cur = cur or next((e for e in existing if e["title"] == b["title"]), None)
        attrs = {"asil": b.get("asil", "QM")}
        if b.get("hw"):
            attrs["hw"] = b["hw"]
        lay = b.get("layout") or {}
        if cur is None:
            cur = create_block(repo, cfg, canvas, b["title"], b.get("text", ""), b.get("domain", "GEN"),
                               lay.get("x", 40), lay.get("y", 40), attrs, user=user)
            created.append(cur["id"])
        else:
            changed = {k: v for k, v in attrs.items() if cur["attrs"].get(k) != v}
            text = b.get("text") if b.get("text") and b.get("text") != cur["text"] else None
            if changed or text:
                ops.edit_item(repo, cfg, cur["id"], text=text, attrs=changed or None, user=user)
                updated.append(cur["id"])
            if lay:
                set_layout(repo, {cur["id"]: lay})
        keymap[key] = cur["id"]
        # trace hints: realise a system element, be controlled by a SW component
        for title in b.get("refines_title", []):
            el = next((i for i in repo.items(type_="SYS3") if i["title"] == title), None)
            if el and typ == "HWE2":
                repo.add_link(cur["id"], "refines", el["id"])
        for title in b.get("controlled_by_title", []):
            sw = next((i for i in repo.items(type_="SWE2") if i["title"] == title), None)
            if sw and typ == "HWE2":
                repo.add_link(sw["id"], "controls", cur["id"])
    ifs_now = [i for i in repo.items(type_="IF") if i["attrs"].get("canvas") == canvas]
    n_if = 0
    for f in data.get("interfaces", []):
        src, dst = keymap.get(f["from"], f["from"]), keymap.get(f["to"], f["to"])
        if not repo.get(src) or not repo.get(dst):
            continue
        same = next((i for i in ifs_now if i["attrs"].get("from") == src and i["attrs"].get("to") == dst and i["title"] == f["name"]), None)
        if same is None:
            it = create_interface(repo, cfg, canvas, src, dst, f["name"], f.get("signal_class", "digital"), f.get("signals"), user=user)
            keymap[f.get("key") or it["id"]] = it["id"]
            n_if += 1
        else:
            keymap[f.get("key") or same["id"]] = same["id"]
    n_tc = 0
    for t in data.get("tests", []):
        tc_type = t.get("type", "HWE3_TC")
        cur = next((i for i in repo.items(type_=tc_type) if i["title"] == t["title"]), None)
        if cur is None:
            cur = ops.create_item(repo, cfg, tc_type, t["text"], domain=t.get("domain"), title=t["title"],
                                  attrs={k: t[k] for k in ("kind", "tool", "pass_criteria", "expected", "pre_condition") if k in t},
                                  user=user)
            n_tc += 1
        keymap[t.get("key") or cur["id"]] = cur["id"]
        for v in t.get("verifies", []):
            tgt = keymap.get(v, v)
            if repo.get(tgt):
                repo.add_link(cur["id"], "verifies", tgt)
    repo.commit()
    res = {"canvas": canvas, "created": created, "updated": updated, "interfaces": n_if, "tests": n_tc, "results": 0}
    if data.get("results"):
        rows = [{**r, "tc": keymap.get(r["tc"], r["tc"])} for r in data["results"]]
        res["results"] = len(ingest_results(repo, cfg, {"results": rows}, user=user)["updated"])
    return res


def load_sample(repo: Repo, cfg: dict, user: str = "sample") -> dict:
    return import_arch(repo, cfg, json.loads(SAMPLE.read_text(encoding="utf-8")), user=user)
