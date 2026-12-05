"""Carry the tables of the customer document into the system architecture (SYS.3).

A customer specification states much of the architecture in tables, not in requirement sentences: the connector
pin-out, the operating-state transitions, the voltage ranges, constraints on key parts, the safety mechanisms.
Derivation moves requirement sentences only, so this step reads those tables (they stay information items of SYS.1)
and adds what they say to SYS.3:

  connector pin table      -> the connector element with its pin list, and one external interface per signal group
                              (vehicle supply, each bus, motor phases, sensor supply, sensor signals)
  state transition table   -> a state scenario in the dynamic view, with the state names of the document
  part requirement table   -> constraints on the element that contains the part
  safety mechanism table   -> the mechanisms listed on the element that implements them
  voltage range table      -> referenced from the power supply element

Tables are recognised by their header row. Everything created names the table it came from, nothing is created
twice, and what a person already wrote is not overwritten.
"""
from __future__ import annotations

import re

from . import arch, dynamic, ops
from .db import Repo

ROLES = {"power": "전원 회로 (PMIC)", "comm": "통신 트랜시버", "driver": "구동 드라이버", "mcu": "제어기 MCU",
         "actuator": "액추에이터 및 센서", "shutoff": "하드웨어 안전 차단 경로 (Shut-off Path)", "connector": "기구부 및 커넥터",
         "ext_power": "차량 전원 (배터리·IGN)", "ext_net": "차량 네트워크 (CAN)"}
_H = {"connector": (r"핀|pin", r"신호|signal"), "states": (r"현재|current|from", r"다음|next|^to$"),
      "parts": (r"부품|part|component", r"요구사항|requirement"), "mechanisms": (r"안전 메커니즘|safety mechanism", r"고장|fault"),
      "voltage": (r"전압|voltage", r"기능|상태|function|state")}


