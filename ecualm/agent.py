"""AI agent: the assistant carries out a request by itself, step by step.

The user writes what they want ("고객 요구사항을 시스템 요구사항으로 전개하고, 빠진 필수 항목을 알려줘").
The model works in a loop: it picks one tool, sees the result, picks the next, and ends with an answer.
Reading is free. Additive changes (derive, link, create, fill empty cells, reports) run at once.
Changes that rewrite or decide something (edit a requirement, change a status) stop and ask the
user first - or every change does, when the user asked for that. Every tool checks the user's role,
so the agent can never do more than the person who is talking to it.

The protocol is plain JSON in text, so it works with any chat model (Anthropic or an OpenAI-compatible server):
    {"say": "한 줄 설명", "tool": "name", "args": {...}}      one step
    {"final": "마크다운 답변"}                                 done
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import Counter

from .auth import ROLE_LABEL, rank

MAX_STEPS = 14
JOBS: dict = {}
_jl = threading.Lock()


# ------------------------------------------------------------------ tools
def _brief(it: dict, n: int = 140) -> dict:
    t = re.sub(r"\s+", " ", it["text"])
    d = {"id": it["id"], "type": it["type"], "status": it["status"], "text": t[:n] + ("…" if len(t) > n else "")}
    if it["attrs"].get("native_id"):
        d["native_id"] = it["attrs"]["native_id"]
    if it["attrs"].get("asil"):
        d["asil"] = it["attrs"]["asil"]
    return d


def t_status(repo, cfg, a, u):
    from .stages import stage_counts
    sc = stage_counts(repo, cfg)
    stages = [{"stage": s["id"], "name": f"{s['aspice']} {s['name']}", "items": sc[s["id"]]["total"],
               "approved": sc[s["id"]]["status"].get("approved", 0), "suspect": sc[s["id"]]["suspect"], "next": s.get("next", [])}
              for s in cfg["stages"]]
    from . import changes
    return {"project": cfg.get("project", ""), "stages": stages, "releases": cfg.get("releases", []),
            "documents": [{"doc": i["doc"], "rev": i["rev"], "import_id": i["import_id"]} for i in repo.imports()][-8:],
            "revisions_with_changes": [{"doc": r["doc"], "rev": r["rev"], "import_id": r["import_id"], "changed": r["changed"]}
                                       for r in changes.revision_imports(repo)][-5:]}


def t_search(repo, cfg, a, u):
    from .assistant import search
    types = {a["type"]} if a.get("type") else None
    from .assistant import knowledge
    out = {"items": [_brief(i) for i in search(repo, str(a.get("query", "")), int(a.get("limit") or 10), types)]}
    if not types:                 # descriptive paragraphs of the documents (purpose, scope, overview, definitions) on the same topic
        K = knowledge(repo, str(a.get("query", "")), 5)
        out["info"] = [{"id": x["id"], "section": x["section"], "text": x["text"][:400]} for x in K["info"]]
        out["chapters"] = [{"chapter": n, "requirements": c} for n, c in K["chapters"][:8]]
    return out


def t_get_item(repo, cfg, a, u):
    it = repo.get(str(a.get("id", "")))
    if not it:
        hit = next((i for i in repo.items() if i["attrs"].get("native_id") == a.get("id")), None)
        if not hit:
            raise ValueError(f"항목 {a.get('id')} 없음")
        it = hit
    ls = repo.links(it["id"])
    keep = ("native_id", "asil", "release", "req_type", "feasibility", "tech_risk", "impact_analysis", "verification_method",
            "verification_criteria", "why", "result")
    return {"id": it["id"], "type": it["type"], "status": it["status"], "version": it["version"], "domain": it["domain"],
            "section": it["section"], "text": it["text"][:1500], "attrs": {k: it["attrs"][k] for k in keep if it["attrs"].get(k)},
            "lint": [f["msg"] for f in it["lint"][:5]],
            "up": [{"id": l["dst"], "role": l["role"], "suspect": bool(l["suspect"]), "reviewed": bool(l.get("reviewed_at"))} for l in ls if l["src"] == it["id"]][:20],
            "down": [{"id": l["src"], "role": l["role"], "suspect": bool(l["suspect"])} for l in ls if l["dst"] == it["id"]][:30]}


def t_list_items(repo, cfg, a, u):
    st = next((s for s in cfg["stages"] if s["id"] == a.get("stage")), None)
    if not st:
        raise ValueError("stage 는 " + ", ".join(s["id"] for s in cfg["stages"]) + " 중 하나")
    items = [i for i in repo.items() if i["type"] in st["types"] and i["status"] != "deleted"]
    f = a.get("filter") or ""
    links = repo.links()
    if f == "suspect":
        bad = {l["src"] for l in links if l["suspect"]}
        items = [i for i in items if i["id"] in bad]
    elif f == "unlinked_up":
        has = {l["src"] for l in links if l["state"] == "confirmed" and l["role"] not in ("refers", "relates")}
        items = [i for i in items if i["id"] not in has]
    elif f == "not_derived":
        has = {l["dst"] for l in links if l["state"] == "confirmed" and l["role"] not in ("refers", "relates", "verifies")}
        items = [i for i in items if i["id"] not in has]
    elif f == "no_test":
        has = {l["dst"] for l in links if l["role"] == "verifies"}
        items = [i for i in items if i["id"] not in has]
    elif f == "missing_required":
        from . import workproducts
        miss = {r["id"]: r["missing"] for r in workproducts.table(repo, cfg, st["id"])["rows"] if r.get("missing")}
        out = [{**_brief(i, 80), "missing": miss[i["id"]]} for i in items if i["id"] in miss]
        return {"stage": st["id"], "count": len(out), "items": out[:int(a.get("limit") or 25)],
                "missing_columns": dict(Counter(k for v in miss.values() for k in v))}
    elif f in ("draft", "review", "approved"):
        items = [i for i in items if i["status"] == f]
    elif f == "lint":
        items = [i for i in items if i["lint"]]
    elif f:
        raise ValueError("filter 는 suspect, unlinked_up, not_derived, no_test, missing_required, draft, review, approved, lint 중 하나")
    lim = int(a.get("limit") or 25)
    return {"stage": st["id"], "count": len(items), "items": [_brief(i, 100) for i in items[:lim]], "more": max(0, len(items) - lim)}


def t_audit(repo, cfg, a, u):
    from .audit import run_audit
    A = run_audit(repo, cfg)
    fs = [f for f in A["findings"] if not a.get("rule") or f["rule"] == a["rule"]]
    fs.sort(key=lambda f: {"error": 0, "warn": 1, "info": 2}[f["sev"]])
    return {"summary": A["summary"], "by_rule": dict(Counter(f["rule"] for f in A["findings"] if f["sev"] != "info").most_common(15)),
            "findings": [{"sev": f["sev"], "rule": f["rule"], "item": f["item"], "msg": f["msg"][:160]} for f in fs[:int(a.get("limit") or 12)]]}


def t_impact(repo, cfg, a, u):
    from . import changes
    r = changes.item_impact(repo, cfg, str(a.get("id", "")))
    return {"id": r["id"], "review": r["review"][:40], "retest": r["retest"][:40], "by_stage": r["by_stage"], "safety_items": r["asil"][:20] if isinstance(r["asil"], list) else []}


def t_releases(repo, cfg, a, u):
    from . import releases
    O = releases.overview(repo, cfg)
    keep = ("name", "total", "approved", "derived", "pass", "fail", "tested", "no_test", "suspect", "ready")
    return {"releases": [{k: r[k] for k in keep} for r in O["releases"]], "unassigned": O["unassigned"]["total"]}


def t_derive(repo, cfg, a, u):
    from .stages import derive
    ids = a.get("ids") or None
    if str(a.get("from")) == "SYS1" and str(a.get("to")) == "SYS2":
        # SYS.2 is the basis of everything below it: it is planned with the derivation considerations
        # (customer answers, agreed deviations, atomic split, criteria, open questions, missing topics)
        # and saved by the user after review - the same path as the button on the screen.
        from . import derive_ai
        plan = derive_ai.plan_local(repo, cfg, ids, None)
        sm = plan["summary"]
        return {"saved": False, "review_opened": True,
                "plan": {"customer_requirements": sm["sources"], "to_derive": sm["derive"], "on_agreed_deviation": sm["deviation"],
                         "on_hold": sm["hold"], "excluded": sm["skip"], "already_derived": sm["done"]},
                "note": "전개안 검토 화면을 사용자에게 열었습니다. SYS.2 는 사용자가 검토 후 저장해야 생깁니다. "
                        "SYS.2 가 있어야 하는 다음 단계(SYS.3, SWE.1, HWE.1 전개 등)는 지금 진행하지 말고, 여기까지 한 일과 남은 일을 알리고 마무리하세요.",
                "_ui": {"type": "derive", "from": "SYS1", "to": "SYS2", "label": "SYS.2 전개안 검토 화면 열기"}}
    r = derive(repo, cfg, str(a.get("from", "")), str(a.get("to", "")), ids, u["username"])
    return {"from": r["from"], "to": r["to"], "created": len(r["created"]), "links": r["links"], "skipped": len(r["skipped"]),
            "examples": r["created"][:8]}


def t_link(repo, cfg, a, u):
    from . import ops
    ops.link(repo, cfg, a["src"], a["role"], a["dst"])
    return {"linked": f"{a['src']} -{a['role']}-> {a['dst']}"}


def t_create(repo, cfg, a, u):
    from . import ops
    it = ops.create_item(repo, cfg, a["type"], a["text"], a.get("domain") or None, user=u["username"])
    out = {"created": it["id"]}
    if a.get("parent"):
        role = a.get("role") or "derives"
        ops.link(repo, cfg, it["id"], role, a["parent"]); out["linked_to"] = a["parent"]
    return out


def t_edit(repo, cfg, a, u):
    from . import ops
    it = ops.edit_item(repo, cfg, a["id"], text=a["text"], user=u["username"])
    return {"id": it["id"], "version": it["version"], "note": "하위 링크가 Suspect 로 표시됨"}


def t_set_status(repo, cfg, a, u):
    from . import ops
    if a.get("status") not in ("draft", "review", "approved"):
        raise ValueError("status 는 draft, review, approved")
    done, failed = [], []
    for i in (a.get("ids") or [a.get("id")])[:200]:
        try:
            ops.edit_item(repo, cfg, i, status=a["status"], user=u["username"]); done.append(i)
        except Exception as e:           # approval criteria not met: reported, never forced
            failed.append({"id": i, "why": str(e)[:200]})
    return {"status": a["status"], "done": len(done), "failed": failed[:10], "failed_count": len(failed)}


def t_fill(repo, cfg, a, u):
    from . import workproducts
    r = workproducts.bulk_set(repo, cfg, a["stage"], a.get("ids") or [], a["column"], a.get("value"), u["username"],
                              only_empty=not a.get("overwrite"))
    return {"column": r["column"], "changed": len(r["changed"]), "kept": r["kept"]}


def t_columns(repo, cfg, a, u):
    from . import workproducts
    _, _, cols = workproducts.columns(repo, cfg, a.get("stage", ""))
    return {"columns": [{"key": c["key"], "label": c["label"], "required": c["required"], "options": c.get("options") or []}
                        for c in cols if c["edit"]]}


def t_impact_report(repo, cfg, a, u):
    from . import changes
    revs = changes.revision_imports(repo, a.get("doc", ""))
    iid = a.get("import_id") or (revs[-1]["import_id"] if revs else "")
    if not iid:
        raise ValueError("개정으로 바뀐 요구사항이 없습니다")
    rep = changes.analyze_local(repo, cfg, changes.summary_from_history(repo, cfg, iid))
    changes.save(repo, rep, u["username"])
    return {"import_id": iid, "doc": rep["doc"], "rev": rep["rev"], "summary": rep["summary"], "counts": rep["counts"],
            "high": [{"id": r["id"], "change": r["change"], "detail": (r.get("detail") or r.get("explain") or "")[:160],
                      "review": r["impact"]["review"], "retest": r["impact"]["retest"]} for r in rep["rows"] if r["severity"] == "high"][:12],
            "_ui": {"type": "nav", "kind": "changes", "cid": iid, "label": f"{rep['doc']} rev {rep['rev']} 영향 분석 보고서 열기"}}


def t_record(repo, cfg, a, u):
    from . import sup
    kind = a.get("kind", "")
    if kind not in sup.KINDS:
        raise ValueError("kind 는 " + ", ".join(f"{k}({v['label']})" for k, v in sup.KINDS.items()))
    if not a.get("title"):                                   # asked what the kind needs
        return {"kind": kind, "fields": [{"key": f["key"], "label": f["label"], "required": f["required"], "options": f["options"]}
                                         for f in sup.KINDS[kind]["fields"]]}
    r = sup.create(repo, cfg, kind, {"title": a["title"], "fields": a.get("fields") or {}, "owner": a.get("owner", ""),
                                     "due": a.get("due", ""), "items": a.get("items") or []}, u)
    return {"created": r["id"], "status": r["status"]}


def t_open(repo, cfg, a, u):
    if a.get("id"):
        if not repo.get(a["id"]):
            raise ValueError(f"항목 {a['id']} 없음")
        return {"_ui": {"type": "open", "id": a["id"], "label": f"{a['id']} 열기"}, "opened": a["id"]}
    from .assistant import NAV
    if a.get("screen") not in NAV:
        raise ValueError("screen 은 " + ", ".join(NAV))
    return {"_ui": {"type": "nav", "kind": a["screen"], "label": f"{NAV[a['screen']][0]} 열기"}, "opened": a["screen"]}


# name: (function, minimum role, kind, description for the model)
#   kind: read = no change · add = additive, runs at once · decide = asks the user first
TOOLS = {
    "status": (t_status, "viewer", "read", "프로젝트 현황: 단계별 건수·승인·Suspect·다음 단계, 가져온 문서와 개정. args: {}"),
    "search": (t_search, "viewer", "read", "키워드로 요구사항 검색 + 같은 주제의 문서 설명 문단(info)·장별 분포(chapters). args: {query, type?, limit?}"),
    "get_item": (t_get_item, "viewer", "read", "항목 하나의 본문·속성·상위/하위 링크. args: {id}"),
    "list_items": (t_list_items, "viewer", "read", "단계의 항목 목록. args: {stage, filter?: suspect|unlinked_up|not_derived|no_test|missing_required|draft|review|approved|lint, limit?}"),
    "audit": (t_audit, "viewer", "read", "감사 결과 요약과 상위 지적. args: {rule?, limit?}"),
    "impact": (t_impact, "viewer", "read", "항목 하나가 바뀌면 다시 볼 하위 항목과 재시험 TC. args: {id}"),
    "releases": (t_releases, "viewer", "read", "릴리스별 배정·승인·검증 현황. args: {}"),
    "columns": (t_columns, "viewer", "read", "단계 표에서 채울 수 있는 열과 선택지. args: {stage}"),
    "derive": (t_derive, "engineer", "add", "한 단계에서 다음 단계로 전개 (이미 전개된 항목은 건너뜀). SYS1→SYS2 는 저장하지 않고 고려사항을 반영한 전개안 검토 화면을 사용자에게 엽니다. args: {from, to, ids?}"),
    "link": (t_link, "engineer", "add", "추적 링크 생성. args: {src: 하위ID, role: derives|refines|verifies|satisfies|allocates|refers, dst: 상위ID}"),
    "create_item": (t_create, "engineer", "add", "새 항목 생성. args: {type, text, domain?, parent?: 상위ID, role?}"),
    "fill_column": (t_fill, "engineer", "add", "표의 한 열에 같은 값 넣기 (기본: 빈 칸만). args: {stage, ids, column: 열 key, value, overwrite?}"),
    "impact_report": (t_impact_report, "engineer", "add", "개정으로 바뀐 요구사항의 영향 분석 보고서 생성·저장. args: {import_id?, doc?}"),
    "record": (t_record, "engineer", "add", "지원 기록 생성 (PR 문제, CR 변경요청, RSK 리스크, COM 전달, SG 안전목표 등). title 없이 부르면 필요한 필드를 알려줌. args: {kind, title?, fields?, owner?, due?, items?: [{id, role}]}"),
    "edit_item": (t_edit, "engineer", "decide", "요구사항 문장 수정 (버전 +1, 하위 Suspect). args: {id, text}"),
    "set_status": (t_set_status, "engineer", "decide", "상태 변경. approved 는 승인 기준을 통과한 항목만 됨. args: {ids, status: draft|review|approved}"),
    "open": (t_open, "viewer", "read", "사용자 화면에서 항목이나 화면 열기. args: {id} 또는 {screen: rtm|rel|ev|audit|tests|plan|changes|wb|history}"),
}

SYSTEM = """당신은 자동차 ECU 개발 도구 ECU-ALM 안에서 일하는 AI 에이전트입니다. ASPICE PAM 4.0, ISO 26262 관점에서 판단합니다.
사용자가 맡긴 일을 도구를 써서 직접 끝까지 처리합니다. 설명만 하고 끝내지 말고, 할 수 있는 일은 실행하세요.

