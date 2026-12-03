"""Release view: what is assigned to each release (A/B/C-Sample, SOP ...) and how far it is.

A requirement belongs to the release in its "릴리스" column. For every release this
shows how many requirements are assigned, approved, carried on to the next stage and
verified, plus the test sessions that were run for that release.
"""
from __future__ import annotations

from collections import defaultdict

from .db import Repo

REQ_TYPES = ("SYS2", "SWE1", "HWE1")


def overview(repo: Repo, cfg: dict) -> dict:
    from . import testruns
    items = {i["id"]: i for i in repo.items() if i["status"] != "deleted"}
    down = defaultdict(list)
    for l in repo.links():
        if l["state"] == "confirmed" and l["src"] in items and l["dst"] in items:
            down[l["dst"]].append(l)
    names = list(cfg.get("releases") or [])
    reqs = [i for i in items.values() if i["type"] in REQ_TYPES]
    for i in reqs:
        r = (i["attrs"].get("release") or "").strip()
        if r and r not in names:
            names.append(r)
    testruns.init(repo)
    sess = defaultdict(list)
    for row in repo.con.execute("SELECT id, release FROM test_sessions WHERE release!='' ORDER BY id"):
        s = testruns.session(repo, cfg, row["id"])
        sess[row["release"]].append({"id": s["id"], "name": s["name"], "stage": s["stage_name"], "status": s["status"],
                                     "verdict": s["verdict"], "total": s["counts"]["total"], "pass": s["counts"]["PASS"],
                                     "fail": s["counts"]["FAIL"], "pass_rate": s["counts"]["pass_rate"]})
        if row["release"] not in names:
            names.append(row["release"])

    def block(name, rs):
        by = {}
        tot = {"total": 0, "approved": 0, "derived": 0, "pass": 0, "fail": 0, "tested": 0, "no_test": 0, "suspect": 0}
        for t in REQ_TYPES:
            b = dict.fromkeys(tot, 0)
            for i in (x for x in rs if x["type"] == t):
                ls = down[i["id"]]
                res = [(items[l["src"]]["attrs"].get("result") or {}).get("status") or "NOT_RUN" for l in ls if l["role"] == "verifies"]
                b["total"] += 1
                b["approved"] += i["status"] == "approved"
                b["derived"] += any(l["role"] != "verifies" for l in ls)
                b["suspect"] += any(l["suspect"] for l in ls)
                k = "fail" if "FAIL" in res else "pass" if res and all(x == "PASS" for x in res) else "tested" if res else "no_test"
                b[k] += 1
            if b["total"]:
                by[t] = b
                for k in tot:
                    tot[k] += b[k]
        pc = lambda n: round(n * 100 / tot["total"]) if tot["total"] else 0
        return {"name": name, "by_type": by, **tot, "approved_pct": pc(tot["approved"]), "pass_pct": pc(tot["pass"]),
                "sessions": sess.get(name, []),
                "ready": bool(tot["total"]) and tot["pass"] == tot["total"] and tot["approved"] == tot["total"]}
    out = [block(n, [i for i in reqs if (i["attrs"].get("release") or "").strip() == n]) for n in names]
    un = block("", [i for i in reqs if not (i["attrs"].get("release") or "").strip()])
    types = {t: cfg["types"][t]["aspice"] for t in REQ_TYPES if t in cfg["types"]}
    return {"releases": out, "unassigned": un, "types": types, "total": len(reqs)}
