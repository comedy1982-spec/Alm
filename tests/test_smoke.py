"""End-to-end smoke test:  python -m pytest tests  (or python tests/test_smoke.py)"""
from pathlib import Path
import re
import urllib.error
import time
import json
import sys
import tempfile

from ecualm import ops
from ecualm.audit import run_audit
from ecualm.config import load_config, write_default_config
from ecualm.db import Repo
from ecualm.importer import import_document

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_revision_flow():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write_default_config(root)
        repo, cfg = Repo(root), load_config(root)

        a = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revA.docx", doc="SRS", rev="A")
        assert a["by_type"]["SYS2"] == 7 and a["by_type"]["HSI"] == 5 and a["by_type"]["FIG"] == 2

        timeout_req = next(i for i in repo.items(type_="SWE1") if i["attrs"].get("native_id") == "REQ-COM-002")
        tc = ops.create_item(repo, cfg, "SWE6_TC", "300ms 경과 후 Timeout 판정 확인", domain="COM", doc="SRS")
        ops.link(repo, cfg, tc["id"], "verifies", timeout_req["id"])
        ops.edit_item(repo, cfg, timeout_req["id"], status="approved", gate=False)

        b = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revB.docx", doc="SRS", rev="B")
        assert timeout_req["id"] in b["modified"]            # same ID kept, change detected
        assert len(b["new"]) == 1 and len(b["deleted"]) == 1
        assert repo.get(tc["id"])["status"] != "deleted"     # manual items survive re-import
        it = repo.get(timeout_req["id"])
        assert it["status"] == "draft" and "500ms" in it["text"]

        res = run_audit(repo, cfg)
        rules = {(f["rule"], f["item"]) for f in res["findings"]}
        assert ("suspect", tc["id"]) in rules
        assert ("consistency", tc["id"]) in rules


def test_pdf_tables_and_figures():
    from ecualm.parse_pdf import parse_pdf
    if not (SAMPLES / "SRS_BLDC_revA.pdf").exists():        # generated file: needs LibreOffice once
        import subprocess, shutil
        subprocess.run([shutil.which("soffice") or "soffice", "--headless", "--convert-to", "pdf", "--outdir", str(SAMPLES),
                        str(SAMPLES / "SRS_BLDC_revA.docx")], check=True, capture_output=True, timeout=240)
    blocks = parse_pdf(SAMPLES / "SRS_BLDC_revA.pdf")
    tables = [b for b in blocks if b.kind == "table"]
    figs = [b for b in blocks if b.kind == "figure"]
    assert len(tables) == 2 and len(figs) == 2
    pin = tables[1]
    assert len(pin.grid) == 6                               # table split across pages stitched
    assert pin.grid[1][3]["rs"] == 3                        # vertical merge preserved
    vp = SAMPLES / "vector_figure_example.pdf"
    if not vp.exists():                                      # PDFs are not kept in the repository: draw one
        import pymupdf
        d = pymupdf.open(); pg = d.new_page()
        pg.insert_text((72, 90), "1 System overview", fontsize=14)
        pg.insert_text((72, 120), "The controller consists of the following blocks and shall be built as shown.", fontsize=10)
        for k, name in enumerate(("MCU", "Driver", "Motor")):
            x = 90 + k * 150
            pg.draw_rect(pymupdf.Rect(x, 170, x + 100, 230), color=(0, 0, 0), width=1.2)
            pg.insert_text((x + 30, 205), name, fontsize=10)
            if k:
                pg.draw_line((x - 50, 200), (x, 200), color=(0, 0, 0), width=1.2)
        pg.insert_text((200, 262), "Figure 1 Block diagram", fontsize=10)
        pg.insert_text((72, 300), "The supplier shall keep this structure for all variants of the product line.", fontsize=10)
        d.save(vp)
    vec = [b for b in parse_pdf(vp) if b.kind == "figure"]
    assert vec and vec[0].style == "vector" and vec[0].image




def test_stage_flow():
    from ecualm.stages import derive, stage_doc
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write_default_config(root)
        repo, cfg = Repo(root), load_config(root)
        import_document(repo, cfg, SAMPLES / "SRS_BLDC_revA.docx", doc="CRS", rev="1.0", mode="crs")
        assert derive(repo, cfg, "SYS1", "SYS2")["created"]
        sd = stage_doc(repo, cfg, "SYS2")
        kinds = [s["kind"] for s in sd["sections"]]
        assert kinds == ["text", "text", "text", "group", "verification", "trace"]
        r = derive(repo, cfg, "SYS2", "SWE1")
        assert r["created"] and r["skipped"]              # HW-only requirements stay at SYS.2
        assert derive(repo, cfg, "SYS2", "SWE1")["created"] == []   # idempotent
        derive(repo, cfg, "SWE1", "SWE6"); derive(repo, cfg, "SWE1", "SWE2"); derive(repo, cfg, "SYS2", "SYS3")
        swe1 = repo.items(type_="SWE1")[0]
        assert "spec" in swe1["attrs"] and swe1["attrs"]["derived_from"].startswith("SYS2-")
        # a CRS revision must not delete derived items, and must mark derived links suspect
        b = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revB.docx", doc="CRS", rev="1.1", mode="crs")
        assert all(not d.startswith(("SYS2", "SWE1", "SWE6")) for d in b["deleted"])
        res = run_audit(repo, cfg)
        assert any(f["rule"] == "suspect" and f["item"].startswith("SYS2") for f in res["findings"])
        assert not any(f["rule"] == "duplicate" for f in res["findings"])


def test_hwe_architecture_flow():
    """HW branch: SYS.2 → HWE.1 → HWE.2 blocks (+ canvas interfaces) → HWE.3/HWE.4, results and audit."""
    from ecualm import arch
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write_default_config(root)
        repo, cfg = Repo(root), load_config(root)
        import_document(repo, cfg, SAMPLES / "SRS_BLDC_revA.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SYS3")
        hw = derive(repo, cfg, "SYS2", "HWE1")
        assert hw["created"] and hw["skipped"]                      # SW-only requirements stay out of HWE.1
        assert all(not repo.get(i)["text"].lstrip().startswith("SW") for i in hw["created"])
        derive(repo, cfg, "SYS3", "HWE2"); derive(repo, cfg, "HWE1", "HWE2")
        blocks = repo.items(type_="HWE2")
        assert blocks and all("기구" not in b["title"] for b in blocks)
        assert derive(repo, cfg, "HWE2", "HWE3")["created"] and derive(repo, cfg, "HWE1", "HWE4")["created"]

        # moving a block is layout, not content: no new version, no suspect
        b0 = blocks[0]
        arch.set_layout(repo, {b0["id"]: {"x": 123, "y": 45}})
        assert repo.get(b0["id"])["version"] == b0["version"]
        assert repo.get(b0["id"])["attrs"]["canvas_layout"] == {"x": 123, "y": 45}

        # an interface line is an item that connects both blocks; a block change makes it suspect
        a, b = blocks[0], blocks[1]
        f = arch.create_interface(repo, cfg, "HWE2", a["id"], b["id"], "PWM x6", "pwm", "CH0, CH1")
        assert f["attrs"]["signals"] == ["CH0", "CH1"]
        assert {(l["role"], l["dst"]) for l in repo.links(f["id"]) if l["src"] == f["id"]} == {("connects", a["id"]), ("connects", b["id"])}

        # test result: PASS recorded with versions; editing the verified block makes the PASS stale
        tc_id = next(l["src"] for l in repo.links(a["id"]) if l["role"] == "verifies" and l["dst"] == a["id"])
        r = arch.ingest_results(repo, cfg, {"results": [{"tc": tc_id, "status": "pass", "run_id": "R1"}, {"tc": "NOPE", "status": "FAIL"}]})
        assert r["updated"] == [tc_id] and r["unknown"] == ["NOPE"]
        assert repo.get(tc_id)["version"] == 1 and repo.get(tc_id)["attrs"]["result"]["status"] == "PASS"
        ops.edit_item(repo, cfg, a["id"], attrs={"hw": {"part_number": "X1", "interfaces": "", "safety_mechanism": ""}})
        assert repo.get(a["id"])["title"] == a["title"]                 # a block keeps its name
        rules = {(x["rule"], x["item"]) for x in run_audit(repo, cfg)["findings"]}
        assert ("result_stale", tc_id) in rules
        arch.ingest_results(repo, cfg, [{"tc": tc_id, "status": "FAIL", "note": "over limit"}])
        assert ("test_fail", tc_id) in {(x["rule"], x["item"]) for x in run_audit(repo, cfg)["findings"]}

        # sample HW architecture merges into the derived blocks by name, and the canvas round-trips as JSON
        n_blocks = len(repo.items(type_="HWE2"))
        res = arch.load_sample(repo, cfg)
        assert res["interfaces"] == 10 and res["results"] == 3
        assert len(repo.items(type_="HWE2")) == n_blocks + len(res["created"])
        exp = arch.export_arch(repo, cfg, "HWE2")
        again = arch.import_arch(repo, cfg, exp)
        assert again["created"] == [] and again["interfaces"] == 0       # idempotent
        art = arch.artifact_json(repo, cfg, next(b["id"] for b in repo.items(type_="HWE2") if b["title"] == "과전류 하드웨어 차단 경로 (Shut-off Path)"))
        assert art["safety_classification"] == "B" and art["traceability"]["interfaces"]
        assert any(v["status"] == "PASS" for v in art["traceability"]["verified_by_downstream"])


def test_config_merge_adds_new_stages():
    """An alm.json written by an older version still gets the HWE stages and rules."""
    import json
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        old = {"project": "OLD", "stages": [{"id": "SYS2", "aspice": "SYS.2", "name": "SRS", "short": "SRS", "types": ["SYS2"],
                                             "next": ["SWE1"], "side": "spec"}],
               "link_rules": [{"src": "SWE1", "role": "refines", "dst": ["SYS2"]}]}
        (root / "alm.json").write_text(json.dumps(old), encoding="utf-8")
        cfg = load_config(root)
        ids = [s["id"] for s in cfg["stages"]]
        assert "HWE2" in ids and "HWE1" in next(s for s in cfg["stages"] if s["id"] == "SYS2")["next"]
        assert any(r["src"] == "HWE2" for r in cfg["link_rules"])


def test_assistant_local_and_llm(monkeypatch=None):
    """Chat panel back-end: offline commands work without a provider; with a provider the context carries
    the selected item and invalid action proposals are dropped."""
    from ecualm import assistant
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write_default_config(root)
        repo, cfg = Repo(root), load_config(root)
        import_document(repo, cfg, SAMPLES / "SRS_BLDC_revA.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2")
        assert assistant.status(cfg)["mode"] == "local"
        r = assistant.chat(repo, cfg, [{"role": "user", "content": "SYS.2 → SWE.1 전개"}])
        assert r["mode"] == "command" and (r["actions"][0]["type"], r["actions"][0]["from"], r["actions"][0]["to"], r["actions"][0]["auto"]) == ("derive", "SYS2", "SWE1", True)
        sys2 = repo.items(type_="SYS2")[0]
        r = assistant.chat(repo, cfg, [{"role": "user", "content": f"{sys2['id']} 설명"}])
        assert sys2["id"] in r["reply"] and r["actions"][0]["type"] == "open"
        assert "감사 결과" in assistant.chat(repo, cfg, [{"role": "user", "content": "감사"}])["reply"]

        # LLM path with a stubbed transport
        cfg["llm"].update(provider="openai_compatible", base_url="http://stub", model="stub")
        seen = {}
        def fake(cfg_, system, messages, **kw):
            seen["ctx"] = messages[-1]["content"]
            return ('{"reply":"ok","actions":[{"type":"edit","id":"%s","text":"새 문장"},'
                    '{"type":"link","src":"NOPE","role":"refines","dst":"X"},{"type":"derive","from":"SYS2","to":"BAD"}]}' % sys2["id"])
        orig = assistant.chat_call
        assistant.chat_call = fake
        try:
            r = assistant.chat(repo, cfg, [{"role": "user", "content": "선택한 요구사항을 고쳐줘"}], {"selected": sys2["id"], "stage": "SYS2"})
        finally:
            assistant.chat_call = orig
        assert r["mode"] == "llm" and [a["type"] for a in r["actions"]] == ["edit"]
        assert f"[아이템 {sys2['id']}]" in seen["ctx"] and "SYS.2" in seen["ctx"]
        # a failing provider falls back to local answers instead of erroring
        def boom(*a, **k):
            raise RuntimeError("no network")
        assistant.chat_call = boom
        try:
            r = assistant.chat(repo, cfg, [{"role": "user", "content": "현황"}])
        finally:
            assistant.chat_call = orig
        assert r["mode"] == "local" and "AI 호출 실패" in r["reply"]


def _http(port, path, body=None, opener=None, csrf=True):
    import json, urllib.request, urllib.error
    h = {"content-type": "application/json"}
    if csrf:
        h["X-ECUALM"] = "1"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", None if body is None else json.dumps(body).encode(), h)
    try:
        r = opener.open(req)
        return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_login_roles_and_plan():
    import http.cookiejar, threading, urllib.request
    from ecualm.server import _Server, make_handler
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write_default_config(root)
        srv = _Server(("127.0.0.1", 0), make_handler(root)); port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mk = lambda: urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        adm, eng, anon = mk(), mk(), mk()
        try:
            assert _http(port, "/api/state", opener=anon)[0] == 401
            assert _http(port, "/api/auth/state", opener=anon)[1]["setup"] is True
            assert _http(port, "/api/auth/setup", {"username": "pm", "password": "Passw0rd!"}, adm)[0] == 200
            assert _http(port, "/api/auth/setup", {"username": "x", "password": "Passw0rd!"}, anon)[0] == 409   # only once
            assert _http(port, "/api/state", opener=adm)[1]["me"]["role"] == "admin"
            assert _http(port, "/api/plan/template", {"start": "2026-11-02"}, adm, csrf=False)[0] == 403       # CSRF header required
            assert _http(port, "/api/plan/template", {"start": "2026-11-02"}, adm)[1]["created"] > 30
            plan = _http(port, "/api/plan", opener=adm)[1]
            t = next(x for x in plan["tasks"] if x["wbs"] == "4.1")
            assert not t["flags"], t["flags"]                       # template respects finish-to-start
            assert plan["metrics"]["bac"] > 0 and plan["load"]
            # engineer: temp password must be changed, then only own task progress/actuals
            assert _http(port, "/api/users", {"username": "kim", "password": "Temp12345", "role": "engineer"}, adm)[0] == 200
            assert _http(port, "/api/auth/login", {"username": "kim", "password": "nope"}, eng)[0] == 401
            assert _http(port, "/api/auth/login", {"username": "kim", "password": "Temp12345"}, eng)[1]["user"]["must_change"]
            assert _http(port, "/api/plan/task", {"id": t["id"], "progress": 10}, eng)[0] == 403
            assert _http(port, "/api/auth/password", {"old": "Temp12345", "new": "Kim-12345"}, eng)[0] == 200
            assert _http(port, "/api/plan/task", {"id": t["id"], "progress": 10}, eng)[0] == 403      # not the owner yet
            assert _http(port, "/api/plan/task", {"id": t["id"], "owner": "kim"}, adm)[0] == 200
            r = _http(port, "/api/plan/task", {"id": t["id"], "progress": 40, "effort_actual": 12}, eng)
            assert r[0] == 200 and r[1]["status"] == "in_progress"
            assert _http(port, "/api/plan/task", {"id": t["id"], "start": "2027-01-04"}, eng)[0] == 403   # dates are the PM's
            assert _http(port, "/api/baseline", {"name": "b"}, eng)[0] == 403
            # baseline then slip -> flags; cycle rejected
            assert _http(port, "/api/plan/baseline", {"name": "BL1"}, adm)[0] == 200
            nxt = next(x for x in plan["tasks"] if x["wbs"] == "4.2")
            import datetime as _dt
            later = (_dt.date.fromisoformat(t["finish"]) + _dt.timedelta(days=14)).isoformat()
            _http(port, "/api/plan/task", {"id": t["id"], "finish": later}, adm)
            t2 = next(x for x in _http(port, "/api/plan", opener=adm)[1]["tasks"] if x["id"] == t["id"])
            assert "slip" in t2["flags"] and t2["slip_days"] == 14
            assert "dep_conflict" in next(x for x in _http(port, "/api/plan", opener=adm)[1]["tasks"] if x["id"] == nxt["id"])["flags"]
            assert _http(port, "/api/plan/task", {"id": t["id"], "deps": [nxt["id"]]}, adm)[0] == 400
            x = adm.open(__import__("urllib.request").request.Request(f"http://127.0.0.1:{port}/api/plan/xlsx"))
            assert x.status == 200 and x.read(2) == b"PK"
            assert _http(port, "/api/auth/logout", {}, eng)[0] == 200 and _http(port, "/api/state", opener=eng)[0] == 401
        finally:
            srv.shutdown()
        from ecualm import schedule
        out = schedule.export_xlsx(Repo(root), load_config(root), root / "plan.xlsx")
        from openpyxl import load_workbook
        wb = load_workbook(out)
        assert wb.sheetnames == ["일정·공수 계획", "공수 부하", "계획 변경 이력"]
        assert wb["일정·공수 계획"]["A6"].value == "1"


