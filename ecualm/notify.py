"""What needs my attention.

For the signed-in user: items they wrote or edited that someone else has changed since
their last look, their items whose upstream changed (Suspect), and records, schedule tasks
and test sessions they own that are due soon or overdue. Without sign-in the same list is
project-wide (minus the "changed by others" part, which needs a "me").
"""
from __future__ import annotations

import datetime as dt
import time

SCHEMA = "CREATE TABLE IF NOT EXISTS user_seen (username TEXT PRIMARY KEY, at REAL NOT NULL);"
SOON_DAYS = 7


def init(repo):
    repo.con.executescript(SCHEMA)
    repo.con.commit()


def seen(repo, username: str) -> float:
    r = repo.con.execute("SELECT at FROM user_seen WHERE username=?", (username or "local",)).fetchone()
    return r[0] if r else 0.0


def mark_seen(repo, username: str) -> float:
    now = time.time()
    repo.con.execute("INSERT INTO user_seen(username, at) VALUES (?,?) ON CONFLICT(username) DO UPDATE SET at=excluded.at",
                     (username or "local", now))
    repo.con.commit()
    return now


def _due(date: str, today: dt.date):
    try:
        d = dt.date.fromisoformat(date[:10])
    except (ValueError, TypeError):
        return None
    return (d - today).days


def feed(repo, cfg, user: dict | None) -> dict:
    from . import schedule, sup, testruns
    init(repo); sup.init(repo); schedule.init(repo); testruns.init(repo)
    me = {user["username"], user.get("name") or user["username"]} if user else None
    mine = lambda v: me is None or (v or "").strip() in me
    since = seen(repo, user["username"] if user else "local")
    today = dt.date.today()
    out = []
    add = lambda kind, sev, title, detail, ref, at=None: out.append({"kind": kind, "sev": sev, "title": title, "detail": detail, "ref": ref, "at": at})
    items = {i["id"]: i for i in repo.items() if i["status"] != "deleted"}
    my_items = set(items)
    if me is not None:
        ph = ",".join("?" * len(me))
        last = {r[0]: r[1] for r in repo.con.execute(f"SELECT id, MAX(at) FROM history WHERE by IN ({ph}) GROUP BY id", tuple(me))}
        my_items = set(last) & set(items)
        # someone else changed something I wrote or edited - after my own last change to it and after my last look
        for r in repo.con.execute(f"SELECT id, at, by FROM history WHERE at > ? AND by NOT IN ({ph}) AND by != '' ORDER BY at DESC", (since, *me)):
            if r["id"] in my_items and r["at"] > last[r["id"]] and not any(x["ref"]["id"] == r["id"] and x["kind"] == "changed" for x in out):
                i = items[r["id"]]
                add("changed", "info", f"{i['id']} 을(를) {r['by']} 님이 수정했습니다", (i["title"] or i["text"])[:90],
                    {"type": "item", "id": i["id"]}, r["at"])
    # upstream of my items changed
    sus = {}
    for l in repo.links():
        if l["suspect"] and l["src"] in my_items and l["dst"] in items:
            sus.setdefault(l["src"], []).append(l["dst"])
    for src, ups in list(sus.items())[:60]:
        i = items[src]
        add("suspect", "warn", f"{src} 재검토 필요 — 상위 {', '.join(ups[:3])}{' …' if len(ups) > 3 else ''} 변경", (i["title"] or i["text"])[:90],
            {"type": "item", "id": src})
    # records, tasks and sessions I own with a date coming up
    for r in sup.list_records(repo):
        K = sup.KINDS[r["kind"]]
        if r["status"] in K["terminal"] or not mine(r["owner"]) or not r["due"]:
            continue
        n = _due(r["due"], today)
        if n is not None and n <= SOON_DAYS:
            add("due", "error" if n < 0 else "warn", f"{r['id']} {K['label']} — " + (f"기한 {-n}일 지남" if n < 0 else "오늘 마감" if n == 0 else f"{n}일 남음"),
                r["title"][:90], {"type": "rec", "id": r["id"]})
    for t in schedule.tasks(repo):
        if not mine(t["owner"]) or not t["finish"] or float(t["progress"] or 0) >= 100 or t["status"] == "done":
            continue
        n = _due(t["finish"], today)
        if n is not None and n <= SOON_DAYS:
            add("due", "error" if n < 0 else "warn", f"일정 {t['wbs'] or t['id']} — " + (f"{-n}일 지연" if n < 0 else "오늘 종료" if n == 0 else f"{n}일 남음"),
                f"{t['name']} · 진척 {float(t['progress'] or 0):g}%", {"type": "plan", "id": t["id"]})
    for s in repo.con.execute("SELECT id, name, owner, planned_end, status FROM test_sessions WHERE status != 'closed'"):
        if not mine(s["owner"]) or not s["planned_end"]:
            continue
        n = _due(s["planned_end"], today)
        if n is not None and n <= SOON_DAYS:
            add("due", "error" if n < 0 else "warn", f"테스트 세션 {s['id']} — " + (f"{-n}일 지남" if n < 0 else "오늘 종료 예정" if n == 0 else f"{n}일 남음"),
                s["name"][:90], {"type": "session", "id": s["id"]})
    # compliance answers waiting for me
    if me is not None:
        from .compliance import STATUSES
        final = {s["label"] for s in STATUSES if s["final"]}
        mine_c = [i for i in items.values() if i["type"] == "CRS" and (i["attrs"].get("compliance_owner") or "") in me
                  and i["attrs"].get("compliance") not in final]
        if mine_c:
            add("todo", "info", f"내가 담당인 컴플라이언스 답변 {len(mine_c)}건이 확정되지 않았습니다", ", ".join(i["id"] for i in mine_c[:6]),
                {"type": "stage", "id": "SYS1", "tab": "cm"})
    order = {"error": 0, "warn": 1, "info": 2}
    out.sort(key=lambda x: (order[x["sev"]], -(x["at"] or 0)))
    return {"items": out[:200], "count": len(out), "urgent": sum(1 for x in out if x["sev"] != "info"), "since": since,
            "personal": me is not None, "soon_days": SOON_DAYS}
