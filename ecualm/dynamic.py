"""Dynamic view of an architecture (PAM 4.0 SYS.3 / SWE.2 BP "specify dynamic aspects").

The block diagram says what exists; a scenario says how the elements behave together.
A scenario is a few lines of text, so it can be written and reviewed like a requirement:

    sequence     Sensor -> Controller: position sample [1 ms]
    state        Standby -> Active: IGN on [self test passed]

A sequence can be framed and budgeted:

    loop 2.5 ms 제어 루프            a periodic part, closed by `end`
    alt 정상 / else 고장 검출        alternative branches, closed by `end`
    A -> B: 차단 [+10 ms 디바운스]    a leading + marks a duration that counts towards the budget
    budget FTTI 200 ms               the limit the + durations are summed against

The names are matched against the blocks on the stage's block diagram, and every
scenario is tied to the requirements it explains.

Design decisions (PAM SYS.3 / SWE.2: analyse the architecture, evaluate alternatives) are kept next to it:
a question, the alternatives considered, which one was selected and why.
"""
from __future__ import annotations

import json
import re
import time

from .db import Repo

SCHEMA = """
CREATE TABLE IF NOT EXISTS arch_scenarios (
  id TEXT PRIMARY KEY, canvas TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'sequence',
  script TEXT NOT NULL DEFAULT '', reqs TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
  created REAL, created_by TEXT, updated REAL, updated_by TEXT
);
CREATE TABLE IF NOT EXISTS arch_decisions (
  id TEXT PRIMARY KEY, canvas TEXT NOT NULL, title TEXT NOT NULL, alternatives TEXT NOT NULL DEFAULT '[]',
  rationale TEXT NOT NULL DEFAULT '', reqs TEXT NOT NULL DEFAULT '[]', created REAL, created_by TEXT, updated REAL, updated_by TEXT
);
"""
KINDS = {"sequence": "시퀀스 (요소 간 상호작용)", "state": "상태 · 모드 전이"}
_LINE = re.compile(r"^\s*(.+?)\s*-+>\s*(.+?)\s*(?::\s*(.*?))?\s*(?:\[(.*?)\])?\s*$")
_FRAME = re.compile(r"^\s*(loop|alt|else|end|budget)\b\s*(.*)$", re.I)
_DUR = re.compile(r"^\+\s*([0-9]+(?:\.[0-9]+)?)\s*(µs|us|ms|s)\b", re.I)
_LIM = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(µs|us|ms|s)\s*$", re.I)
_MS = {"µs": 0.001, "us": 0.001, "ms": 1.0, "s": 1000.0}


def init(repo: Repo):
    repo.con.executescript(SCHEMA)
    repo.con.commit()


def _blocks(repo: Repo, cfg: dict, canvas: str) -> list[dict]:
    st = next((s for s in cfg["stages"] if s.get("canvas") == canvas or s["id"] == canvas), None)
    types = [t for t in (st or {}).get("types", []) if t != "HSI"]
    return [i for i in repo.items() if i["type"] in types and i["status"] != "deleted"]


def _name(i: dict) -> str:
    return (i.get("title") or i["attrs"].get("title") or i["text"].split("\n")[0])[:60].strip()


