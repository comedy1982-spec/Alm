"""Functional safety (ISO 26262) on top of the requirement chain.

Safety goals come from the hazard analysis (record kind SG) with S / E / C and an ASIL.
The requirements that realise a goal are attached to it, and from there the ASIL has to
be carried down the trace chain: a requirement may only have a lower ASIL than what it
is derived from when a decomposition is documented ("ASIL 분해 근거" column).
Safety analyses (FMEA / FTA / DFA) are records of kind SA.
"""
from __future__ import annotations

from collections import defaultdict

RANK = {"QM": 0, "A": 1, "B": 2, "C": 3, "D": 4}
REQ = ("CRS", "SYS2", "SWE1", "HWE1")


def determine(s: str, e: str, c: str) -> str:
    """ISO 26262-3 table 4: ASIL from severity, exposure and controllability classes."""
    try:
        sv, ev, cv = int(s[1:]), int(e[1:]), int(c[1:])
    except (ValueError, IndexError, TypeError):
        return ""
    if not sv or not ev or not cv:
        return "QM"
    return {10: "D", 9: "C", 8: "B", 7: "A"}.get(sv + ev + cv, "QM")


def _asil(i) -> str:
    a = str(i["attrs"].get("asil") or "").strip().upper().replace("ASIL", "").strip(" -")
    return a[:1] if a[:1] in "ABCD" and a[:1] else "QM" if a.startswith("QM") else ""


def overview(repo, cfg) -> dict:
    from . import sup
    sup.init(repo)
    items = {i["id"]: i for i in repo.items() if i["status"] != "deleted"}
    up, down = defaultdict(list), defaultdict(list)
    for l in repo.links():
        if l["state"] == "confirmed" and l["src"] in items and l["dst"] in items:
            up[l["src"]].append(l); down[l["dst"]].append(l)
    findings = []
    add = lambda sev, rule, item, msg, related=(): findings.append({"sev": sev, "rule": rule, "item": item, "msg": msg, "related": list(related)})
    goals, covered = [], set()
    for r in sorted(sup.list_records(repo, "SG"), key=lambda r: r["id"]):
        f = r["fields"]
        calc = determine(f.get("severity", ""), f.get("exposure", ""), f.get("controllability", ""))
        stated = f.get("asil", "")
        reqs = [{"id": x["id"], "asil": _asil(items[x["id"]]), "type": items[x["id"]]["type"], "title": items[x["id"]]["title"],
                 "decomp": bool(items[x["id"]]["attrs"].get("asil_decomp"))} for x in r["items"] if x["id"] in items]
        covered.update(x["id"] for x in reqs)
        if calc and stated and calc != stated:
            add("warn", "asil_mismatch", r["id"], f"{r['id']} 안전 목표의 ASIL {stated} 이 S·E·C({f.get('severity')}/{f.get('exposure')}/{f.get('controllability')}) 로 정해지는 ASIL {calc} 과 다릅니다")
        if RANK.get(stated, 0) and not reqs:
            add("warn", "asil_goal_unrealized", r["id"], f"{r['id']} 안전 목표(ASIL {stated})를 구현하는 안전 요구사항이 연결되지 않았습니다")
        low = [x["id"] for x in reqs if RANK.get(x["asil"] or "QM", 0) < RANK.get(stated, 0) and not x["decomp"]]
        if low:
            add("warn", "asil_below_goal", low[0], f"{r['id']} 안전 목표는 ASIL {stated} 인데 연결된 요구사항의 ASIL 이 더 낮습니다 (분해 근거 없음): " + ", ".join(low[:6]), low[1:10])
        goals.append({"id": r["id"], "title": r["title"], "status": r["status"], "asil": stated, "computed": calc, "sec": "/".join(f.get(k, "?") for k in ("severity", "exposure", "controllability")),
                      "safety_goal": f.get("safety_goal", ""), "safe_state": f.get("safe_state", ""), "ftti": f.get("ftti", ""), "reqs": reqs})
    lowered, unverified, matrix = [], [], defaultdict(lambda: defaultdict(int))
    for i in items.values():
        if i["type"] not in REQ:
            continue
        a = _asil(i)
        matrix[i["type"]][a or "미지정"] += 1
        if i["type"] == "CRS":
            continue
        parents = [items[l["dst"]] for l in up[i["id"]] if items[l["dst"]]["type"] in REQ and l["role"] not in ("refers", "relates", "verifies")]
        top = max((RANK.get(_asil(p), 0) for p in parents), default=0)
        if top > RANK.get(a or "QM", 0) and not i["attrs"].get("asil_decomp"):
            hi = next(p for p in parents if RANK.get(_asil(p), 0) == top)
            lowered.append({"id": i["id"], "asil": a or "미지정", "parent": hi["id"], "parent_asil": _asil(hi)})
            add("warn", "asil_lowered", i["id"], f"{i['id']} 의 ASIL({a or '미지정'}) 이 상위 {hi['id']} 의 ASIL {_asil(hi)} 보다 낮습니다 — ASIL 분해 근거를 적거나 등급을 맞추세요", [hi["id"]])
        if RANK.get(a, 0) and not any(l["role"] == "verifies" for l in down[i["id"]]):
            unverified.append(i["id"])
            add("warn" if i["status"] == "approved" else "info", "asil_unverified", i["id"], f"ASIL {a} 요구사항 {i['id']} 에 검증 수단(TC)이 없습니다")
        if goals and i["type"] == "SYS2" and RANK.get(a, 0) and i["id"] not in covered:
            add("info", "asil_no_goal", i["id"], f"ASIL {a} 시스템 요구사항 {i['id']} 이 어느 안전 목표에도 연결되지 않았습니다")
    analyses = sup.list_records(repo, "SA")
    for r in analyses:
        if r["fields"].get("residual") == "추가 조치 필요" and r["status"] == "closed":
            add("warn", "safety_analysis_open_risk", r["id"], f"{r['id']} 안전 분석이 '추가 조치 필요' 상태로 종결됐습니다")
    order = ["D", "C", "B", "A", "QM", "미지정"]
    return {"goals": goals, "lowered": lowered, "unverified": unverified, "findings": findings, "levels": order,
            "matrix": [{"type": t, "aspice": cfg["types"][t]["aspice"], **{k: matrix[t].get(k, 0) for k in order}} for t in REQ if t in matrix],
            "kpi": {"goals": len(goals), "mismatch": sum(1 for f in findings if f["rule"] == "asil_mismatch"),
                    "unrealized": sum(1 for f in findings if f["rule"] == "asil_goal_unrealized"), "lowered": len(lowered),
                    "unverified": len(unverified), "analyses": len(analyses),
                    "analyses_open": sum(1 for r in analyses if r["status"] != "closed"),
                    "safety_reqs": sum(1 for i in items.values() if i["type"] in REQ[1:] and RANK.get(_asil(i), 0))}}


def audit_findings(repo, cfg) -> list[dict]:
    return overview(repo, cfg)["findings"]
