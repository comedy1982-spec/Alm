"""Approval criteria (CL2 GP 2.2: work products are reviewed against defined criteria before approval).

Setting an item to "approved" is refused while any of the configured rules is not met.
A manager may still approve with a reason; the reason and the unmet criteria are kept on the item.

Rules (alm.json -> approval_gate.rules):
  audit_error     no audit finding of severity "error" on the item (missing mandatory link, lint error ...)
  required        every required work-product column is filled
  suspect         no upstream link is Suspect
  links_reviewed  every confirmed upstream link has a consistency review
  open_findings   no open problem / review finding record points at the item
"""
from __future__ import annotations

import time
from collections import defaultdict

RULES = {"audit_error": "감사 오류 없음", "required": "필수 컬럼 입력", "suspect": "상위 Suspect 없음",
         "links_reviewed": "상위 링크 일관성 검토", "open_findings": "미해결 문제·지적 없음"}
DEFAULT = {"enabled": True, "rules": list(RULES)}


class GateError(ValueError):
    def __init__(self, item_id: str, blockers: list[dict]):
        self.item_id, self.blockers = item_id, blockers
        super().__init__(f"{item_id} 승인 기준 미충족 {len(blockers)}건: " + " / ".join(b["msg"] for b in blockers[:3])
                         + (" …" if len(blockers) > 3 else ""))


def settings(cfg: dict) -> dict:
    g = {**DEFAULT, **(cfg.get("approval_gate") or {})}
    g["rules"] = [r for r in g.get("rules") or [] if r in RULES]
    return g


class Checker:
    """Evaluates the criteria for many items against one snapshot of the project."""

    def __init__(self, repo, cfg):
        self.repo, self.cfg, self.g = repo, cfg, settings(cfg)
        self._audit = self._wp = self._up = self._open = None

    def _load(self):
        if self._up is not None:
            return
        from .audit import run_audit
        rules = self.g["rules"]
        self._audit, self._wp = defaultdict(list), defaultdict(list)
        if "audit_error" in rules or "required" in rules:
            for f in run_audit(self.repo, self.cfg)["findings"]:
                if f["rule"] == "wp_required":
                    self._wp[f["item"]].append(f["msg"])
                elif f["sev"] == "error":
                    self._audit[f["item"]].append(f["msg"])
        self._up = defaultdict(list)
        for l in self.repo.links():
            if l["state"] == "confirmed" and l["role"] not in ("refers", "relates"):
                self._up[l["src"]].append(l)
        self._open = defaultdict(list)
        if "open_findings" in rules:
            from . import sup
            for r in sup.list_records(self.repo):
                K = sup.KINDS[r["kind"]]
                if r["kind"] in ("PR", "QF") and r["status"] not in K["terminal"]:
                    for x in r["items"]:
                        self._open[x["id"]].append(f"{r['id']} {r['title']}")

    def blockers(self, item_id: str) -> list[dict]:
        if not self.g["enabled"]:
            return []
        self._load()
        out = []
        add = lambda rule, msg: out.append({"rule": rule, "label": RULES[rule], "msg": msg})
        rules = self.g["rules"]
        if "audit_error" in rules:
            for m in self._audit.get(item_id, []):
                add("audit_error", m)
        if "required" in rules:
            for m in self._wp.get(item_id, []):
                add("required", "필수 컬럼 누락: " + m.split("필수 컬럼 누락: ", 1)[-1])
        ups = self._up.get(item_id, [])
        if "suspect" in rules:
            sus = [l["dst"] for l in ups if l["suspect"]]
            if sus:
                add("suspect", "상위 항목이 바뀌어 재검토 필요 (Suspect): " + ", ".join(sus[:5]))
        if "links_reviewed" in rules:
            nr = [l["dst"] for l in ups if not l.get("reviewed_at") and not l["suspect"]]
            if nr:
                add("links_reviewed", "일관성 검토 기록이 없는 상위 링크: " + ", ".join(nr[:5]) + (" …" if len(nr) > 5 else ""))
        if "open_findings" in rules:
            for m in self._open.get(item_id, [])[:5]:
                add("open_findings", "미해결 기록: " + m)
        return out


def check(repo, cfg, item_id: str) -> list[dict]:
    return Checker(repo, cfg).blockers(item_id)


def approve(repo, cfg, ids: list, user: str, role: str = "engineer", reason: str = "") -> dict:
    """Approve several items against one snapshot. With a reason (manager) unmet criteria are overridden and recorded."""
    from . import ops
    reason = (reason or "").strip()
    if reason and role not in ("manager", "admin"):
        raise PermissionError("기준 예외 승인은 PM 이상만 할 수 있습니다")
    ck = Checker(repo, cfg)
    done, blocked = [], []
    for i in ids:
        it = repo.get(i)
        if not it or it["status"] == "deleted":
            continue
        if it["status"] == "approved":
            continue
        bl = ck.blockers(i)
        if bl and not reason:
            blocked.append({"id": i, "blockers": bl})
            continue
        ops.edit_item(repo, cfg, i, status="approved", user=user, gate=False,
                      attrs={"approval_override": {"by": user, "at": time.time(), "reason": reason,
                                                   "unmet": [b["msg"] for b in bl]}} if bl else None)
        done.append(i)
    return {"approved": done, "blocked": blocked, "overridden": bool(reason)}
