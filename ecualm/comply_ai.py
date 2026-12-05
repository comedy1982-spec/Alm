"""Compliance answers proposed from the development history, with the evidence and a cost review.

Most customer requirements were answered before. For every customer requirement of this project the earlier
projects in the workspace are searched for the same requirement (customer ID, identical text, or very similar text):

Any number of earlier projects can be used. Each is read through a history index (one compact file per project,
rebuilt only when that project changed). When several projects know a requirement, the most recently updated one is
the primary reference, the others are listed; if they answered differently the row is marked as a conflict.

  same      the earlier answer (status, comment, deviation) is proposed again; the evidence names the project, the
            requirement, who answered when, and what was derived and verified from it (SYS.2 / SWE.1 / HWE.1 / TC results)
  changed   the earlier answer no longer covers the text: "Under Review" is proposed with what changed (values)
  new       nothing to take over: the status stays Open; the closest related requirements are named

A separate cost review (none / low / medium / high + the reasons) is written for every requirement: reuse of
what exists, rework after a change, or new development with its cost drivers (hardware, safety, test equipment …).
No prices are estimated — the tool has no price data.

With an AI provider connected, changed and new requirements (and their related history) are judged by the model,
which may propose a status and writes the evidence and the cost review. Nothing is saved until the reviewed
proposal is applied; every saved field is stamped and logged like a manual answer.
"""
from __future__ import annotations

import difflib
import json
import re
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import compliance, reuse
from .classify import quantities
from .llm import chat_call

COST = compliance.COST
_norm = reuse._norm
_HW = r"전압|전류|회로|커넥터|하네스|센서|PCB|소자|부품|반도체|MCU|메모리 용량|방수|방진|하우징|EMC|CISPR|ISO 16750|ESD|암전류|정격|발열|방열"
_TEST = r"내구|다이나모|차량 시험|실차|환경 시험|진동|염수|열충격|챔버|시험 장비|HIL"
_SEC = r"SecOC|HSM|사이버보안|보안|secure|21434|R155|R156|OTA|부트로더"
_PROC = r"문서|제출|보고|회의|일정|납품|감사|심사|프로세스|ASPICE|계획서|추적성"


def _grams(t: str) -> set:
    t = re.sub(r"\s+", "", t.lower())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _down_summary(items: dict, down: dict, root: str) -> dict:
    ids = reuse._reach(root, down)
    by = Counter(items[i]["type"] for i in ids if i in items)
    res = Counter((items[i]["attrs"].get("result") or {}).get("status", "") for i in ids if i in items and items[i]["type"].endswith("_TC"))
    tc = sum(v for k, v in by.items() if k.endswith("_TC"))
    return {"total": len(ids), "sys2": by.get("SYS2", 0), "swe1": by.get("SWE1", 0), "hwe1": by.get("HWE1", 0), "tc": tc,
            "pass": res.get("PASS", 0), "fail": res.get("FAIL", 0), "approved": sum(1 for i in ids if i in items and items[i]["status"] == "approved")}


def _down_text(d: dict) -> str:
    if not d["total"]:
        return "하위 산출물 없음"
    parts = [f"{k} {d[v]}" for k, v in (("SYS.2", "sys2"), ("SWE.1", "swe1"), ("HWE.1", "hwe1")) if d[v]]
    if d["tc"]:
        run = d["pass"] + d["fail"]
        parts.append(f"TC {d['tc']}" + (f" (PASS {d['pass']}" + (f" · FAIL {d['fail']}" if d["fail"] else "") + ")" if run else " (미실행)"))
    return " · ".join(parts)


def _value_changes(old: str, new: str) -> list[str]:
    a, b = quantities(old), quantities(new)
    out = []
    if [x["raw"] for x in a] != [x["raw"] for x in b]:
        for x, y in zip(a, b):
            if x["raw"] != y["raw"]:
                out.append(f"{x['raw']} → {y['raw']}")
        if len(b) > len(a):
            out += [f"추가: {y['raw']}" for y in b[len(a):]]
        if len(a) > len(b):
            out += [f"삭제: {x['raw']}" for x in a[len(b):]]
    return out[:5]