매 응답은 JSON 객체 하나만 출력합니다 (다른 글자 금지):
  한 단계 실행:  {"say": "지금 하는 일을 한 줄로", "tool": "도구 이름", "args": {...}}
  일을 마침:     {"final": "사용자에게 보여 줄 마크다운 답변"}

규칙:
- 한 번에 도구 하나. 결과를 본 뒤 다음 단계를 정합니다. 모르는 것은 추측하지 말고 먼저 조회하세요 (status, list_items, get_item).
- 이 프로젝트에 대한 사실은 도구 결과에 있는 것만 말합니다. 아이템은 반드시 ID 로 부릅니다. search 는 요구사항(items)과 함께 문서의 일반 정보 문단(info)과 장별 분포(chapters)를 돌려주니, 설명을 요청받으면 이들을 함께 읽고 종합하세요.
- 일반 지식(기술 원리, 통상적 구성, 표준·관행)을 덧붙일 때는 "**일반 지식 (프로젝트 문서 외)**" 문단으로 구분하고, 프로젝트의 사실처럼 쓰지 않습니다.
- 요청이 모호해 잘못 실행하면 되돌리기 어려울 때만 final 로 되물으세요. 그 밖에는 합리적으로 해석해 진행합니다.
- 문장 수정·상태 변경은 사용자가 승인해야 실행됩니다. 승인이 거절되면 그 단계는 건너뛰고 나머지를 계속하거나 마무리하세요.
- 승인(approved)은 승인 기준을 통과한 항목만 됩니다. 실패한 항목은 이유와 함께 보고하고, 우회하려 하지 마세요.
- 도구가 오류를 돌려주면 원인을 읽고 인자를 고쳐 다시 시도하거나, 안 되는 이유를 사용자에게 알리세요.
- 마지막 답변은 한국어로 짧게: 무엇을 했는지(건수), 무엇이 남았는지, 다음에 할 만한 일.