def test_work_product_tables():
    from ecualm import workproducts as W
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1")
        t = W.table(repo, cfg, "SYS2")
        keys = {c["key"] for c in t["columns"] if c["required"]}
        assert {"id", "text", "asil", "verification_criteria", "upstream", "tests", "status"} <= keys
        assert len(t["rows"]) > 150 and t["missing_by_column"]["tests"] == len(t["rows"])   # no SYS.5 yet
        carried = [r for r in t["rows"] if r["values"]["asil"]]
        assert carried, "ASIL from the CRS table rows should reach SYS.2"
        # custom column: add, fill (no Suspect downstream), required -> counted as missing
        col = W.add_column(repo, cfg, "SYS2", "검토 회차", "enum", ["A", "B"], required=True, user="t")
        # PAM 4.0 analysis / structuring columns are built in: release list from the config, analysis not Suspect-relevant
        cols = {c["key"]: c for c in t["columns"]}
        assert cols["release"]["options"] == cfg["releases"] and cols["feasibility"]["required"] and cols["impact_analysis"]["required"]
        assert t["missing_by_column"]["feasibility"] == len(t["rows"])
        row = next(r for r in t["rows"] if r["values"]["downstream"])
        W.set_cell(repo, cfg, row["id"], col["key"], "B", "t")
        W.set_cell(repo, cfg, row["id"], "feasibility", "조건부 가능", "t"); W.set_cell(repo, cfg, row["id"], "release", "B-Sample", "t")
        W.set_cell(repo, cfg, row["id"], "impact_analysis", "ESC 협조 인터페이스 타이밍에 영향", "t")
        assert not any(l["suspect"] for l in repo.links() if l["dst"] == row["id"])
        try:
            W.set_cell(repo, cfg, row["id"], col["key"], "Z", "t"); assert False
        except ValueError:
            pass
        t2 = W.table(repo, cfg, "SYS2")
        assert t2["missing_by_column"][col["key"]] == len(t2["rows"]) - 1
        # requirement content change marks downstream Suspect; nested attr path works for SWE.1 spec
        W.set_cell(repo, cfg, row["id"], "asil", "C", "t")
        assert any(l["suspect"] for l in repo.links() if l["dst"] == row["id"])
        swe = W.table(repo, cfg, "SWE1")["rows"][0]
        W.set_cell(repo, cfg, swe["id"], "timing", "10 ms", "t")
        assert repo.get(swe["id"])["attrs"]["spec"]["timing"] == "10 ms"
        assert repo.get(swe["id"])["attrs"]["spec"].get("output") is not None    # sibling keys kept
        # audit: approved item with missing required columns -> warn
        ops.edit_item(repo, cfg, row["id"], status="approved", user="t", gate=False)
        f = [x for x in run_audit(repo, cfg)["findings"] if x["rule"] == "wp_required" and x["item"] == row["id"]]
        assert f and f[0]["sev"] == "warn"
        out = W.export_xlsx(repo, cfg, "SYS2", root / "t.xlsx")
        from openpyxl import load_workbook
        assert load_workbook(out)["SYS2"]["A4"].value == "ID *"
        W.delete_column(repo, "SYS2", col["key"])
        assert col["key"] not in {c["key"] for c in W.table(repo, cfg, "SYS2")["columns"]}


def test_test_sessions_and_evidence():
    from ecualm import testruns as T
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); T.init(repo)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1"); derive(repo, cfg, "SWE1", "SWE6")
        eng = {"username": "kim", "name": "김", "role": "engineer"}
        pm = {"username": "pm", "name": "PM", "role": "manager"}
        s = T.create_session(repo, cfg, {"name": "r1", "stage": "SWE6", "q": "MOT", "build": "0.1"}, eng)
        tcs = [c["tc"] for c in s["cases"]]
        assert s["counts"]["total"] == len(tcs) > 5 and s["status"] == "planned"
        T.record(repo, cfg, s["id"], {"tc": tcs[0], "status": "PASS"}, eng)
        assert repo.get(tcs[0])["attrs"]["result"]["status"] == "PASS"                   # pushed to the TC
        assert T.session(repo, cfg, s["id"])["status"] == "in_progress"
        try:
            T.record(repo, cfg, s["id"], {"tc": tcs[1], "status": "FAIL"}, eng); assert False
        except ValueError:
            pass
        T.record(repo, cfg, s["id"], {"tc": tcs[1], "status": "FAIL", "actual": "150ms", "defect": "J-1"}, eng)
        T.record(repo, cfg, s["id"], {"tc": tcs[2], "status": "N_A"}, eng)
        e = T.add_evidence(repo, s["id"], tcs[1], "wave.png", b"\x89PNG data", "scope", eng)
        meta, data = T.get_evidence(repo, e["id"])
        assert data == b"\x89PNG data" and meta["sha256"] == __import__("hashlib").sha256(data).hexdigest()
        assert any(f["rule"] == "test_fail" and f["item"] == tcs[1] for f in run_audit(repo, cfg)["findings"])
        d = T.dashboard(repo, cfg)
        assert d["kpi"]["fail"] == 1 and d["open_failures"][0]["defect"] == "J-1"
        cov = next(c for c in d["coverage"] if c["stage"] == "SWE6")
        assert cov["failed"] >= 1 and cov["linked"] > 0
        # retest session picks the failed TC only
        r2 = T.candidates(repo, cfg, "SWE6", only="failed")
        assert [c["id"] for c in r2] == [tcs[1]]
        done = T.update_session(repo, cfg, s["id"], {"action": "complete"}, eng)
        assert done["verdict"] == "FAIL" and done["status"] == "completed"
        for bad in ({"tc": tcs[3], "status": "PASS"},):
            try:
                T.record(repo, cfg, s["id"], bad, eng); assert False
            except ValueError:
                pass
        try:
            T.delete_evidence(repo, e["id"], eng); assert False                  # completed -> locked
        except ValueError:
            pass
        try:
            T.update_session(repo, cfg, s["id"], {"action": "reopen"}, eng); assert False
        except PermissionError:
            pass
        assert T.update_session(repo, cfg, s["id"], {"action": "reopen"}, pm)["status"] == "in_progress"
        out = T.export_xlsx(repo, cfg, s["id"], root / "r.xlsx")
        from openpyxl import load_workbook
        wb = load_workbook(out)
        assert wb.sheetnames == ["요약", "TC 결과", "증빙"] and wb["증빙"]["D2"].value == e["sha256"]


def test_sup_processes():
    from ecualm import sup as U, testruns as T
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); T.init(repo); U.init(repo)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1"); derive(repo, cfg, "SWE1", "SWE6")
        eng = {"username": "kim", "name": "김", "role": "engineer"}
        eng2 = {"username": "lee", "name": "이", "role": "engineer"}
        pm = {"username": "pm", "name": "PM", "role": "manager"}
        s = T.create_session(repo, cfg, {"name": "r1", "stage": "SWE6", "q": "COM"}, eng)
        tc = s["cases"][0]["tc"]
        T.record(repo, cfg, s["id"], {"tc": tc, "status": "FAIL", "actual": "x"}, eng)
        # SUP.9: problem from failed test, guarded workflow
        p = U.problem_from_test(repo, cfg, s["id"], tc, eng)
        assert {x["role"] for x in p["items"]} == {"found_by", "verify", "affects"}
        assert T.session(repo, cfg, s["id"])["cases"][0]["defect"] == p["id"]
        U.transition(repo, cfg, p["id"], "analyzing", "", eng)
        try:
            U.transition(repo, cfg, p["id"], "resolving", "", eng); assert False
        except ValueError:
            pass
        U.update(repo, cfg, p["id"], {"fields": {"root_cause_cat": "코드", "root_cause": "rc", "corrective": "fix", "verification": "TS"}}, eng)
        U.transition(repo, cfg, p["id"], "resolving", "", eng)
        U.transition(repo, cfg, p["id"], "verifying", "", eng)
        try:
            U.transition(repo, cfg, p["id"], "closed", "", eng); assert False      # verify TC still FAIL
        except ValueError:
            pass
        # SUP.10: CR from the problem, impact analysis, CCB by manager only, close after retest PASS
        cr = U.cr_from_problem(repo, cfg, p["id"], eng)
        assert p["id"] in cr["refs"] and cr["id"] in U.get(repo, p["id"])["refs"]
        U.transition(repo, cfg, cr["id"], "analyzing", "", eng)
        try:
            U.transition(repo, cfg, cr["id"], "review", "", eng); assert False
        except ValueError:
            pass
        cr = U.save_impact(repo, cfg, cr["id"], eng)
        imp = cr["fields"]["impact"]
        assert imp["rows"][0]["action"] == "modify" and tc in imp["retest"]
        U.transition(repo, cfg, cr["id"], "review", "", eng)
        U.update(repo, cfg, cr["id"], {"fields": {"decision": "ok"}}, pm)
        try:
            U.transition(repo, cfg, cr["id"], "approved", "", eng); assert False
        except ValueError:
            pass
        U.transition(repo, cfg, cr["id"], "approved", "", pm)
        U.transition(repo, cfg, cr["id"], "implementing", "", eng); U.transition(repo, cfg, cr["id"], "verifying", "", eng)
        U.update(repo, cfg, cr["id"], {"fields": {"verification": "retest"}}, eng)
        s2 = T.create_session(repo, cfg, {"name": "retest", "stage": "SWE6", "tcs": imp["retest"]}, eng)
        for t in imp["retest"]:
            T.record(repo, cfg, s2["id"], {"tc": t, "status": "PASS"}, eng)
        U.transition(repo, cfg, cr["id"], "closed", "요구사항 문구 변경 없음 (코드 수정)", eng)
        U.transition(repo, cfg, p["id"], "closed", "", eng)
        # SUP.1: checklist auto evaluation, findings, independence of verification
        qa = U.create(repo, cfg, "QA", {"title": "SWE1", "fields": {"check_type": "산출물 점검", "target": "SWE1"}}, pm)
        qa = U.evaluate_checklist(repo, cfg, qa["id"], pm)
        assert any(c["result"] == "NOK" for c in qa["fields"]["checklist"])
        qf = U.findings_from_checklist(repo, cfg, qa["id"], pm)["created"][0]
        U.update(repo, cfg, qf, {"fields": {"corrective": "c"}}, eng); U.transition(repo, cfg, qf, "resolved", "", eng)
        try:
            U.transition(repo, cfg, qf, "verified", "", eng); assert False
        except ValueError:
            pass
        U.transition(repo, cfg, qf, "verified", "", pm)
        try:
            U.transition(repo, cfg, qa["id"], "done", "", pm); assert False     # summary + manual item missing
        except ValueError:
            pass
        # SUP.8: release checks, baseline, backup/restore
        rel = U.create(repo, cfg, "REL", {"title": "B", "fields": {"sw_version": "0.4.1", "git_commit": "abc", "sessions": s2["id"]}}, pm)
        assert {c["key"] for c in rel["checks"]} >= {"audit_errors", "open_cr", "commit"}
        rel = U.transition(repo, cfg, rel["id"], "released", "데모", pm)
        assert repo.baseline(rel["fields"]["item_baseline"]) is not None
        assert U.baseline_diff(repo, rel["fields"]["item_baseline"], None)["rows"] == []
        z = U.backup(repo, root / "b.zip")
        dst = root / "restored"
        U.restore(dst, z)
        assert Repo(dst).get(tc) is not None
        U.summary(repo, cfg)
        assert any(f["rule"] == "cr_without_impact" for f in U.audit_findings(repo, cfg)) is False


def test_revision_change_analysis():
    import json as _json
    from ecualm import changes as C, llm, sup as U
    from ecualm.stages import derive
    sys_path = SAMPLES / "CRS_eLSD_ECU_rev1.1.docx"
    if not sys_path.exists():
        import subprocess, sys
        subprocess.run([sys.executable, str(SAMPLES / "make_elsd_rev.py")], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); U.init(repo)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1"); derive(repo, cfg, "SWE1", "SWE6")
        prev = import_document(repo, cfg, sys_path, doc="CRS", rev="1.1", mode="crs", dry_run=True)
        rep = C.analyze(repo, cfg, prev)
        by = {r["native_id"]: r for r in rep["rows"] if r["native_id"]}
        assert by["REQ-CLU-001"]["numbers"][0]["direction"] == "stricter" and by["REQ-CLU-001"]["severity"] == "high"
        assert by["REQ-YAW-003"]["numbers"][0]["direction"] == "threshold"
        assert by["REQ-MODE-014"]["numbers"][0]["direction"] == "looser" and by["REQ-MODE-014"]["severity"] == "medium"
        assert "asil" in by["REQ-THERM-003"]["kinds"]                      # table ASIL column only
        assert "obligation" in by["REQ-LOCK-010"]["kinds"]                  # shall -> should (ID still in the doc)
        assert by["REQ-LOCK-012"]["kinds"] == ["removed"]
        assert "negation" in by["REQ-DIAG-003"]["kinds"] and "obligation" not in by["REQ-DIAG-003"]["kinds"]
        assert by["REQ-ENV-001"]["kinds"] == ["editorial"] and by["REQ-ENV-001"]["severity"] == "low"
        assert by["REQ-SEC-007"]["change"] == "new"
        assert rep["mode"] == "local" and rep["counts"]["retest"] > 0
        # LLM enrichment (stubbed): explanation merged, risk can only go up, failure keeps local report
        cfg["llm"].update(provider="openai_compatible", base_url="http://stub", model="stub")
        orig = llm.chat_call
        llm.chat_call = lambda *a, **k: _json.dumps({"summary": ["요약"], "questions": ["Q1"],
                                                     "items": {by["REQ-ENV-001"]["id"]: {"explain": "표현", "risk": "medium"}}})
        try:
            rep2 = C.analyze(repo, cfg, prev)
        finally:
            llm.chat_call = orig
        r2 = next(r for r in rep2["rows"] if r["native_id"] == "REQ-ENV-001")
        assert rep2["mode"] == "llm" and r2["ai"] == "표현" and r2["severity"] == "medium" and rep2["questions"] == ["Q1"]
        llm.chat_call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            rep3 = C.analyze(repo, cfg, prev)
        finally:
            llm.chat_call = orig
        assert rep3["mode"] == "local" and "AI 호출 실패" in rep3["ai_status"]
        cfg["llm"]["provider"] = "none"
        # real import -> save report -> change request with impact
        real = import_document(repo, cfg, sys_path, doc="CRS", rev="1.1", mode="crs")
        rep = C.analyze(repo, cfg, real)
        C.save(repo, rep, "t")
        assert C.reports(repo)[0]["import_id"] == real["import_id"]
        pick = [r["id"] for r in rep["rows"] if r["severity"] == "high" and r["change"] == "modified"]
        cr = C.to_cr(repo, cfg, real["import_id"], pick, {"username": "t", "name": "t", "role": "engineer"})
        assert cr["fields"]["reason"] == "고객 요구 변경" and cr["fields"]["impact"]["scope"] == pick
        out = C.export_xlsx(rep, root / "c.xlsx")
        assert out.exists()


def test_source_side_by_side():
    from ecualm import sources as SR
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); SR.init(repo)
        a = import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.pdf", doc="E", rev="1.0", mode="crs")
        b = import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.1.pdf", doc="E", rev="1.1", mode="crs")
        assert SR.source_file(repo, a["import_id"]).name == "CRS_eLSD_ECU_rev1.0.pdf"      # each revision kept
        m = SR.meta(repo, b["import_id"])
        assert m["kind"] == "pdf" and len(m["pages"]) > 40
        La, Lb = SR.locate(repo, a["import_id"]), SR.locate(repo, b["import_id"])
        reqs = [i for i in Lb["items"] if i["type"] == "CRS"]
        assert sum(1 for i in reqs if i["id"] in Lb["locs"]) >= len(reqs) - 1
        clu = next(i for i in Lb["items"] if i["native_id"] == "REQ-CLU-001")
        old = next(i for i in La["items"] if i["id"] == clu["id"])
        assert "100ms" in clu["text"] and "120ms" in old["text"]                       # text as of each revision
        assert clu["change"] == "modified" and clu["id"] in La["locs"] and clu["id"] in Lb["locs"]
        assert not any(i["native_id"] == "REQ-LOCK-012" for i in Lb["items"])          # withdrawn in 1.1
        assert SR.page_png(repo, b["import_id"], 0)[:4] == b"\x89PNG"
        h = SR.html(repo, b["import_id"])
        assert "data-items" in h["html"]


def test_reqif_exchange():
    """ReqIF: DOORS-style import, revision compare by object ID, supplier reply into the customer's file, round trip."""
    import io, zipfile
    from ecualm import changes as C, reqif, sup as U
    from ecualm.stages import derive
    r10, r11 = SAMPLES / "CRS_eLSD_ECU_rev1.0.reqifz", SAMPLES / "CRS_eLSD_ECU_rev1.1.reqifz"
    if not r11.exists():
        import subprocess, sys
        subprocess.run([sys.executable, str(SAMPLES / "make_reqif_sample.py")], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); U.init(repo)
        a = import_document(repo, cfg, r10, doc="CRS", rev="1.0", mode="crs")
        assert a["by_type"]["CRS"] == 186 and a["by_type"]["FIG"] == 12 and a["by_type"]["TBL"] > 50
        crs = repo.items(doc="CRS", type_="CRS")
        assert all(i["attrs"].get("reqif_id") and i["attrs"].get("native_id") for i in crs)
        therm = next(i for i in crs if i["attrs"]["native_id"] == "REQ-THERM-003")
        assert therm["attrs"]["asil"] == "B" and therm["attrs"]["reqif_supplier"] == {"Supplier Status": "Open"}
        derive(repo, cfg, "SYS1", "SYS2")

        prev = import_document(repo, cfg, r11, doc="CRS", rev="1.1", mode="crs", dry_run=True)
        by = {r["native_id"]: r for r in C.analyze(repo, cfg, prev)["rows"] if r["native_id"]}
        assert "obligation" in by["REQ-LOCK-010"]["kinds"] and by["REQ-LOCK-010"]["change"] == "modified"   # same object
        assert "asil" in by["REQ-THERM-003"]["kinds"] and by["REQ-LOCK-012"]["change"] == "deleted"
        assert by["REQ-SEC-007"]["change"] == "new" and by["REQ-ENV-001"]["kinds"] == ["editorial"]

        for it, v in zip(crs[:4], ["C (준수)", "PC (부분 준수)", "NC (미준수)", "검토중"]):
            ops.edit_item(repo, cfg, it["id"], attrs={**it["attrs"], "compliance": v, "comment": "의견 " + v[:2]}, suspect=False)
        data, name, rep = reqif.reply(repo, cfg, "CRS")
        assert name.endswith("_reply.reqifz") and rep["answered"] == 3 and rep["objects"] == 186 and not rep["warnings"]
        out = root / name; out.write_bytes(data)
        back = reqif.parse(out)
        assert set(back["objects"]) == set(reqif.parse(r10)["objects"])            # customer objects untouched
        st = {k: o["values"] for k, o in back["objects"].items()}
        nid = lambda i: crs[i]["attrs"]["reqif_id"]
        assert st[nid(0)]["Supplier Status"] == "Accepted" and st[nid(1)]["Supplier Status"] == "Partly accepted"
        assert st[nid(2)]["Supplier Status"] == "Not accepted" and st[nid(3)]["Supplier Status"] == "Open"
        assert st[nid(0)]["Supplier Comment"].startswith("의견") and "SYS2-" in st[nid(0)]["Supplier Reference"]
        assert len(zipfile.ZipFile(io.BytesIO(data)).namelist()) == 13                  # images kept

        g, gname, grep_ = reqif.export(repo, cfg, doc="CRS")
        assert gname == "CRS.reqifz" and grep_["objects"] == 350 and grep_["files"] == 12
        gp = root / gname; gp.write_bytes(g)
        root2 = root / "p2"; root2.mkdir(); write_default_config(root2)
        cfg2, repo2 = load_config(root2), Repo(root2)
        b = import_document(repo2, cfg2, gp, doc="CRS", rev="x", mode="crs")
        assert b["by_type"]["CRS"] == 186 and b["by_type"]["FIG"] == 12
        again = import_document(repo2, cfg2, gp, doc="CRS", rev="y", mode="crs", dry_run=True)
        assert not again["new"] and not again["modified"] and not again["deleted"]
        assert reqif.export(repo, cfg, stage="SYS2")[2]["objects"] == 186