def _drivers(text: str, asil: str) -> list[str]:
    d = []
    if re.search(_HW, text, re.I):
        d.append("HW 설계·부품(BOM) 영향 가능")
    if (asil or "").strip().upper()[:1] in ("B", "C", "D"):
        d.append(f"ASIL {asil} — 안전 분석·검증 추가")
    if re.search(_TEST, text, re.I):
        d.append("시험 장비·환경 시험 필요")
    if re.search(_SEC, text, re.I):
        d.append("보안 기능·키 관리 영향")
    return d


def _cost_new(text: str, asil: str) -> tuple[str, str]:
    d = _drivers(text, asil)
    if not d and re.search(_PROC, text):
        return "low", "신규 요구사항이나 문서·프로세스 성격 — 개발 물량 영향 작음"
    hard = any(x.startswith(("HW", "시험")) for x in d) or (asil or "").strip().upper()[:1] in ("C", "D")
    return ("high" if hard else "medium"), "신규 개발 (재사용할 이력 없음)" + (" — " + "; ".join(d) if d else " — SW 개발·검증 물량 추가")


def _cost_changed(text: str, asil: str, d: dict, vals: list[str]) -> tuple[str, str]:
    dr = _drivers(text, asil)
    lvl = "high" if d["total"] >= 6 or (asil or "").strip().upper()[:1] in ("C", "D") or any(x.startswith("HW") for x in dr) else "medium"
    work = (f"기존 하위 {d['total']}건 재검토" + (f", TC {d['tc']}건 재시험" if d["tc"] else "")) if d["total"] else "기존 하위 산출물 없음 — 신규 전개 필요"
    return lvl, "요구사항 변경" + (f" ({', '.join(vals)})" if vals else "") + f" — {work}" + ("; " + "; ".join(dr) if dr else "")


def _cost_same(prev: str, d: dict) -> tuple[str, str]:
    if prev in ("Not Accept", "Not Applicable", "Noted"):
        return "none", f"이전과 같은 회신({prev}) — 개발 대상 아님"
    if not d["total"]:
        return "medium", "문장은 같지만 이전 프로젝트에 하위 산출물이 없음 — 전개·검증 물량 필요"
    if d["fail"]:
        return "low", f"기존 산출물 재사용 ({_down_text(d)}) — FAIL {d['fail']}건 재검증 필요"
    if d["tc"] and not (d["pass"] + d["fail"]):
        return "low", f"기존 산출물 재사용 ({_down_text(d)}) — 시험은 미실행이라 검증 물량 남음"
    return "none", f"기존 산출물 그대로 재사용 가능 ({_down_text(d)})"


INDEX_VERSION = 2


def snapshot(repo, cfg: dict, pid: str, name: str) -> dict:
    """Everything the matching needs from one earlier project, in compact form: its customer requirements with the
    answer given and a summary of what was derived and tested from each. This is what the history index stores."""
    items, down = reuse._graph(repo, reuse._allowed(cfg, "req_tc"))
    rows = []
    for i in items.values():
        if i["type"] != "CRS":
            continue
        at = i["attrs"]
        meta = (at.get("compliance_meta") or {}).get("status") or {}
        who = " · ".join(x for x in (meta.get("by") or at.get("compliance_by", ""), (meta.get("at") or at.get("compliance_at", ""))[:10]) if x)
        d = _down_summary(items, down, i["id"])
        rows.append({"id": i["id"], "native_id": at.get("native_id", ""), "fp": i["fingerprint"], "text": i["text"],
                     "asil": at.get("asil", ""), "status": compliance.normalize(at.get("compliance", "")), "comment": at.get("comment", ""),
                     "deviation": at.get("deviation", ""), "by": who, "cost": at.get("cost_impact", ""), "down": d})
    return {"v": INDEX_VERSION, "id": pid, "name": name, "rows": rows}


