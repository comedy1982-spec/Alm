"""Dynamic view of an architecture (PAM 4.0 SYS.3 / SWE.2 BP "specify dynamic aspects").

The block diagram says what exists; a scenario says how the elements behave together.
A scenario is a few lines of text, so it can be written and reviewed like a requirement:

    sequence     Sensor -> Controller: position sample [1 ms]
    state        Standby -> Active: IGN on [self test passed]

The names are matched against the blocks on the stage's block diagram, and every
scenario is tied to the requirements it explains.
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
"""
KINDS = {"sequence": "시퀀스 (요소 간 상호작용)", "state": "상태 · 모드 전이"}
_LINE = re.compile(r"^\s*(.+?)\s*-+>\s*(.+?)\s*(?::\s*(.*?))?\s*(?:\[(.*?)\])?\s*$")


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
        m = _LINE.match(line)
        if not m:
            notes.append({"line": n, "text": line})
            continue
        a, b, msg, extra = m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""
        steps.append({"from": part(a), "to": part(b), "msg": msg.strip(), "extra": extra.strip(), "line": n})
    return {"steps": steps, "participants": parts, "notes": notes, "unknown": unknown}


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
        if len(blocks) >= 2 and not D["scenarios"]:
            out.append({"sev": "warn", "rule": "no_dynamic_view", "item": blocks[0]["id"], "related": [],
                        "msg": f"{st['aspice']} 아키텍처에 동적 관점(시퀀스·상태 전이)이 없습니다 — 블록 {len(blocks)}개, 시나리오 0건"})
        for d in D["scenarios"]:
            if d["parsed"]["unknown"]:
                out.append({"sev": "info", "rule": "dynamic_unknown_element", "item": d["id"], "related": [],
                            "msg": f"{d['id']} {d['title']}: 블록도에 없는 요소 — " + ", ".join(d["parsed"]["unknown"][:6])})
            if not d["reqs"]:
                out.append({"sev": "info", "rule": "dynamic_no_requirement", "item": d["id"], "related": [],
                            "msg": f"{d['id']} {d['title']}: 이 시나리오가 설명하는 요구사항이 연결되지 않았습니다"})
    return out
