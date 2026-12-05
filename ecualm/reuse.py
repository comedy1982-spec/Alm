"""Reuse from an earlier project.

A new customer specification is rarely new: most requirements were answered before.
`compare` lines the customer requirements of this project up against those of another
project in the workspace (same / changed / new / dropped). `apply` copies what the
other project had derived from the matching requirements - system, SW and HW
requirements and optionally their verification measures - into this project with new
IDs and the same trace links. Copies start as drafts and remember where they came from;
where the customer text changed, the copied links are marked Suspect so they get reviewed.
"""
from __future__ import annotations

import difflib
import re
from collections import defaultdict

from .db import Repo
from .importer import fingerprint

SCOPES = {"sys2": "SYS.2 시스템 요구사항만", "req": "요구사항 계층 (SYS.2 · SWE.1 · HWE.1)", "req_tc": "요구사항 + 검증 수단 (TC)"}
_DROP = {"result", "approval_override", "compliance_meta", "prev_text", "unit_verif", "derived_from", "reused_from",
         "compliance", "comment", "deviation", "compliance_owner", "customer_response", "release", "compliance_basis", "cost_impact", "cost_note"}
_norm = lambda t: re.sub(r"\s+", " ", t or "").strip().lower()


def _allowed(cfg, scope):
    if scope == "sys2":
        return {"SYS2"}
    base = {"SYS2", "SWE1", "HWE1"}
    return base | {t for t in cfg["types"] if t.endswith("_TC")} if scope == "req_tc" else base


def _graph(src_repo, allowed):
    items = {i["id"]: i for i in src_repo.items() if i["status"] != "deleted"}
    down = defaultdict(list)
    for l in src_repo.links():
        if (l["state"] == "confirmed" and l["role"] not in ("refers", "relates") and l["src"] in items and l["dst"] in items
                and items[l["src"]]["type"] in allowed):
            down[l["dst"]].append(l)
    return items, down


def _reach(root, down):
    seen, todo = [], [root]
    while todo:
        cur = todo.pop()
        for l in down.get(cur, []):
            if l["src"] not in seen:
                seen.append(l["src"]); todo.append(l["src"])
    return seen


def compare(repo: Repo, cfg: dict, src_repo: Repo, scope: str = "req") -> dict:
    scope = scope if scope in SCOPES else "req"
    mine = [i for i in repo.items(type_="CRS") if i["status"] != "deleted"]
    items, down = _graph(src_repo, _allowed(cfg, scope))
    theirs = [i for i in items.values() if i["type"] == "CRS"]
    by_native = {i["attrs"].get("native_id"): i for i in theirs if i["attrs"].get("native_id")}
    by_fp = {}
    for i in theirs:
        by_fp.setdefault(i["fingerprint"], i)
    norm = {i["id"]: _norm(i["text"]) for i in theirs}
    has_down = {l["dst"] for l in repo.links() if l["role"] == "derives" and l["state"] == "confirmed"}
    used, rows = set(), []
    for b in mine:
        a = by_native.get(b["attrs"].get("native_id")) if b["attrs"].get("native_id") else None
        how = "id" if a else ""
        if not a and b["fingerprint"] in by_fp:
            a, how = by_fp[b["fingerprint"]], "text"
        sim = 1.0
        nb = _norm(b["text"])
        if not a and len(nb) >= 12:
            best, score = None, 0.0
            sm = difflib.SequenceMatcher(None, "", nb, autojunk=False)
            for t in theirs:
                if t["id"] in used:
                    continue
                sm.set_seq1(norm[t["id"]])
                if sm.real_quick_ratio() < 0.8 or sm.quick_ratio() < 0.8:
                    continue
                r = sm.ratio()
                if r > score:
                    best, score = t, r
            if best and score >= 0.8:
                a, how, sim = best, "similar", score
        if a:
            used.add(a["id"])
            same = a["fingerprint"] == b["fingerprint"] or norm[a["id"]] == nb
            if not same and how == "id":
                sim = difflib.SequenceMatcher(None, norm[a["id"]], nb, autojunk=False).ratio()
            n = len(_reach(a["id"], down))
            rows.append({"id": b["id"], "native_id": b["attrs"].get("native_id", ""), "text": b["text"], "status": "same" if same else "changed",
                         "match": how, "similarity": round(sim, 2), "source": {"id": a["id"], "native_id": a["attrs"].get("native_id", ""), "text": a["text"]},
                         "reusable": n, "has_down": b["id"] in has_down})
        else:
            rows.append({"id": b["id"], "native_id": b["attrs"].get("native_id", ""), "text": b["text"], "status": "new", "match": "",
                         "similarity": 0, "source": None, "reusable": 0, "has_down": b["id"] in has_down})
    dropped = [{"id": t["id"], "native_id": t["attrs"].get("native_id", ""), "text": t["text"], "reusable": len(_reach(t["id"], down))}
               for t in theirs if t["id"] not in used]
    cnt = lambda s: sum(1 for r in rows if r["status"] == s)
    return {"scope": scope, "scopes": SCOPES, "rows": rows, "dropped": dropped,
            "summary": {"total": len(rows), "same": cnt("same"), "changed": cnt("changed"), "new": cnt("new"), "dropped": len(dropped),
                        "reusable": sum(r["reusable"] for r in rows if not r["has_down"]),
                        "candidates": sum(1 for r in rows if r["reusable"] and not r["has_down"])}}


