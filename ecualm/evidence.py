"""Assessment evidence package.

For every process in scope the PAM 4.0 base practices are listed with what this
project can show for each: how much is there, where to find it and a self-check
rating. It is a preparation aid - an assessor rates on the evidence, not on these
numbers - and practices the tool cannot see are marked for manual evidence.
"""
from __future__ import annotations

import time
from collections import defaultdict
from pathlib import Path

REQ_BPS = [("BP1", "요구사항 명세", "spec"), ("BP2", "요구사항 구조화", "struct"), ("BP3", "요구사항 분석", "analyze"),
           ("BP4", "운영 환경·시스템 맥락에 대한 영향 분석", "impact"), ("BP5", "일관성 확보 및 양방향 추적성", "trace"),
           ("BP6", "합의된 요구사항 전달", "comm")]
ARCH_BPS = [("BP1", "아키텍처 정적 관점 명세", "static"), ("BP2", "아키텍처 동적 관점 명세", "dynamic"), ("BP3", "아키텍처 분석", "arch_analysis"),
            ("BP4", "일관성 확보 및 양방향 추적성", "trace"), ("BP5", "합의된 아키텍처 전달", "comm")]
VER_BPS = [("BP1", "검증 수단 명세", "tc_spec"), ("BP2", "검증 수단 선택", "select"), ("BP3", "검증 수행", "perform"),
           ("BP4", "일관성 확보 및 양방향 추적성", "trace"), ("BP5", "결과 요약 및 전달", "summarize")]
PROCESSES = [
    ("SYS.1", "요구사항 도출", "SYS1", [("BP1", "이해관계자 기대·요청 수집", "spec"), ("BP2", "요구사항 합의", "agree"),
                                    ("BP3", "이해관계자 요구사항 변경 분석", "changes"), ("BP4", "요구사항 상태 전달", "comm")]),
    ("SYS.2", "시스템 요구사항 분석", "SYS2", REQ_BPS), ("SYS.3", "시스템 아키텍처 설계", "SYS3", ARCH_BPS),
    ("SYS.4", "시스템 통합 및 통합 검증", "SYS4", VER_BPS), ("SYS.5", "시스템 검증", "SYS5", VER_BPS),
    ("SWE.1", "SW 요구사항 분석", "SWE1", REQ_BPS), ("SWE.2", "SW 아키텍처 설계", "SWE2", ARCH_BPS),
    ("SWE.3", "SW 상세설계 및 유닛 구현", "SWE3", [("BP1", "상세설계 정적 관점 명세", "unit_design"), ("BP2", "상세설계 동적 관점 명세", "manual"),
                                           ("BP3", "SW 유닛 개발", "unit_impl"), ("BP4", "일관성 확보 및 양방향 추적성", "trace"),
                                           ("BP5", "합의된 상세설계 전달", "comm")]),
    ("SWE.4", "SW 유닛 검증", "SWE4", [("BP1", "유닛 검증 수단 명세", "unit_tc"), ("BP2", "검증 수단 선택", "unit_select"),
                                    ("BP3", "SW 유닛 검증", "unit_verify"), ("BP4", "일관성 확보 및 양방향 추적성", "trace"),
                                    ("BP5", "결과 요약 및 전달", "summarize")]),
    ("SWE.5", "SW 컴포넌트 검증 및 통합 검증", "SWE5", VER_BPS), ("SWE.6", "SW 검증", "SWE6", VER_BPS),
    ("HWE.1", "HW 요구사항 분석", "HWE1", REQ_BPS), ("HWE.2", "HW 설계", "HWE2", ARCH_BPS),
    ("HWE.3", "HW 설계 대비 검증", "HWE3", VER_BPS), ("HWE.4", "HW 요구사항 대비 검증", "HWE4", VER_BPS),
    ("VAL.1", "밸리데이션", "VAL1", VER_BPS),
    ("SUP.1", "품질 보증", None, [("BP", "품질 보증 활동 기록", "rec:QA"), ("BP", "부적합 사항 해결", "rec_closed:QF")]),
    ("SUP.8", "형상 관리", None, [("BP", "베이스라인 수립", "baseline"), ("BP", "변경 이력 관리", "history")]),
    ("SUP.9", "문제 해결 관리", None, [("BP", "문제 기록·분석", "rec:PR"), ("BP", "문제 해결·종결 추적", "rec_closed:PR")]),
    ("SUP.10", "변경 요청 관리", None, [("BP", "변경 요청 기록·분석", "rec:CR"), ("BP", "변경 요청 종결 추적", "rec_closed:CR")]),
    ("MAN.3", "프로젝트 관리", None, [("BP", "일정·작업 정의", "schedule"), ("BP", "프로세스별 전략·목표 (GP 2.1)", "rec:STR")]),
    ("MAN.5", "리스크 관리", None, [("BP", "리스크 식별·분석", "rec:RSK"), ("BP", "리스크 완화 조치", "risk_mitigation")]),
]
RATING = [(85, "F", "충분히 달성"), (50, "L", "대체로 달성"), (15, "P", "부분 달성"), (-1, "N", "미달성")]