def load_history(cache_dir, pid: str, name: str, root, cfg: dict) -> dict:
    """Snapshot of an earlier project through the history index: one small JSON file per project in the workspace,
    rebuilt only when that project's database has changed. Reading 50 unchanged projects opens no database."""
    from pathlib import Path
    from .db import Repo
    db = Path(root) / ".alm" / "alm.db"
    st = db.stat() if db.exists() else None
    key = [st.st_mtime_ns, st.st_size] if st else [0, 0]
    f = Path(cache_dir) / f"{pid}.json"
    try:
        snap = json.loads(f.read_text(encoding="utf-8"))
        if snap.get("v") == INDEX_VERSION and snap.get("key") == key:
            snap.update(name=name, cached=True)
            return snap
    except (OSError, ValueError):
        pass
    r = Repo(Path(root))
    try:
        snap = snapshot(r, cfg, pid, name)
    finally:
        r.con.close()
    st = db.stat() if db.exists() else None          # opening may touch the file: key on what is there now
    snap["key"] = [st.st_mtime_ns, st.st_size] if st else [0, 0]
    snap["updated"] = st.st_mtime if st else 0
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass
    snap["cached"] = False
    return snap


def _ref(h: dict, a: dict) -> str:
    return f"{h['name']} {a['id']}" + (f" ({a['native_id']})" if a.get("native_id") else "")