def apply(repo: Repo, cfg: dict, src_repo: Repo, src_pid: str, src_name: str, ids: list, scope: str = "req",
          user: str = "reuse") -> dict:
    """Copy what the other project derived from the requirements matching `ids` (customer requirements of this project)."""
    from .classify import Analyzer, quantities
    from .importer import REQ_TYPES
    from .ops import _fmt
    C = compare(repo, cfg, src_repo, scope)
    rows = {r["id"]: r for r in C["rows"]}
    items, down = _graph(src_repo, _allowed(cfg, scope))
    an = Analyzer(cfg)
    mapping = {}       # id in the other project -> id here
    for i in repo.items():
        rf = i["attrs"].get("reused_from") or {}
        if rf.get("project") == src_pid and i["status"] != "deleted":
            mapping[rf.get("id")] = i["id"]
    created, links, skipped, by_type = [], 0, [], defaultdict(int)
    for bid in ids:
        r = rows.get(bid)
        if not r or not r["source"] or not r["reusable"]:
            skipped.append({"id": bid, "why": "일치하는 기존 요구사항 또는 재사용할 하위 항목이 없음"}); continue
        if r["has_down"]:
            skipped.append({"id": bid, "why": "이미 하위 요구사항이 있음"}); continue
        root_b, root_a = repo.get(bid), r["source"]["id"]
        local = {root_a: bid}
        order = _reach(root_a, down)[::-1]
        # parents first: an item can only be linked once what it depends on exists here
        pending, guard = list(order), 0
        while pending and guard < 10000:
            guard += 1
            old = pending.pop(0)
            parents = [l for l in src_repo.links(old) if l["src"] == old and l["state"] == "confirmed" and l["role"] not in ("refers", "relates")]
            known = [l for l in parents if l["dst"] in local or l["dst"] in mapping]
            if not known and pending:
                pending.append(old); continue
            a = items[old]
            if a["type"] not in cfg["types"]:
                continue
            if old in mapping:
                new_id = mapping[old]
            else:
                new_id = repo.next_id(_fmt(cfg, a["type"], a["domain"]), cfg["types"][a["type"]]["prefix"], a["domain"], cfg)
                attrs = {k: v for k, v in a["attrs"].items() if k not in _DROP}
                attrs.update(quantities=quantities(a["text"]), derived_from=bid,
                             reused_from={"project": src_pid, "project_name": src_name, "id": old, "customer_changed": r["status"] == "changed"})
                repo.insert({"id": new_id, "type": a["type"], "domain": a["domain"], "title": a["title"], "text": a["text"], "attrs": attrs,
                             "lint": an.lint(a["text"], a["type"]) if a["type"] in REQ_TYPES else [],
                             "doc": root_b["doc"], "doc_rev": root_b["doc_rev"], "section": root_b["section"],
                             "source_loc": f"reused:{src_pid}:{old}", "ord": root_b["ord"] + 0.5, "fingerprint": fingerprint(a["text"])}, by=user)
                mapping[old] = new_id; created.append(new_id); by_type[a["type"]] += 1
            local[old] = new_id
            for l in known:
                dst = local.get(l["dst"]) or mapping.get(l["dst"])
                if not repo.con.execute("SELECT 1 FROM links WHERE src=? AND role=? AND dst=?", (new_id, l["role"], dst)).fetchone():
                    repo.add_link(new_id, l["role"], dst, note=f"reused from {src_name} {old}"); links += 1
                    if r["status"] == "changed" and dst == bid:        # the customer text is not what it was derived from
                        repo.con.execute("UPDATE links SET suspect=1 WHERE src=? AND role=? AND dst=?", (new_id, l["role"], dst))
    repo.commit()
    return {"created": created, "links": links, "by_type": dict(by_type), "skipped": skipped, "scope": scope}