단계 ID: {stages}
도구:
{tools}"""


def system_prompt(cfg: dict) -> str:
    tools = "\n".join(f"- {n} [{'조회' if k == 'read' else '실행' if k == 'add' else '승인 필요'}] {d}" for n, (_, _, k, d) in TOOLS.items())
    stages = " ".join(f"{s['id']}({s['aspice']} {s['name']})" for s in cfg["stages"])
    return SYSTEM.replace("{stages}", stages).replace("{tools}", tools)


def parse(raw: str) -> dict:
    """The model's reply as a step or a final answer. Anything that is not the protocol counts as the final answer."""
    txt = raw.strip()
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            j = json.loads(m.group(0))
            if isinstance(j, dict):
                if j.get("tool"):
                    return {"tool": str(j["tool"]), "args": j.get("args") if isinstance(j.get("args"), dict) else {},
                            "say": str(j.get("say") or "")[:200]}
                if "final" in j:
                    return {"final": str(j["final"])}
                if "reply" in j:
                    return {"final": str(j["reply"])}
        except ValueError:
            pass
    return {"final": txt}


def describe(tool: str, a: dict) -> str:
    """One line a person can approve or refuse."""
    if tool == "edit_item":
        return f"{a.get('id')} 문장을 수정합니다"
    if tool == "set_status":
        ids = a.get("ids") or [a.get("id")]
        return f"{len(ids)}건의 상태를 {a.get('status')} 로 바꿉니다 ({', '.join(str(i) for i in ids[:5])}{' …' if len(ids) > 5 else ''})"
    if tool == "derive":
        return f"{a.get('from')} → {a.get('to')} 전개" + (f" ({len(a['ids'])}건)" if a.get("ids") else "")
    if tool == "link":
        return f"{a.get('src')} —{a.get('role')}→ {a.get('dst')} 링크 생성"
    if tool == "create_item":
        return f"{a.get('type')} 항목 생성: {str(a.get('text', ''))[:80]}"
    if tool == "fill_column":
        return f"{a.get('stage')} 표의 '{a.get('column')}' 열에 '{a.get('value')}' 입력 ({len(a.get('ids') or [])}건{', 덮어쓰기' if a.get('overwrite') else ', 빈 칸만'})"
    if tool == "impact_report":
        return "변경 영향 분석 보고서 생성"
    if tool == "record":
        return f"{a.get('kind')} 기록 생성: {a.get('title', '')}"
    return tool