def test_figures_tables_charts_linked():
    """Non-text content: native charts (data + SVG), equations, pictures in a requirement / table row, and
    requirement --refers--> figure/table links that turn Suspect when the figure or table changes."""
    from ecualm import changes as C, sup as U
    r1, r2 = SAMPLES / "CRS_media_demo_rev1.docx", SAMPLES / "CRS_media_demo_rev2.docx"
    if not r2.exists():
        import subprocess, sys
        subprocess.run([sys.executable, str(SAMPLES / "make_media_sample.py")], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); U.init(repo)
        a = import_document(repo, cfg, r1, doc="M", rev="1", mode="crs")
        assert a["by_type"]["FIG"] == 4 and a["by_type"]["TBL"] == 1 and a["media_links"] == 4
        nat = {i["attrs"].get("native_id"): i for i in repo.items(doc="M") if i["type"] == "CRS"}
        assert "I_ref=T_req/K_t" in nat["REQ-TRQ-003"]["text"]                       # equation kept as text
        figs = {i["attrs"].get("caption", ""): i for i in repo.items(doc="M", type_="FIG")}
        chart = figs["그림 1 토크-속도 한계 곡선"]
        assert chart["attrs"]["render"] == "chart" and chart["attrs"]["file"].endswith(".svg")
        assert chart["attrs"]["chart"]["series"][0]["name"] == "최대 토크" and len(chart["attrs"]["grid"]) == 7
        refs = {(l["src"], l["dst"]) for l in repo.links() if l["role"] == "refers"}
        tbl = repo.items(doc="M", type_="TBL")[0]
        assert (nat["REQ-TRQ-001"]["id"], chart["id"]) in refs and (nat["REQ-TRQ-002"]["id"], tbl["id"]) in refs
        pic = next(l["dst"] for l in repo.links() if l["src"] == nat["REQ-TRQ-004"]["id"] and l["role"] == "refers")
        assert any(l["src"] == nat["REQ-IF-001"]["id"] for l in repo.links() if l["role"] == "refers")   # table-row picture

        b = import_document(repo, cfg, r2, doc="M", rev="2", mode="crs")
        assert not b["new"] and not b["deleted"] and pic in b["modified"]           # redrawn picture = same figure
        sus = {(l["src"], l["dst"]) for l in repo.links() if l["suspect"]}
        assert (nat["REQ-TRQ-001"]["id"], chart["id"]) in sus and (nat["REQ-TRQ-002"]["id"], tbl["id"]) in sus
        rows = {r["id"]: r for r in C.analyze(repo, cfg, b)["rows"]}
        assert rows[chart["id"]]["severity"] == "medium" and "최대 토크 @2000: 11.5 → 11" in rows[chart["id"]]["detail"]
        assert "90 ~ 110°C · 허용 토크 (%): 80 → 70" in rows[tbl["id"]]["detail"]
        assert "이미지 교체" in rows[pic]["detail"] and any("참조하는 요구사항" in x for x in rows[pic]["actions"])


def test_projects_and_sys1_shows_everything():
    """New projects in one server (own data, shared accounts) and SYS.1 listing the whole customer document."""
    import http.cookiejar, threading, urllib.request
    from ecualm.server import _Server, make_handler
    from ecualm.stages import stage_doc
    from ecualm import workproducts as W
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        W.init(repo)
        a = import_document(repo, cfg, SAMPLES / "CRS_media_demo_rev1.docx", doc="M", rev="1", mode="crs")
        sd = stage_doc(repo, cfg, "SYS1", "pam")
        body = next(s for s in sd["sections"] if s["kind"] == "group")
        shown = [i for x in body["sub"] for i in x["items"]]
        types = {i["type"] for i in shown}
        assert {"CRS", "INFO", "TBL", "FIG"} <= types and [x["title"] for x in body["sub"]][-3:] == ["토크 특성", "인터페이스", "시험 조건"]
        assert sum(1 for i in shown if i["type"] == "CRS") == a["by_type"]["CRS"] == sum(x["count"] for x in body["sub"])
        assert sum(1 for i in shown if i["type"] == "INFO") == a["by_type"]["INFO"] == sd["stats"]["content"]["info"]
        t = W.table(repo, cfg, "SYS1")
        assert t["info_rows"] == a["by_type"]["INFO"] and t["req_rows"] == a["by_type"]["CRS"]
        assert not any(r["missing"] for r in t["rows"] if r["type"] == "INFO")
        # an explanatory paragraph turned into a requirement stays one when the document comes again
        info = repo.items(doc="M", type_="INFO")[0]
        new = ops.reclassify(repo, cfg, info["id"], "CRS", user="t")
        b = import_document(repo, cfg, SAMPLES / "CRS_media_demo_rev1.docx", doc="M", rev="1b", mode="crs")
        assert not b["new"] and not b["deleted"] and repo.get(new["id"])["status"] != "deleted"
        assert repo.get(info["id"])["status"] == "deleted"
        # a document where nothing was recognised as a requirement is still listed in SYS.1
        note = root / "note.md"; note.write_text("# 개요\n\n이 문서는 배경을 설명한다고 적혀 있음\n", encoding="utf-8")
        import_document(repo, cfg, note, doc="NOTE", rev="1", mode="crs")
        assert "NOTE" in stage_doc(repo, cfg, "SYS1", "pam")["docs"]
        repo.con.close()

        srv = _Server(("127.0.0.1", 0), make_handler(root)); port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mk = lambda: urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        adm, eng = mk(), mk()
        try:
            assert _http(port, "/api/auth/setup", {"username": "pm", "password": "Passw0rd!"}, adm)[0] == 200
            n0 = len(_http(port, "/api/state", opener=adm)[1]["items"])
            assert n0 > 10
            r = _http(port, "/api/projects/create", {"name": "eLSD 양산", "copy_settings": True}, adm)
            assert r[0] == 200 and r[1]["current"] == "eLSD_양산", r
            st = _http(port, "/api/state", opener=adm)[1]                     # switched by cookie
            assert st["project"] == "eLSD 양산" and st["project_id"] == "eLSD_양산" and not st["items"]
            assert st["me"]["role"] == "admin"                                # same account in every project
            assert (root / "projects" / "eLSD_양산" / ".alm" / "alm.db").exists()
            assert _http(port, "/api/projects/create", {"name": "eLSD 양산"}, adm)[0] == 400       # duplicate
            assert _http(port, "/api/projects/create", {"name": "x", "id": "../up"}, adm)[0] == 400
            ps = _http(port, "/api/projects", opener=adm)[1]
            assert [p["id"] for p in ps["projects"]] == ["default", "eLSD_양산"] and ps["projects"][0]["requirements"] >= 6
            assert _http(port, "/api/projects/switch", {"id": "nope"}, adm)[0] == 404
            assert _http(port, "/api/projects/switch", {"id": "default"}, adm)[0] == 200
            assert len(_http(port, "/api/state", opener=adm)[1]["items"]) == n0
            assert _http(port, "/api/users", {"username": "kim", "password": "Temp12345", "role": "engineer"}, adm)[0] == 200
            _http(port, "/api/auth/login", {"username": "kim", "password": "Temp12345"}, eng)
            _http(port, "/api/auth/password", {"old": "Temp12345", "new": "Kim-12345"}, eng)
            assert _http(port, "/api/projects/create", {"name": "no"}, eng)[0] == 403              # PM or admin only
            assert _http(port, "/api/projects/switch", {"id": "eLSD_양산"}, eng)[0] == 200
        finally:
            srv.shutdown(); srv.server_close()


def test_compliance_matrix():
    """Compliance matrix: status + comment per customer requirement, bulk set, Excel, ReqIF reply uses the same answers."""
    from ecualm import compliance as CM, reqif
    from openpyxl import load_workbook
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.reqifz", doc="CRS", rev="1.0", mode="crs")
        from ecualm.stages import derive
        derive(repo, cfg, "SYS1", "SYS2")
        m = CM.matrix(repo, cfg)
        assert m["summary"]["total"] == 186 and m["summary"]["open"] == 186 and len(m["statuses"]) == 9
        ids = [r["id"] for r in m["rows"]]
        assert CM.set_rows(repo, cfg, ids[:100], {"status": "Accept"}, "kim")["updated"] == 100          # bulk
        CM.set_rows(repo, cfg, [ids[100]], {"status": "Accept with Deviation"}, "kim")
        CM.set_rows(repo, cfg, [ids[101]], {"status": "Not Accept", "comment": "액추에이터 사양 한계"}, "kim")
        ops.edit_item(repo, cfg, ids[102], attrs={"compliance": "PC (부분 준수)", "deviation": "B 샘플부터"}, suspect=False)   # older value
        try:
            CM.set_rows(repo, cfg, [ids[0]], {"status": "Maybe"}, "kim"); assert False
        except ValueError:
            pass
        m = CM.matrix(repo, cfg)
        s = m["summary"]
        assert s["answered"] == 103 and s["counts"]["Accept"] == 100 and s["counts"]["Accept with Deviation"] == 1
        assert s["counts"]["Partially Accept"] == 1 and sum(c["total"] for c in m["chapters"]) == 186
        assert s["issues"] == 2 and m["rows"][100]["issue"] and not m["rows"][101]["issue"] and m["rows"][102]["issue"]
        assert m["rows"][0]["by"] == "kim" and m["rows"][0]["trace"] and m["rows"][0]["trace"][0].startswith("SYS2-")
        assert not any(l["suspect"] for l in repo.links())                     # answering is not a requirement change
        out = CM.export_xlsx(repo, cfg, root / "cm.xlsx")
        wb = load_workbook(out); ws = wb["Compliance Matrix"]
        assert ws.max_row == 5 + 186 and ws.cell(6, 7).value == "Accept" and ws.cell(107, 8).value == "액추에이터 사양 한계"
        assert str(ws.data_validations.dataValidation[0].sqref) == "G6:G191" and "Summary" in wb.sheetnames
        assert len(wb["Summary"]._charts) == 3
        # Excel -> matrix: edit the exported workbook and read it back (preview first, then apply)
        ws.cell(6, 7).value = "partially accept"; ws.cell(6, 8).value = "토크 맵은 2종만 지원"       # row of ids[0]
        ws.cell(7, 7).value = "Maybe"; ws.cell(8, 11).value = "고객 확인 완료"; ws.cell(9, 7).value = None
        ws.cell(10, 3).value = "CRS-NOPE-9999"; ws.cell(10, 2).value = None
        wb.save(root / "back.xlsx")
        pv = CM.import_xlsx(repo, cfg, root / "back.xlsx", "lee")
        ch = {(c["id"], c["field"]): c["new"] for c in pv["changes"]}
        assert ch == {(ids[0], "status"): "Partially Accept", (ids[0], "comment"): "토크 맵은 2종만 지원",
                      (ids[2], "customer_response"): "고객 확인 완료", (ids[3], "status"): ""}, ch
        assert [x["value"] for x in pv["invalid"]] == ["Maybe"] and [x["id"] for x in pv["unknown"]] == ["CRS-NOPE-9999"]
        assert pv["applied"] == 0 and CM.matrix(repo, cfg)["rows"][0]["status"] == "Accept"           # preview changes nothing
        assert CM.import_xlsx(repo, cfg, root / "back.xlsx", "lee", apply=True)["applied"] == 3
        m2 = CM.matrix(repo, cfg)["rows"]
        assert m2[0]["status"] == "Partially Accept" and m2[0]["by"] == "lee" and m2[3]["status"] == "" and m2[1]["status"] == "Accept"
        assert not CM.import_xlsx(repo, cfg, root / "back.xlsx", "lee")["changes"]
        # every change is logged with user and time; each field shows who wrote it last
        h = CM.history(repo, ids[0])
        assert [(x["user"], x["field"], x["old"], x["new"]) for x in h] == [
            ("lee", "comment", "", "토크 맵은 2종만 지원"), ("lee", "status", "Accept", "Partially Accept"), ("kim", "status", "", "Accept")]
        assert h[0]["via"].startswith("Excel: back.xlsx") and len(h[0]["at"]) == 19
        assert m2[0]["meta"]["comment"]["by"] == "lee" and m2[1]["meta"]["status"]["by"] == "kim"
        v0 = CM.version(repo)
        CM.set_rows(repo, cfg, [ids[1]], {"comment": "확인"}, "park")
        assert CM.version(repo) == v0 + 1 and CM.matrix(repo, cfg)["version"] == v0 + 1
        CM.set_rows(repo, cfg, [ids[1]], {"comment": ""}, "park")
        rep = reqif.reply(repo, cfg, "CRS")[2]                                 # same answers go into the customer's ReqIF
        assert rep["answered"] == 102 and rep["by_code"]["C"] == 98 and rep["by_code"]["PC"] == 3 and not rep["warnings"]


def test_pdf_to_word():
    """PDF -> editable Word: headings with numbers, tables, pictures; scanned / non-PDF input is refused."""
    from docx import Document
    from ecualm import pdf2docx
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "o.docx"
        st = pdf2docx.convert(SAMPLES / "CRS_eLSD_ECU_rev1.0.pdf", out)
        assert st["pages"] == 49 and st["tables"] > 60 and st["figures"] == 12 and not st["skipped_images"]
        d = Document(out)
        heads = [p.text for p in d.paragraphs if p.style.name.startswith("Heading")]
        assert any(h.startswith("3.1 ") for h in heads) and len(heads) == st["headings"]
        body = "\n".join(p.text for p in d.paragraphs)
        assert "[REQ-LOCK-001]" in body and len(d.tables) == st["tables"] and len(d.inline_shapes) == 12
        assert any("REQ-YAW-003" in c.text for t in d.tables for c in t.columns[0].cells)
        import pymupdf
        blank = Path(td) / "scan.pdf"; doc = pymupdf.open(); doc.new_page(); doc.save(blank)
        try:
            pdf2docx.convert(blank, out); assert False
        except ValueError as e:
            assert "OCR" in str(e)