def parse(script: str, blocks: list[dict]) -> dict:
    """Lines of `A -> B: message [timing or guard]`; `#` starts a comment, anything else is a note."""
    by = {}
    for b in blocks:
        by[b["id"].lower()] = b
        by[_name(b).lower()] = b
    steps, parts, notes, unknown = [], [], [], []
    rows, open_frames, budget = [], [], None      # rows: steps and frame markers in drawing order

    def part(name):
        b = by.get(name.lower())
        key = b["id"] if b else name
        if not any(p["key"] == key for p in parts):
            parts.append({"key": key, "name": _name(b) if b else name, "item": b["id"] if b else ""})
            if not b:
                unknown.append(name)
        return key
    for n, raw in enumerate((script or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        f = _FRAME.match(line) if "->" not in line else None
        if f:
            kw, label = f.group(1).lower(), f.group(2).strip()
            if kw == "budget":
                lim = _LIM.search(label)
                if lim:
                    budget = {"label": label[:lim.start()].strip() or "시간 한도", "limit_ms": float(lim.group(1)) * _MS[lim.group(2).lower()],
                              "limit": lim.group(0).strip()}
                else:
                    notes.append({"line": n, "text": line + "  ← budget 뒤에 한도를 적으세요 (예: budget FTTI 200 ms)"})
            elif kw in ("loop", "alt"):
                open_frames.append(kw)
                rows.append({"type": "frame", "kind": kw, "label": label, "depth": len(open_frames) - 1})
            elif kw == "else" and open_frames and open_frames[-1] == "alt":
                rows.append({"type": "else", "label": label, "depth": len(open_frames) - 1})
            elif kw == "end" and open_frames:
                open_frames.pop()
                rows.append({"type": "end", "depth": len(open_frames)})
            else:
                notes.append({"line": n, "text": line + "  ← 짝이 맞지 않는 " + kw})
            continue
        m = _LINE.match(line)
        if not m:
            notes.append({"line": n, "text": line})
            continue
        a, b, msg, extra = m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""
        st = {"from": part(a), "to": part(b), "msg": msg.strip(), "extra": extra.strip(), "line": n}
        d = _DUR.match(st["extra"])
        if d:
            st["ms"] = float(d.group(1)) * _MS[d.group(2).lower()]
            st["extra"] = st["extra"][1:].strip()
        steps.append(st)
        rows.append({"type": "step", "step": len(steps) - 1, "depth": len(open_frames)})
    for _ in open_frames:                      # an unclosed frame is closed at the end
        rows.append({"type": "end", "depth": 0})
    out = {"steps": steps, "participants": parts, "notes": notes, "unknown": unknown, "rows": rows}
    timed = [(i, s2) for i, s2 in enumerate(steps) if "ms" in s2]
    if budget or timed:
        total = round(sum(s2["ms"] for _, s2 in timed), 4)
        out["budget"] = dict(budget or {"label": "", "limit_ms": None, "limit": ""}, total_ms=total,
                             parts=[{"step": i + 1, "ms": s2["ms"], "msg": s2["msg"]} for i, s2 in timed])
        if budget:
            out["budget"]["margin_ms"] = round(budget["limit_ms"] - total, 4)
    return out


def _row(repo, cfg, r, blocks=None) -> dict:
    d = dict(r)
    d["reqs"] = json.loads(d["reqs"] or "[]")
    blocks = _blocks(repo, cfg, d["canvas"]) if blocks is None else blocks
    d["parsed"] = parse(d["script"], blocks if d["kind"] == "sequence" else [])
    if d["kind"] == "state":
        d["parsed"]["unknown"] = []
    return d


def scenarios(repo: Repo, cfg: dict, canvas: str = "") -> dict:
    init(repo)
    q = "SELECT * FROM arch_scenarios" + (" WHERE canvas=?" if canvas else "") + " ORDER BY id"
    rows = repo.con.execute(q, (canvas,) if canvas else ()).fetchall()
    cache: dict = {}
    out = []
    for r in rows:
        if r["canvas"] not in cache:
            cache[r["canvas"]] = _blocks(repo, cfg, r["canvas"])
        out.append(_row(repo, cfg, r, cache[r["canvas"]]))
    blocks = _blocks(repo, cfg, canvas) if canvas else []
    used = {s["from"] for d in out for s in d["parsed"]["steps"]} | {s["to"] for d in out for s in d["parsed"]["steps"]}
    return {"canvas": canvas, "kinds": KINDS, "scenarios": out,
            "blocks": [{"id": b["id"], "name": _name(b)} for b in blocks],
            "unused": [{"id": b["id"], "name": _name(b)} for b in blocks if b["id"] not in used] if any(d["kind"] == "sequence" for d in out) else []}


def save(repo: Repo, cfg: dict, b: dict, user: str) -> dict:
    init(repo)
    title = (b.get("title") or "").strip()
    if not title:
        raise ValueError("시나리오 이름을 입력하세요")
    kind = b.get("kind") if b.get("kind") in KINDS else "sequence"
    reqs = b.get("reqs") or []
    if isinstance(reqs, str):
        reqs = [x for x in re.split(r"[\s,;]+", reqs) if x]
    known = {i["id"]: i for i in repo.items()}
    native = {i["native_id"]: i["id"] for i in known.values() if i.get("native_id")}
    reqs = [native.get(x, x) for x in reqs]
    bad = [x for x in reqs if x not in known]
    if bad:
        raise ValueError("없는 아이템 ID: " + ", ".join(bad[:5]))
    now = time.time()
    sid = b.get("id")
    if sid:
        if not repo.con.execute("SELECT 1 FROM arch_scenarios WHERE id=?", (sid,)).fetchone():
            raise ValueError("시나리오를 찾을 수 없습니다")
        repo.con.execute("UPDATE arch_scenarios SET title=?, kind=?, script=?, reqs=?, note=?, updated=?, updated_by=? WHERE id=?",
                         (title, kind, b.get("script", ""), json.dumps(reqs), b.get("note", ""), now, user, sid))
    else:
        canvas = b.get("canvas") or ""
        if not any(s.get("canvas") == canvas for s in cfg["stages"]):
            raise ValueError("아키텍처 단계가 아닙니다")
        n = repo.con.execute("SELECT COUNT(*) FROM arch_scenarios").fetchone()[0] + 1
        while repo.con.execute("SELECT 1 FROM arch_scenarios WHERE id=?", (f"DYN-{n:03d}",)).fetchone():
            n += 1
        sid = f"DYN-{n:03d}"
        repo.con.execute("INSERT INTO arch_scenarios VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (sid, canvas, title, kind, b.get("script", ""), json.dumps(reqs), b.get("note", ""), now, user, now, user))
    repo.con.commit()
    return _row(repo, cfg, repo.con.execute("SELECT * FROM arch_scenarios WHERE id=?", (sid,)).fetchone())


def delete(repo: Repo, sid: str) -> int:
    n = repo.con.execute("DELETE FROM arch_scenarios WHERE id=?", (sid,)).rowcount
    repo.con.commit()
    return n


def audit_findings(repo: Repo, cfg: dict) -> list[dict]:
    init(repo)
    out = []
    for st in cfg["stages"]:
        cv = st.get("canvas")
        if not cv:
            continue
        blocks = _blocks(repo, cfg, cv)
        D = scenarios(repo, cfg, cv)
        if len(blocks) >= 2 and not decisions(repo, cfg, cv)["decisions"]:
            out.append({"sev": "info", "rule": "no_design_decision", "item": blocks[0]["id"], "related": [],
                        "msg": f"{st['aspice']} 아키텍처에 설계 결정(검토한 대안과 선택 사유) 기록이 없습니다"})
        if len(blocks) >= 2 and not D["scenarios"]:
            out.append({"sev": "warn", "rule": "no_dynamic_view", "item": blocks[0]["id"], "related": [],
                        "msg": f"{st['aspice']} 아키텍처에 동적 관점(시퀀스·상태 전이)이 없습니다 — 블록 {len(blocks)}개, 시나리오 0건"})
        for d in D["scenarios"]:
            if d["parsed"]["unknown"]:
                out.append({"sev": "info", "rule": "dynamic_unknown_element", "item": d["id"], "related": [],
                            "msg": f"{d['id']} {d['title']}: 블록도에 없는 요소 — " + ", ".join(d["parsed"]["unknown"][:6])})
            bud = d["parsed"].get("budget")
            if bud and bud.get("limit_ms") is not None and bud["margin_ms"] < 0:
                out.append({"sev": "warn", "rule": "dynamic_budget_exceeded", "item": d["id"], "related": d["reqs"][:6],
                            "msg": f"{d['id']} {d['title']}: 단계별 시간 합 {bud['total_ms']:g} ms 가 한도 {bud['label']} {bud['limit']} 를 넘습니다"})
            if not d["reqs"]:
                out.append({"sev": "info", "rule": "dynamic_no_requirement", "item": d["id"], "related": [],
                            "msg": f"{d['id']} {d['title']}: 이 시나리오가 설명하는 요구사항이 연결되지 않았습니다"})
    return out


# ---------------------------------------------------------------- design decisions (alternatives and rationale)
def _dec(r) -> dict:
    d = dict(r)
    d["alternatives"] = json.loads(d["alternatives"] or "[]")
    d["reqs"] = json.loads(d["reqs"] or "[]")
    d["selected"] = [a["name"] for a in d["alternatives"] if a.get("selected")]
    return d


def decisions(repo: Repo, cfg: dict, canvas: str = "") -> dict:
    init(repo)
    q = "SELECT * FROM arch_decisions" + (" WHERE canvas=?" if canvas else "") + " ORDER BY id"
    return {"canvas": canvas, "decisions": [_dec(r) for r in repo.con.execute(q, (canvas,) if canvas else ()).fetchall()]}


def save_decision(repo: Repo, cfg: dict, b: dict, user: str) -> dict:
    """b: {id?, canvas, title, alternatives: [{name, desc, selected}] or text lines "* 채택안: 설명" / "- 대안: 설명", rationale, reqs}"""
    init(repo)
    title = (b.get("title") or "").strip()
    if not title:
        raise ValueError("결정할 문제(제목)를 입력하세요")
    alts = b.get("alternatives") or []
    if isinstance(alts, str):                 # one alternative per line; a leading * marks the selected one
        parsed = []
        for ln in alts.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            sel = ln.startswith("*")
            name, _, desc = ln.lstrip("*-• ").partition(":")
            parsed.append({"name": name.strip(), "desc": desc.strip(), "selected": sel})
        alts = parsed
    alts = [{"name": str(a.get("name", "")).strip(), "desc": str(a.get("desc", "")).strip(), "selected": bool(a.get("selected"))}
            for a in alts if str(a.get("name", "")).strip()]
    if len(alts) < 2:
        raise ValueError("대안을 둘 이상 적으세요 (채택한 안 앞에 * 표시)")
    if sum(1 for a in alts if a["selected"]) != 1:
        raise ValueError("채택한 대안 하나에만 * 를 붙이세요")
    rationale = (b.get("rationale") or "").strip()
    if not rationale:
        raise ValueError("선정 사유를 적으세요")
    reqs = b.get("reqs") or []
    if isinstance(reqs, str):
        reqs = [x for x in re.split(r"[\s,;]+", reqs) if x]
    known = {i["id"] for i in repo.items()}
    bad = [x for x in reqs if x not in known]
    if bad:
        raise ValueError("없는 아이템 ID: " + ", ".join(bad[:5]))
    now, did = time.time(), b.get("id")
    if did:
        if not repo.con.execute("SELECT 1 FROM arch_decisions WHERE id=?", (did,)).fetchone():
            raise ValueError("설계 결정을 찾을 수 없습니다")
        repo.con.execute("UPDATE arch_decisions SET title=?, alternatives=?, rationale=?, reqs=?, updated=?, updated_by=? WHERE id=?",
                         (title, json.dumps(alts, ensure_ascii=False), rationale, json.dumps(reqs), now, user, did))
    else:
        canvas = b.get("canvas") or ""
        if not any(s.get("canvas") == canvas for s in cfg["stages"]):
            raise ValueError("아키텍처 단계가 아닙니다")
        n = repo.con.execute("SELECT COUNT(*) FROM arch_decisions").fetchone()[0] + 1
        while repo.con.execute("SELECT 1 FROM arch_decisions WHERE id=?", (f"ADR-{n:03d}",)).fetchone():
            n += 1
        did = f"ADR-{n:03d}"
        repo.con.execute("INSERT INTO arch_decisions VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (did, canvas, title, json.dumps(alts, ensure_ascii=False), rationale, json.dumps(reqs), now, user, now, user))
    repo.con.commit()
    return _dec(repo.con.execute("SELECT * FROM arch_decisions WHERE id=?", (did,)).fetchone())


def delete_decision(repo: Repo, did: str) -> int:
    init(repo)
    n = repo.con.execute("DELETE FROM arch_decisions WHERE id=?", (did,)).rowcount
    repo.con.commit()
    return n
