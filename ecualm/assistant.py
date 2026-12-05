"""AI assistant behind the chat panel.

* LLM mode (alm.json llm.provider = anthropic | openai_compatible): the question is sent together with a
  compact, grounded context — project status, the stage on screen, the selected item with its trace,
  and the items that best match the question. The model answers in Korean and may PROPOSE actions
  (derive / link / create / edit / status / open / audit). Nothing is executed here: the web UI shows
  each proposal as a button and runs it only when the user clicks.
* Local mode (no provider or the call failed): rule-based commands over the same data, so the panel is
  useful offline — status summary, "explain <ID>", "SYS2→SWE1 전개", Suspect / FAIL / 고아 lists, search.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict

from .audit import run_audit
from .db import Repo
from .importer import bigrams
from .llm import api_key, chat_call
from .stages import stage_counts

ACTION_TYPES = ("derive", "link", "create", "edit", "status", "open", "audit", "impact", "nav", "comply")
NAV = {"rtm": ("추적 매트릭스", ("추적 매트릭스", "추적매트릭스", "rtm", "traceability")), "rel": ("릴리스 현황", ("릴리스", "release")),
       "ev": ("심사 증거 패키지", ("심사", "증거 패키지", "evidence")), "audit": ("감사 콘솔", ("감사 콘솔",)),
       "tests": ("시험", ("테스트 세션", "시험 화면", "시험 세션")), "plan": ("일정·공수", ("일정", "간트", "schedule")),
       "changes": ("변경 분석", ("변경 분석 목록", "변경 분석 화면")), "wb": ("링크 작업대", ("링크 작업대",)),
       "history": ("이력·베이스라인", ("베이스라인", "이력 화면"))}
ID_RE = re.compile(r"\b(?:[A-Z]{2,5}\d?(?:-TC)?-(?:[A-Z]{2,5}-)?\d{4}|[A-Z][A-Z0-9]{1,10}-[A-Z]{2,8}-\d{3})\b")

SYSTEM = """당신은 자동차 ECU 개발 조직의 요구사항·추적성 전문가이자 ECU-ALM 도구의 어시스턴트입니다.
ASPICE PAM 4.0 (SYS.1~5, HWE.1~4, SWE.1~6), ISO 26262, AUTOSAR 관점에서 답합니다.
규칙:
- 한국어로, 짧고 구체적으로 답합니다. 아이템을 말할 때는 반드시 ID 를 씁니다 (예: SYS2-MOT-0003).
- 이 프로젝트에 대한 사실(요구사항, 수치, 상태, 추적, 범위)은 아래 [문맥] 에 있는 것만 사용합니다. 문맥은 요구사항뿐 아니라 문서의 일반 정보 문단(목적·범위·시스템 개요·용어·그림 설명)과 주제별 요구사항 분포를 포함합니다. 이들을 함께 읽고 종합해 답하고, 근거가 된 아이템 ID 나 장 제목을 밝힙니다.
- "무엇인가 / 설명해줘" 같은 질문에는 먼저 **이 프로젝트 문서 기준**으로 답합니다 (무엇이고, 무엇으로 구성되고, 요구사항이 어떤 주제를 다루는지). 문맥에 없으면 없다고 말합니다.
- 그다음 도움이 되면 당신의 일반 지식(해당 기술의 원리, 통상적인 구성, 관련 표준·관행)을 덧붙이되, 반드시 "**일반 지식 (프로젝트 문서 외)**" 라는 별도 문단으로 구분합니다. 일반 지식을 이 프로젝트의 사실처럼 쓰지 않습니다. 문서와 일반 지식이 다르면 문서가 우선이고, 차이를 알려 줍니다.
- 프로젝트의 수치·상태·ID 는 문맥에 없으면 지어내지 않습니다.
- 도구에서 실행할 수 있는 일을 제안할 때는 actions 에 넣습니다. 사용자가 버튼을 눌러야 실행되므로 확실한 것만 제안합니다.
- 반드시 JSON 한 개로만 답합니다: {"reply": "마크다운 답변", "actions": [ ... ]}
actions 형식 (필요할 때만, 최대 6개):
  {"type":"derive","from":"SYS2","to":"SWE1","label":"..."}                 단계 전개 (단계 ID: SYS1 SYS2 SYS3 HWE1 HWE2 SWE1 SWE2 SWE3 SWE4 SWE5 SWE6 HWE3 HWE4 SYS4 SYS5)
  {"type":"link","src":"하위ID","role":"refines|verifies|satisfies|allocates|derives|uses|controls|connects","dst":"상위ID","label":"..."}
  {"type":"create","item_type":"SWE1","text":"요구사항 문장","domain":"MOT","label":"..."}
  {"type":"edit","id":"ID","text":"수정된 문장","label":"..."}                요구사항 문장 개선 제안
  {"type":"status","id":"ID","status":"review|approved|draft","label":"..."}
  {"type":"open","id":"ID","label":"..."}                                    아이템 열기
  {"type":"audit","label":"감사 콘솔 열기"}
  {"type":"impact","label":"..."}                                            가장 최근 개정으로 바뀐 요구사항의 영향 분석 보고서 만들기
  {"type":"nav","kind":"rtm|rel|ev|audit|tests|plan|changes|wb|history","label":"..."}   화면 열기"""

HELP = """**바로 실행되는 명령** (AI 연결 여부와 관계없이 동작)
- `SYS1 전개해줘` — 다음 단계로 전개. 다음 단계가 여럿이면 고를 수 있게 버튼으로 보여 줍니다. `SYS2 → SWE1 전개` 처럼 대상을 적어도 됩니다
- `변경된 요구사항의 영향 분석 만들어줘` — 가장 최근 개정의 변경 영향 분석 보고서를 만들고 엽니다
- `SYS2-PWR-0003 영향 분석` — 그 항목이 바뀌면 다시 봐야 할 하위 항목과 재시험 TC
- `추적 매트릭스 열어줘` · `릴리스 현황` · `심사 증거 패키지` · `일정` — 화면 열기