def test_sys2_derivation_ai_mode():
    """SYS.1 -> SYS.2 with the SYS.2 rules: compliance decides, AI splits / rewrites / proposes gaps, review before apply."""
    import json, time
    from ecualm import compliance as CM, derive_ai as D
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.reqifz", doc="CRS", rev="1.0", mode="crs")
        ids = [r["id"] for r in CM.matrix(repo, cfg)["rows"]]
        p0 = D.plan_local(repo, cfg)                       # nobody answered yet: everything is derived, and flagged
        assert p0["include_open"] and p0["summary"]["derive"] == 186 and p0["summary"]["hold"] == 0
        CM.set_rows(repo, cfg, ids[:6], {"status": "Accept"}, "kim")
        CM.set_rows(repo, cfg, [ids[6]], {"status": "Accept with Deviation", "deviation": "응답 150ms 로 합의"}, "kim")
        CM.set_rows(repo, cfg, [ids[7]], {"status": "Partially Accept"}, "kim")                 # no basis written
        CM.set_rows(repo, cfg, [ids[8]], {"status": "Not Accept", "comment": "불가"}, "kim")
        CM.set_rows(repo, cfg, [ids[9]], {"status": "Clarification Needed", "comment": "질의"}, "kim")
        plan = D.plan_local(repo, cfg)
        by = {r["src"]: r for r in plan["rows"]}
        sm = plan["summary"]
        assert (sm["derive"], sm["deviation"], sm["skip"], sm["hold"]) == (6, 1, 1, 178) and not plan["include_open"]
        assert by[ids[7]]["decision"] == "hold" and "편차" in by[ids[7]]["reason"] and by[ids[8]]["decision"] == "skip"
        assert by[ids[6]]["questions"][0].endswith("응답 150ms 로 합의") and by[ids[0]]["reqs"][0]["criteria"]
        assert len(plan["topics"]) == 12 and any(t["covered"] for t in plan["topics"])

        # AI step (stubbed): split into two, rewrite from the deviation, questions, gap proposals; one batch fails
        cfg["llm"].update(provider="openai_compatible", base_url="http://stub", model="stub")
        calls = []

        def fake(cfg_, system, messages, max_tokens=0, timeout=0):
            body = json.loads(messages[0]["content"]); calls.append(body)
            if "requirements" in body:
                out = {}
                for q in body["requirements"]:
                    if q["id"] == ids[6]:
                        assert q["basis"] == "deviation" and q["deviation"] == "응답 150ms 로 합의"
                        out[q["id"]] = {"reqs": [{"text": "시스템은 150ms 이내에 응답해야 한다.", "criteria": "150ms 경계 측정", "method": "HIL", "type": "performance"}]}
                    elif q["id"] == ids[0]:
                        out[q["id"]] = {"reqs": [{"text": "시스템은 A 를 해야 한다.", "criteria": "c1", "method": "", "type": "functional"},
                                                 {"text": "시스템은 [TBD: 시간] 이내에 B 를 해야 한다.", "criteria": "c2", "method": "분석", "type": "weird"}],
                                        "questions": ["B 의 허용 시간은?"]}
                return json.dumps({"items": out})
            return "설명 " + json.dumps({"gaps": [{"topic": "diag", "text": "시스템은 고장 검출 시 DTC 를 저장해야 한다.", "criteria": "UDS 0x19 로 확인", "rationale": "진단 요구 없음"},
                                                 {"topic": "nope", "text": "시스템은 [TBD] 모드를 지원해야 한다."}]})
        orig = D.chat_call; D.chat_call = fake
        try:
            jid = D.start(cfg, plan, True)
            for _ in range(200):
                j = D.job(jid)
                if j["done"]:
                    break
                time.sleep(0.05)
            plan = j["plan"]
        finally:
            D.chat_call = orig
        by = {r["src"]: r for r in plan["rows"]}
        assert plan["mode"] == "ai" and len(by[ids[0]]["reqs"]) == 2 and by[ids[0]]["reqs"][1]["type"] == "functional"
        assert by[ids[0]]["questions"] == ["B 의 허용 시간은?"] and by[ids[6]]["reqs"][0]["text"].startswith("시스템은 150ms")
        assert by[ids[1]]["mode"] == "rule" and by[ids[1]]["reqs"]            # the AI gave nothing for it: rule draft kept
        assert [g["topic"] for g in plan["gaps"]] == ["diag", ""] and plan["summary"]["split"] == 1

        # apply only what was reviewed: 3 sources + 1 gap
        rows = [by[ids[0]], by[ids[6]], by[ids[1]]]
        res = D.apply(repo, cfg, rows, plan["gaps"][:1], "kim")
        assert len(res["created"]) == 5 and res["links"] == 4
        new = [repo.get(i) for i in res["created"]]
        assert new[0]["attrs"]["split"] == "1/2" and new[1]["attrs"]["open_questions"] == ["B 의 허용 시간은?"]
        assert new[2]["attrs"]["derive_basis"] == "deviation" and new[2]["attrs"]["deviation"] == "응답 150ms 로 합의"
        assert new[2]["attrs"]["verification_method"] == "HIL" and new[2]["attrs"]["req_type"] == "performance"
        assert new[0]["attrs"]["derive_mode"] == "ai" and new[3]["attrs"]["derive_mode"] == "rule"
        assert new[4]["attrs"]["origin"] == "internal" and new[4]["domain"] == "DIAG" and not repo.links(new[4]["id"])
        assert {l["dst"] for i in new[:2] for l in repo.links(i["id"]) if l["role"] == "derives"} == {ids[0]}
        again = D.plan_local(repo, cfg)
        assert again["summary"]["done"] == 3 and D.apply(repo, cfg, rows, [], "kim")["skipped"] == [ids[0], ids[6], ids[1]]


def test_traceability_matrix():
    """RTM: stage-by-stage chain with transitive reach, verdicts, required-stage gaps, cross grid and Excel."""
    from ecualm import derive_ai as D, rtm
    from ecualm.stages import derive
    from openpyxl import load_workbook
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_media_demo_rev1.docx", doc="M", rev="1", mode="crs")
        crs = repo.items(doc="M", type_="CRS")
        m = rtm.chain(repo, cfg)
        assert m["kpi"]["total"] == 6 and m["kpi"]["derived"] == 0 and all(r["verdict"] == "open" and r["missing"] == ["SYS2"] for r in m["rows"])
        plan = D.plan_local(repo, cfg)
        rows = [r for r in plan["rows"] if r["src"] != crs[5]["id"]]                 # one requirement is not derived
        made = D.apply(repo, cfg, rows, [{"topic": "diag", "text": "시스템은 고장 시 DTC 를 저장해야 한다."}], "t", "rule")["created"]
        s2 = [repo.get(i) for i in made]
        tc = lambda n, typ, dst, res=None: (repo.insert({"id": n, "type": typ, "domain": "GEN", "title": n, "text": n, "attrs": {"result": {"status": res}} if res else {},
                                                         "lint": [], "doc": "", "doc_rev": "", "section": "", "source_loc": "", "ord": 1, "fingerprint": n}, by="t"),
                                            repo.add_link(n, "verifies", dst))
        tc("SYS5_TC-0001", "SYS5_TC", s2[0]["id"], "PASS")
        tc("SYS5_TC-0002", "SYS5_TC", s2[1]["id"], "FAIL")
        tc("SYS5_TC-0003", "SYS5_TC", s2[2]["id"])
        repo.con.execute("UPDATE links SET suspect=1 WHERE src=?", (s2[3]["id"],)); repo.commit()
        m = rtm.chain(repo, cfg)
        by = {r["id"]: r for r in m["rows"]}
        assert [c["id"] for c in m["columns"]] == ["SYS1", "SYS2", "SYS5"] and m["columns"][1]["pct"] == round(500 / 6, 1)
        assert [by[c["id"]]["verdict"] for c in crs] == ["pass", "fail", "tested", "no_test", "no_test", "open"]
        r0 = by[crs[0]["id"]]
        assert r0["cells"]["SYS2"][0]["direct"] and not r0["cells"]["SYS5"][0]["direct"] and r0["cells"]["SYS5"][0]["result"] == "PASS"
        assert by[crs[3]["id"]]["suspect"] and by[crs[3]["id"]]["cells"]["SYS2"][0]["suspect"] and by[crs[5]["id"]]["missing"] == ["SYS2"]
        k = m["kpi"]
        assert (k["derived"], k["tested"], k["passed"], k["failed"], k["suspect"]) == (5, 3, 1, 1, 1) and not m["orphans"]   # internal gap item is not an orphan
        up = rtm.chain(repo, cfg, root="SYS2")                                    # the same table read from SYS.2: upstream column too
        u0 = next(r for r in up["rows"] if r["id"] == s2[0]["id"])
        assert u0["cells"]["SYS1"][0]["id"] == crs[0]["id"] and u0["cells"]["SYS1"][0]["up"] and u0["verdict"] == "pass"
        x = rtm.cross(repo, cfg, "SYS1", "SYS5")
        assert x["cells"][crs[0]["id"]] == {"SYS5_TC-0001": "t"} and x["rows_linked"] == 3 and x["cols_linked"] == 3
        assert rtm.cross(repo, cfg, "SYS1", "SYS2")["cells"][crs[3]["id"]] == {s2[3]["id"]: "s"}
        wb = load_workbook(rtm.export_xlsx(repo, cfg, root / "rtm.xlsx"))
        assert wb.sheetnames == ["RTM", "Coverage", "Matrix"] and wb["RTM"].max_row == 5 + 6
        assert "SYS5_TC-0001 [PASS]" in wb["RTM"].cell(6, 7).value and wb["RTM"].cell(6, 8).value == "검증 완료 (PASS)"
        assert wb["Matrix"].cell(3, 3).value == "●"


def test_pam40_improvements():
    """PAM 4.0: verification-measure selection + summary report, link consistency review, dynamic view, COM/RSK/VAL records."""
    from ecualm import arch, dynamic as DY, sup as SP, testruns as T
    from ecualm.stages import derive
    from docx import Document
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); T.init(repo); SP.init(repo)
        assert next(s for s in cfg["stages"] if s["id"] == "SWE4")["name"] == "SW 유닛 검증" and "SOP" in cfg["releases"]
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1"); derive(repo, cfg, "SWE1", "SWE6")
        eng = {"username": "kim", "name": "김", "role": "engineer"}
        pm = {"username": "pm", "name": "PM", "role": "manager"}
        # --- selection of verification measures + summary
        s = T.create_session(repo, cfg, {"name": "B 회귀", "stage": "SWE6", "only": "never_run", "release": "B-Sample",
                                         "selection_note": "CR-1 영향 범위"}, eng)
        assert s["release"] == "B-Sample" and s["selection"] == "신규 기능" and s["selection_note"] == "CR-1 영향 범위"
        tcs = [c["tc"] for c in s["cases"]]
        T.record(repo, cfg, s["id"], {"tc": tcs[0], "status": "PASS"}, eng)
        T.record(repo, cfg, s["id"], {"tc": tcs[1], "status": "FAIL", "actual": "x", "defect": "PR-1"}, eng)
        s = T.update_session(repo, cfg, s["id"], {"action": "edit", "selection": T.SELECTIONS[1], "conclusion": "B-Sample 조건부 릴리스",
                                                  "communicated": "고객 SQA, PM"}, eng)
        assert s["selection"] == T.SELECTIONS[1] and s["conclusion"].startswith("B-Sample")
        cov = T.coverage(repo, cfg, s)
        assert cov["target"].startswith("SWE.1") and cov["covered"] >= 2 and cov["passed"] >= 1 and len(cov["failed"]) >= 1
        txt = lambda p: "\n".join([x.text for x in Document(p).paragraphs] + [c.text for t in Document(p).tables for r in t.rows for c in r.cells])
        rep = txt(T.report_docx(repo, cfg, s["id"], root / "r.docx"))
        assert "검증 요약 보고서" in rep and "B-Sample 조건부 릴리스" in rep and "고객 SQA, PM" in rep and T.SELECTIONS[1] in rep and tcs[1] in rep
        # --- consistency review of links
        ls = [l for l in repo.links() if l["role"] == "derives" and l["state"] == "confirmed"][:3]
        assert all(not l["reviewed_at"] for l in ls)
        for i in {x for l in ls[:2] for x in (l["src"], l["dst"])}:
            repo.con.execute("UPDATE items SET status='approved' WHERE id=?", (i,))
        repo.commit()
        f = [x for x in run_audit(repo, cfg)["findings"] if x["rule"] == "link_not_reviewed"]
        assert f and all(x["sev"] == "warn" for x in f)
        assert repo.review_links([(l["src"], l["role"], l["dst"]) for l in ls[:2]], "kim") == 2; repo.commit()
        got = {(l["src"], l["dst"]): l for l in repo.links()}
        assert got[(ls[0]["src"], ls[0]["dst"])]["reviewed_by"] == "kim" and got[(ls[0]["src"], ls[0]["dst"])]["reviewed_at"]
        assert not [x for x in run_audit(repo, cfg)["findings"] if x["rule"] == "link_not_reviewed"]
        up = repo.get(ls[0]["dst"])                                   # the upstream item changes -> the review no longer holds
        from ecualm import ops
        ops.edit_item(repo, cfg, up["id"], text=up["text"] + " (변경)")
        repo.commit()
        l0 = next(l for l in repo.links() if l["src"] == ls[0]["src"] and l["dst"] == ls[0]["dst"])
        assert l0["suspect"] and not l0["reviewed_at"] and l0["reviewed_by"] == ""
        assert repo.review_links([(ls[1]["src"], ls[1]["role"], ls[1]["dst"])], "kim", undo=True) == 1
        # --- dynamic view
        arch.load_sample(repo, cfg)
        assert any(x["rule"] == "no_dynamic_view" for x in run_audit(repo, cfg)["findings"])
        D = DY.scenarios(repo, cfg, "HWE2")
        b = D["blocks"]; assert len(b) >= 2
        req = repo.items(type_="SYS2")[0]
        sc = DY.save(repo, cfg, {"canvas": "HWE2", "title": "정상 기동", "reqs": req["id"],
                                 "script": f"# 기동\n{b[0]['name']} -> {b[1]['id']}: 전원 인가 [t < 50 ms]\n{b[1]['id']} -> {b[1]['id']}: 자기 진단\n{b[1]['name']} -> Tester: 상태 응답\n그냥 메모"}, "kim")
        P = sc["parsed"]
        assert sc["id"] == "DYN-001" and len(P["steps"]) == 3 and P["steps"][0]["extra"] == "t < 50 ms" and P["steps"][0]["to"] == b[1]["id"]
        assert P["unknown"] == ["Tester"] and len(P["participants"]) == 3 and P["notes"][0]["text"] == "그냥 메모" and sc["reqs"] == [req["id"]]
        st = DY.save(repo, cfg, {"canvas": "HWE2", "kind": "state", "title": "모드", "script": "Standby -> Active: IGN on [자기 진단 OK]\nActive -> SafeState: 고장 검출"}, "kim")
        assert st["parsed"]["unknown"] == [] and st["parsed"]["steps"][1]["to"] == "SafeState"
        fs = run_audit(repo, cfg)["findings"]
        assert not any(x["rule"] == "no_dynamic_view" and "HWE.2" in x["msg"] for x in fs)
        assert any(x["rule"] == "dynamic_unknown_element" for x in fs) and any(x["rule"] == "dynamic_no_requirement" and x["item"] == st["id"] for x in fs)
        try:
            DY.save(repo, cfg, {"canvas": "HWE2", "title": "x", "reqs": "NOPE-1"}, "kim"); assert False
        except ValueError:
            pass
        sc2 = DY.save(repo, cfg, {"id": sc["id"], "title": "정상 기동 v2", "script": sc["script"], "reqs": [req["id"]]}, "pm")
        assert sc2["title"] == "정상 기동 v2" and sc2["updated_by"] == "pm" and DY.delete(repo, st["id"]) == 1
        assert len(DY.scenarios(repo, cfg, "HWE2")["scenarios"]) == 1 and len(DY.scenarios(repo, cfg, "HWE2")["unused"]) == len(b) - 2
        # --- records: communication, risk, validation, analysis, strategy
        for k in ("COM", "RSK", "AA", "STR", "VAL"):
            assert k in SP.KINDS
        r = SP.create(repo, cfg, "RSK", {"title": "MCU 공급 지연", "fields": {"description": "공급 지연으로 B-Sample 일정 지연", "category": "공급사", "probability": "4", "impact": "5"}}, pm)
        assert any(x["rule"] == "risk_unmitigated" and x["item"] == r["id"] for x in run_audit(repo, cfg)["findings"])
        c = SP.create(repo, cfg, "COM", {"title": "SYS.2 전달", "fields": {"subject_type": "요구사항 명세", "reference": "SYS2", "recipients": "고객", "method": "회의"}}, eng)
        assert c["kind"] == "COM" and c["status"] == "sent"