def rate(pct):
    if pct is None:
        return ""
    return next(r for lim, r, _ in RATING if pct > lim)


class _Ctx:
    def __init__(self, repo, cfg):
        from . import dynamic, sup, testruns, units
        self.repo, self.cfg = repo, cfg
        self.stages = {s["id"]: s for s in cfg["stages"]}
        self.items = [i for i in repo.items() if i["status"] != "deleted"]
        self.by_id = {i["id"]: i for i in self.items}
        self.up = defaultdict(list)
        for l in repo.links():
            if l["state"] == "confirmed" and l["role"] not in ("refers", "relates") and l["src"] in self.by_id and l["dst"] in self.by_id:
                self.up[l["src"]].append(l)
        sup.init(repo); testruns.init(repo)
        self.recs = defaultdict(list)
        for r in sup.list_records(repo):
            self.recs[r["kind"]].append(r)
        self.kinds = sup.KINDS
        self.sessions = defaultdict(list)
        for s in testruns.sessions(repo, cfg):
            self.sessions[s["stage"]].append(s)
        self.scen = defaultdict(list)
        for d in dynamic.scenarios(repo, cfg)["scenarios"]:
            self.scen[d["canvas"]].append(d)
        self.units = units.overview(repo, cfg)
        self._tables = {}

    def of(self, st):
        ty = [t for t in self.stages[st]["types"]]
        return [i for i in self.items if i["type"] in ty]

    def table(self, st):
        if st not in self._tables:
            from . import workproducts
            try:
                self._tables[st] = [r for r in workproducts.table(self.repo, self.cfg, st)["rows"] if r.get("type") != "INFO"]
            except Exception:
                self._tables[st] = []
        return self._tables[st]


def _share(n, d):
    return round(n * 100 / d) if d else 0