def _table(it: dict) -> tuple[list[str], list[list[str]]]:
    lines = [[c.strip() for c in ln.split(" | ")] for ln in (it["text"] or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return [], []
    head = lines[0]
    return head, [r + [""] * (len(head) - len(r)) for r in lines[1:]]


def _col(head: list[str], pat: str) -> int:
    return next((i for i, h in enumerate(head) if re.search(pat, h, re.I)), -1)


def find(repo: Repo) -> dict:
    """{kind: [table item, …]} of the recognised tables, in document order."""
    out: dict = {k: [] for k in _H}
    for it in repo.items(type_="TBL"):
        if it["status"] == "deleted":
            continue
        head, rows = _table(it)
        if not rows:
            continue
        for kind, pats in _H.items():
            if all(_col(head, p) >= 0 for p in pats) and not (kind == "voltage" and not re.search(r"전압|voltage", head[0], re.I)):
                out[kind].append(it)
                break
    return out


def _cap(it: dict) -> str:
    return it["attrs"].get("caption") or it["title"] or it["id"]


def _group(sig: str, direction: str, elec: str) -> tuple | None:
    """(key, ECU-side element role, signal class, interface name, external side role, ECU side is the source?) for a pin."""
    s, d = sig.upper(), direction.upper()
    if not s or re.fullmatch(r"NC|N\.?C\.?|RESERVED|—|-", s):
        return None
    if re.search(r"VCC|_SUP|_PWR", s):
        return ("sensor_supply", "power", "power", "센서 전원", "actuator", True)
    if re.match(r"(KL\s?30|KL\s?31|KL\s?15|GND|VBAT|BAT)", s):
        return ("supply", "power", "power", "차량 전원", "ext_power", False)
    m = re.match(r"((?:CAN|LIN|FR|ETH)\s?\d*)", s)
    if m:
        label = re.search(r"\(([^)]+)\)", sig)
        return ("bus:" + m.group(1), "comm", "can", m.group(1) + (f" ({label.group(1)})" if label else ""), "ext_net", False)
    if re.search(r"MOT_|PHASE|^(U|V|W)$", s):
        return ("motor", "driver", "mech", "모터 상 출력", "actuator", True)
    if re.search(r"SPI|MISO|MOSI|_CS|_CLK", s):
        return ("spi:" + s.split("_")[0], "mcu", "spi", s.split("_")[0] + " SPI", "actuator", False)
    if re.search(r"HALL|ENC", s):
        return ("hall", "mcu", "digital", "홀 센서", "actuator", False)
    if re.search(r"NTC|TEMP", s) or "아날로그" in elec or "analog" in elec.lower():
        return ("analog", "mcu", "analog", "아날로그 센서 입력", "actuator", False)
    return None


def _span(pin: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*[~\-–]\s*(\d+)\s*", pin or "")
    return int(m.group(2)) - int(m.group(1)) + 1 if m else 1


def _add_ref(at: dict, tbl: dict) -> bool:
    refs = at.setdefault("doc_refs", [])
    if any(r["id"] == tbl["id"] for r in refs):
        return False
    refs.append({"id": tbl["id"], "caption": _cap(tbl)})
    return True


def apply(repo: Repo, cfg: dict, user: str = "derive") -> dict:
    conf = cfg.get("sys3_tables") or {}
    roles = dict(ROLES, **(conf.get("roles") or {}))
    T = find(repo)
    blocks = {i["title"]: i for i in repo.items(type_="SYS3") if i["status"] != "deleted"}
    rep = {"tables": {k: [t["id"] for t in v] for k, v in T.items() if v}, "elements": [], "interfaces": [], "scenarios": [],
           "constraints": 0, "mechanisms": 0, "pins": 0}
    if not blocks:
        return rep

    layers = cfg.get("sys3_elements") or {}

    def block(role: str, create: bool = False):
        name = roles[role]
        if name not in blocks and create:
            lay = layers.get(name, {}).get("layer", "hw")
            it = ops.create_item(repo, cfg, "SYS3", name, domain="MECH" if role == "connector" else "GEN", title=name,
                                 attrs={"element_kind": "external" if lay == "ext" else "system element", "layer": lay}, user=user)
            blocks[name] = repo.get(it["id"])
            rep["elements"].append(it["id"])
        return blocks.get(name)

    def save(it: dict, at: dict, text: str | None = None):
        repo.update(it["id"], {"attrs": at}, bump_version=False)
        if text and (it["text"] or "").strip() in ("", it["title"]):          # only where nobody wrote a description yet
            ops.edit_item(repo, cfg, it["id"], text=text, user=user, suspect=False, gate=False)
        blocks[it["title"]] = repo.get(it["id"])

    # ---- connector pin tables
    for tbl in T["connector"]:
        head, rows = _table(tbl)
        ci, pi, si = _col(head, r"커넥터|connector"), _col(head, r"핀|pin"), _col(head, r"신호|signal")
        di, ei, ni = _col(head, r"방향|direction|dir"), _col(head, r"전압|전류|voltage|current|level"), _col(head, r"비고|note|remark")
        g = lambda r, i: r[i] if i >= 0 else ""
        con = block("connector", create=True)
        at = dict(con["attrs"])
        pins = [{"connector": g(r, ci), "pin": g(r, pi), "signal": g(r, si), "direction": g(r, di), "electrical": g(r, ei), "note": g(r, ni)} for r in rows]
        new_pins = at.get("pins_source") != tbl["id"]
        if new_pins:
            at["pins"], at["pins_source"] = pins, tbl["id"]
            rep["pins"] += len(pins)
        _add_ref(at, tbl)
        per = {}
        for p in pins:
            per.setdefault(p["connector"] or "—", []).append(p)
        save(con, at, "외부 커넥터 " + ", ".join(f"{c} ({sum(_span(x['pin']) for x in v)}핀)" for c, v in per.items()) + f" — {_cap(tbl)}. 핀별 신호·방향·전기 특성은 핀 목록 참조.")
        # one external interface per signal group, between the vehicle-side element and the ECU element behind the pins
        groups: dict = {}
        for p in pins:
            k = _group(p["signal"], p["direction"], p["electrical"])
            if k:
                groups.setdefault(k, []).append(p)
        have = {(i["title"], (i["attrs"].get("from_doc") or {}).get("id")) for i in repo.items(type_="IF")
                if i["status"] != "deleted" and i["attrs"].get("canvas") == "SYS3"}
        for (key, role, cls, name, ext_role, ecu_src), ps in groups.items():
            el = block(role)
            if not el or cls not in cfg.get("signal_classes", {}) or (name, tbl["id"]) in have:
                continue
            ext = block(ext_role, create=True)
            a, b = (el["id"], ext["id"]) if ecu_src else (ext["id"], el["id"])
            sig = [f"{p['signal']} ({p['connector']}-{p['pin']}" + (f", {p['electrical']}" if p["electrical"] else "") + ")" for p in ps]
            it = arch.create_interface(repo, cfg, "SYS3", a, b, name, cls, sig, user=user)
            ia = dict(it["attrs"]); ia["from_doc"] = {"id": tbl["id"], "caption": _cap(tbl)}; ia["external"] = True
            repo.update(it["id"], {"attrs": ia}, bump_version=False)
            rep["interfaces"].append(it["id"])

    # ---- state transition tables -> dynamic view
    existing = {s["title"] for s in dynamic.scenarios(repo, cfg, "SYS3")["scenarios"]} if blocks else set()
    for tbl in T["states"]:
        title = f"운용 모드 전이 — {_cap(tbl)}"
        if title in existing or not blocks:
            continue
        head, rows = _table(tbl)
        a, b = _col(head, r"현재|current|from"), _col(head, r"다음|next|^to$")
        c, t = _col(head, r"조건|이벤트|condition|event|trigger"), _col(head, r"시간|time")
        lines, states = [], []
        for r in rows:
            for src in re.split(r"\s*/\s*", r[a]):
                for dst in re.split(r"\s*/\s*", r[b]):
                    if not src or not dst:
                        continue
                    tm = r[t].strip() if t >= 0 else ""
                    lines.append(f"{src} -> {dst}: {r[c] if c >= 0 else ''}" + (f" [{tm}]" if tm and tm not in ("—", "-") else ""))
                    states += [x for x in (src, dst) if x not in states]
        if not lines:
            continue
        names = [s for s in states if len(s) >= 4]
        reqs = [i["id"] for i in repo.items(type_="SYS2") if i["status"] != "deleted"
                and sum(1 for s in names if re.search(r"(?<![A-Za-z])" + re.escape(s) + r"(?![A-Za-z])", i["text"])) >= 1][:12]
        sc = dynamic.save(repo, cfg, {"canvas": "SYS3", "kind": "state", "title": title, "script": "\n".join(lines), "reqs": reqs,
                                      "note": f"고객 문서 {_cap(tbl)} ({tbl['id']}) 에서 가져옴. 상태 이름과 조건은 문서 그대로."}, user)
        rep["scenarios"].append(sc["id"])

    # ---- part requirements -> constraints on the element that contains the part
    part_role = [(r"MCU|마이크로|프로세서", "mcu"), (r"PMIC|전원|레귤레이터|SBC", "power"), (r"게이트|드라이버|인버터|전류 감지|션트|MOSFET", "driver"),
                 (r"CAN|LIN|트랜시버|transceiver", "comm"), (r"센서|sensor|모터|motor|액추에이터", "actuator")]
    for tbl in T["parts"]:
        head, rows = _table(tbl)
        pi, ri, gi = _col(head, r"부품|part|component"), _col(head, r"요구사항|requirement"), _col(head, r"등급|grade|asil|qualification")
        for r in rows:
            role = next((ro for pat, ro in part_role if re.search(pat, r[pi], re.I)), None)
            el = block(role) if role else None
            if not el:
                continue
            at = dict(el["attrs"])
            cons = at.setdefault("constraints", [])
            if any(x["part"] == r[pi] and x["source"] == tbl["id"] for x in cons):
                continue
            cons.append({"part": r[pi], "text": r[ri], "grade": r[gi] if gi >= 0 else "", "source": tbl["id"]})
            _add_ref(at, tbl)
            save(el, at, f"{el['title']}. 부품 제약 ({_cap(tbl)}): " + "; ".join(f"{x['part']} — {x['text']}" + (f" [{x['grade']}]" if x["grade"] else "") for x in cons))
            rep["constraints"] += 1

    # ---- safety mechanisms -> listed on the implementing element
    for tbl in T["mechanisms"]:
        head, rows = _table(tbl)
        ni, fi = _col(head, r"안전 메커니즘|safety mechanism"), _col(head, r"고장|fault")
        ti, ai, gi, ii = _col(head, r"시간|time"), _col(head, r"반응|reaction"), _col(head, r"^SG|안전 목표|goal"), _col(head, r"구현|implement")
        for r in rows:
            impl, name = (r[ii] if ii >= 0 else ""), r[ni]
            if re.search(r"기구|mech", impl, re.I):
                role = "actuator"
            elif re.search(r"HW", impl) and re.search(r"게이트|과전류|차단|WDG|와치독|비교기", name + " " + (r[ai] if ai >= 0 else "")):
                role = "shutoff"
            else:
                role = "mcu"
            el = block(role)
            if not el:
                continue
            at = dict(el["attrs"])
            ms = at.setdefault("mechanisms", [])
            if any(x["name"] == name and x["source"] == tbl["id"] for x in ms):
                continue
            ms.append({"name": name, "fault": r[fi], "time": r[ti] if ti >= 0 else "", "reaction": r[ai] if ai >= 0 else "",
                       "sg": r[gi] if gi >= 0 else "", "impl": impl, "source": tbl["id"]})
            _add_ref(at, tbl)
            save(el, at)
            rep["mechanisms"] += 1

    # ---- voltage ranges: the power supply element points at the table
    for tbl in T["voltage"]:
        el = block("power")
        if el:
            at = dict(el["attrs"])
            if _add_ref(at, tbl):
                save(el, at)
    return rep