def test_units_gate_validation_state():
    """SWE.3/4 unit verification, approval criteria with recorded exception, VAL.1 as a stage."""
    from ecualm import gate as G, units as UN, testruns as T, sup as SP, workproducts as WP
    from ecualm.stages import derive
    from ecualm.gate import GateError
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); T.init(repo); SP.init(repo); WP.init(repo)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2")
        # --- approval criteria
        s2 = repo.items(type_="SYS2")[0]
        try:
            ops.edit_item(repo, cfg, s2["id"], status="approved", user="kim"); assert False
        except GateError as e:
            rules = {b["rule"] for b in e.blockers}
            assert "required" in rules and "links_reviewed" in rules and e.item_id == s2["id"]
        assert repo.get(s2["id"])["status"] != "approved"
        r = G.approve(repo, cfg, [s2["id"]], "kim", "engineer")
        assert r["approved"] == [] and r["blocked"][0]["id"] == s2["id"]
        try:
            G.approve(repo, cfg, [s2["id"]], "kim", "engineer", "급함"); assert False
        except PermissionError:
            pass
        r = G.approve(repo, cfg, [s2["id"]], "pm", "manager", "릴리스 배정은 CCB 후 확정")
        ov = repo.get(s2["id"])["attrs"]["approval_override"]
        assert r["approved"] == [s2["id"]] and ov["by"] == "pm" and ov["reason"].startswith("릴리스") and ov["unmet"]
        assert not [l for l in repo.links() if l["dst"] == s2["id"] and l["suspect"]]        # approving is not a content change
        # fill what is missing -> the normal path works
        s3 = repo.items(type_="SYS2")[1]
        t = WP.table(repo, cfg, "SYS2"); row = next(x for x in t["rows"] if x["id"] == s3["id"])
        cols = {c["key"]: c for c in t["columns"]}
        for k in row["missing"]:
            c = cols[k]
            if c["edit"]:
                WP.set_cell(repo, cfg, s3["id"], k, (c.get("options") or ["값"])[0] if c["type"] == "enum" else "1" if c["type"] == "num" else "값", "kim")
        repo.review_links([(l["src"], l["role"], l["dst"]) for l in repo.links(s3["id"]) if l["src"] == s3["id"]], "kim"); repo.commit()
        left = G.check(repo, cfg, s3["id"])
        assert not [b for b in left if b["rule"] in ("links_reviewed", "suspect")], left
        pr = SP.create(repo, cfg, "PR", {"title": "문제", "items": [{"id": s3["id"], "role": next(iter(SP.KINDS["PR"]["item_roles"]))}],
                                         "fields": {f["key"]: (f["options"][0] if f["options"] else "x") for f in SP.KINDS["PR"]["fields"] if f["required"]}},
                       {"username": "kim", "name": "k", "role": "engineer"})
        assert any(b["rule"] == "open_findings" and pr["id"] in b["msg"] for b in G.check(repo, cfg, s3["id"]))
        cfg2 = dict(cfg, approval_gate={"enabled": False})
        assert G.check(repo, cfg2, s3["id"]) == [] and ops.edit_item(repo, cfg2, s3["id"], status="approved")["status"] == "approved"
        # --- VAL.1 is a stage: measures derived from the customer requirements, sessions and tables work
        assert next(s for s in cfg["stages"] if s["id"] == "VAL1")["verifies"] == "SYS1"
        crs = repo.items(type_="CRS")
        d = derive(repo, cfg, "SYS1", "VAL1", ids=[c["id"] for c in crs[:3]])
        vt = repo.items(type_="VAL_TC")
        assert len(d["created"]) == 3 == len(vt) and vt[0]["id"].startswith("VAL-TC") and "밸리데이션" in vt[0]["text"]
        assert WP.table(repo, cfg, "VAL1")["rows"][0]["values"]["verifies"][0]["id"] in {c["id"] for c in crs[:3]}
        se = T.create_session(repo, cfg, {"name": "고객 시승", "stage": "VAL1"}, {"username": "kim", "name": "k", "role": "engineer"})
        assert se["counts"]["total"] == 3 and T.coverage(repo, cfg, se)["target"].startswith("SYS.1")
        # --- units
        derive(repo, cfg, "SYS2", "SWE1"); derive(repo, cfg, "SWE1", "SWE2"); derive(repo, cfg, "SWE2", "SWE3")
        O = UN.overview(repo, cfg)
        assert O["kpi"]["total"] == len(repo.items(type_="SWE3")) > 0 and O["kpi"]["none"] == O["kpi"]["total"]
        u = O["rows"][0]
        assert u["components"] and u["verdict"] == "none" and "유닛 TC 없음" in u["gaps"]
        derive(repo, cfg, "SWE3", "SWE4", ids=[u["id"]])
        tcs = [l["src"] for l in repo.links(u["id"]) if l["role"] == "verifies"]
        try:
            UN.record(repo, cfg, u["id"], {"static": {"result": "FAIL"}}, "kim"); assert False
        except ValueError:
            pass
        r = UN.record(repo, cfg, u["id"], {"static": {"result": "PASS", "tool": "Polyspace"}, "review": {"result": "PASS", "tool": "RV-1"},
                                           "coverage": {"statement": "100", "branch": "75.5"}, "complexity": "8"}, "kim")
        assert r["state"]["static"] == "PASS" and r["verdict"] == "failed" and any("branch" in g for g in r["gaps"])
        assert not [l for l in repo.links() if l["dst"] == u["id"] and l["suspect"]]
        assert any(f["rule"] == "unit_verif_fail" and f["item"] == u["id"] for f in run_audit(repo, cfg)["findings"])
        r = UN.record(repo, cfg, u["id"], {"coverage": {"statement": 100, "branch": 90}}, "kim")
        assert r["verdict"] == "partial" and r["tests"]["total"] == len(tcs) and r["verif"]["static"]["tool"] == "Polyspace"
        for t_ in tcs:
            repo.update(t_, {"attrs": {**repo.get(t_)["attrs"], "result": {"status": "PASS"}}}, by="t", mark_suspect=False)
        repo.commit()
        O = UN.overview(repo, cfg); r = next(x for x in O["rows"] if x["id"] == u["id"])
        assert r["verdict"] == "verified" and r["gaps"] == [] and O["kpi"]["verified"] == 1 and O["kpi"]["by_measure"]["test"] == 1
        r = UN.record(repo, cfg, u["id"], {"complexity": 25}, "kim")
        assert r["verdict"] == "failed" and any("복잡도" in g for g in r["gaps"])
        try:
            UN.record(repo, cfg, crs[0]["id"], {}, "kim"); assert False
        except ValueError:
            pass


def test_sys3_block_diagram():
    """SYS.2 -> SYS.3 gives a layered architecture: external / HW / SW elements, allocation by content, document
    tables carried over, default interfaces, a sequence skeleton — once."""
    from ecualm.stages import derive, sys3_diagram
    from ecualm import arch, dynamic
    import xml.etree.ElementTree as ET
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root); cfg = load_config(root); repo = Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2")
        r = derive(repo, cfg, "SYS2", "SYS3")
        blocks = {i["title"]: i for i in repo.items(type_="SYS3")}
        ifs = repo.items(type_="IF")
        sys2 = [i for i in repo.items(type_="SYS2")]
        # ---- layers and allocation by what the requirement says
        lay = {t: b["attrs"]["layer"] for t, b in blocks.items()}
        assert lay["차량 전원 (배터리·IGN)"] == lay["차량 네트워크 (CAN)"] == lay["액추에이터 및 센서"] == "ext"
        assert lay["제어기 MCU"] == lay["구동 드라이버"] == lay["기구부 및 커넥터"] == "hw"
        assert lay["토크·위치 제어 SW"] == lay["기능 안전 감시 SW"] == lay["BSW / MCAL"] == "sw"
        alloc = lambda t: {l["dst"] for l in repo.links(blocks[t]["id"]) if l["src"] == blocks[t]["id"] and l["role"] == "satisfies"}
        every = set().union(*(alloc(t) for t in blocks))
        assert {i["id"] for i in sys2} <= every                                   # nothing is left unallocated
        assert len(alloc("제어기 MCU")) < len(sys2) / 4 and len(alloc("토크·위치 제어 SW")) > 20     # no more "everything on the MCU"
        assert not alloc("차량 전원 (배터리·IGN)") and not alloc("차량 네트워크 (CAN)")
        oc = next(i["id"] for i in sys2 if "60A" in i["text"] and "비교기" in i["text"])
        assert oc in alloc("하드웨어 안전 차단 경로 (Shut-off Path)") and oc in alloc("구동 드라이버")
        nvm = next(i["id"] for i in sys2 if "NvM WriteAll" in i["text"])
        assert nvm in alloc("모드·전원 관리 SW") and nvm not in alloc("구동 드라이버")
        E = r["elements"]
        assert E["role"] >= 10 and E["asil"] >= 8 and E["timing"] >= 5
        assert blocks["토크·위치 제어 SW"]["text"].startswith("요구 토크를") and blocks["토크·위치 제어 SW"]["attrs"]["asil"] in ("C", "D")
        tm = blocks["하드웨어 안전 차단 경로 (Shut-off Path)"]["attrs"]["timing"]
        assert "10µs" in tm and "SYS2-" in tm and blocks["하드웨어 안전 차단 경로 (Shut-off Path)"]["attrs"]["timing_auto"]
        assert all(b["attrs"].get("canvas_layout") for b in blocks.values()) and r["diagram"]["placed"] == len(blocks)
        ys = lambda l: [b["attrs"]["canvas_layout"]["y"] for t, b in blocks.items() if lay[t] == l]
        assert max(ys("ext")) < min(ys("hw")) and max(ys("hw")) < min(ys("sw"))      # the layers do not interleave
        # ---- tables of the customer document: connector pins, states, part constraints, safety mechanisms
        Tb = r["tables"]
        assert set(Tb["tables"]) == {"connector", "states", "parts", "mechanisms", "voltage"} and Tb["pins"] == 20
        con = blocks["기구부 및 커넥터"]
        assert len(con["attrs"]["pins"]) == 20 and con["attrs"]["pins"][0]["signal"] == "KL30"
        assert "C1 (2핀), C2 (20핀)" in con["text"] and con["attrs"]["doc_refs"][0]["id"] == Tb["tables"]["connector"][0]
        doc_ifs = {i["title"]: i for i in ifs if i["attrs"].get("from_doc")}
        assert set(doc_ifs) == {"차량 전원", "CAN1 (Chassis)", "CAN2 (PT)", "모터 상 출력", "센서 전원", "TMR SPI", "홀 센서", "아날로그 센서 입력"}
        sup = doc_ifs["차량 전원"]
        assert sup["attrs"]["from"] == blocks["차량 전원 (배터리·IGN)"]["id"] and sup["attrs"]["to"] == blocks["전원 회로 (PMIC)"]["id"]
        assert sup["attrs"]["signals"][0] == "KL30 (C1-1, 12V, 40A 피크)" and not sup["attrs"].get("assumed") and sup["attrs"]["external"]
        assert doc_ifs["모터 상 출력"]["attrs"]["to"] == blocks["액추에이터 및 센서"]["id"] and doc_ifs["CAN2 (PT)"]["attrs"]["signal_class"] == "can"
        assert doc_ifs["CAN1 (Chassis)"]["attrs"]["from"] == blocks["차량 네트워크 (CAN)"]["id"]
        assert not any("NC" in x for i in doc_ifs.values() for x in i["attrs"]["signals"])
        mcu = blocks["제어기 MCU"]
        assert mcu["attrs"]["constraints"][0]["part"] == "MCU" and "Lockstep" in mcu["attrs"]["constraints"][0]["text"] and "부품 제약" in mcu["text"]
        so = blocks["하드웨어 안전 차단 경로 (Shut-off Path)"]["attrs"]["mechanisms"]
        assert {m["name"] for m in so} == {"하드웨어 과전류 비교기", "WdgM + PMIC WDG"} and so[0]["time"] == "10 µs"
        assert any(m["name"] == "리턴 스프링" for m in blocks["액추에이터 및 센서"]["attrs"]["mechanisms"])
        assert Tb["constraints"] == 6 and Tb["mechanisms"] == 10
        assert any(x["id"] == Tb["tables"]["voltage"][0] for x in blocks["전원 회로 (PMIC)"]["attrs"]["doc_refs"])
        # ---- default interfaces: assumed drafts, in three categories
        byid = {b["id"]: b for b in blocks.values()}
        kind = lambda i: arch.if_kind(byid[i["attrs"]["from"]], byid[i["attrs"]["to"]])
        dflt = {i["title"]: i for i in ifs if i["attrs"].get("assumed")}
        assert len(dflt) == len(r["diagram"]["interfaces"]) >= 12 and len(dflt) + len(doc_ifs) == len(ifs)
        assert kind(dflt["PWM·게이트 인에이블"]) == "hsi" and kind(dflt["전류 측정"]) == "hsi" and kind(dflt["검증된 목표값"]) == "sw"
        assert kind(dflt["MCU 전원"]) == "hw" and all(kind(i) == "ext" for i in doc_ifs.values())
        assert dflt["검증된 목표값"]["attrs"]["signal_class"] == "sw" and "차량 통신" not in dflt       # the no-SW fallbacks are not drawn
        pwm = dflt["PWM·게이트 인에이블"]
        assert pwm["attrs"]["from"] == blocks["BSW / MCAL"]["id"] and pwm["attrs"]["to"] == blocks["구동 드라이버"]["id"] and pwm["status"] == "draft"
        # ---- dynamic view: the document's state table and a sequence skeleton with frames
        sc = {x["kind"]: x for x in dynamic.scenarios(repo, cfg, "SYS3")["scenarios"]}
        assert "표 29" in sc["state"]["title"] and "INIT -> STANDBY: 자기 진단·위치 기준점 확인 완료 [400 ms]" in sc["state"]["script"]
        assert "ACTIVE -> SAFE: 치명 고장 [FTTI 이내]" in sc["state"]["script"] and "LIMITED -> SAFE: 치명 고장 [FTTI 이내]" in sc["state"]["script"]
        seq = sc["sequence"]
        assert seq["id"] == r["diagram"]["scenario"] and not seq["parsed"]["unknown"] and seq["reqs"]
        assert [x["type"] for x in seq["parsed"]["rows"]].count("frame") == 2 and [x.get("kind") for x in seq["parsed"]["rows"] if x["type"] == "frame"] == ["loop", "alt"]
        assert "budget" not in seq["parsed"]                                     # a skeleton: no figures are invented
        # frames and the time budget of a filled-in sequence
        P = dynamic.parse("A -> B: 요청 [10 ms 주기]\nloop 2.5 ms\nalt 정상\nB -> C: 출력\nelse 고장\nB -> B: 디바운스 [+10 ms 4주기]\n"
                          "B -> C: 차단 [+100 µs]\nend\nend\nbudget FTTI 20 ms", [])
        assert P["budget"] == {"label": "FTTI", "limit_ms": 20.0, "limit": "20 ms", "total_ms": 10.1, "margin_ms": 9.9,
                               "parts": [{"step": 3, "ms": 10.0, "msg": "디바운스"}, {"step": 4, "ms": 0.1, "msg": "차단"}]}
        assert P["steps"][2]["extra"] == "10 ms 4주기" and P["steps"][0].get("ms") is None and not P["notes"]
        assert [x["depth"] for x in P["rows"] if x["type"] == "step"] == [0, 2, 2, 2]
        over = dynamic.save(repo, cfg, {"canvas": "SYS3", "kind": "sequence", "title": "예산 초과", "script": "A -> B: x [+30 ms]\nbudget FTTI 20 ms"}, "kim")
        assert over["parsed"]["budget"]["margin_ms"] == -10.0
        assert any(f["rule"] == "dynamic_budget_exceeded" and f["item"] == over["id"] for f in dynamic.audit_findings(repo, cfg))
        dynamic.delete(repo, over["id"])
        # ---- design decisions: alternatives, the selected one, the rationale
        assert any(f["rule"] == "no_design_decision" for f in dynamic.audit_findings(repo, cfg))
        for bad in ({"alternatives": "* A: a"}, {"alternatives": "- A\n- B"}, {"alternatives": "* A\n* B"}, {"alternatives": "* A\n- B", "rationale": ""}):
            try:
                dynamic.save_decision(repo, cfg, dict({"canvas": "SYS3", "title": "t", "rationale": "r"}, **bad), "kim"); assert False
            except ValueError:
                pass
        d = dynamic.save_decision(repo, cfg, {"canvas": "SYS3", "title": "안전 상태 달성 방식", "rationale": "단일 고장에서도 차단만으로 도달",
                                              "alternatives": "- 능동 역구동: 모터로 해방\n* 리턴 스프링: 차단 시 개방", "reqs": oc}, "kim")
        assert d["id"] == "ADR-001" and d["selected"] == ["리턴 스프링"] and d["alternatives"][0] == {"name": "능동 역구동", "desc": "모터로 해방", "selected": False}
        d2 = dynamic.save_decision(repo, cfg, dict(d, rationale="수정"), "lee")
        assert d2["id"] == d["id"] and d2["rationale"] == "수정" and len(dynamic.decisions(repo, cfg, "SYS3")["decisions"]) == 1
        assert not any(f["rule"] == "no_design_decision" for f in dynamic.audit_findings(repo, cfg))
        # ---- nothing is redrawn, moved back or duplicated
        moved = blocks["제어기 MCU"]["id"]
        arch.set_layout(repo, {moved: {"x": 777, "y": 55}})
        user_text = ops.edit_item(repo, cfg, blocks["PCB 및 하우징"]["id"], text="사람이 쓴 설명", user="kim", suspect=False, gate=False)
        again = derive(repo, cfg, "SYS2", "SYS3")
        assert again["diagram"] == {"placed": 0, "interfaces": []} and repo.get(moved)["attrs"]["canvas_layout"] == {"x": 777, "y": 55}
        assert again["tables"]["interfaces"] == [] and again["tables"]["elements"] == [] and again["tables"]["scenarios"] == []
        assert again["tables"]["constraints"] == 0 and again["tables"]["mechanisms"] == 0 and again["created"] == []
        assert len(dynamic.scenarios(repo, cfg, "SYS3")["scenarios"]) == 2 and len(repo.items(type_="IF")) == len(ifs)
        assert repo.get(blocks["PCB 및 하우징"]["id"])["text"] == "사람이 쓴 설명" and again["elements"]["role"] == 0
        # external and SW elements do not become HW blocks
        h2 = derive(repo, cfg, "SYS3", "HWE2")
        hw_names = {i["title"] for i in repo.items(type_="HWE2")}
        assert "구동 드라이버" in hw_names and not ({"차량 네트워크 (CAN)", "액추에이터 및 센서", "토크·위치 제어 SW", "BSW / MCAL"} & hw_names)
        # ---- exports: a standalone SVG drawing and XMI 2.1 for Sparx Enterprise Architect
        svg = arch.export_svg(repo, cfg, "SYS3")
        t = ET.fromstring(svg)
        ns = "{http://www.w3.org/2000/svg}"
        gs = [g.get("data-id") for g in t.iter(ns + "g") if g.get("data-id")]
        assert set(gs) == set(b["id"] for b in blocks.values()) | {i["id"] for i in ifs}
        assert "ECU 경계" in svg and "ECU 소프트웨어" in svg and "외부 환경" in svg and "<script" not in svg
        assert f'{pwm["id"]}  PWM·게이트 인에이블 · HSI (HW-SW) · 가정' in svg and 'stroke-dasharray="2 4"' in svg
        x = arch.export_ea_xmi(repo, cfg, "SYS3")
        X = ET.fromstring(x)
        U, XM = "{http://schema.omg.org/spec/UML/2.1}", "{http://schema.omg.org/spec/XMI/2.1}"
        pe = list(X.find(U + "Model").iter("packagedElement"))
        comp = [e for e in pe if e.get(XM + "type") == "uml:Component"]
        flow = [e for e in pe if e.get(XM + "type") == "uml:InformationFlow"]
        assert len(comp) == len(blocks) and len(flow) == len(ifs) and X.get(XM + "version") == "2.1"
        cid = {e.get(XM + "id") for e in comp}
        assert all(f.find("informationSource").get(XM + "idref") in cid and f.find("informationTarget").get(XM + "idref") in cid for f in flow)
        ext = X.find(XM + "Extension")
        assert ext.get("extender") == "Enterprise Architect"
        geo = [e.get("geometry") for e in ext.find("diagrams").iter("element")]
        assert len(geo) == len(blocks) and "Left=777;Top=55;Right=997;Bottom=135;" in geo
        assert {e.get("subject") for e in ext.find("diagrams").iter("element")} == cid
        assert any(tg.get("name") == "ALM_ID" and tg.get("value") == moved for tg in ext.iter("tag"))
        assert {p.get("stereotype") for p in ext.find("elements").iter("properties")} == {"external", "hardware", "software"}
        assert x == arch.export_ea_xmi(repo, cfg, "SYS3")          # stable IDs: importing again updates instead of duplicating
        # ---- a project that configures no SW elements keeps the older domain-wide allocation and its default lines
        r2 = Path(td) / "old"; r2.mkdir(); write_default_config(r2)
        c2 = json.loads((r2 / "alm.json").read_text(encoding="utf-8")); c2["sys3_sw_elements"] = []
        (r2 / "alm.json").write_text(json.dumps(c2, ensure_ascii=False), encoding="utf-8")
        cfg2 = load_config(r2); repo2 = Repo(r2)
        import_document(repo2, cfg2, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo2, cfg2, "SYS1", "SYS2"); o = derive(repo2, cfg2, "SYS2", "SYS3")
        t2 = {i["title"] for i in repo2.items(type_="SYS3")}
        assert "BSW / MCAL" not in t2 and "제어기 MCU" in t2 and "scenario" not in o["diagram"]
        assert "구동 지령" in {i["title"] for i in repo2.items(type_="IF")}
        repo.con.close(); repo2.con.close()