**로컬 명령 모드** (AI 공급자가 연결되지 않았을 때)
- `현황` · `요약` — 단계별 건수, 승인, Suspect, 시험 결과
- `SYS2-MOT-0003` 처럼 **ID** — 아이템 설명과 상·하위 추적
- `SYS2 → SWE1 전개` — 전개 버튼 제안
- `감사` — 오류·경고 상위 항목, `Suspect`, `FAIL`, `고아`(상위 미연결), `모호`(품질 경고)
- 그 밖의 문장 — 관련 요구사항 검색

AI 모드를 쓰려면 ⚙ 에서 공급자(Anthropic 또는 사내 LLM)와 키를 설정하세요."""


# ------------------------------------------------------------------ context
def _short(t: str, n: int = 160) -> str:
    t = (t or "").replace("\n", " ")
    return t if len(t) <= n else t[: n - 1] + "…"


def _item_line(it: dict) -> str:
    a = it["attrs"]
    extra = []
    if a.get("native_id"):
        extra.append(f"원문 {a['native_id']}")
    if a.get("asil") and a["asil"] != "QM":
        extra.append(f"ASIL {a['asil']}")
    if a.get("result"):
        extra.append(f"결과 {a['result'].get('status')}")
    return f"{it['id']} [{it['type']}/{it['domain']}/{it['status']}{'/' + ', '.join(extra) if extra else ''}] {_short(it['title'] if it['type'] in ('HWE2', 'SYS3', 'SWE2', 'IF') else it['text'])}"


def search(repo: Repo, q: str, limit: int = 10, types: set | None = None) -> list[dict]:
    """Requirements closest to a question. Question words and filler ("요구사항", "알려줘") are ignored and a rare
    topic word counts more than one nearly every requirement contains."""
    alts = _alts(terms(q))
    ts = list(alts)
    qb = bigrams(" ".join(sorted(set().union(*alts.values())))) if ts else bigrams(q)
    if not qb:
        return []
    pool = [it for it in repo.items() if it["type"] not in ("HDG", "INFO", "TBL", "FIG") and not (types and it["type"] not in types)]
    hays = [(it, (it["text"] + " " + it["title"] + " " + it["id"] + " " + str(it["attrs"].get("native_id", ""))).lower()) for it in pool]
    n = max(1, len(hays))
    has = lambda t, h: any(a in h for a in alts[t])
    idf = {t: math.log(1 + n / (1 + sum(1 for _, h in hays if has(t, h)))) for t in ts}
    tot = sum(idf.values()) or 1.0
    scored = []
    for it, hay in hays:
        s = len(qb & bigrams(hay)) / (len(qb) or 1) * 0.6
        s += 0.6 * sum(idf[t] for t in ts if has(t, hay)) / tot
        if s > 0.18:
            scored.append((s, it))
    scored.sort(key=lambda x: -x[0])
    return [it for _, it in scored[:limit]]


# the same notion in the two languages documents and questions mix: a hit on one side also searches the other
GLOSSARY = [("safety goal", "안전 목표"), ("safe state", "안전 상태"), ("functional safety", "기능 안전"), ("hazard", "위험원"),
            ("fault", "고장"), ("diagnos", "진단"), ("cybersecurity", "사이버 보안"), ("security", "보안"), ("timeout", "타임아웃"),
            ("torque", "토크"), ("voltage", "전압"), ("current", "전류"), ("temperature", "온도"), ("wake", "웨이크"), ("sleep", "슬립"),
            ("calibration", "캘리브레이션"), ("bootloader", "부트로더"), ("watchdog", "와치독"), ("interface", "인터페이스"),
            ("architecture", "아키텍처"), ("verification", "검증"), ("validation", "밸리데이션"), ("quiescent current", "암전류"),
            ("grade", "등급"), ("level", "등급"), ("asil", "등급")]
_STOP = {"뭐고", "뭐야", "뭐지", "뭔가", "무엇", "무엇인가", "뭐", "설명", "설명해줘", "설명해", "알려줘", "알려", "대해", "대해서", "관련", "관련된", "어떤",
         "어떻게", "있어", "있나", "해줘", "좀", "그리고", "이건", "그게", "what", "is", "the", "about", "explain", "요구사항", "요구사항들", "항목", "아이템", "목록", "전부", "모두", "찾아줘", "보여줘"}
_JOSA = ("이란", "에서", "으로", "에게", "은", "는", "이", "가", "을", "를", "의", "에", "란", "로", "과", "와", "도")
_OVERVIEW = re.compile(r"목적|범위|개요|소개|배경|정의|용어|약어|overview|scope|purpose|introduction|glossary|definition", re.I)
EXPLAIN = re.compile(r"뭐야|뭐지|뭔가|무엇|이란|란\s|설명|개요|소개|what\s+is|explain|overview", re.I)


def terms(q: str) -> list[str]:
    """Topic words of a question: tokens without particles and question words ("eLSD 어플리케이션은 뭐야" -> eLSD, 어플리케이션)."""
    out, ql, rest = [], q.lower(), q
    for en, ko in GLOSSARY:            # phrases first ("Safety goal" is one topic, and also "안전 목표")
        if " " in en and en in ql:
            out += [x for x in (q[ql.index(en):ql.index(en) + len(en)], ko) if x not in out]
            rest = re.sub(re.escape(en), " ", rest, flags=re.I)
        elif " " in ko and ko in q:
            out += [x for x in (ko, en) if x not in out]
            rest = rest.replace(ko, " ")
    for w in re.findall(r"[A-Za-z0-9가-힣._-]{2,}", rest):
        if w.lower() in _STOP:
            continue
        if re.search(r"[가-힣]$", w):
            for j in _JOSA:
                if w.endswith(j) and len(w) - len(j) >= 2:
                    w = w[:-len(j)]
                    break
        if w.lower() not in _STOP and w not in out:
            out.append(w)
    return out[:8]


def _alts(ts: list[str]) -> dict:
    """term -> the spellings that count as a hit for it (itself and its glossary counterpart)."""
    out = {}
    for t in ts:
        tl = t.lower()
        out[tl] = {tl} | {ko for en, ko in GLOSSARY if en == tl} | {en for en, ko in GLOSSARY if ko == tl and " " not in en}
    return out


def knowledge(repo: Repo, q: str, limit: int = 8) -> dict:
    """What the documents say about the topic besides single requirements: descriptive paragraphs (purpose, scope,
    system overview, definitions, figure captions) and how many requirements of each chapter mention the topic."""
    alts = _alts(terms(q))
    ts = list(alts)
    has = lambda t, low: any(a in low for a in alts[t])
    qb = bigrams(" ".join(ts) or q)
    items = [i for i in repo.items() if i["status"] != "deleted"]
    reqs = [i for i in items if i["type"] not in ("HDG", "INFO", "TBL", "FIG")]
    n = max(1, len(reqs))
    # a word nearly every requirement contains (the product name) says little about a single requirement
    df = {t: sum(1 for i in reqs if has(t, i["text"].lower())) for t in ts}
    w = {t: (0.3 if df[t] > 0.4 * n else 1.0) for t in ts}
    scored = []
    for i in items:
        if i["type"] not in ("INFO", "FIG", "TBL"):
            continue
        text = (i["attrs"].get("caption") or i["title"] or "") if i["type"] != "INFO" else i["text"]
        cap = text.lower() if i["type"] != "INFO" else ""
        if i["type"] == "TBL":                               # a table is found by what its cells say, not only by its caption
            text = (text + " — " + i["text"]) if text else i["text"]
        text = re.sub(r"\s+", " ", text or "").strip()
        if len(text) < 12 and i["type"] == "INFO":          # headings repeated as plain lines, page furniture
            continue
        low = text.lower()
        hit = [t for t in ts if has(t, low)]
        if not hit and not (qb and len(qb & bigrams(text)) / len(qb) > 0.5):
            continue
        s = sum(w[t] for t in hit) * 1.5 + min(len(text), 400) / 800
        s += (2.0 if i["type"] == "TBL" and len(ts) > 1 else 0.0) * sum(w[t] for t in ts if cap and has(t, cap))      # the table or figure is *about* the topic
        if i["type"] == "TBL" and len(hit) >= 2:
            s += 1.0                                         # a table whose columns are the things asked about
        if _OVERVIEW.search(i["section"] or ""):
            s += 1.5
        if re.search(r"(이다|한다|된다|있다|시킨다|따른다)\.?$", text) and "해야 한다" not in text:
            s += 0.5                                         # a describing sentence rather than a requirement
        if i["type"] == "INFO" and any(re.match(re.escape(x) + r"\s?(는|은|란|이란|:|—|-|=)", low) for t in hit for x in alts[t]) or (
                i["type"] == "INFO" and len(text) < 80 and re.search(r"(이다|말한다|뜻한다)\.?$", text) and any(low.startswith(x) for t in hit for x in alts[t])):
            s += 2.0                                         # "X 는 … 이다": the sentence that defines the topic
        if i["type"] != "INFO":
            s -= 0.3
        if i["type"] == "TBL" and not any(has(t, cap) for t in ts):
            s -= min(len(text), 400) / 800 + 0.7             # the topic is only mentioned somewhere in the cells
        scored.append((s, i["ord"], {"id": i["id"], "type": i["type"], "doc": i["doc"], "section": i["section"], "text": text[:1200 if i["type"] == "TBL" else 700]}))
    scored.sort(key=lambda x: (-x[0], x[1]))
    info = [x[2] for x in scored[:limit]]
    chapters: Counter = Counter()
    strong = [t for t in ts if w[t] == 1.0] or ts
    for i in reqs:
        low = i["text"].lower()
        if any(has(t, low) for t in strong):
            chapters[(i["section"] or "—").split(" > ")[0]] += 1
    return {"terms": terms(q), "common": [t for t in terms(q) if w.get(t.lower()) == 0.3], "info": info,
            "chapters": chapters.most_common(12), "requirements": sum(chapters.values()), "total": len(reqs)}


def build_context(repo: Repo, cfg: dict, question: str, ctx: dict) -> str:
    sc = stage_counts(repo, cfg)
    lines = [f"프로젝트: {cfg['project']}", "단계별 현황 (전체/승인/Suspect):"]
    for s in cfg["stages"]:
        c = sc.get(s["id"], {})
        if c.get("total"):
            lines.append(f"  {s['id']} {s['aspice']} {s['name']}: {c['total']} / {c['status'].get('approved', 0)} / {c['suspect']}")
    tcs = [i for i in repo.items() if i["type"].endswith("_TC") and i["attrs"].get("result")]
    if tcs:
        cnt = Counter(i["attrs"]["result"]["status"] for i in tcs)
        lines.append("시험 결과: " + ", ".join(f"{k} {v}" for k, v in cnt.items()))
    if ctx.get("stage"):
        st = next((s for s in cfg["stages"] if s["id"] == ctx["stage"]), None)
        if st:
            lines.append(f"사용자가 보고 있는 화면: {st['aspice']} {st['name']} ({ctx.get('tab') or '문서'})")
    seen = set()
    sel = repo.get(ctx.get("selected") or "") if ctx.get("selected") else None
    mentioned = [repo.get(m) for m in dict.fromkeys(ID_RE.findall(question))]
    by_native = {}
    for nid in re.findall(r"\b[A-Z][A-Z0-9]{1,10}-[A-Z]{2,8}-\d{3}\b", question):
        hit = next((i for i in repo.items() if i["attrs"].get("native_id") == nid), None)
        if hit:
            by_native[nid] = hit
    focus = [x for x in [sel, *mentioned, *by_native.values()] if x]
    for it in focus:
        if it["id"] in seen:
            continue
        seen.add(it["id"])
        lines.append(f"\n[아이템 {it['id']}] 타입 {it['type']} 상태 {it['status']} v{it['version']} 도메인 {it['domain']}")
        lines.append(f"  문장: {it['text']}")
        a = it["attrs"]
        for k in ("native_id", "asil", "verification_method", "verification_criteria", "rationale", "spec", "hw", "result"):
            if a.get(k):
                v = a[k]
                if k == "result":
                    v = {x: a[k].get(x) for x in ("status", "run_id", "metrics", "note")}
                lines.append(f"  {k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v}")
        if it["lint"]:
            lines.append("  품질 경고: " + "; ".join(f["msg"] for f in it["lint"][:5]))
        links = repo.links(it["id"])
        for l in links[:25]:
            other = repo.get(l["dst"] if l["src"] == it["id"] else l["src"])
            if not other:
                continue
            arrow = f"↑ {l['role']}" if l["src"] == it["id"] else f"↓ {l['role']} (by)"
            lines.append(f"  {arrow} {_item_line(other)}{' [SUSPECT]' if l['suspect'] else ''}{' [제안]' if l['state'] == 'proposed' else ''}")
    K = knowledge(repo, question)
    if K["info"]:
        lines.append("\n문서의 일반 정보 (요구사항이 아닌 설명 문단 — 목적·범위·개요·용어·그림 설명):")
        for x in K["info"]:
            lines.append(f"  [{x['id']}{' · ' + x['section'] if x['section'] else ''}] {x['text']}")
    if K["chapters"]:
        lines.append(f"\n주제어 {', '.join(K['terms'])} 를 다루는 요구사항 {K['requirements']}건 (전체 {K['total']}건) — 장별 분포:")
        lines += [f"  {name}: {cnt}건" for name, cnt in K["chapters"]]
    hits = [h for h in search(repo, question, 12) if h["id"] not in seen]
    if hits:
        lines.append("\n질문과 관련 있어 보이는 요구사항:")
        lines += ["  " + _item_line(h) for h in hits]
    text = "\n".join(lines)
    return text[:18000]


# ------------------------------------------------------------------ entry point
def status(cfg: dict) -> dict:
    llm = cfg.get("llm", {})
    prov = llm.get("provider", "none")
    has_key = bool(api_key(cfg))
    ready = (prov == "anthropic" and has_key) or (prov == "openai_compatible" and bool(llm.get("base_url")))
    return {"provider": prov, "model": llm.get("model", ""), "base_url": llm.get("base_url", ""), "has_key": has_key,
            "mode": "llm" if ready else "local"}


def chat(repo: Repo, cfg: dict, messages: list[dict], ctx: dict | None = None) -> dict:
    ctx = ctx or {}
    msgs = [m for m in messages if m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()][-12:]
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("마지막 메시지는 사용자 질문이어야 합니다")
    question = msgs[-1]["content"]
    st = status(cfg)
    cmd = command(repo, cfg, question, ctx)          # a clear command is carried out the same way with or without an LLM
    if cmd:
        return cmd
    if st["mode"] == "llm" and not question.strip().startswith("/local"):
        context = build_context(repo, cfg, question, ctx)
        convo = msgs[:-1] + [{"role": "user", "content": f"[문맥]\n{context}\n\n[질문]\n{question}"}]
        try:
            raw = chat_call(cfg, SYSTEM, convo)
            reply, actions = _parse(raw)
            return {"mode": "llm", "model": st["model"], "reply": reply, "actions": _clean_actions(repo, cfg, actions)}
        except Exception as e:  # network / key / quota problems: answer locally and say why
            out = local(repo, cfg, question, ctx)
            out["reply"] = f"⚠ AI 호출 실패 — {e}\n로컬 명령으로 답합니다.\n\n" + out["reply"]
            return out
    return local(repo, cfg, question.replace("/local", "", 1).strip(), ctx)


def _parse(raw: str) -> tuple[str, list]:
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            j = json.loads(m.group(0))
            return str(j.get("reply", "")).strip() or raw, j.get("actions") or []
        except ValueError:
            pass
    return raw.strip(), []


def _clean_actions(repo: Repo, cfg: dict, actions: list) -> list:
    stages = {s["id"] for s in cfg["stages"]}
    out = []
    for a in actions[:6]:
        if not isinstance(a, dict) or a.get("type") not in ACTION_TYPES:
            continue
        t = a["type"]
        if t == "derive" and a.get("from") in stages and a.get("to") not in stages:
            nx = next((s.get("next") or [] for s in cfg["stages"] if s["id"] == a["from"]), [])
            if len(nx) == 1:
                a["to"] = nx[0]
        if t == "derive" and not (a.get("from") in stages and a.get("to") in stages):
            continue
        if t == "nav" and a.get("kind") not in NAV:
            continue
        a.pop("auto", None)                              # only what the user typed runs without a click
        if t in ("link",) and not (repo.get(str(a.get("src"))) and repo.get(str(a.get("dst"))) and a.get("role")):
            continue
        if t in ("edit", "status", "open") and not repo.get(str(a.get("id"))):
            continue
        if t == "create" and not (a.get("item_type") in cfg["types"] and str(a.get("text", "")).strip()):
            continue
        a["label"] = str(a.get("label") or _label(a))[:80]
        out.append(a)
    return out


def _label(a: dict) -> str:
    return {"derive": lambda: f"{a['from']} → {a['to']} 전개", "link": lambda: f"{a['src']} —{a['role']}→ {a['dst']}",
            "create": lambda: f"{a['item_type']} 생성", "edit": lambda: f"{a['id']} 문장 수정", "status": lambda: f"{a['id']} → {a['status']}",
            "open": lambda: f"{a['id']} 열기", "audit": lambda: "감사 콘솔 열기",
            "impact": lambda: "변경 영향 분석 만들기", "nav": lambda: f"{NAV[a['kind']][0]} 열기"}[a["type"]]()


# ------------------------------------------------------------------ commands the user typed
_STAGE = r"(SYS\s*\.?\s*[1-5]|SWE\s*\.?\s*[1-6]|HWE\s*\.?\s*[1-4]|VAL\s*\.?\s*1)"


def command(repo: Repo, cfg: dict, q: str, ctx: dict) -> dict | None:
    """Recognise an instruction ("SYS1 전개해줘", "변경된 요구사항 영향 분석 만들어줘", "추적 매트릭스 열어줘").
    Returns a reply whose actions carry auto=True: the page runs them at once through the normal,
    role-checked API. Returns None for anything that is a question rather than a command."""
    ql = q.lower().strip()
    if not ql or ql.startswith("/local"):
        return None
    stages = {s["id"]: s for s in cfg["stages"]}
    found = [re.sub(r"[\s.]", "", m).upper() for m in re.findall(_STAGE, q, re.I)]
    found = [f for f in dict.fromkeys(found) if f in stages]
    asks = any(w in q for w in ("어떻게", "방법", "뭐야", "무엇", "왜", "설명", "?", "？", "알려"))

    # ---- compliance answers from the development history, with a cost review
    if (any(w in ql for w in ("컴플라이언스", "compliance", "회신")) and any(w in q for w in ("채워", "채우", "작성", "만들", "맺", "검토해", "분석해"))
            or ("비용" in q and any(w in q for w in ("검토", "분석")) and any(w in q for w in ("해줘", "해 줘", "만들", "채워")))) and not asks:
        n = sum(1 for i in repo.items(type_="CRS") if i["status"] != "deleted")
        if not n:
            return _cmd("고객 요구사항(SYS.1)이 아직 없어 컴플라이언스를 채울 것이 없습니다. 먼저 고객 요구사양서를 가져오세요.")
        return _cmd(f"**컴플라이언스 초안**을 만듭니다 (고객 요구사항 {n}건). 기존 프로젝트의 회신·개발·시험 이력과 대조해 회신과 근거를 제안하고, "
                    "비용 검토는 따로 적습니다. 검토 화면에서 확인한 뒤 반영하세요.",
                    [{"type": "comply", "label": "컴플라이언스 제안 검토 화면 열기", "auto": True}])

    # ---- derive
    if ("전개" in q or "derive" in ql) and found and not asks:
        src = found[0]
        if len(found) >= 2:
            targets = found[1:2]
        else:
            targets = list(stages[src].get("next") or [])
        if not targets:
            return _cmd(f"**{stages[src]['aspice']}** 는 전개할 다음 단계가 없습니다 (검증 단계).")
        n = sum(1 for i in repo.items() if i["type"] in stages[src]["types"] and i["status"] != "deleted")
        if not n:
            return _cmd(f"**{stages[src]['aspice']} {stages[src]['name']}** 에 아직 항목이 없어 전개할 것이 없습니다.")
        acts = [{"type": "derive", "from": src, "to": t, "label": f"{stages[src]['aspice']} → {stages[t]['aspice']} {stages[t]['name']} 전개"}
                for t in targets]
        if len(acts) == 1 and (src, targets[0]) == ("SYS1", "SYS2"):
            acts[0].update(auto=True, label="SYS.2 전개안 검토 화면 열기")
            return _cmd(f"**SYS.1 → SYS.2** 전개안을 만듭니다 ({n}건 대상). 컴플라이언스 답변, 합의된 편차, 문장 분해, 검증 기준, "
                        "고객 확인 질문, 누락 주제를 반영하고, 검토한 뒤 저장합니다.", acts)
        if len(acts) == 1:
            acts[0]["auto"] = True
            return _cmd(f"**{stages[src]['aspice']} → {stages[targets[0]]['aspice']}** 전개를 실행합니다 ({n}건 대상, 이미 전개된 항목은 건너뜀).", acts)
        return _cmd(f"**{stages[src]['aspice']} {stages[src]['name']}** 의 다음 단계가 {len(acts)}개입니다. 전개할 단계를 고르세요 "
                    f"({n}건 대상, 이미 전개된 항목은 건너뜀).", acts)

    # ---- impact analysis
    if any(w in ql for w in ("impact", "영향 분석", "영향분석", "영향도", "변경 분석", "변경분석")) and not asks:
        from . import changes
        ids = [i for i in dict.fromkeys(ID_RE.findall(q)) if repo.get(i)]
        if ids:                                           # one item: answer here, nothing is written
            parts, acts = [], []
            for iid in ids[:3]:
                r = changes.item_impact(repo, cfg, iid)
                by = ", ".join(f"{k} {v}" for k, v in r["by_stage"].items()) or "없음"
                parts.append(f"**{iid} 가 바뀌면** (ASIL {r['asil'] or '미지정'})\n> {_short(r['text'], 200)}\n"
                             f"- 다시 검토할 하위 항목 {len(r['review'])}건: {', '.join(r['review'][:10]) or '없음'}{' …' if len(r['review']) > 10 else ''}\n"
                             f"- 재시험할 TC {len(r['retest'])}건: {', '.join(r['retest'][:10]) or '없음'}{' …' if len(r['retest']) > 10 else ''}\n"
                             f"- 단계별: {by}")
                acts.append({"type": "open", "id": iid, "label": f"{iid} 열기"})
            return _cmd("\n\n".join(parts), acts)
        revs = changes.revision_imports(repo)
        if revs:
            m = re.search(r"(?:rev|개정)\s*\.?\s*([A-Za-z0-9.\-]+)", q, re.I)       # "rev B 영향 분석"
            named = [x for x in revs if m and str(x["rev"]).lower() == m.group(1).lower()]
            last = named[-1] if named else revs[-1]
            return _cmd(f"**{last['doc']} rev {last['rev']}** 로 바뀐 요구사항의 영향 분석을 만듭니다 (변경·삭제 {last['changed']}건).",
                        [{"type": "impact", "import_id": last["import_id"], "auto": True,
                          "label": f"{last['doc']} rev {last['rev']} 영향 분석 만들기"}])
        # no customer revision yet: what was edited inside the tool and still needs a second look
        items = {i["id"]: i for i in repo.items()}
        by_up = defaultdict(list)
        for l in repo.links():
            if l["suspect"] and l["dst"] in items and l["src"] in items:
                by_up[l["dst"]].append(l["src"])
        if not by_up:
            return _cmd("바뀐 요구사항이 없습니다. 문서의 새 개정을 가져오거나 요구사항을 수정하면, 그 변경의 영향 분석을 만들 수 있습니다.")
        lines = [f"**도구 안에서 수정되어 하위 재검토가 필요한 항목 {len(by_up)}건** (고객 문서 개정은 아직 없음)"]
        for up, subs in list(by_up.items())[:12]:
            tcs = [x for x in subs if items[x]["type"].endswith("_TC")]
            lines.append(f"- {up} — 재검토 {len(subs)}건 ({', '.join(subs[:5])}{' …' if len(subs) > 5 else ''})"
                         + (f", 재시험 TC {len(tcs)}건" if tcs else ""))
        return _cmd("\n".join(lines), [{"type": "open", "id": u, "label": f"{u} 열기"} for u in list(by_up)[:3]])

    # ---- open a screen
    if any(w in q for w in ("열어", "보여", "이동", "가줘", "띄워")) or ql in {n[0].lower() for n in NAV.values()}:
        for kind, (name, words) in NAV.items():
            if any(w.lower() in ql for w in words) or ql == name.lower():
                return _cmd(f"**{name}** 화면을 엽니다.", [{"type": "nav", "kind": kind, "auto": True, "label": f"{name} 열기"}])
    return None


def is_single_command(q: str) -> bool:
    """One short instruction ("SYS1 전개해줘"). A request with several parts or conditions is for the agent,
    which can plan; the rule parser would pick one keyword and do only that."""
    q = q.strip()
    return len(q) <= 45 and not re.search(r",|그리고|하고\s|한 다음|한 뒤|후에|다음에|까지|면\s|중에서|찾아", q)


def _cmd(reply: str, actions: list | None = None) -> dict:
    return {"mode": "command", "reply": reply, "actions": actions or []}


# ------------------------------------------------------------------ local (offline) commands
def local(repo: Repo, cfg: dict, q: str, ctx: dict) -> dict:
    ql = q.lower()
    acts: list[dict] = []
    stage_ids = [s["id"] for s in cfg["stages"]]
    norm = re.sub(r"(SYS|SWE|HWE)\.(\d)", r"\1\2", q.upper())

    if not q or ql in ("도움말", "help", "?", "명령"):
        return _out(HELP)

    pair = re.findall(r"\b(SYS[1-5]|SWE[1-6]|HWE[1-4])\b", norm)
    if ("전개" in q or "derive" in ql) and len(pair) >= 2 and pair[0] in stage_ids and pair[1] in stage_ids:
        a = {"type": "derive", "from": pair[0], "to": pair[1]}
        a["label"] = _label(a)
        return _out(f"**{pair[0]} → {pair[1]}** 전개를 실행할 수 있습니다. 이미 전개된 항목은 건너뜁니다.", [a])

    ids = list(dict.fromkeys(ID_RE.findall(q)))
    natives = re.findall(r"\b[A-Z][A-Z0-9]{1,10}-[A-Z]{2,8}-\d{3}\b", q)
    focus = [repo.get(i) for i in ids if repo.get(i)]
    for nid in natives:
        hit = next((i for i in repo.items() if i["attrs"].get("native_id") == nid), None)
        if hit and hit not in focus:
            focus.append(hit)
    if not focus and ctx.get("selected") and any(w in q for w in ("이것", "선택", "설명", "이 아이템", "현재")):
        it = repo.get(ctx["selected"])
        focus = [it] if it else []
    if focus:
        parts = []
        for it in focus[:3]:
            parts.append(_explain(repo, it))
            acts.append({"type": "open", "id": it["id"], "label": f"{it['id']} 열기"})
        return _out("\n\n".join(parts), acts)

    if any(w in q for w in ("현황", "요약", "상태", "summary", "다음 할 일", "할 일")):
        sc = stage_counts(repo, cfg)
        rows = [f"- **{s['aspice']} {s['name']}** {sc[s['id']]['total']}건 (승인 {sc[s['id']]['status'].get('approved', 0)}"
                f"{', Suspect ' + str(sc[s['id']]['suspect']) if sc[s['id']]['suspect'] else ''})" for s in cfg["stages"] if sc[s["id"]]["total"]]
        nxt = []
        for s in cfg["stages"]:
            if not sc[s["id"]]["total"]:
                continue
            for n in s.get("next", []):
                if not sc.get(n, {}).get("total"):
                    nxt.append({"type": "derive", "from": s["id"], "to": n, "label": f"{s['id']} → {n} 전개"})
        tcs = Counter(i["attrs"]["result"]["status"] for i in repo.items() if i["type"].endswith("_TC") and i["attrs"].get("result"))
        txt = "**프로젝트 현황**\n" + ("\n".join(rows) or "- 아직 아이템이 없습니다. 고객 요구사항 문서를 가져오세요.")
        if tcs:
            txt += "\n\n시험 결과: " + ", ".join(f"{k} {v}" for k, v in tcs.items())
        if nxt:
            txt += "\n\n아직 전개하지 않은 다음 단계가 있습니다."
        return _out(txt, nxt[:5])

    if "감사" in q or "audit" in ql or "오류" in q:
        A = run_audit(repo, cfg)
        s = A["summary"]
        top = [f for f in A["findings"] if f["sev"] == "error"][:8] or A["findings"][:8]
        by = Counter(f["rule"] for f in A["findings"] if f["sev"] in ("error", "warn"))
        txt = (f"**감사 결과** — Error {s['errors']} · Warning {s['warnings']} · Info {s['infos']}\n"
               + ("규칙별: " + ", ".join(f"{k} {v}" for k, v in by.most_common(6)) + "\n" if by else "")
               + "\n".join(f"- `{f['sev']}` {f['item']} — {_short(f['msg'], 110)}" for f in top))
        return _out(txt, [{"type": "audit", "label": "감사 콘솔 열기"}])

    if "suspect" in ql or "재검토" in q:
        sus = [l for l in repo.links() if l["suspect"]]
        if not sus:
            return _out("Suspect 링크가 없습니다.")
        txt = f"**Suspect 링크 {len(sus)}건** (상위가 바뀌어 하위 재검토 필요)\n" + "\n".join(
            f"- {l['src']} —{l['role']}→ {l['dst']}" for l in sus[:15]) + ("\n- …" if len(sus) > 15 else "")
        return _out(txt, [{"type": "open", "id": l["src"], "label": f"{l['src']} 열기"} for l in sus[:3]])

    if "fail" in ql or "실패" in q or "시험 결과" in q:
        tcs = [i for i in repo.items() if i["type"].endswith("_TC") and (i["attrs"].get("result") or {}).get("status") == "FAIL"]
        if not tcs:
            return _out("FAIL 인 시험 결과가 없습니다.")
        txt = f"**FAIL {len(tcs)}건**\n" + "\n".join(
            f"- {t['id']} {t['title']} — {_short(t['attrs']['result'].get('note') or '', 90)}" for t in tcs[:10])
        return _out(txt, [{"type": "open", "id": t["id"], "label": f"{t['id']} 열기"} for t in tcs[:3]])

    if "고아" in q or "미연결" in q or "orphan" in ql:
        st = ctx.get("stage")
        types = next((set(s["types"]) for s in cfg["stages"] if s["id"] == st), None)
        ups = defaultdict(int)
        for l in repo.links():
            if l["state"] == "confirmed" and l["role"] != "relates":
                ups[l["src"]] += 1
        cand = [i for i in repo.items() if i["type"] not in ("CRS", "HDG", "INFO", "TBL", "FIG") and (not types or i["type"] in types) and not ups[i["id"]]]
        if not cand:
            return _out("상위 링크가 없는 아이템이 없습니다." + (f" ({st})" if st else ""))
        return _out(f"**상위 미연결 {len(cand)}건**{' — ' + st if st else ''}\n" + "\n".join("- " + _item_line(i) for i in cand[:12]),
                    [{"type": "open", "id": i["id"], "label": f"{i['id']} 열기"} for i in cand[:3]])

    if "모호" in q or "품질" in q or "lint" in ql:
        bad = [i for i in repo.items() if i["lint"] and i["type"] not in ("HDG", "INFO", "TBL", "FIG")]
        if not bad:
            return _out("품질 경고가 있는 요구사항이 없습니다.")
        return _out(f"**품질 경고 {len(bad)}건** (예시)\n" + "\n".join(f"- {i['id']} — {i['lint'][0]['msg']}" for i in bad[:10]),
                    [{"type": "open", "id": i["id"], "label": f"{i['id']} 열기"} for i in bad[:3]])

    hits = search(repo, q, 8)
    K = knowledge(repo, q, 5)
    if K["info"] and (EXPLAIN.search(q) or not hits):
        parts = ["**문서에서 찾은 설명** (요구사항이 아닌 일반 정보 문단)"]
        parts += [f"- {x['text'][:700 if x['type'] == 'TBL' else 400]}{'…' if len(x['text']) > (700 if x['type'] == 'TBL' else 400) else ''}  \n  _{x['id']}{' · ' + x['section'] if x['section'] else ''}_" for x in K["info"]]
        if K["chapters"]:
            parts.append(f"\n**{', '.join(K['terms'])} 관련 요구사항 {K['requirements']}건** — 장별")
            parts += [f"- {name}: {cnt}건" for name, cnt in K["chapters"][:8]]
        if hits:
            parts.append("\n**관련 요구사항 (예시)**")
            parts += ["- " + _item_line(h) for h in hits[:5]]
        parts.append("\n(로컬 모드: 문서 내용만 모아 보여 줍니다. AI 공급자를 연결하면 이 내용을 종합해 설명하고 일반 지식을 구분해 덧붙입니다.)")
        return _out("\n".join(parts), [{"type": "open", "id": h["id"], "label": f"{h['id']} 열기"} for h in hits[:3]])
    if hits:
        more = ("\n\n**문서의 관련 설명·표**\n" + "\n".join(
            f"- {x['text'][:500]}{'…' if len(x['text']) > 500 else ''}  \n  _{x['id']}{' · ' + x['section'] if x['section'] else ''}_" for x in K["info"][:3])) if K["info"] else ""
        return _out("**관련 아이템**\n" + "\n".join("- " + _item_line(h) for h in hits) + more
                    + "\n\n(로컬 모드: 검색 결과입니다. 자연어 분석·문장 개선은 AI 공급자를 연결하면 사용할 수 있습니다.)",
                    [{"type": "open", "id": h["id"], "label": f"{h['id']} 열기"} for h in hits[:3]])
    return _out("관련 아이템을 찾지 못했습니다. `도움말` 을 입력하면 사용할 수 있는 명령을 볼 수 있습니다.")


def _explain(repo: Repo, it: dict) -> str:
    a = it["attrs"]
    lines = [f"**{it['id']}** ({it['type']}, {it['status']}, v{it['version']}{', ASIL ' + a['asil'] if a.get('asil') and a['asil'] != 'QM' else ''})",
             f"> {_short(it['text'], 300)}"]
    if a.get("native_id"):
        lines.append(f"원문 ID: {a['native_id']}")
    if a.get("verification_criteria") or a.get("verification_method"):
        lines.append(f"검증: {a.get('verification_method') or ''} {a.get('verification_criteria') or ''}".strip())
    if a.get("result"):
        r = a["result"]
        lines.append(f"시험 결과: **{r.get('status')}** ({r.get('run_id') or '-'}) {r.get('note') or ''}")
    ups = [l for l in repo.links(it["id"]) if l["src"] == it["id"]]
    downs = [l for l in repo.links(it["id"]) if l["dst"] == it["id"]]
    if ups:
        lines.append("상위: " + ", ".join(f"{l['role']} {l['dst']}{' (SUSPECT)' if l['suspect'] else ''}" for l in ups[:8]))
    else:
        lines.append("상위: 없음")
    if downs:
        lines.append("하위: " + ", ".join(f"{l['src']} {l['role']}" for l in downs[:8]) + (" …" if len(downs) > 8 else ""))
    if it["lint"]:
        lines.append("품질: " + "; ".join(f["msg"] for f in it["lint"][:3]))
    return "\n".join(lines)


def _out(reply: str, actions: list | None = None) -> dict:
    return {"mode": "local", "reply": reply, "actions": actions or []}