def plan_local(repo, cfg: dict, sources: list[dict], answered: bool = True) -> dict:
    """sources: snapshots of earlier projects (or {"id", "name", "repo"}). Any number; when several know the same
    requirement the most recently updated project is the primary reference and the others are listed with it.
    Database access to this project only, no AI."""
    labels = {s["label"]: s for s in compliance.statuses(cfg)}
    hist = []
    for s in sources:
        snap = snapshot(s["repo"], cfg, s["id"], s["name"]) if "repo" in s else s
        theirs = snap["rows"]
        by_native, by_fp = {}, {}
        for a in theirs:
            a["down_text"] = _down_text(a["down"])
            if a["native_id"]:
                by_native.setdefault(a["native_id"], a)
            by_fp.setdefault(a["fp"], a)
        hist.append({"id": snap["id"], "name": snap["name"], "theirs": theirs, "by_native": by_native, "by_fp": by_fp,
                     "updated": snap.get("updated", 0), "answered": sum(1 for a in theirs if a["status"])})
    hist.sort(key=lambda h: -h["updated"])                  # newest project first: it wins a tie
    # fuzzy matching runs over distinct texts only: carry-over projects repeat most sentences
    uniq: dict = {}
    for hi, h in enumerate(hist):
        for a in h["theirs"]:
            u = uniq.get(a["fp"])
            if not u:
                u = uniq[a["fp"]] = {"norm": _norm(a["text"]), "grams": _grams(a["text"]), "text": a["text"], "at": []}
            u["at"].append((hi, a))
    inv: dict = {}
    for fp, u in uniq.items():
        for g in u["grams"]:
            inv.setdefault(g, []).append(fp)
    names = ", ".join(h["name"] for h in hist[:6]) + (f" 외 {len(hist) - 6}개" if len(hist) > 6 else "") or "없음"

    def similar(text: str, top: int = 6) -> list:
        """[(jaccard, fp)] of the closest distinct history texts, through the bigram index."""
        g = _grams(text)
        hits = Counter()
        for x in g:
            lst = inv.get(x)
            if lst and len(lst) <= 400:                       # skip bigrams nearly every text has
                hits.update(lst)
        out = [(n / max(1, len(g) + len(uniq[fp]["grams"]) - n), fp) for fp, n in hits.most_common(40)]
        return sorted(out, reverse=True)[:top]

    M = compliance.matrix(repo, cfg)
    rows = []
    for r in M["rows"]:
        nb = _norm(r["text"])
        fp = repo.get(r["id"])["fingerprint"]
        found = {}              # project index -> (same, sim, how, row)
        for hi, h in enumerate(hist):
            a = h["by_native"].get(r["native_id"]) if r["native_id"] else None
            how = "id" if a else ""
            if not a and fp in h["by_fp"]:
                a, how = h["by_fp"][fp], "text"
            if a:
                same = _norm(a["text"]) == nb
                found[hi] = (same, 1.0 if same else difflib.SequenceMatcher(None, _norm(a["text"]), nb, autojunk=False).ratio(), how, a)
        near = similar(r["text"]) if len(nb) >= 12 else []
        for j, ufp in near[:3]:
            u = uniq[ufp]
            s2 = 1.0 if u["norm"] == nb else difflib.SequenceMatcher(None, u["norm"], nb, autojunk=False).ratio()
            if s2 < 0.8:
                continue
            for hi, a in u["at"]:
                if hi not in found or (not found[hi][0] and s2 > found[hi][1]):
                    found[hi] = (s2 == 1.0, s2, "similar", a)
        row = {"id": r["id"], "native_id": r["native_id"], "section": r["section"], "text": r["text"], "asil": r["asil"],
               "current": {k: r[k] for k in ("status", "comment", "deviation", "basis", "cost", "cost_note")},
               "locked": bool(r["status"]), "mode": "rule", "source": None, "others": [], "related": [], "conflict": False,
               "status": "", "comment": "", "deviation": "", "basis": "", "cost": "", "cost_note": "", "on": True}
        if found:
            order = sorted(found, key=lambda hi: (-int(found[hi][0]), -int(bool(found[hi][3]["status"])), hi, -found[hi][1]))
            pi = order[0]
            same, sim, how, a = found[pi]
            h = hist[pi]
            prev, d, who, ref = a["status"], a["down"], a["by"], _ref(hist[pi], a)
            src = lambda hi: {"project": hist[hi]["id"], "project_name": hist[hi]["name"], "id": found[hi][3]["id"],
                              "native_id": found[hi][3]["native_id"], "text": found[hi][3]["text"], "match": found[hi][2],
                              "similarity": round(found[hi][1], 2), "same": found[hi][0], "status": found[hi][3]["status"],
                              "comment": found[hi][3]["comment"], "deviation": found[hi][3]["deviation"], "by": found[hi][3]["by"],
                              "down": found[hi][3]["down"], "down_text": found[hi][3]["down_text"]}
            row["source"] = src(pi)
            row["others"] = [src(hi) for hi in order[1:]]
            if same:
                row["match"] = "same"
                peers = [found[hi][3] for hi in order if found[hi][0] and found[hi][3]["status"]]
                answers = list(dict.fromkeys(x["status"] for x in peers))
                if prev and prev in labels and labels[prev].get("final", True):
                    row.update(status=prev, comment=a["comment"], deviation=a["deviation"])
                    row["basis"] = (f"{ref} 와 동일한 요구사항 — 당시 '{prev}' 로 회신" + (f" ({who})" if who else "")
                                    + f". 개발 이력: {a['down_text']}" + (f", 승인 {d['approved']}건" if d["approved"] else "") + ".")
                elif prev:
                    row.update(status=prev if prev in labels else "Under Review", comment=a["comment"])
                    row["basis"] = f"{ref} 와 동일한 요구사항 — 이전 프로젝트에서도 '{prev}' 로 확정되지 않았음. 개발 이력: {a['down_text']}."
                else:
                    row["basis"] = f"{ref} 와 동일한 요구사항이지만 이전 프로젝트에 회신 기록이 없음. 개발 이력: {a['down_text']}."
                    if d["total"]:
                        row["status"] = "Accept" if "Accept" in labels else ""
                        row["basis"] += " 회신은 없었으나 하위 산출물까지 개발되어 수용으로 제안."
                row["cost"], row["cost_note"] = _cost_same(prev or row["status"], d)
                if len(answers) > 1:              # the earlier projects did not answer alike: a person decides
                    row["conflict"] = True
                    row["status"] = "Under Review" if "Under Review" in labels else ""
                    row["comment"] = row["deviation"] = ""
                    row["basis"] = ("기존 프로젝트 간 회신이 다름 — " + "; ".join(
                        f"{_ref(hist[hi], found[hi][3])}: '{found[hi][3]['status']}'" + (f" ({found[hi][3]['deviation'][:80]})" if found[hi][3]["deviation"] else "")
                        for hi in order if found[hi][0] and found[hi][3]["status"]) + f". 가장 최근 프로젝트는 {h['name']}. 개발 이력: {a['down_text']}.")
                elif len(peers) > 1:
                    row["basis"] += f" 같은 회신을 한 프로젝트 {len(peers)}개: " + ", ".join(
                        hist[hi]["name"] for hi in order if found[hi][0] and found[hi][3]["status"]) + "."
            else:
                row["match"] = "changed"
                vals = _value_changes(a["text"], r["text"])
                row["changes"] = vals
                row["status"] = "Under Review" if "Under Review" in labels else ""
                row["basis"] = (f"{ref} 에서 변경된 요구사항 (유사도 {round(sim * 100)}%" + (f", 변경 값: {', '.join(vals)}" if vals else "")
                                + f"). 이전 회신: '{prev or '없음'}'" + (f" — {a['comment'][:160]}" if a["comment"] else "")
                                + (f" / 편차: {a['deviation'][:160]}" if a["deviation"] else "") + f". 개발 이력: {a['down_text']}. 변경분 재검토 필요."
                                + (f" 다른 프로젝트 {len(row['others'])}개에도 변경 전 요구사항 있음." if row["others"] else ""))
                row["cost"], row["cost_note"] = _cost_changed(r["text"], r["asil"], d, vals)
        else:
            row["match"] = "new"
            for j, ufp in near:
                if j < 0.3 or len(row["related"]) >= 3:
                    break
                hi, a = uniq[ufp]["at"][0]
                row["related"].append({"project_name": hist[hi]["name"], "id": a["id"], "text": a["text"][:300], "similarity": round(j, 2),
                                       "status": a["status"], "comment": a["comment"][:200], "down_text": a["down_text"],
                                       "projects": len(uniq[ufp]["at"])})
            row["basis"] = (f"기존 프로젝트({names})에 일치하는 요구사항 없음 — 신규 요구사항." if hist else "비교할 기존 프로젝트가 없음 — 신규 요구사항으로 검토.")
            if row["related"]:
                row["basis"] += " 관련 이력: " + "; ".join(
                    f"{x['project_name']} {x['id']} ({x['status'] or '회신 없음'}, {x['down_text']})" for x in row["related"])
            row["cost"], row["cost_note"] = _cost_new(r["text"], r["asil"])
        if row["locked"]:                 # already answered here: the answer is not touched, only empty evidence / cost are filled
            row["status"], row["comment"], row["deviation"] = r["status"], r["comment"], r["deviation"]
            row["on"] = bool(answered) and not (r["basis"] and r["cost"])
            if r["basis"]:
                row["basis"] = r["basis"]
            if r["cost"]:
                row["cost"], row["cost_note"] = r["cost"], r["cost_note"]
        rows.append(row)
    used = Counter(r["source"]["project"] for r in rows if r["source"])
    plan = {"mode": "rule", "rows": rows, "statuses": [s["label"] for s in compliance.statuses(cfg)], "cost_levels": COST,
            "sources": [{"id": h["id"], "name": h["name"], "requirements": len(h["theirs"]), "answered": h["answered"],
                         "primary": used.get(h["id"], 0)} for h in hist],
            "history": {"projects": len(hist), "requirements": sum(len(h["theirs"]) for h in hist), "distinct": len(uniq)},
            "ai_status": "", "model": ""}
    plan["summary"] = _summary(rows)
    return plan