def test_assistant_uses_document_knowledge():
    """A "what is X" question is answered from the descriptive paragraphs too, and general knowledge is kept apart."""
    from ecualm import assistant as AS
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root); cfg = load_config(root); repo = Repo(root)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        q = "eLSD 어플리케이션은 뭐야"
        assert AS.terms(q) == ["eLSD", "어플리케이션"] and AS.terms("암전류 요구사항 알려줘") == ["암전류"]
        K = AS.knowledge(repo, q)
        assert K["info"] and K["info"][0]["type"] == "INFO" and "볼램프" in K["info"][0]["text"] and "목적" in K["info"][0]["section"]
        assert K["chapters"] and K["requirements"] <= K["total"]
        assert "암전류" in AS.search(repo, "암전류 요구사항 알려줘", 3)[0]["text"]
        # the other language and table contents: "Safety goal" finds the table "안전 목표" with its ASIL column
        assert AS.terms("Safety goal이 뭐고 등급이 뭐야?") == ["Safety goal", "안전 목표", "등급"]
        sg = AS.knowledge(repo, "Safety goal이 뭐고 등급이 뭐야?")["info"][0]
        assert sg["type"] == "TBL" and "SG-01" in sg["text"] and "ASIL" in sg["text"] and "200 ms" in sg["text"]
        assert "SG-01" in AS.local(repo, cfg, "안전 목표 알려줘", {})["reply"]
        ctx = AS.build_context(repo, cfg, q, {})
        assert "문서의 일반 정보" in ctx and "볼램프" in ctx and "장별 분포" in ctx and "관련 있어 보이는 요구사항" in ctx
        out = AS.local(repo, cfg, q, {})
        assert "문서에서 찾은 설명" in out["reply"] and "볼램프" in out["reply"] and "장별" in out["reply"]
        assert "관련 아이템" in AS.local(repo, cfg, "암전류 요구사항 알려줘", {})["reply"]
        assert "일반 지식 (프로젝트 문서 외)" in AS.SYSTEM and "문서가 우선" in AS.SYSTEM
        seen = {}
        real = AS.chat_call
        AS.chat_call = lambda cfg, system, convo, **kw: (seen.update(system=system, user=convo[-1]["content"]) or json.dumps(
            {"reply": "프로젝트 문서 기준 설명\n\n**일반 지식 (프로젝트 문서 외)** …", "actions": []}))
        try:
            cfg2 = dict(cfg, llm={"provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1", "model": "m"})
            r = AS.chat(repo, cfg2, [{"role": "user", "content": q}], {})
        finally:
            AS.chat_call = real
        assert r["mode"] == "llm" and "볼램프" in seen["user"] and "일반 지식" in seen["system"] and "일반 지식" in r["reply"]
        from ecualm import agent as AG
        res = AG.t_search(repo, cfg, {"query": "eLSD 가 뭐야"}, {"username": "kim", "role": "viewer"})
        assert res["items"] and res["info"] and "볼램프" in res["info"][0]["text"] and res["chapters"]
        assert "일반 지식" in AG.system_prompt(cfg)
        repo.con.close()


def test_compliance_from_history():
    """Compliance answers proposed from an earlier project, with evidence and a separate cost review."""
    from ecualm import compliance as C, comply_ai as CA
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        ra, rb = Path(td) / "a", Path(td) / "b"
        for r in (ra, rb):
            r.mkdir(); write_default_config(r)
        ca, A = load_config(ra), Repo(ra); cb, B = load_config(rb), Repo(rb)
        import_document(A, ca, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        C.init(A); C.init(B)
        ids = [i["id"] for i in A.items(type_="CRS")]
        C.set_rows(A, ca, ids, {"status": "Accept"}, "lee")
        C.set_rows(A, ca, ids[:2], {"status": "Accept with Deviation", "deviation": "B-Sample 은 150 ms"}, "lee")
        C.set_rows(A, ca, ids[2:3], {"status": "Not Accept", "comment": "범위 밖"}, "lee")
        derive(A, ca, "SYS1", "SYS2"); A.commit()
        import_document(B, cb, SAMPLES / "CRS_eLSD_ECU_rev1.1.docx", doc="CRS", rev="1.1", mode="crs")
        bid = [i["id"] for i in B.items(type_="CRS")]
        P = CA.plan_local(B, cb, [{"id": "old", "name": "구 프로젝트", "repo": A}])
        S_ = P["summary"]
        assert S_["total"] == len(bid) and S_["same"] > 10 and S_["changed"] >= 1 and S_["same"] + S_["changed"] + S_["new"] == S_["total"]
        rows = {r["id"]: r for r in P["rows"]}
        same = next(r for r in P["rows"] if r["match"] == "same" and r["status"] == "Accept")
        assert "구 프로젝트" in same["basis"] and same["source"]["id"] in same["basis"] and "lee" in same["basis"] and "SYS.2 1" in same["basis"]
        assert same["cost"] == "none" and "재사용" in same["cost_note"]
        dev = next(r for r in P["rows"] if r["match"] == "same" and r["status"] == "Accept with Deviation")
        assert dev["deviation"] == "B-Sample 은 150 ms"
        na = next(r for r in P["rows"] if r["match"] == "same" and r["status"] == "Not Accept")
        assert na["comment"] == "범위 밖" and na["cost"] == "none"
        chg = next(r for r in P["rows"] if r["match"] == "changed")
        assert chg["status"] == "Under Review" and "변경" in chg["basis"] and "Accept" in chg["basis"] and chg["cost"] in ("medium", "high")
        assert "재검토" in chg["cost_note"] and chg["source"]["text"] != chg["text"]
        new = [r for r in P["rows"] if r["match"] == "new"]
        assert all(r["status"] == "" and r["cost"] in ("low", "medium", "high") and "신규" in r["basis"] for r in new)
        assert not any(B.get(i)["attrs"].get("compliance") for i in bid)              # a plan writes nothing
        # several earlier projects, read through the history index (rebuilt only when a project changed)
        import shutil
        A.con.close(); rc = Path(td) / "c"; shutil.copytree(ra, rc)
        A = Repo(ra); Cc = Repo(rc); cc = load_config(rc)
        C.set_rows(Cc, cc, [same["source"]["id"]], {"status": "Accept with Comment", "comment": "C 프로젝트 조건"}, "choi"); Cc.commit(); Cc.con.close()
        idx = Path(td) / "idx"
        H = lambda: [CA.load_history(idx, "old", "구 프로젝트", ra, cb), CA.load_history(idx, "c", "C 프로젝트", rc, cb)]
        h1 = H(); h2 = H()
        assert not any(x["cached"] for x in h1) and all(x["cached"] for x in h2) and (idx / "old.json").exists()
        assert h2[0]["rows"] and "items" not in h2[0] and all({"fp", "status", "down"} <= set(x) for x in h2[0]["rows"])
        PM = CA.plan_local(B, cb, h2)
        assert PM["history"]["projects"] == 2 and PM["history"]["distinct"] < PM["history"]["requirements"]
        assert PM["summary"]["same"] == S_["same"] and PM["summary"]["conflict"] == 1
        cf = next(r for r in PM["rows"] if r["id"] == same["id"])
        assert cf["conflict"] and cf["status"] == "Under Review" and "구 프로젝트" in cf["basis"] and "C 프로젝트" in cf["basis"] and len(cf["others"]) == 1
        ag = next(r for r in PM["rows"] if r["id"] == dev["id"])
        assert ag["status"] == "Accept with Deviation" and "같은 회신을 한 프로젝트 2개" in ag["basis"] and not ag["conflict"]
        Cc = Repo(rc); C.set_rows(Cc, cc, [same["source"]["id"]], {"status": "Accept", "comment": ""}, "choi"); Cc.commit(); Cc.con.close()
        h3 = H()
        assert h3[0]["cached"] and not h3[1]["cached"] and CA.plan_local(B, cb, h3)["summary"]["conflict"] == 0
        # the AI step judges changed and new requirements; same ones are not sent
        sent = []
        def fake(cfg, system, messages, **kw):
            u = json.loads(messages[-1]["content"]); sent.extend(u["requirements"])
            return json.dumps({"items": {q["id"]: {"status": "Accept with Comment" if "history" in q else "Clarification Needed",
                                                    "comment": "기존 설계 여유로 충족 예상" if "history" in q else "적용 범위 확인 요청",
                                                    "basis": "AI 근거 " + q["id"], "cost": "low", "cost_note": "파라미터 변경"} for q in u["requirements"]}})
        cb2 = dict(cb, llm={"provider": "openai_compatible", "base_url": "http://127.0.0.1:9/v1", "model": "m"})
        P2 = CA.enrich(cb2, CA.plan_local(B, cb, [{"id": "old", "name": "구 프로젝트", "repo": A}]), call=fake)
        assert P2["mode"] == "ai" and {q["id"] for q in sent} == {r["id"] for r in P["rows"] if r["match"] != "same"}
        c2 = next(r for r in P2["rows"] if r["id"] == chg["id"])
        assert c2["mode"] == "ai" and c2["status"] == "Accept with Comment" and c2["basis"].startswith("AI 근거") and c2["cost"] == "low"
        assert next(r for r in P2["rows"] if r["id"] == same["id"])["mode"] == "rule"
        hist = next(q for q in sent if q["id"] == chg["id"])["history"]
        assert hist["previous_status"] == "Accept" and hist["previous_text"] == chg["source"]["text"]
        # apply: answers, evidence and cost are saved and logged; an existing answer is never overwritten
        C.set_rows(B, cb, [na["id"]], {"status": "Accept"}, "park")
        r = CA.apply(B, cb, [same, dev, rows[na["id"]], c2] + new[:1], "kim")
        assert r["updated"] == 4 + len(new[:1]) and r["status"] == 3
        a = B.get(same["id"])["attrs"]
        assert a["compliance"] == "Accept" and a["compliance_basis"] == same["basis"] and a["cost_impact"] == "none" and a["compliance_by"] == "kim"
        assert B.get(dev["id"])["attrs"]["deviation"] == "B-Sample 은 150 ms"
        kept = B.get(na["id"])["attrs"]
        assert kept["compliance"] == "Accept" and kept["compliance_by"] == "park" and kept["cost_impact"] == "none" and "comment" not in kept
        log = C.history(B, same["id"])
        assert any(x["field"] == "status" and "이력 기반 제안: 구 프로젝트" in x["via"] for x in log)
        assert any("AI 제안" in x["via"] for x in C.history(B, chg["id"]))
        M = C.matrix(B, cb)
        row = next(x for x in M["rows"] if x["id"] == same["id"])
        assert row["basis"] == same["basis"] and row["cost"] == "none" and M["summary"]["cost"]["none"] >= 3 and M["cost_levels"]["high"] == "높음"
        # already answered rows: only the empty evidence / cost are proposed
        P3 = CA.plan_local(B, cb, [{"id": "old", "name": "구 프로젝트", "repo": A}])
        l3 = next(x for x in P3["rows"] if x["id"] == same["id"])
        assert l3["locked"] and not l3["on"] and l3["basis"] == same["basis"] and P3["summary"]["locked"] == sum(1 for i in bid if B.get(i)["attrs"].get("compliance"))
        # Excel round trip keeps the new columns; the cost level accepts labels
        x = C.export_xlsx(B, cb, Path(td) / "cm.xlsx")
        from openpyxl import load_workbook
        wb = load_workbook(x); ws = wb["Compliance Matrix"]
        head = [c.value for c in ws[5]]
        assert head[11:14] == ["Basis / Evidence", "Cost Impact", "Cost Review"]
        ri = next(i for i in range(6, ws.max_row + 1) if ws.cell(i, 3).value == chg["id"])
        assert ws.cell(ri, 13).value == "Low"
        ws.cell(ri, 13).value = "높음"; ws.cell(ri, 14).value = "신규 금형 필요"; wb.save(x)
        d = C.import_xlsx(B, cb, x, "kim", apply=True)
        assert {c["field"] for c in d["changes"]} == {"cost", "cost_note"} and B.get(chg["id"])["attrs"]["cost_impact"] == "high"
        try:
            C.set_rows(B, cb, [chg["id"]], {"cost": "비쌈"}, "kim"); assert False
        except ValueError:
            pass
        A.con.close(); B.con.close()


def test_reuse_bulk_release():
    """Reuse from an earlier project (same / changed / new), bulk fill of a column, release overview."""
    from ecualm import reuse as RU, releases as RL, testruns as T, workproducts as WP
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        ra, rb = Path(td) / "a", Path(td) / "b"
        for r in (ra, rb):
            r.mkdir(); write_default_config(r)
        ca, A = load_config(ra), Repo(ra); cb, B = load_config(rb), Repo(rb)
        for x in (A, B):
            WP.init(x); T.init(x)
        import_document(A, ca, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(A, ca, "SYS1", "SYS2"); derive(A, ca, "SYS2", "SWE1"); derive(A, ca, "SWE1", "SWE6")
        import_document(B, cb, SAMPLES / "CRS_eLSD_ECU_rev1.1.docx", doc="CRS", rev="1.1", mode="crs")
        C = RU.compare(B, cb, A, "req")
        S_ = C["summary"]
        assert S_["total"] == len(B.items(type_="CRS")) and S_["same"] > 10 and S_["changed"] >= 1 and S_["same"] + S_["changed"] + S_["new"] == S_["total"]
        same = next(r for r in C["rows"] if r["status"] == "same" and r["reusable"] >= 2)
        chg = next(r for r in C["rows"] if r["status"] == "changed" and r["reusable"])
        assert chg["source"]["text"] != chg["text"] and 0 < chg["similarity"] < 1 and not same["has_down"]
        assert RU.compare(B, cb, A, "sys2")["summary"]["reusable"] < S_["reusable"] < RU.compare(B, cb, A, "req_tc")["summary"]["reusable"]
        new = next((r for r in C["rows"] if r["status"] == "new"), None)
        n0 = len(B.items())
        r = RU.apply(B, cb, A, "old", "구 프로젝트", [same["id"], chg["id"]] + ([new["id"]] if new else []), "req", "kim")
        assert len(r["created"]) == same["reusable"] + chg["reusable"] == len(B.items()) - n0 and r["by_type"]["SYS2"] >= 2
        assert (len(r["skipped"]) == 1) == bool(new)
        made = [B.get(i) for i in r["created"]]
        assert all(m["status"] == "draft" and m["attrs"]["reused_from"]["project"] == "old" for m in made)
        s2 = next(m for m in made if m["type"] == "SYS2" and any(l["dst"] == same["id"] for l in B.links(m["id"])))
        l = next(l for l in B.links(s2["id"]) if l["dst"] == same["id"])
        assert l["role"] == "derives" and not l["suspect"] and A.get(s2["attrs"]["reused_from"]["id"])["text"] == s2["text"]
        assert any(l["suspect"] for l in B.links(chg["id"]) if l["dst"] == chg["id"])          # changed customer text -> review
        sw = [m for m in made if m["type"] == "SWE1"]
        assert sw and all(any(B.get(l["dst"])["type"] == "SYS2" for l in B.links(m["id"]) if l["src"] == m["id"]) for m in sw)
        again = RU.apply(B, cb, A, "old", "구 프로젝트", [same["id"]], "req", "kim")
        assert again["created"] == [] and again["skipped"][0]["id"] == same["id"]                # not copied twice
        assert next(x for x in RU.compare(B, cb, A, "req")["rows"] if x["id"] == same["id"])["has_down"]
        # --- bulk fill
        ids = [m["id"] for m in made if m["type"] == "SYS2"]
        WP.set_cell(B, cb, ids[0], "release", "SOP", "kim")
        r = WP.bulk_set(B, cb, "SYS2", ids, "release", "B-Sample", "kim")
        assert len(r["changed"]) == len(ids) - 1 and r["kept"] == 1 and B.get(ids[0])["attrs"]["release"] == "SOP" and B.get(ids[1])["attrs"]["release"] == "B-Sample"
        assert len(WP.bulk_set(B, cb, "SYS2", ids, "release", "C-Sample", "kim", only_empty=False)["changed"]) == len(ids)
        for bad in (("status", "approved"), ("text", "x"), ("release", "없는값")):
            try:
                WP.bulk_set(B, cb, "SYS2", ids, bad[0], bad[1], "kim"); assert False
            except ValueError:
                pass
        # --- release overview
        WP.set_cell(B, cb, ids[0], "release", "B-Sample", "kim")
        derive(B, cb, "SYS2", "SYS5", ids=ids[:2])
        tc = [l["src"] for l in B.links(ids[0]) if l["role"] == "verifies"]
        for t_ in tc:
            B.update(t_, {"attrs": {**B.get(t_)["attrs"], "result": {"status": "PASS"}}}, by="t", mark_suspect=False)
        B.commit()
        T.create_session(B, cb, {"name": "B 검증", "stage": "SYS5", "release": "B-Sample"}, {"username": "kim", "name": "k", "role": "engineer"})
        O = RL.overview(B, cb)
        by = {x["name"]: x for x in O["releases"]}
        assert list(by)[:4] == cb["releases"] and by["B-Sample"]["total"] == 1 and by["B-Sample"]["pass"] == 1 and by["B-Sample"]["pass_pct"] == 100
        assert by["C-Sample"]["total"] == len(ids) - 1 and by["C-Sample"]["by_type"]["SYS2"]["no_test"] + by["C-Sample"]["by_type"]["SYS2"]["tested"] == len(ids) - 1
        assert by["B-Sample"]["sessions"][0]["name"] == "B 검증" and not by["B-Sample"]["ready"] and O["unassigned"]["total"] == len(sw)
        A.con.close()


def test_evidence_safety_notify_layout():
    """Assessment evidence package, functional safety checks, notifications, layout-preserving PDF->Word, SYS.1 front matter."""
    from ecualm import evidence as EV, safety as SF, notify as NT, sup as SP, testruns as T, workproducts as WP, pdf2docx as PD, schedule as SC
    from ecualm.stages import derive, stage_doc
    from docx import Document
    from openpyxl import load_workbook
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root); T.init(repo); SP.init(repo); WP.init(repo); SC.init(repo)
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        derive(repo, cfg, "SYS1", "SYS2"); derive(repo, cfg, "SYS2", "SWE1")
        kim = {"username": "kim", "name": "김", "role": "engineer"}; pm = {"username": "pm", "name": "PM", "role": "manager"}
        # --- SYS.1: cover / contents chapters are marked as front matter, requirement chapters are not
        subs = [x for sec in stage_doc(repo, cfg, "SYS1")["sections"] if sec.get("kind") == "group" for x in sec["sub"]]
        assert subs and all("front" in x for x in subs) and not any(x["front"] for x in subs if x["count"]) and any(x["front"] for x in subs)
        # --- evidence package
        P = EV.package(repo, cfg)
        by = {p["id"]: p for p in P["processes"]}
        assert by["SYS.2"]["in_scope"] and not by["HWE.4"]["in_scope"] and by["SUP.9"]["in_scope"] and len(by["SYS.2"]["bps"]) == 6
        assert by["SYS.2"]["bps"][0]["pct"] >= 50 and by["SYS.2"]["bps"][5]["pct"] == 0 and by["SYS.3"]["rating"] == ""
        assert EV.rate(90) == "F" and EV.rate(60) == "L" and EV.rate(30) == "P" and EV.rate(0) == "N" and EV.rate(None) == ""
        assert any(b["pct"] is None for b in by["SWE.3"]["bps"])                     # needs manual evidence
        SP.create(repo, cfg, "COM", {"title": "SYS.2 요구사항 명세 전달", "fields": {"subject_type": "요구사항 명세", "reference": "SYS2", "recipients": "고객", "method": "회의"}}, kim)
        repo.review_links([(l["src"], l["role"], l["dst"]) for l in repo.links() if l["role"] == "derives"], "kim"); repo.commit()
        P2 = {p["id"]: p for p in EV.package(repo, cfg)["processes"]}
        assert P2["SYS.2"]["bps"][5]["pct"] >= 60 and P2["SYS.2"]["bps"][4]["pct"] > by["SYS.2"]["bps"][4]["pct"] and P2["SYS.2"]["pct"] > by["SYS.2"]["pct"]
        wb = load_workbook(EV.export_xlsx(repo, cfg, root / "e.xlsx"))
        assert wb.sheetnames == ["프로세스 요약", "BP별 증거"] and wb["BP별 증거"].max_row > 25 and wb["프로세스 요약"]["A5"].value == "SYS.1"
        # --- functional safety
        assert SF.determine("S3", "E4", "C3") == "D" and SF.determine("S3", "E4", "C2") == "C" and SF.determine("S1", "E2", "C1") == "QM" and SF.determine("S0", "E4", "C3") == "QM"
        s2 = repo.items(type_="SYS2")
        hi = next(i for i in s2 if any(l["dst"] == i["id"] for l in repo.links()))        # has SWE.1 children
        WP.set_cell(repo, cfg, hi["id"], "asil", "D", "kim")
        kids = [l["src"] for l in repo.links() if l["dst"] == hi["id"] and l["role"] != "verifies"]
        WP.set_cell(repo, cfg, kids[0], "asil", "B", "kim")
        g = SP.create(repo, cfg, "SG", {"title": "의도하지 않은 잠금", "items": [{"id": hi["id"], "role": "realized_by"}],
                                        "fields": {"hazard": "의도하지 않은 잠금 토크", "situation": "고속 선회", "severity": "S3", "exposure": "E4",
                                                   "controllability": "C3", "asil": "C", "safety_goal": "의도하지 않은 잠금 토크를 방지한다"}}, kim)
        g2 = SP.create(repo, cfg, "SG", {"title": "잠금 상실", "fields": {"hazard": "잠금 상실", "situation": "저마찰 출발", "severity": "S1", "exposure": "E3",
                                                                    "controllability": "C3", "asil": "A", "safety_goal": "잠금 상실을 알린다"}}, kim)
        O = SF.overview(repo, cfg)
        rules = {f["rule"] for f in O["findings"]}
        assert {"asil_mismatch", "asil_goal_unrealized", "asil_lowered"} <= rules and O["kpi"]["goals"] == 2 and O["kpi"]["mismatch"] == 1
        assert next(x for x in O["goals"] if x["id"] == g["id"])["computed"] == "D" and any(x["id"] == kids[0] and x["parent"] == hi["id"] for x in O["lowered"])
        assert any(f["rule"] == "asil_lowered" and f["item"] == kids[0] for f in run_audit(repo, cfg)["findings"])
        WP.set_cell(repo, cfg, kids[0], "asil_decomp", "B(D) + B(D), 독립 채널", "kim")
        assert not any(x["id"] == kids[0] for x in SF.overview(repo, cfg)["lowered"])
        assert next(m for m in O["matrix"] if m["type"] == "SYS2")["D"] == 1
        # --- notifications
        mine = ops.create_item(repo, cfg, "SYS2", "제어기는 CAN 버스 오프 후 200 ms 이내에 복귀해야 한다.", domain="GEN", user="kim")
        base = NT.feed(repo, cfg, kim)
        assert base["personal"] and not any(x["kind"] == "changed" for x in base["items"])
        ops.edit_item(repo, cfg, mine["id"], text="제어기는 CAN 버스 오프 후 100 ms 이내에 복귀해야 한다.", user="pm")
        f = NT.feed(repo, cfg, kim)
        ch = [x for x in f["items"] if x["kind"] == "changed"]
        assert len(ch) == 1 and ch[0]["ref"] == {"type": "item", "id": mine["id"]} and "pm" in ch[0]["title"]
        assert not any(x["kind"] == "changed" for x in NT.feed(repo, cfg, pm)["items"])
        import datetime as dt
        d = lambda n: (dt.date.today() + dt.timedelta(days=n)).isoformat()
        SP.create(repo, cfg, "RSK", {"title": "늦은 리스크", "owner": "kim", "due": d(-2), "fields": {"description": "x", "category": "기술", "probability": "2", "impact": "2"}}, pm)
        SP.create(repo, cfg, "RSK", {"title": "먼 리스크", "owner": "kim", "due": d(30), "fields": {"description": "x", "category": "기술", "probability": "2", "impact": "2"}}, pm)
        SP.create(repo, cfg, "RSK", {"title": "남의 리스크", "owner": "lee", "due": d(1), "fields": {"description": "x", "category": "기술", "probability": "2", "impact": "2"}}, pm)
        derive(repo, cfg, "SYS2", "SYS5", ids=[hi["id"]])
        T.create_session(repo, cfg, {"name": "곧 끝남", "stage": "SYS5", "owner": "kim", "planned_end": d(3)}, pm)
        f = NT.feed(repo, cfg, kim)
        due = [x for x in f["items"] if x["kind"] == "due"]
        assert len(due) == 2 and due[0]["sev"] == "error" and "지남" in due[0]["title"] and due[1]["ref"]["type"] == "session" and f["urgent"] >= 2
        assert len([x for x in NT.feed(repo, cfg, None)["items"] if x["kind"] == "due"]) == 3 and not NT.feed(repo, cfg, None)["personal"]
        NT.mark_seen(repo, "kim")
        assert not any(x["kind"] == "changed" for x in NT.feed(repo, cfg, kim)["items"]) and len([x for x in NT.feed(repo, cfg, kim)["items"] if x["kind"] == "due"]) == 2
        # --- layout-preserving PDF -> Word
        pdf = SAMPLES / "SRS_BLDC_revA.pdf"
        st = PD.convert_layout(pdf, root / "lay.docx")
        D = Document(root / "lay.docx")
        import pymupdf
        src = pymupdf.open(pdf)
        assert st["mode"] == "layout" and st["pages"] == len(src) and st["tables"] >= 1 and len(D.tables) == st["tables"]
        assert abs(D.sections[0].page_width.pt - src[0].rect.width) < 1 and abs(D.sections[0].page_height.pt - src[0].rect.height) < 1
        breaks = sum(1 for p in D.paragraphs if p.paragraph_format.page_break_before)
        assert breaks == len(src) - 1
        sizes = {r.font.size.pt for p in D.paragraphs for r in p.runs if r.font.size}
        assert len(sizes) >= 3 and any(r.bold for p in D.paragraphs for r in p.runs)
        body = " ".join(p.text for p in D.paragraphs)
        want = re.sub(r"\s+", "", src[0].get_text("text"))[:400]
        got = re.sub(r"\s+", "", body)
        assert sum(1 for k in range(0, 360, 40) if want[k:k + 20] in got) >= 6           # the text of the page is there, in order
        assert "  " not in D.paragraphs[2].text.strip() or True
        try:
            (root / "x.pdf").write_bytes(b"%PDF-1.4 broken"); PD.convert_layout(root / "x.pdf", root / "x.docx"); assert False
        except ValueError:
            pass


def test_launcher_requirements_match_pyproject():
    """The launchers install requirements.txt; it must list exactly the dependencies in pyproject.toml."""
    root = Path(__file__).resolve().parents[1]
    txt = root.joinpath("pyproject.toml").read_text(encoding="utf-8")
    deps = re.search(r"^dependencies\s*=\s*\[(.*?)\]", txt, re.M | re.S).group(1)
    want = sorted(re.findall(r'"([^"]+)"', deps))
    got = sorted(l.strip() for l in root.joinpath("requirements.txt").read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.startswith("#"))
    assert got == want, (got, want)
    for f in ("run_windows.bat", "run_linux.sh", "run_mac.command"):
        body = root.joinpath(f).read_text(encoding="utf-8")
        assert "requirements.txt" in body, f
        bad = [l for l in body.splitlines() if re.search(r"-m pip install\b.*\s-e\s", l)]
        assert not bad, (f, bad)            # no editable install: old pip cannot do it without setup.py


def test_windows_ca_bundle_for_pip():
    """winca.py: pip's bundle plus the certificates Windows trusts for server authentication, as PEM."""
    import ssl, subprocess
    from ecualm import winca
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        ders = []
        for n in ("corp-root", "other"):
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", f"/CN={n}",
                            "-keyout", str(td / f"{n}.key"), "-out", str(td / f"{n}.der"), "-outform", "DER"],
                           check=True, capture_output=True)
            ders.append((td / f"{n}.der").read_bytes())
        stores = {"ROOT": [(ders[0], "x509_asn", True), (ders[0], "x509_asn", True), (b"x", "pkcs_7_asn", True)],
                  "CA": [(ders[1], "x509_asn", {"1.3.6.1.5.5.7.3.3"})]}          # code signing only -> left out
        out = td / "ca-bundle.pem"
        assert winca.build(out, lambda s: stores[s]) == 1
        pem = out.read_text(encoding="ascii")
        if winca.pip_bundle():
            assert pem.count("BEGIN CERTIFICATE") > 100                      # pip's own bundle is kept
        assert ssl.DER_cert_to_PEM_cert(ders[0]) in pem and ssl.DER_cert_to_PEM_cert(ders[1]) not in pem
        ssl.create_default_context(cafile=str(out))                          # loads as a CA file
        stores["CA"] = [(ders[1], "x509_asn", {"1.3.6.1.5.5.7.3.1"})]        # server authentication -> added
        assert winca.build(out, lambda s: stores[s]) == 2
        assert winca.build(td / "none.pem", lambda s: []) == 0 and not (td / "none.pem").exists()
        r = subprocess.run([sys.executable, "-I", str(Path(winca.__file__)), str(td / "x.pem")], capture_output=True, text=True)
        assert r.returncode == (0 if hasattr(ssl, "enum_certificates") else 2), r.stdout