# ------------------------------------------------------------------ the loop
def start(repo, cfg, lock, user: dict, messages: list, ctx: dict, confirm_all: bool = False, call=None) -> str:
    """Start a run in the background. `lock` is the server's write lock; `call` replaces the LLM in tests."""
    from .llm import chat_call
    call = call or (lambda system, convo: chat_call(cfg, system, convo, max_tokens=2048, timeout=150))
    msgs = [{"role": m["role"], "content": str(m["content"])[:4000]} for m in messages
            if m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()][-10:]
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("마지막 메시지는 사용자 요청이어야 합니다")
    head = []
    if ctx.get("stage"):
        head.append(f"지금 보고 있는 단계: {ctx['stage']}")
    if ctx.get("selected"):
        head.append(f"선택한 항목: {ctx['selected']}")
    if head:
        msgs[-1] = {"role": "user", "content": "[화면] " + " · ".join(head) + "\n\n" + msgs[-1]["content"]}
    jid = uuid.uuid4().hex[:12]
    job = {"id": jid, "t": time.time(), "state": "running", "steps": [], "pending": None, "final": "", "actions": [],
           "changed": False, "error": "", "_convo": msgs, "_decision": None, "_ev": threading.Event(), "_stop": False,
           "user": user["username"]}
    with _jl:
        for k in [k for k, v in JOBS.items() if time.time() - v["t"] > 3600]:
            del JOBS[k]
        JOBS[jid] = job
    threading.Thread(target=_run, args=(job, repo, cfg, lock, user, confirm_all, call), daemon=True).start()
    return jid