def _eval(c: _Ctx, pid: str, st, kind: str):
    """-> (percent or None, evidence text, where to look)"""
    S = c.stages.get(st) if st else None
    name = f"{pid} 화면" if S else "지원(SUP)"
    its = c.of(st) if S else []
    n = len(its)
    if kind == "manual":
        return None, "도구에서 관리하지 않는 활동입니다 — 설계 문서·모델 등 별도 증거가 필요합니다", "수동 증거"
    if kind == "spec":
        ap = sum(1 for i in its if i["status"] == "approved")
        return (0 if not n else 50 + _share(ap, n) // 2), f"{n}건 작성, 승인 {ap}건", f"{name} → 라이브 문서 · 표"
    if kind in ("struct", "analyze", "impact"):
        keys = {"struct": ("req_type", "release"), "analyze": ("feasibility", "tech_risk"), "impact": ("impact_analysis",)}[kind]
        rows = c.table(st)
        ok = sum(1 for r in rows if all(str(r["values"].get(k) or "").strip() for k in keys[:1 if kind == "analyze" else None]))
        lab = {"struct": "유형·릴리스 배정", "analyze": "타당성 분석", "impact": "영향 분석"}[kind]
        return _share(ok, len(rows)), f"{lab} 입력 {ok}/{len(rows)}건", f"{name} → 표"
    if kind == "trace":
        if not n:
            return 0, "항목 없음", f"{name} → 추적"
        linked = [i for i in its if c.up[i["id"]]]
        ls = [l for i in its for l in c.up[i["id"]]]
        rv = sum(1 for l in ls if l.get("reviewed_at"))
        sus = sum(1 for l in ls if l["suspect"])
        pct = round(_share(len(linked), n) * 0.6 + _share(rv, len(ls)) * 0.4)
        return pct, f"상위 연결 {len(linked)}/{n}건, 일관성 검토 {rv}/{len(ls)} 링크" + (f", Suspect {sus}" if sus else ""), f"{name} → 추적 · 추적 매트릭스"
    if kind == "comm":
        keys = [pid, st or "", (S or {}).get("name", "")]
        mine = [r for r in c.recs["COM"] if any(k and k in (r["title"] + " " + str(r["fields"].get("reference", "")) + " " + str(r["fields"].get("subject_type", ""))) for k in keys)]
        agreed = [r for r in mine if r["status"] in ("acknowledged", "agreed")]
        bl = len(c.repo.baselines())
        pct = 100 if agreed else 60 if mine else 30 if (c.recs["COM"] or bl) else 0
        return pct, f"이 프로세스의 전달 기록 {len(mine)}건 (수신 확인·합의 {len(agreed)}건), 프로젝트 전체 전달 {len(c.recs['COM'])}건 · 베이스라인 {bl}개", "지원(SUP) → 전달·합의"
    if kind == "agree":
        from .compliance import STATUSES
        final = {s["label"] for s in STATUSES if s["final"]}
        reqs = [i for i in its if i["type"] == "CRS"]
        ok = sum(1 for i in reqs if i["attrs"].get("compliance") in final)
        return _share(ok, len(reqs)), f"컴플라이언스 최종 답변 {ok}/{len(reqs)}건", "SYS.1 → 컴플라이언스"
    if kind == "changes":
        from . import changes
        revs = {(i["doc"], i["doc_rev"]) for i in its}
        reps = changes.reports(c.repo)
        if len(revs) <= 1 and not reps:
            return None, "고객 문서 개정이 아직 없습니다 — 개정이 들어오면 변경 분석 보고서가 만들어집니다", "변경 분석"
        return (100 if reps else 30), f"변경 분석 보고서 {len(reps)}건", "변경 분석 화면"
    if kind == "static":
        blocks = [i for i in its if i["type"] != "HSI"]
        ap = sum(1 for i in blocks if i["status"] == "approved")
        return (0 if not blocks else 50 + _share(ap, len(blocks)) // 2), f"아키텍처 요소 {len(blocks)}개, 승인 {ap}개", f"{name} → 블록도"
    if kind == "dynamic":
        sc = c.scen.get(S.get("canvas") or st, [])
        linked = sum(1 for d in sc if d["reqs"])
        return (0 if not sc else 70 + (30 if linked == len(sc) else 0)), f"동적 시나리오 {len(sc)}건 (요구사항 연결 {linked}건)", f"{name} → 동적 뷰"
    if kind == "arch_analysis":
        mine = [r for r in c.recs["AA"] if str(r["fields"].get("stage", "")).startswith(pid)]
        done = [r for r in mine if r["status"] == "done"]
        return (100 if done else 40 if mine else 0), f"아키텍처 분석 기록 {len(mine)}건 (완료 {len(done)}건)", "지원(SUP) → 분석·전략·밸리데이션"
    if kind == "tc_spec":
        rows = c.table(st)
        ok = sum(1 for r in rows if not r["missing"])
        return _share(ok, len(rows)), f"검증 수단 {len(rows)}건, 필수 항목(절차·기대 결과·합격 기준) 완비 {ok}건", f"{name} → 표"
    if kind == "select":
        ss = c.sessions.get(st, [])
        sel = [s for s in ss if s.get("selection")]
        why = [s for s in sel if s.get("selection_note")]
        return (100 if why else 60 if sel else 0), f"테스트 세션 {len(ss)}건 중 선택 기준 기록 {len(sel)}건, 근거 기록 {len(why)}건", "시험 → 세션"
    if kind == "perform":
        run = sum(1 for i in its if (i["attrs"].get("result") or {}).get("status") in ("PASS", "FAIL"))
        ps = sum(1 for i in its if (i["attrs"].get("result") or {}).get("status") == "PASS")
        return _share(run, n), f"실행 {run}/{n}건 (PASS {ps}, FAIL {run - ps})", "시험 → 세션 · 결과"
    if kind == "summarize":
        ss = c.sessions.get(st, [])
        closed = [s for s in ss if s["status"] == "closed"]
        full = [s for s in closed if s.get("conclusion") and s.get("communicated")]
        return (100 if full else 50 if closed else 20 if ss else 0), f"종료된 세션 {len(closed)}건, 결론·전달 대상 기록 {len(full)}건", "시험 → 세션 → 검증 요약 보고서"
    U = c.units
    nu = U["kpi"]["total"]
    if kind == "unit_design":
        return _share(U["kpi"]["designed"], nu), f"유닛 {nu}개 중 파일·시그니처 정의 {U['kpi']['designed']}개", "SWE.3 → 표 · 유닛 검증"
    if kind == "unit_impl":
        ok = sum(1 for r in U["rows"] if r["file"])
        return _share(ok, nu), f"소스 파일이 지정된 유닛 {ok}/{nu}개 (코드 자체는 형상 관리 도구에서 확인)", "SWE.3 → 유닛 검증"
    if kind == "unit_tc":
        return _share(U["kpi"]["with_tc"], nu), f"유닛 TC 가 있는 유닛 {U['kpi']['with_tc']}/{nu}개", "SWE.4 → 유닛 검증"
    if kind == "unit_select":
        req = [U["measures"][m] for m in U["settings"]["required"]]
        cov = ", ".join(f"{k} {v:g}%" for k, v in U["settings"]["coverage"].items())
        return (100 if req else 0), f"유닛별 검증 수단: {' · '.join(req) or '없음'}; 커버리지 목표: {cov or '없음'}", "alm.json → unit_verification"
    if kind == "unit_verify":
        return _share(U["kpi"]["verified"], nu), f"검증 완료 {U['kpi']['verified']}/{nu}개, 불합격 {U['kpi']['failed']}개", "SWE.4 → 유닛 검증"
    if kind.startswith("rec:"):
        k = kind[4:]
        rs = c.recs[k]
        return (100 if rs else 0), f"{c.kinds[k]['label']} 기록 {len(rs)}건", "지원(SUP)"
    if kind.startswith("rec_closed:"):
        k = kind[11:]
        rs = c.recs[k]
        if not rs:
            return None, f"{c.kinds[k]['label']} 기록이 없습니다 — 발생한 건이 없는지 확인 필요", "지원(SUP)"
        cl = sum(1 for r in rs if r["status"] in c.kinds[k]["terminal"])
        return _share(cl, len(rs)), f"{len(rs)}건 중 종결 {cl}건", "지원(SUP)"
    if kind == "baseline":
        bl = c.repo.baselines()
        return (100 if bl else 0), f"베이스라인 {len(bl)}개" + (f" (최근: {bl[0]['name']})" if bl else ""), "이력·베이스라인"
    if kind == "history":
        h = c.repo.con.execute("SELECT COUNT(*) FROM history").fetchone()[0]
        return (100 if h else 0), f"항목 변경 이력 {h}건 (누가·언제·무엇을)", "이력·베이스라인"
    if kind == "schedule":
        from . import schedule
        schedule.init(c.repo)
        t = schedule.tasks(c.repo)
        own = sum(1 for x in t if x.get("owner"))
        return (0 if not t else 60 + _share(own, len(t)) * 4 // 10), f"일정 작업 {len(t)}건, 담당 지정 {own}건", "일정·공수"
    if kind == "risk_mitigation":
        rs = c.recs["RSK"]
        if not rs:
            return 0, "리스크 기록 없음", "지원(SUP) → 리스크"
        ok = sum(1 for r in rs if str(r["fields"].get("mitigation") or "").strip() or r["status"] in ("accepted", "closed"))
        return _share(ok, len(rs)), f"리스크 {len(rs)}건 중 완화 조치·수용 근거 있음 {ok}건", "지원(SUP) → 리스크"
    return None, "", ""


def package(repo, cfg) -> dict:
    c = _Ctx(repo, cfg)
    out = []
    for pid, name, st, bps in PROCESSES:
        if st and st not in c.stages:
            continue
        rows = []
        for n, (bp, title, kind) in enumerate(bps, 1):
            pct, ev, where = _eval(c, pid, st, kind)
            rows.append({"bp": bp if bp != "BP" else f"활동 {n}", "title": title, "pct": pct, "rating": rate(pct), "evidence": ev, "where": where})
        vals = [r["pct"] for r in rows if r["pct"] is not None]
        scope = bool(c.of(st)) if st else True       # support and management processes apply to every project
        pct = round(sum(vals) / len(vals)) if vals else None
        out.append({"id": pid, "name": name, "stage": st, "in_scope": scope, "pct": pct, "rating": rate(pct) if scope else "", "bps": rows,
                    "gaps": [f"{r['bp']} {r['title']}" for r in rows if r["pct"] is not None and r["pct"] <= 50],
                    "manual": sum(1 for r in rows if r["pct"] is None)})
    sc = [p for p in out if p["in_scope"]]
    return {"project": cfg.get("project", ""), "generated": time.time(), "processes": out,
            "ratings": [{"code": r, "label": lab} for _, r, lab in RATING],
            "summary": {"in_scope": len(sc), **{r: sum(1 for p in sc if p["rating"] == r) for _, r, _ in RATING},
                        "gaps": sum(len(p["gaps"]) for p in sc)}}


def export_xlsx(repo, cfg, out: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    P = package(repo, cfg)
    fill = {"F": "C6EFCE", "L": "DDEBF7", "P": "FFEB9C", "N": "FFC7CE", "": "EDEDED"}
    head = PatternFill("solid", fgColor="1F3864")
    wb = Workbook()
    ws = wb.active; ws.title = "프로세스 요약"
    ws.append([f"{P['project']} — ASPICE PAM 4.0 심사 증거 패키지 (자체 점검)"]); ws["A1"].font = Font(bold=True, size=13)
    ws.append([f"생성 {time.strftime('%Y-%m-%d %H:%M', time.localtime(P['generated']))} · 등급은 도구가 가진 데이터로 계산한 준비 상태이며 심사 결과가 아닙니다"])
    ws.append([])
    ws.append(["프로세스", "이름", "범위", "자체 점검", "달성도 %", "보완이 필요한 BP", "수동 증거 필요 BP 수"])
    for p in P["processes"]:
        ws.append([p["id"], p["name"], "대상" if p["in_scope"] else "데이터 없음", p["rating"], p["pct"], "; ".join(p["gaps"]), p["manual"]])
        ws.cell(ws.max_row, 4).fill = PatternFill("solid", fgColor=fill[p["rating"]])
    w2 = wb.create_sheet("BP별 증거")
    w2.append(["프로세스", "BP", "기본 실무", "자체 점검", "달성도 %", "증거", "확인 위치", "심사 메모"])
    for p in P["processes"]:
        if not p["in_scope"]:
            continue
        for r in p["bps"]:
            w2.append([p["id"], r["bp"], r["title"], r["rating"] or "수동", r["pct"], r["evidence"], r["where"], ""])
            w2.cell(w2.max_row, 4).fill = PatternFill("solid", fgColor=fill[r["rating"]])
    for sh, hr, widths in ((ws, 4, [11, 30, 12, 11, 10, 70, 14]), (w2, 1, [11, 8, 36, 11, 10, 70, 34, 30])):
        for cell in sh[hr]:
            cell.font = Font(bold=True, color="FFFFFF"); cell.fill = head
        for i, w in enumerate(widths):
            sh.column_dimensions[chr(65 + i)].width = w
        for row in sh.iter_rows(min_row=hr + 1):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        sh.freeze_panes = sh.cell(hr + 1, 1)
    wb.save(out)
    return out