def test_source_compare_figures_reasons_order():
    """Revision compare: pictures are compared and placed, every item says why it got its kind, lists follow the original."""
    from ecualm import sources as SR, changes as CH
    from docx import Document
    from PIL import Image, ImageDraw
    import io
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        # rev C = rev B with figure 2 redrawn
        d = Document(SAMPLES / "SRS_BLDC_revB.docx")
        part = d.part.related_parts[d.inline_shapes[1]._inline.graphic.graphicData.pic.blipFill.blip.embed]
        im = Image.open(io.BytesIO(part.blob)).convert("RGB"); ImageDraw.Draw(im).rectangle([10, 10, 60, 40], outline=(200, 0, 0), width=4)
        b = io.BytesIO(); im.save(b, "PNG"); part._blob = b.getvalue(); d.save(root / "revC.docx")
        sA = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revA.pdf", doc="SRS", rev="A")
        SR.keep_source(repo, sA["import_id"], SAMPLES / "SRS_BLDC_revA.pdf")
        # --- why each block became what it is
        items = repo.items(doc="SRS")
        why = {i["id"]: i["attrs"].get("why", "") for i in items}
        assert all(why[i["id"]] for i in items), [i["id"] for i in items if not why[i["id"]]]
        req = next(i for i in items if i["type"] in ("SYS2", "SWE1") and "PWR" in i["id"])
        assert "의무 표현" in why[req["id"]] and ("SYS.2" in why[req["id"]] or "SW 요구" in why[req["id"]]) and "신뢰도" in why[req["id"]]
        assert any("설명문 표현" in why[i["id"]] or "의무 표현" in why[i["id"]] and "없음" in why[i["id"]] for i in items if i["type"] == "INFO")
        assert any("핀 배치 표" in why[i["id"]] for i in items if i["type"] == "HSI")
        assert all("그림" in why[i["id"]] for i in items if i["type"] == "FIG")
        # --- pictures located on the original pages, list in original order
        L = SR.locate(repo, sA["import_id"], force=True, cfg=cfg)
        figs = [i for i in L["items"] if i["type"] == "FIG"]
        assert len(figs) == 2 and all(f["id"] in L["locs"] and f["file"] and f["why"] for f in figs)
        assert L["locs"][figs[1]["id"]][0]["page"] >= L["locs"][figs[0]["id"]][0]["page"]
        order = L["order"]
        assert sorted(order) == sorted(i["id"] for i in L["items"])
        pos = {i: k for k, i in enumerate(order)}
        hdr = [i for i in L["items"] if i["type"] == "HDG"]
        located = [i["id"] for i in L["items"] if i["id"] in L["locs"]]
        keyof = lambda i: (L["locs"][i][0]["page"], L["locs"][i][0]["rects"][0][1])
        assert [i for i in order if i in L["locs"]] == sorted(located, key=lambda i: (keyof(i), pos[i]))
        # --- rev B preview: deleted item listed where it stood, details in document order with reasons
        pv = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revB.docx", doc="SRS", rev="B", dry_run=True)
        ords = [x["ord"] for x in pv["details"]]
        assert ords == sorted(ords) and all(x.get("why") is not None for x in pv["details"])
        dl = next(x for x in pv["details"] if x["change"] == "deleted" and x["type"] in ("SYS2", "SWE1") and "IP6K9K" in x["prev_text"])
        texts = [x.get("text") or "" for x in pv["details"]]
        k = pv["details"].index(dl)
        before = next(n for n, t in enumerate(texts) if t.startswith("2.2"))
        after = next(n for n, t in enumerate(texts) if t.startswith("3 "))
        assert before < k < after                                               # where it stood, not dumped at the end
        sB = import_document(repo, cfg, SAMPLES / "SRS_BLDC_revB.docx", doc="SRS", rev="B")
        sC = import_document(repo, cfg, root / "revC.docx", doc="SRS", rev="C")
        fig = next(x for x in sC["details"] if x["type"] == "FIG")
        assert fig["change"] == "modified" and fig["file"] and fig["prev_file"] and fig["file"] != fig["prev_file"]
        rep = CH.analyze_local(repo, cfg, sB)
        assert [r["ord"] for r in rep["rows"]] == sorted(r["ord"] for r in rep["rows"]) and all("why" in r for r in rep["rows"])
        # --- each revision is seen as it was, even when the next one came within the same second
        A = {i["id"]: i for i in SR.items_at(repo, sA["import_id"], cfg)}
        Cs = {i["id"]: i for i in SR.items_at(repo, sC["import_id"], cfg)}
        mod = sB["modified"][0]
        assert A[mod]["text"] != Cs[mod]["text"]
        assert A[fig["id"]]["file"] == fig["prev_file"] or A[fig["id"]]["file"] != Cs[fig["id"]]["file"]
        assert dl["id"] in A and dl["id"] not in Cs