def _summary(rows: list[dict]) -> dict:
    c = Counter(r["match"] for r in rows)
    todo = [r for r in rows if not r["locked"]]
    return {"total": len(rows), "same": c.get("same", 0), "changed": c.get("changed", 0), "new": c.get("new", 0),
            "locked": sum(1 for r in rows if r["locked"]), "conflict": sum(1 for r in rows if r.get("conflict")), "proposed": sum(1 for r in todo if r["status"]),
            "ai": sum(1 for r in rows if r["mode"] == "ai"),
            "cost": dict(Counter(r["cost"] or "" for r in rows))}


SYSTEM = """당신은 자동차 ECU 공급사의 시스템 엔지니어다. 고객 요구사항(ASPICE SYS.1)마다 Compliance 회신 초안과 그 근거, 비용 검토를 쓴다.
입력의 각 요구사항에는 기존 프로젝트의 개발 이력(history: 같은/변경 전 요구사항과 당시 회신·하위 산출물·시험 결과, related: 비슷한 요구사항)이 붙어 있다.
규칙:
- status 는 statuses 목록의 값 중 하나, 또는 판단할 근거가 부족하면 "" (Open 유지). 이력이 뒷받침할 때만 Accept 계열을 제안한다. 근거 없이 수용하지 않는다.
- 이력에서 값이 바뀐 요구사항은 바뀐 값이 기존 설계·시험 결과로 충족되는지 알 수 없으면 "Under Review", 고객에게 물어야 풀리는 모호함이면 "Clarification Needed" 로 하고 comment 에 질문을 쓴다.
- "Accept with Deviation" 은 deviation 에 편차·대안을, 코멘트가 필요한 상태는 comment 에 사유를 반드시 쓴다.
- basis(근거): 어느 프로젝트의 어느 요구사항·회신·산출물·시험 결과에 근거했는지 1~3문장. 입력에 없는 사실, 시험 결과, 수치를 지어내지 않는다. 이력이 없으면 없다고 쓴다.
- cost: none | low | medium | high. cost_note: 왜 그 수준인지(재사용 / 변경 재작업 / 신규 개발, HW·BOM, 안전, 시험 장비, 보안 등 비용 요인) 1~2문장. 금액·공수 숫자는 입력에 없으면 쓰지 않는다.
JSON 만 출력: {"items": {"<id>": {"status": "", "comment": "", "deviation": "", "basis": "", "cost": "", "cost_note": ""}}}"""


