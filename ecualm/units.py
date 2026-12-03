"""SW units: detailed design (SWE.3) and unit verification (SWE.4) side by side.

PAM 4.0 SWE.4 asks for verification *measures* per unit, not only unit tests: static
analysis, code review and unit tests each leave a result here, next to the unit they
belong to. Which measures a unit needs and the coverage it has to reach come from
alm.json -> unit_verification.
"""
from __future__ import annotations

import time
from collections import defaultdict

from . import ops
from .db import Repo

MEASURES = {"static": "정적 분석", "review": "코드 리뷰", "test": "유닛 테스트"}
RESULTS = ["", "PASS", "FAIL"]
DEFAULT = {"required": ["static", "review", "test"], "coverage": {"statement": 100, "branch": 80}}
VERDICTS = {"verified": "검증 완료", "failed": "불합격", "partial": "진행 중", "none": "미착수"}


def settings(cfg: dict) -> dict:
    u = {**DEFAULT, **(cfg.get("unit_verification") or {})}
    u["required"] = [m for m in u.get("required") or [] if m in MEASURES]
    u["coverage"] = {k: float(v) for k, v in (u.get("coverage") or {}).items() if k in ("statement", "branch", "mcdc")}
    return u


def _num(v):
    try:
        return float(v) if v not in ("", None) else None
    except (TypeError, ValueError):
        raise ValueError(f"숫자가 아닙니다: {v}")


def overview(repo: Repo, cfg: dict) -> dict:
    U = settings(cfg)
    items = {i["id"]: i for i in repo.items()}
    up, down = defaultdict(list), defaultdict(list)
    for l in repo.links():
        if l["state"] == "confirmed" and l["src"] in items and l["dst"] in items:
            up[l["src"]].append(l); down[l["dst"]].append(l)
    rows = []
    for u in sorted((i for i in items.values() if i["type"] == "SWE3" and i["status"] != "deleted"), key=lambda i: i["id"]):
        a = u["attrs"]
        v = a.get("unit_verif") or {}
        tcs = [items[l["src"]] for l in down[u["id"]] if l["role"] == "verifies" and items[l["src"]]["type"] == "SWE4_TC"]
        res = [(t["attrs"].get("result") or {}).get("status") or "NOT_RUN" for t in tcs]
        t = {"total": len(tcs), "pass": res.count("PASS"), "fail": res.count("FAIL"), "blocked": res.count("BLOCKED"),
             "not_run": res.count("NOT_RUN"), "ids": [x["id"] for x in tcs]}
        cov = v.get("coverage") or {}
        state, gaps = {}, []
        for m in U["required"]:
            if m == "test":
                st = "FAIL" if t["fail"] else "PASS" if t["total"] and t["pass"] == t["total"] else ""
                if not t["total"]:
                    gaps.append("유닛 TC 없음")
                elif t["fail"]:
                    gaps.append(f"유닛 TC FAIL {t['fail']}건")
                elif t["pass"] < t["total"]:
                    gaps.append(f"유닛 TC 미실행 {t['total'] - t['pass']}건")
                for k, target in U["coverage"].items():
                    got = cov.get(k)
                    if got is None:
                        gaps.append(f"{k} 커버리지 미기록"); st = st if st == "FAIL" else ""
                    elif got < target:
                        gaps.append(f"{k} 커버리지 {got:g}% < {target:g}%"); st = "FAIL"
            else:
                st = (v.get(m) or {}).get("result", "")
                if not st:
                    gaps.append(f"{MEASURES[m]} 결과 없음")
                elif st == "FAIL":
                    gaps.append(f"{MEASURES[m]} 불합격")
            state[m] = st
        cx, cxt = v.get("complexity"), a.get("complexity_target")
        if cx is not None and cxt not in ("", None) and cx > float(cxt):
            gaps.append(f"복잡도 {cx:g} > 목표 {float(cxt):g}")
        vals = list(state.values())
        over = cx is not None and cxt not in ("", None) and cx > float(cxt)
        verdict = ("failed" if "FAIL" in vals or over else "verified" if vals and all(x == "PASS" for x in vals)
                   else "none" if not any(vals) and not t["pass"] and not cov else "partial")
        rows.append({"id": u["id"], "title": u["title"], "text": u["text"], "status": u["status"], "domain": u["domain"],
                     "file": a.get("c_file", ""), "signature": a.get("function_signature", ""), "complexity_target": cxt,
                     "components": [l["dst"] for l in up[u["id"]] if items[l["dst"]]["type"] == "SWE2"],
                     "tests": t, "verif": v, "state": state, "verdict": verdict, "gaps": gaps})
    n = len(rows)
    cnt = {k: sum(1 for r in rows if r["verdict"] == k) for k in VERDICTS}
    return {"settings": U, "measures": MEASURES, "verdicts": VERDICTS, "rows": rows,
            "kpi": {"total": n, **cnt, "designed": sum(1 for r in rows if r["file"] and r["signature"]),
                    "with_tc": sum(1 for r in rows if r["tests"]["total"]),
                    "by_measure": {m: sum(1 for r in rows if r["state"].get(m) == "PASS") for m in U["required"]}}}


def record(repo: Repo, cfg: dict, unit_id: str, b: dict, user: str) -> dict:
    """Store the results of the non-test measures and the measured coverage / complexity of one unit."""
    u = repo.get(unit_id)
    if not u or u["type"] != "SWE3":
        raise ValueError("SW 유닛(SWE.3)이 아닙니다")
    v = dict(u["attrs"].get("unit_verif") or {})
    now = time.time()
    for m in ("static", "review"):
        if m in b:
            x = b[m] or {}
            if x.get("result", "") not in RESULTS:
                raise ValueError("결과는 PASS / FAIL 또는 빈 값")
            if x.get("result") == "FAIL" and not (x.get("note") or "").strip():
                raise ValueError(f"{MEASURES[m]} 불합격이면 지적 내용을 적어야 합니다")
            v[m] = {"result": x.get("result", ""), "tool": (x.get("tool") or "").strip(), "note": (x.get("note") or "").strip(),
                    "ref": (x.get("ref") or "").strip(), "by": user, "at": now}
    if "coverage" in b:
        cov = {}
        for k in ("statement", "branch", "mcdc"):
            n = _num((b["coverage"] or {}).get(k))
            if n is not None:
                if not 0 <= n <= 100:
                    raise ValueError("커버리지는 0~100 %")
                cov[k] = n
        v["coverage"] = cov
    if "complexity" in b:
        v["complexity"] = _num(b["complexity"])
    v["updated"] = {"by": user, "at": now}
    ops.edit_item(repo, cfg, unit_id, attrs={"unit_verif": v}, user=user, suspect=False)     # a result is not a design change
    return next(r for r in overview(repo, cfg)["rows"] if r["id"] == unit_id)


def audit_findings(repo: Repo, cfg: dict) -> list[dict]:
    out = []
    for r in overview(repo, cfg)["rows"]:
        if r["verdict"] == "failed":
            out.append({"sev": "warn", "rule": "unit_verif_fail", "item": r["id"], "related": r["tests"]["ids"][:10],
                        "msg": f"유닛 {r['title']} 검증 불합격: " + ", ".join(r["gaps"][:4])})
        elif r["status"] == "approved" and r["verdict"] != "verified":
            out.append({"sev": "warn", "rule": "unit_not_verified", "item": r["id"], "related": [],
                        "msg": f"승인된 유닛 {r['title']} 의 검증이 끝나지 않았습니다: " + ", ".join(r["gaps"][:4])})
    return out