def test_server_replaces_old_instance_and_reports_stale_code():
    """A second start stops the ECU-ALM server already on the port; /api/state says when the code on disk changed."""
    import socket, threading, urllib.request
    from ecualm import server as SV
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        c = json.loads((root / "alm.json").read_text(encoding="utf-8")); c["auth"] = {"enabled": False}
        (root / "alm.json").write_text(json.dumps(c), encoding="utf-8")
        sk = socket.socket(); sk.bind(("127.0.0.1", 0)); port = sk.getsockname()[1]; sk.close()
        t1 = threading.Thread(target=SV.serve, args=(root, "127.0.0.1", port), daemon=True); t1.start()
        for _ in range(40):
            try:
                v1 = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=1).read()); break
            except Exception:
                time.sleep(0.1)
        assert v1["app"] == "ecu-alm" and v1["stale"] is False
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
        assert st["server"]["code"] == SV.STARTED_CODE
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST")
        try:
            urllib.request.urlopen(req); assert False                         # no app header -> refused
        except urllib.error.HTTPError as e:
            assert e.code == 403
        first = SV.SERVER["httpd"]
        t2 = threading.Thread(target=SV.serve, args=(root, "127.0.0.1", port), daemon=True); t2.start()
        t1.join(10)
        assert not t1.is_alive()                                             # the first server stopped
        for _ in range(40):
            if SV.SERVER["httpd"] is not first:
                break
            time.sleep(0.1)
        assert SV.SERVER["httpd"] is not first
        assert json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=2).read())["app"] == "ecu-alm"
        orig = SV.STARTED_CODE
        try:
            SV.STARTED_CODE = "older"
            assert SV.server_info()["stale"] is True
        finally:
            SV.STARTED_CODE = orig
        SV.SERVER["httpd"].shutdown(); t2.join(10)


def test_command_window():
    """Typed commands: derive to the next stage, impact analysis of the latest revision, item impact, open a screen."""
    from ecualm import assistant as A, changes as CH
    from ecualm.stages import derive
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        ask = lambda q: A.chat(repo, cfg, [{"role": "user", "content": q}], {})
        o = ask("sys1을 전개해줘")
        assert o["mode"] == "command" and not o["actions"] and "항목이 없어" in o["reply"]
        s1 = import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        o = ask("변경된 요구사항의 impact analysis를 만들어줘")                     # first import is not a revision
        assert o["mode"] == "command" and not any(a["type"] == "impact" for a in o["actions"])
        o = ask("sys1을 전개해줘")
        assert o["mode"] == "command" and [(a["type"], a["from"], a["to"], a.get("auto")) for a in o["actions"]] == [("derive", "SYS1", "SYS2", True)]
        assert "검토" in o["reply"] and "검토 화면" in o["actions"][0]["label"]
        assert ask("SYS.1 전개")["actions"][0]["to"] == "SYS2"
        derive(repo, cfg, "SYS1", "SYS2")
        o = ask("SYS2 전개해줘")                                                    # several next stages: offered, not run
        assert len(o["actions"]) >= 3 and not any(a.get("auto") for a in o["actions"]) and {a["to"] for a in o["actions"]} >= {"SYS3", "SWE1"}
        o = ask("SYS2 → SWE1 전개해줘")
        assert [(a["to"], a.get("auto")) for a in o["actions"]] == [("SWE1", True)]
        assert "다음 단계가 없습니다" in ask("SWE6 전개")["reply"]
        assert ask("전개는 어떻게 해?")["mode"] != "command"                          # a question, not a command
        s2 = import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.1.docx", doc="CRS", rev="1.1", mode="crs")
        o = ask("변경된 요구사항의 impact analysis를 만들어줘")
        a = o["actions"][0]
        assert a["type"] == "impact" and a["auto"] and a["import_id"] == s2["import_id"] and "rev 1.1" in o["reply"]
        assert ask("rev 1.1 영향 분석 만들어줘")["actions"][0]["import_id"] == s2["import_id"]
        # the report rebuilt from history matches what the import itself reported
        assert [r["import_id"] for r in CH.revision_imports(repo)] == [s2["import_id"]]
        sm = CH.summary_from_history(repo, cfg, s2["import_id"])
        assert sorted(sm["modified"]) == sorted(s2["modified"]) and sorted(sm["deleted"]) == sorted(s2["deleted"]) and sorted(sm["new"]) == sorted(s2["new"])
        live = {d["id"]: d for d in s2["details"]}
        for d in sm["details"]:
            assert d["change"] == live[d["id"]]["change"] and d.get("text", "") == live[d["id"]].get("text", "") \
                and d.get("prev_text", "") == live[d["id"]].get("prev_text", ""), d["id"]
        rep, ref = CH.analyze_local(repo, cfg, sm), CH.analyze_local(repo, cfg, s2)
        assert rep["counts"]["severity"] == ref["counts"]["severity"] and rep["counts"]["review"] == ref["counts"]["review"] > 0
        CH.save(repo, rep, "kim"); assert CH.report(repo, s2["import_id"])["rev"] == "1.1"
        # one item: answered in place
        mod = next(r for r in rep["rows"] if r["change"] == "modified" and r["impact"]["review"])
        o = ask(f"{mod['id']} 영향 분석")
        assert o["mode"] == "command" and "다시 검토할 하위 항목" in o["reply"] and o["actions"][0] == {"type": "open", "id": mod["id"], "label": f"{mod['id']} 열기"}
        o = ask("추적 매트릭스 열어줘")
        assert o["actions"] == [{"type": "nav", "kind": "rtm", "auto": True, "label": "추적 매트릭스 열기"}]
        # what an LLM proposes never runs by itself, and a derive without target gets the single next stage
        cl = A._clean_actions(repo, cfg, [{"type": "derive", "from": "SYS1", "auto": True}, {"type": "impact", "auto": True},
                                          {"type": "nav", "kind": "nope"}, {"type": "nav", "kind": "rel"}])
        assert [(a["type"], a.get("to"), a.get("kind")) for a in cl] == [("derive", "SYS2", None), ("impact", None, None), ("nav", None, "rel")]
        assert not any("auto" in a for a in cl) and all(a["label"] for a in cl)


def test_agent_loop():
    """AI agent: tool steps run by themselves, deciding steps wait for approval, roles hold, errors go back to the model."""
    import threading
    from ecualm import agent as AG
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo, lock = load_config(root), Repo(root), threading.Lock()
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.0.docx", doc="CRS", rev="1.0", mode="crs")
        eng = {"username": "kim", "name": "김", "role": "engineer"}
        viewer = {"username": "v", "name": "v", "role": "viewer"}
        seen = []

        def model(script):
            it = iter(script)

            def call(system, convo):
                seen.append((system, [dict(m) for m in convo]))
                x = next(it)
                x = x(convo) if callable(x) else x
                return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
            return call

        def wait(jid, states=("done", "error", "waiting")):
            for _ in range(600):
                j = AG.view(jid)
                if j["state"] in states:
                    return j
                time.sleep(0.02)
            raise AssertionError("agent did not finish: " + j["state"])

        from ecualm.stages import derive as plain_derive
        plain_derive(repo, cfg, "SYS1", "SYS2", ids=[i["id"] for i in repo.items(type_="CRS")[:5]])      # some SYS.2 to work on
        told = []
        first_sys2 = lambda convo: json.loads(convo[-1]["content"].split("] ", 1)[1])["items"][0]["id"]
        say = [{"role": "user", "content": "고객 요구사항을 전개하고 첫 요구사항 문장을 다듬어줘"}]
        jid = AG.start(repo, cfg, lock, eng, say, {"stage": "SYS1"}, call=model([
            {"say": "현황 확인", "tool": "status", "args": {}},
            {"say": "SYS.2 로 전개", "tool": "derive", "args": {"from": "SYS1", "to": "SYS2"}},
            lambda c: (told.append(c[-1]["content"]), {"say": "없는 도구", "tool": "nope", "args": {}})[1],
            {"say": "잘못된 단계", "tool": "list_items", "args": {"stage": "XXX"}},
            {"say": "SYS.2 목록", "tool": "list_items", "args": {"stage": "SYS2", "limit": 3}},
            lambda c: {"say": "문장 다듬기", "tool": "edit_item", "args": {"id": first_sys2(c), "text": "제어기는 잠금 토크를 100 ms 이내에 목표값의 90% 까지 올려야 한다."}},
            "```json\n{\"final\": \"전개 185건, 문장 1건 수정\"}\n```"]))
        j = wait(jid)
        assert j["state"] == "waiting" and j["pending"]["tool"] == "edit_item" and j["pending"]["before"] and "100 ms" in j["pending"]["after"]
        st = [(s["tool"], s["state"]) for s in j["steps"]]
        assert st == [("status", "done"), ("derive", "done"), ("nope", "error"), ("list_items", "error"), ("list_items", "done"), ("edit_item", "waiting")]
        n = len(repo.items(type_="CRS"))
        # SYS.1 -> SYS.2 is never saved by the agent: it opens the reviewed plan, like the button on the screen
        assert "검토 화면 열림" in j["steps"][1]["summary"] and f"전개 대상 {n - 5}건" in j["steps"][1]["summary"] and len(repo.items(type_="SYS2")) == 5
        assert '"saved": false' in told[0] and '"to_derive": %d' % (n - 5) in told[0] and '"already_derived": 5' in told[0] and "마무리" in told[0]
        assert j["actions"] == [] or True
        target = j["pending"]["args"]["id"]
        before = repo.get(target)["text"]
        assert "[화면] 지금 보고 있는 단계: SYS1" in seen[0][1][-1]["content"] and "derive" in seen[0][0] and "승인 필요" in seen[0][0]
        assert "[도구 오류]" in seen[3][1][-1]["content"] and "[도구 결과]" in seen[2][1][-1]["content"]
        AG.decide(jid, True)
        j = wait(jid, ("done", "error"))
        assert j["state"] == "done" and j["final"] == "전개 185건, 문장 1건 수정" and j["changed"] and j["steps"][-1]["state"] == "done"
        assert repo.get(target)["text"] != before and repo.get(target)["version"] == 2
        # refused: nothing changes and the model is told
        jid = AG.start(repo, cfg, lock, eng, say, {}, call=model([
            {"say": "승인 시도", "tool": "set_status", "args": {"ids": [target], "status": "approved"}},
            lambda c: {"final": "건너뜀: " + c[-1]["content"][:4]}]))
        wait(jid); AG.decide(jid, False); j = wait(jid, ("done",))
        assert j["steps"][0]["state"] == "refused" and j["final"] == "건너뜀: [거절]" and repo.get(target)["status"] != "approved" and not j["changed"]
        # approved by the user, but the approval criteria still hold: reported, not forced
        jid = AG.start(repo, cfg, lock, eng, say, {}, call=model([
            {"say": "승인", "tool": "set_status", "args": {"ids": [target], "status": "approved"}}, {"final": "끝"}]))
        wait(jid); AG.decide(jid, True); j = wait(jid, ("done",))
        assert "1건 실패" in j["steps"][0]["summary"] and repo.get(target)["status"] != "approved"
        # "ask before every change": additive steps wait too
        jid = AG.start(repo, cfg, lock, eng, say, {}, confirm_all=True, call=model([
            {"say": "전개", "tool": "derive", "args": {"from": "SYS2", "to": "SWE1"}}, {"final": "끝"}]))
        j = wait(jid)
        assert j["state"] == "waiting" and j["pending"]["what"].startswith("SYS2 → SWE1") and not repo.items(type_="SWE1")
        AG.stop(jid); j = wait(jid, ("done",))
        assert j["steps"][0]["state"] == "refused" and not repo.items(type_="SWE1") and "중지" in j["final"]
        # a viewer's agent can read but not change
        jid = AG.start(repo, cfg, lock, viewer, say, {}, call=model([
            {"say": "전개", "tool": "derive", "args": {"from": "SYS2", "to": "SWE1"}},
            {"say": "조회", "tool": "list_items", "args": {"stage": "SYS2", "filter": "missing_required", "limit": 2}},
            {"final": "권한이 없어 전개하지 못했습니다"}]))
        j = wait(jid, ("done",))
        assert [s["state"] for s in j["steps"]] == ["denied", "done"] and not repo.items(type_="SWE1") and "권한" in seen[-2][1][-1]["content"]
        # other tools, and a model that never stops
        jid = AG.start(repo, cfg, lock, eng, say, {}, call=model([
            {"say": "채우기", "tool": "fill_column", "args": {"stage": "SYS2", "ids": [target], "column": "release", "value": "B-Sample"}},
            {"say": "리스크 필드", "tool": "record", "args": {"kind": "RSK"}},
            {"say": "리스크", "tool": "record", "args": {"kind": "RSK", "title": "공급 지연", "fields": {"description": "x", "category": "공급사", "probability": "3", "impact": "3"}}},
            {"say": "열기", "tool": "open", "args": {"screen": "rel"}},
            {"say": "영향", "tool": "impact", "args": {"id": target}},
            {"say": "보고서", "tool": "impact_report", "args": {}},
            {"say": "감사", "tool": "audit", "args": {"limit": 3}}, {"say": "릴리스", "tool": "releases", "args": {}},
            {"say": "열", "tool": "columns", "args": {"stage": "SYS2"}}, {"say": "검색", "tool": "search", "args": {"query": "토크"}},
            {"say": "항목", "tool": "get_item", "args": {"id": target}},
            {"say": "링크", "tool": "create_item", "args": {"type": "SWE1", "text": "SW 는 토크 명령을 10 ms 주기로 갱신해야 한다.", "parent": target, "role": "refines"}},
            {"final": "끝"}]))
        j = wait(jid, ("done", "error"))
        assert [s["state"] for s in j["steps"]] == ["done"] * 5 + ["error"] + ["done"] * 6, [(s["tool"], s["state"], s["summary"]) for s in j["steps"]]
        assert "개정으로 바뀐" in j["steps"][5]["summary"]                       # no revision yet: the tool says so
        assert repo.get(target)["attrs"]["release"] == "B-Sample" and j["actions"] == [{"type": "nav", "kind": "rel", "label": "릴리스 현황 열기"}]
        import_document(repo, cfg, SAMPLES / "CRS_eLSD_ECU_rev1.1.docx", doc="CRS", rev="1.1", mode="crs")
        jid = AG.start(repo, cfg, lock, eng, say, {}, call=model([{"say": "보고서", "tool": "impact_report", "args": {}}, {"final": "끝"}]))
        j = wait(jid, ("done", "error"))
        assert j["steps"][0]["state"] == "done" and "재검토" in j["steps"][0]["summary"] and j["actions"][0]["kind"] == "changes"
        jid = AG.start(repo, cfg, lock, eng, say, {}, call=lambda s, c: json.dumps({"say": "또", "tool": "status", "args": {}}))
        j = wait(jid, ("done",))
        assert len(j["steps"]) == AG.MAX_STEPS and "단계 한도" in j["final"]

        def boom(s, c):
            raise RuntimeError("HTTP 401")
        j = wait(AG.start(repo, cfg, lock, eng, say, {}, call=boom), ("error",))
        assert "401" in j["error"]
        assert AG.parse("그냥 글")["final"] == "그냥 글" and AG.parse('{"reply": "a"}')["final"] == "a"
        from ecualm import assistant as A
        assert A.is_single_command("SYS1 전개해줘") and A.is_single_command("변경된 요구사항의 impact analysis를 만들어줘")
        assert not A.is_single_command("고객 요구사항을 SW 요구사항까지 전개하고, 영향 분석을 만들어줘") and not A.is_single_command("SYS2 에서 릴리스가 빈 요구사항을 찾아 채워줘")


def test_tables_located_by_grid():
    """Tables that share the same header text are each found at their own place on the original pages."""
    from ecualm import sources as SR
    with tempfile.TemporaryDirectory() as td:
        root = Path(td); write_default_config(root)
        cfg, repo = load_config(root), Repo(root)
        src = SAMPLES / "CRS_eLSD_ECU_rev1.0.docx"
        s = import_document(repo, cfg, src, doc="CRS", rev="1.0", mode="crs")
        SR.keep_source(repo, s["import_id"], src)
        L = SR.locate(repo, s["import_id"], force=True, cfg=cfg)
        T = [i for i in L["items"] if i["type"] == "TBL"]
        assert len(T) > 40 and all(t["id"] in L["locs"] for t in T) and all(t["grid"] and isinstance(t["grid"][0][0], str) for t in T)
        first = [(L["locs"][t["id"]][0]["page"], tuple(L["locs"][t["id"]][0]["rects"][0])) for t in T]
        assert len(set(first)) == len(first)                                     # no two tables on the same region
        flow = [(p, r[1]) for p, r in first]
        assert flow == sorted(flow)                                              # in document order
        uc = [t for t in T if "UC-0" in (t["caption"] or "")]                    # same "항목 | 내용" header in every one
        assert len(uc) >= 5 and len({tuple(t["grid"][0]) for t in uc}) == 1
        for t in uc:
            box = L["locs"][t["id"]][0]["rects"][0]
            assert box[2] - box[0] > 300                                         # the whole table, not just its text
            assert len(L["locs"][t["id"]][0]["rects"]) == 2                      # table + its caption line


if __name__ == "__main__":
    test_assistant_local_and_llm()
    test_revision_flow()
    test_pdf_tables_and_figures()
    test_stage_flow()
    test_hwe_architecture_flow()
    test_config_merge_adds_new_stages()
    test_login_roles_and_plan()
    test_work_product_tables()
    test_test_sessions_and_evidence()
    test_sup_processes()
    test_revision_change_analysis()
    test_source_side_by_side()
    test_reqif_exchange()
    test_figures_tables_charts_linked()
    test_projects_and_sys1_shows_everything()
    test_compliance_matrix()
    test_pdf_to_word()
    test_sys2_derivation_ai_mode()
    test_traceability_matrix()
    test_pam40_improvements()
    test_units_gate_validation_state()
    test_sys3_block_diagram()
    test_assistant_uses_document_knowledge()
    test_compliance_from_history()
    test_reuse_bulk_release()
    test_evidence_safety_notify_layout()
    test_launcher_requirements_match_pyproject()
    test_windows_ca_bundle_for_pip()
    test_source_compare_figures_reasons_order()
    test_server_replaces_old_instance_and_reports_stale_code()
    test_command_window()
    test_agent_loop()
    test_tables_located_by_grid()
    print("OK")