def _json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0)) if m else {}


def enrich(cfg: dict, plan: dict, progress=None, batch: int = 8, workers: int = 4, call=None) -> dict:
    """The AI part: changed and new requirements are judged with their history. No database access."""
    from .assistant import status
    st = status(cfg)
    if st["mode"] != "llm":
        plan["ai_status"] = "AI 가 연결되어 있지 않아 이력 대조와 규칙으로만 제안을 만들었습니다 (변경·신규 요구사항의 수용 판단은 하지 않음)."
        return plan
    call = call or chat_call
    todo = [r for r in plan["rows"] if not r["locked"] and (r["match"] in ("changed", "new") or r.get("conflict"))]
    chunks = [todo[i:i + batch] for i in range(0, len(todo), batch)]
    done, failed, lock = [0], [], threading.Lock()
    labels = set(plan["statuses"])

    def run(chunk):
        payload = []
        for r in chunk:
            p = {"id": r["id"], "customer_id": r["native_id"], "section": r["section"][:80], "text": r["text"][:1500], "asil": r["asil"]}
            s = r["source"]
            if s:
                p["history"] = {"project": s["project_name"], "id": s["id"], "previous_text": s["text"][:1200], "similarity": s["similarity"],
                                "changed_values": r.get("changes") or [], "previous_status": s["status"], "previous_comment": s["comment"][:400],
                                "previous_deviation": s["deviation"][:400], "developed": s["down_text"]}
            if r.get("others"):
                p["other_projects"] = [{"project": o["project_name"], "id": o["id"], "same_text": o["same"], "status": o["status"],
                                        "deviation": o["deviation"][:200], "developed": o["down_text"]} for o in r["others"][:5]]
            if r["related"]:
                p["related"] = [{"project": x["project_name"], "id": x["id"], "text": x["text"], "status": x["status"],
                                 "comment": x["comment"], "developed": x["down_text"]} for x in r["related"]]
            payload.append(p)
        try:
            j = _json(call(cfg, SYSTEM, [{"role": "user", "content": json.dumps(
                {"statuses": plan["statuses"], "requirements": payload}, ensure_ascii=False)}], max_tokens=5000, timeout=240))
            items = j.get("items") or {}
            for r in chunk:
                x = items.get(r["id"])
                if not isinstance(x, dict):
                    continue
                s = str(x.get("status", "")).strip()
                r["status"] = s if s in labels else ""
                r["comment"] = str(x.get("comment", "")).strip()[:1500]
                r["deviation"] = str(x.get("deviation", "")).strip()[:1500]
                if str(x.get("basis", "")).strip():
                    r["basis"] = str(x["basis"]).strip()[:1500]
                if x.get("cost") in COST:
                    r["cost"] = x["cost"]
                    r["cost_note"] = str(x.get("cost_note", "")).strip()[:800] or r["cost_note"]
                r["mode"] = "ai"
        except Exception as e:
            with lock:
                failed.append(str(e)[:120])
        with lock:
            done[0] += len(chunk)
            if progress:
                progress(done[0], len(todo), "이력 대조·판단")

    if chunks:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(chunks)))) as ex:
            list(ex.map(run, chunks))
    n = sum(1 for r in todo if r["mode"] == "ai")
    plan["mode"] = "ai" if n else "rule"
    plan["model"] = st["model"]
    if failed:
        plan["ai_status"] = (f"AI 호출 일부 실패 — {len(todo) - n}건은 규칙 기반 제안입니다 ({failed[0]})" if n
                             else f"AI 호출 실패 — 규칙 기반 제안만 표시합니다 ({failed[0]})")
    plan["summary"] = _summary(plan["rows"])
    return plan