def _run(job, repo, cfg, lock, user, confirm_all, call):
    system = system_prompt(cfg)
    convo = job["_convo"]
    try:
        for _ in range(MAX_STEPS):
            if job["_stop"]:
                job["final"] = job["final"] or "사용자가 중지했습니다. 여기까지 실행한 내용은 위 단계에 있습니다."
                break
            step = parse(call(system, convo))
            if "final" in step:
                job["final"] = step["final"]
                break
            name, args = step["tool"], step["args"]
            rec = {"say": step["say"], "tool": name, "args": args, "state": "running", "summary": "", "what": describe(name, args)}
            job["steps"].append(rec)
            convo.append({"role": "assistant", "content": json.dumps({"say": step["say"], "tool": name, "args": args}, ensure_ascii=False)})
            spec = TOOLS.get(name)
            if not spec:
                rec.update(state="error", summary="없는 도구")
                convo.append({"role": "user", "content": f"[도구 오류] '{name}' 라는 도구는 없습니다. 쓸 수 있는 도구: {', '.join(TOOLS)}"})
                continue
            fn, need, kind, _ = spec
            if rank(user["role"]) < rank(need):
                rec.update(state="denied", summary=f"권한 없음 ({ROLE_LABEL[need]} 이상 필요)")
                convo.append({"role": "user", "content": f"[거부] 사용자 권한({ROLE_LABEL.get(user['role'], user['role'])})으로는 {name} 을 실행할 수 없습니다. 실행하지 말고 이 사실을 알리세요."})
                continue
            if kind == "decide" or (confirm_all and kind == "add"):
                rec["state"] = "waiting"
                job["pending"] = {"step": len(job["steps"]) - 1, "tool": name, "args": args, "what": rec["what"]}
                if name == "edit_item":
                    cur = repo.get(str(args.get("id", "")))
                    job["pending"]["before"] = cur["text"] if cur else ""
                    job["pending"]["after"] = str(args.get("text", ""))
                job["state"] = "waiting"
                job["_ev"].clear()
                if not job["_ev"].wait(1800):             # nobody answered: stop here, nothing was changed by this step
                    job["_decision"] = False
                    job["_stop"] = True
                job["pending"] = None
                job["state"] = "running"
                if not job["_decision"]:
                    rec.update(state="refused", summary="실행하지 않음")
                    convo.append({"role": "user", "content": "[거절] 사용자가 이 단계를 승인하지 않았습니다. 실행되지 않았습니다. 이 단계 없이 계속하거나 마무리하세요."})
                    continue
                rec["state"] = "running"
            try:
                with lock:
                    out = fn(repo, cfg, args, user)
                    if kind != "read":
                        repo.commit()
                ui = out.pop("_ui", None) if isinstance(out, dict) else None
                if ui:
                    job["actions"].append(ui)
                if kind != "read" and not (isinstance(out, dict) and out.get("saved") is False):
                    job["changed"] = True
                text = json.dumps(out, ensure_ascii=False, default=str)
                rec.update(state="done", summary=_summ(name, out))
                convo.append({"role": "user", "content": "[도구 결과] " + (text[:6000] + " …(잘림)" if len(text) > 6000 else text)})
            except Exception as e:
                rec.update(state="error", summary=str(e)[:200])
                convo.append({"role": "user", "content": f"[도구 오류] {type(e).__name__}: {str(e)[:500]}"})
        else:
            job["final"] = f"단계 한도({MAX_STEPS})에 도달해 멈췄습니다. 여기까지 실행한 내용은 위 단계에 있습니다. 이어서 하려면 다시 요청하세요."
        job["state"] = "done"
    except Exception as e:
        job["error"] = f"AI 호출 실패 — {e}"[:300]
        job["state"] = "error"
    job["t"] = time.time()