def apply(repo, cfg: dict, rows: list[dict], user: str) -> dict:
    """Save the reviewed proposals. A requirement that already has an answer keeps it: only its empty evidence and
    cost fields are filled."""
    types = set(next(s for s in cfg["stages"] if s["id"] == "SYS1")["types"])
    out = {"updated": 0, "status": 0, "cost": 0, "skipped": []}
    for r in rows:
        it = repo.get(r.get("id", ""))
        if not it or it["type"] not in types or it["status"] == "deleted":
            out["skipped"].append({"id": r.get("id", ""), "why": "고객 요구사항이 아님"}); continue
        a = it["attrs"]
        answered = bool(compliance.normalize(a.get("compliance", "")))
        vals = {}
        if not answered:
            for k in ("status", "comment", "deviation"):
                v = str(r.get(k) or "").strip()
                if v:
                    vals[k] = v
        for k in ("basis", "cost", "cost_note"):
            v = str(r.get(k) or "").strip()
            if v and (not answered or not a.get(compliance.FIELDS[k])):
                vals[k] = v
        if not vals:
            continue
        src = r.get("source") or {}
        via = ("AI 제안" if r.get("mode") == "ai" else "이력 기반 제안") + (f": {src.get('project_name', '')} {src.get('id', '')}" if src else "")
        n = compliance.set_rows(repo, cfg, [r["id"]], vals, user, via=via[:120])["updated"]
        out["updated"] += n
        out["status"] += 1 if n and "status" in vals else 0
        out["cost"] += 1 if n and "cost" in vals else 0
    return out


# ---------------------------------------------------------------- background jobs
JOBS: dict = {}
_jl = threading.Lock()


def start(cfg: dict, plan: dict, use_ai: bool) -> str:
    jid = uuid.uuid4().hex[:12]
    job = {"id": jid, "done": False, "progress": [0, 0, "준비"], "plan": None, "t": time.time()}
    with _jl:
        for k in [k for k, v in JOBS.items() if time.time() - v["t"] > 3600]:
            del JOBS[k]
        JOBS[jid] = job

    def run():
        try:
            if use_ai:
                enrich(cfg, plan, lambda a, b, what: job.update(progress=[a, b, what]))
            else:
                plan["ai_status"] = "AI 를 쓰지 않고 이력 대조와 규칙으로 제안을 만들었습니다."
        except Exception as e:
            plan["ai_status"] = f"AI 단계 실패 — 규칙 기반 제안만 표시합니다 ({e})"[:200]
        job["plan"] = plan
        job["done"] = True
    threading.Thread(target=run, daemon=True).start()
    return jid


def job(jid: str) -> dict:
    j = JOBS.get(jid)
    if not j:
        raise KeyError("분석 작업을 찾을 수 없습니다 (서버가 다시 시작됐을 수 있음) — 다시 분석하세요")
    return {"id": jid, "done": j["done"], "progress": j["progress"], "plan": j["plan"] if j["done"] else None}