def _summ(name: str, out) -> str:
    if not isinstance(out, dict):
        return ""
    if name == "derive" and out.get("review_opened"):
        p = out["plan"]
        return f"검토 화면 열림 — 전개 대상 {p['to_derive'] + p['on_agreed_deviation']}건 · 보류 {p['on_hold']}건 · 제외 {p['excluded']}건 (저장 전)"
    if name == "derive":
        return f"신규 {out['created']}건 · 링크 {out['links']}건 · 건너뜀 {out['skipped']}건"
    if name in ("list_items",):
        return f"{out.get('count', 0)}건"
    if name == "search":
        return f"{len(out.get('items', []))}건"
    if name == "audit":
        s = out["summary"]
        return f"Error {s['errors']} · Warning {s['warnings']}"
    if name == "impact":
        return f"재검토 {len(out['review'])}건 · 재시험 {len(out['retest'])}건"
    if name == "fill_column":
        return f"{out['changed']}건 입력" + (f" · {out['kept']}건 유지" if out.get("kept") else "")
    if name == "set_status":
        return f"{out['done']}건 변경" + (f" · {out['failed_count']}건 실패" if out.get("failed_count") else "")
    if name == "impact_report":
        c = out["counts"]
        return f"변경 {c['modified']} · 신규 {c['new']} · 삭제 {c['deleted']} — 재검토 {c['review']} · 재시험 {c['retest']}"
    for k in ("created", "linked", "opened"):
        if out.get(k):
            return str(out[k])
    if name == "edit_item":
        return f"v{out.get('version')}"
    return ""


def view(jid: str, username: str = "") -> dict:
    j = JOBS.get(jid)
    if not j or (username and j["user"] != username):
        raise KeyError("작업을 찾을 수 없습니다 (서버가 다시 시작됐을 수 있습니다)")
    return {k: v for k, v in j.items() if not k.startswith("_") and k != "t"}


def decide(jid: str, approve: bool, username: str = "") -> dict:
    j = JOBS.get(jid)
    if not j or (username and j["user"] != username):
        raise KeyError("작업을 찾을 수 없습니다")
    if j["state"] == "waiting":
        j["_decision"] = bool(approve)
        j["_ev"].set()
    return view(jid, username)


def stop(jid: str, username: str = "") -> dict:
    j = JOBS.get(jid)
    if not j or (username and j["user"] != username):
        raise KeyError("작업을 찾을 수 없습니다")
    j["_stop"] = True
    if j["state"] == "waiting":
        j["_decision"] = False
        j["_ev"].set()
    return view(jid, username)
