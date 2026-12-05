"""Local web UI server (stdlib only). Run: ecualm serve --port 8765"""
from __future__ import annotations

import http.cookies
import json
import mimetypes
import os
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import agent, arch, assistant, changes, compliance, comply_ai, derive_ai, dynamic, evidence, gate, notify, ops, releases, reuse, safety, rtm, reqif, schedule, sources, sup, testruns, units, workproducts
from .auth import COOKIE, ROLE_LABEL, ROLES, Auth, AuthError, is_loopback, rank
from .audit import run_audit, suggest_links
from .config import load_config
from .db import Repo
from .export import export_excel, state_payload
from .importer import import_document
from .projects import DEFAULT, Workspace
from .stages import derive, stage_doc

WEB = Path(__file__).parent / "web"
LOCK = threading.Lock()


# Minimum role per POST path (anything not listed needs "engineer"). /api/plan/* checks rights per task.
POST_ROLE = {"/api/chat": "viewer", "/api/agent/start": "viewer", "/api/agent/decide": "viewer", "/api/agent/stop": "viewer", "/api/auth/logout": "viewer", "/api/auth/password": "viewer",
             "/api/plan/task": "viewer", "/api/plan/task/delete": "viewer", "/api/plan/baseline": "viewer",
             "/api/plan/template": "viewer", "/api/plan/meta": "manager", "/api/baseline": "manager",
             "/api/ai/settings": "admin", "/api/users": "admin", "/api/users/update": "admin", "/api/users/reset": "admin",
             "/api/users/token": "admin", "/api/wpcol": "manager", "/api/wpcol/update": "manager",
             "/api/wpcol/delete": "manager", "/api/projects/switch": "viewer", "/api/presence": "viewer", "/api/notify/seen": "viewer", "/api/derive/plan": "engineer", "/api/derive/apply": "engineer", "/api/comply/plan": "engineer", "/api/comply/apply": "engineer", "/api/convert/pdf2docx": "engineer", "/api/projects/create": "manager",
             "/api/projects/rename": "manager"}
PROJ_COOKIE = "ecualm_proj"
PUBLIC_POST = {"/api/auth/login", "/api/auth/setup"}


def code_signature() -> str:
    """Fingerprint of the program's Python files. Taken once at start and compared with the files on disk,
    so a server that keeps running after an update (git pull) can say so: the page is read fresh from disk
    on every request, the Python code only at start."""
    import hashlib
    h = hashlib.sha1()
    for f in sorted(Path(__file__).parent.rglob("*.py")):
        try:
            st = f.stat()
        except OSError:
            continue
        h.update(f"{f.relative_to(Path(__file__).parent)}:{st.st_size}:{st.st_mtime_ns};".encode())
    return h.hexdigest()[:12]


STARTED_CODE = code_signature()
SERVER = {"httpd": None}


def server_info() -> dict:
    disk = code_signature()
    return {"code": STARTED_CODE, "on_disk": disk, "stale": disk != STARTED_CODE, "pid": os.getpid()}


def _pub(u: dict | None) -> dict | None:
    if not u:
        return None
    return {"username": u["username"], "name": u.get("name") or u["username"], "role": u["role"],
            "role_label": ROLE_LABEL.get(u["role"], u["role"]), "must_change": bool(u.get("must_change"))}


def make_handler(root: Path):
    """Request handler for a workspace: each request is served by the project its cookie (or X-Project header)
    names. Accounts and sessions are shared and live in the first project's database."""
    ws = Workspace(Path(root))
    cfg0 = load_config(ws.root)
    auth = Auth(Repo(ws.root), cfg0)
    auth_on = bool(cfg0.get("auth", {}).get("enabled", True))
    handlers: dict = {}
    hlock = threading.Lock()

    def handler(pid: str):
        with hlock:
            if pid not in handlers:
                handlers[pid] = _project_handler(ws.path(pid), ws, pid, auth, auth_on)
            return handlers[pid]

    class Dispatch(BaseHTTPRequestHandler):
        server_version = "ecualm"

        def _pid(self) -> str:
            pid = self.headers.get("X-Project", "")
            if not pid:
                c = http.cookies.SimpleCookie()
                try:
                    c.load(self.headers.get("Cookie", ""))
                    pid = urllib.parse.unquote(c[PROJ_COOKIE].value) if PROJ_COOKIE in c else ""
                except http.cookies.CookieError:
                    pid = ""
            return pid if pid and ws.exists(pid) else DEFAULT

        def _run(self, method: str):
            cls = handler(self._pid())
            self.__class__ = cls
            try:
                getattr(cls, method)(self)
            finally:
                self.__class__ = Dispatch

        def do_GET(self):
            self._run("do_GET")

        def do_POST(self):
            self._run("do_POST")

        def log_message(self, fmt, *args):
            pass

    handler(DEFAULT)
    return Dispatch


def _project_handler(root: Path, ws: Workspace, pid: str, auth: Auth, auth_on: bool):
    repo = Repo(root)
    schedule.init(repo)
    workproducts.init(repo)
    testruns.init(repo)
    sup.init(repo)
    changes.init(repo)
    sources.init(repo)
    compliance.init(repo)
    dynamic.init(repo)
    presence: dict = {}       # (username, tab) -> what that browser tab is looking at; kept in memory only
    plock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        server_version = "ecualm"

        # ---------------- auth helpers ----------------
        def _token(self) -> str:
            c = http.cookies.SimpleCookie()
            try:
                c.load(self.headers.get("Cookie", ""))
            except http.cookies.CookieError:
                return ""
            return c[COOKIE].value if COOKIE in c else ""

        def _who(self) -> tuple[dict | None, str]:
            """(user, how) — how is 'cookie', 'token' or 'open' (auth disabled)."""
            if not auth_on:
                name = self.headers.get("X-User", "web")
                return {"username": name, "name": name, "role": "admin"}, "open"
            a = self.headers.get("Authorization", "")
            if a.lower().startswith("bearer "):
                return auth.token_user(a[7:].strip()), "token"
            return auth.session_user(self._token()), "cookie"

        def _cookie(self, token: str, max_age: int) -> dict:
            return {"Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}"}

        def _auth_post(self, path: str, b: dict, user):
            addr = self.client_address[0]
            if path == "/api/auth/login":
                token, u = auth.login(b.get("username", ""), b.get("password", ""), addr)
                return self._sent(200, {"user": _pub(u)}, headers=self._cookie(token, int(auth.session_hours * 3600)))
            if path == "/api/auth/setup":
                if auth.count():
                    raise AuthError("이미 사용자가 있습니다. 관리자에게 계정을 요청하세요", 409)
                if not is_loopback(addr):
                    raise AuthError("첫 관리자 계정은 서버 PC(localhost)에서만 만들 수 있습니다", 403)
                auth.create_user(b.get("username", ""), b.get("password", ""), b.get("name", ""), "admin")
                token, u = auth.login(b.get("username", ""), b.get("password", ""), addr)
                return self._sent(200, {"user": _pub(u)}, headers=self._cookie(token, int(auth.session_hours * 3600)))
            if path == "/api/auth/logout":
                auth.logout(self._token())
                return self._sent(200, {"ok": True}, headers=self._cookie("", 0))
            if path == "/api/auth/password":
                auth.set_password(user["username"], b.get("new", ""), b.get("old", ""))
                return self._sent(200, {"ok": True})
            if path == "/api/users":
                u = auth.create_user(b.get("username", ""), b.get("password", ""), b.get("name", ""), b.get("role", "engineer"),
                                     must_change=bool(b.get("must_change", True)))
                return self._sent(200, u)
            if path == "/api/users/update":
                return self._sent(200, auth.update_user(b["username"], b.get("name"), b.get("role"), b.get("disabled"), user["username"]))
            if path == "/api/users/reset":
                auth.set_password(b["username"], b.get("password", ""), must_change=True)
                return self._sent(200, {"ok": True})
            if path == "/api/users/token":
                return self._sent(200, {"token": auth.create_token(b["username"], b.get("label", ""))})
            return None

        def log_message(self, fmt, *args):
            pass

        @property
        def cfg(self):
            return load_config(root)

        def _send(self, code: int, body, ctype="application/json; charset=utf-8", headers=None):
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if "Cache-Control" not in (headers or {}):
                self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _sent(self, *a, **k) -> bool:
            self._send(*a, **k)
            return True

        def _json_body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            try:
                p = urllib.parse.urlparse(self.path)
                path = p.path
                if path in ("/", "/index.html"):
                    return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/api/version":            # no sign-in: the launcher asks before starting a new server
                    return self._send(200, {"app": "ecu-alm", **server_info()})
                user, _how = self._who()
                if path == "/api/auth/state":
                    return self._send(200, {"enabled": auth_on, "setup": auth_on and auth.count() == 0,
                                            "can_setup": is_loopback(self.client_address[0]), "user": _pub(user),
                                            "roles": [{"id": r, "label": ROLE_LABEL[r]} for r in ROLES]})
                if not user:
                    return self._send(401, {"error": "로그인이 필요합니다", "login": True})
                if path == "/api/users":
                    if rank(user["role"]) < rank("admin"):
                        return self._send(403, {"error": "관리자 권한이 필요합니다"})
                    return self._send(200, {"users": auth.users(), "log": auth.log(60)})
                if path == "/api/projects":
                    return self._send(200, {"current": pid, "projects": ws.list()})
                if path == "/api/plan":
                    with LOCK:
                        from .stages import stage_counts
                        return self._send(200, schedule.computed(repo, self.cfg, stage_counts(repo, self.cfg)))
                if path == "/api/plan/history":
                    t = urllib.parse.parse_qs(p.query).get("task", [None])[0]
                    return self._send(200, {"history": schedule.history(repo, t)})
                if path == "/api/plan/xlsx":
                    from .stages import stage_counts
                    with LOCK, tempfile.TemporaryDirectory() as td:
                        out = schedule.export_xlsx(repo, self.cfg, Path(td) / "plan.xlsx", stage_counts(repo, self.cfg))
                        return self._send(200, out.read_bytes(),
                                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                          {"Content-Disposition": "attachment; filename=project_plan_MAN3.xlsx"})
                if path.startswith("/api/source/"):
                    qs = urllib.parse.parse_qs(p.query)
                    parts = path[len("/api/source/"):].split("/")
                    with LOCK:
                        if parts[0] == "list":
                            return self._send(200, {"sources": sources.sources_for(repo, qs.get("doc", [""])[0])})
                        iid = parts[0]
                        what = parts[1] if len(parts) > 1 else "meta"
                        if what == "meta":
                            return self._send(200, sources.meta(repo, iid))
                        if what == "locs":
                            return self._send(200, sources.locate(repo, iid, cfg=self.cfg))
                        if what == "html":
                            return self._send(200, sources.html(repo, iid, cfg=self.cfg))
                        if what == "page" and len(parts) > 2:
                            return self._send(200, sources.page_png(repo, iid, int(parts[2]), int(qs.get("dpi", ["110"])[0])),
                                              "image/png", {"Cache-Control": "private, max-age=86400"})
                        if what == "file":
                            f = sources.source_file(repo, iid)
                            if not f:
                                return self._send(404, {"error": "원문 없음"})
                            return self._send(200, f.read_bytes(), "application/octet-stream",
                                              {"Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(f.name)}"})
                    return self._send(404, {"error": "not found"})
                if path.startswith("/api/agent/job/"):
                    return self._send(200, agent.view(path.rsplit("/", 1)[-1], user["username"] if (auth_on and user) else ""))
                if path.startswith("/api/comply/job/"):
                    return self._send(200, comply_ai.job(path.rsplit("/", 1)[-1]))
                if path.startswith("/api/derive/job/"):
                    return self._send(200, derive_ai.job(path.rsplit("/", 1)[-1]))
                if path.startswith("/api/rtm"):
                    qs = urllib.parse.parse_qs(p.query)
                    g = lambda k, d="": qs.get(k, [d])[0]
                    if path == "/api/rtm/xlsx":
                        with LOCK, tempfile.TemporaryDirectory() as td:
                            out = rtm.export_xlsx(repo, self.cfg, Path(td) / "rtm.xlsx", g("root", "SYS1"), g("a"), g("b"), g("doc"))
                            fn = urllib.parse.quote(f"Traceability_Matrix_{self.cfg.get('project', 'ALM')}.xlsx")
                            return self._send(200, out.read_bytes(),
                                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                              {"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})
                    with LOCK:
                        if path == "/api/rtm/cross":
                            return self._send(200, rtm.cross(repo, self.cfg, g("a", "SYS1"), g("b", "SYS2"), g("domain")))
                        if path == "/api/rtm":
                            return self._send(200, rtm.chain(repo, self.cfg, g("root", "SYS1"), g("doc"), g("domain")))
                    return self._send(404, {"error": "not found"})
                if path == "/api/compliance/history":
                    qs = urllib.parse.parse_qs(p.query)
                    with LOCK:
                        return self._send(200, {"log": compliance.history(repo, qs.get("item", [""])[0], int(qs.get("limit", ["300"])[0]))})
                if path in ("/api/compliance", "/api/compliance/xlsx"):
                    doc = urllib.parse.parse_qs(p.query).get("doc", [""])[0]
                    if path.endswith("/xlsx"):
                        with LOCK, tempfile.TemporaryDirectory() as td:
                            out = compliance.export_xlsx(repo, self.cfg, Path(td) / "cm.xlsx", doc)
                            fn = urllib.parse.quote(f"Compliance_Matrix_{doc or self.cfg.get('project', 'ALM')}.xlsx")
                            return self._send(200, out.read_bytes(),
                                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                              {"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})
                    with LOCK:
                        return self._send(200, compliance.matrix(repo, self.cfg, doc))
                if path.startswith("/api/reqif/"):
                    qs = urllib.parse.parse_qs(p.query)
                    doc, stage = qs.get("doc", [""])[0], qs.get("stage", [""])[0]
                    with LOCK:
                        if path == "/api/reqif/info":
                            imp, src = reqif.reqif_source(repo, doc) if doc else (None, None)
                            out = {"doc": doc, "reqif": bool(src), "file": src.name if src else "",
                                   "rev": imp["rev"] if imp else ""}
                            if src:
                                out["reply"] = reqif.reply(repo, self.cfg, doc)[2]
                            return self._send(200, out)
                        if path in ("/api/reqif/reply", "/api/reqif/export"):
                            data, fn, rep = (reqif.reply(repo, self.cfg, doc) if path.endswith("reply")
                                             else reqif.export(repo, self.cfg, doc or None, stage or None))
                            ctype = "application/zip" if fn.endswith(".reqifz") else "application/xml"
                            return self._send(200, data, ctype, {
                                "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(fn)}",
                                "X-ReqIF-Report": urllib.parse.quote(json.dumps(rep, ensure_ascii=False))})
                    return self._send(404, {"error": "not found"})
                if path == "/api/changes" or path.startswith("/api/changes/"):
                    with LOCK:
                        if path == "/api/changes":
                            return self._send(200, {"reports": changes.reports(repo)})
                        rid = path[len("/api/changes/"):]
                        if rid.endswith("/xlsx"):
                            with tempfile.TemporaryDirectory() as td:
                                out = changes.export_xlsx(changes.report(repo, rid[:-5]), Path(td) / "c.xlsx")
                                return self._send(200, out.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                                  {"Content-Disposition": f"attachment; filename=change_analysis_{rid[:-5]}.xlsx"})
                        return self._send(200, changes.report(repo, rid))
                if path.startswith("/api/sup") or path in ("/api/baseline/diff", "/api/backup"):
                    qs = urllib.parse.parse_qs(p.query)
                    g = lambda k, d="": qs.get(k, [d])[0]
                    with LOCK:
                        if path == "/api/sup":
                            return self._send(200, sup.summary(repo, self.cfg))
                        if path == "/api/sup/impact":
                            return self._send(200, sup.impact(repo, self.cfg, [x for x in g("ids").split(",") if x]))
                        if path.startswith("/api/sup/item/"):
                            return self._send(200, {"records": sup.for_item(repo, urllib.parse.unquote(path[len("/api/sup/item/"):]))})
                        if path.startswith("/api/sup/export/"):
                            kind = path.rsplit("/", 1)[1]
                            with tempfile.TemporaryDirectory() as td:
                                out = sup.export_xlsx(repo, self.cfg, kind, Path(td) / "x.xlsx")
                                return self._send(200, out.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                                  {"Content-Disposition": f"attachment; filename={kind}_records.xlsx"})
                        if path == "/api/baseline/diff":
                            return self._send(200, sup.baseline_diff(repo, g("a"), g("b") or None))
                        if path == "/api/backup":
                            if rank(user["role"]) < rank("admin"):
                                return self._send(403, {"error": "백업은 관리자만 받을 수 있습니다"})
                            with tempfile.TemporaryDirectory() as td:
                                out = sup.backup(repo, Path(td) / "b.zip")
                                return self._send(200, out.read_bytes(), "application/zip",
                                                  {"Content-Disposition": f"attachment; filename=ecualm_backup_{time.strftime('%Y%m%d_%H%M')}.zip"})
                        if path.startswith("/api/sup/"):
                            rid = urllib.parse.unquote(path[len("/api/sup/"):])
                            if rid.endswith("/8d"):
                                with tempfile.TemporaryDirectory() as td:
                                    out = sup.export_8d(repo, self.cfg, rid[:-3], Path(td) / "8d.docx")
                                    return self._send(200, out.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                                      {"Content-Disposition": f"attachment; filename={rid[:-3]}_8D.docx"})
                            return self._send(200, sup.detail(repo, self.cfg, rid))
                if path.startswith("/api/tests/") or path.startswith("/api/evidence/"):
                    qs = urllib.parse.parse_qs(p.query)
                    with LOCK:
                        if path == "/api/tests/dashboard":
                            return self._send(200, testruns.dashboard(repo, self.cfg))
                        if path == "/api/tests/sessions":
                            return self._send(200, {"sessions": testruns.sessions(repo, self.cfg)})
                        if path == "/api/tests/candidates":
                            g = lambda k, d="": qs.get(k, [d])[0]
                            return self._send(200, {"candidates": testruns.candidates(repo, self.cfg, g("stage"), g("domain"), g("only", "all"), g("q"))})
                        if path.startswith("/api/tests/session/"):
                            sid = urllib.parse.unquote(path[len("/api/tests/session/"):])
                            if sid.endswith("/report"):
                                sid = sid[:-7]
                                with tempfile.TemporaryDirectory() as td:
                                    out = testruns.report_docx(repo, self.cfg, sid, Path(td) / "r.docx")
                                    fn = urllib.parse.quote(f"Verification_Summary_{sid}.docx")
                                    return self._send(200, out.read_bytes(),
                                                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                                      {"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})
                            if sid.endswith("/xlsx"):
                                sid = sid[:-5]
                                with tempfile.TemporaryDirectory() as td:
                                    out = testruns.export_xlsx(repo, self.cfg, sid, Path(td) / "r.xlsx")
                                    return self._send(200, out.read_bytes(),
                                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                                      {"Content-Disposition": f"attachment; filename={sid}_test_report.xlsx"})
                            return self._send(200, testruns.session(repo, self.cfg, sid))
                        if path.startswith("/api/evidence/"):
                            meta, data = testruns.get_evidence(repo, int(path.rsplit("/", 1)[1]))
                            inline = meta["mime"] in testruns.INLINE_MIME and "dl" not in qs
                            fn = urllib.parse.quote(meta["filename"])
                            ctype = meta["mime"] + ("; charset=utf-8" if meta["mime"].startswith("text/") else "")
                            return self._send(200, data, ctype if inline else "application/octet-stream",
                                              {"Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{fn}",
                                               "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})
                    return self._send(404, {"error": "not found"})
                if path.startswith("/api/table/"):
                    sid = path[len("/api/table/"):]
                    if sid.endswith("/xlsx"):
                        sid = sid[:-5]
                        with LOCK, tempfile.TemporaryDirectory() as td:
                            out = workproducts.export_xlsx(repo, self.cfg, sid, Path(td) / f"{sid}.xlsx")
                            return self._send(200, out.read_bytes(),
                                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                              {"Content-Disposition": f"attachment; filename={sid}_table.xlsx"})
                    with LOCK:
                        return self._send(200, workproducts.table(repo, self.cfg, sid))
                if path.startswith("/assets/"):
                    f = (repo.assets / Path(path[8:]).name)
                    if f.exists():
                        return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                    return self._send(404, {"error": "not found"})
                if path == "/api/notify":
                    u_, how_ = self._who()
                    with LOCK:
                        return self._send(200, notify.feed(repo, self.cfg, None if how_ == "open" else u_))
                if path == "/api/evidence":
                    with LOCK:
                        return self._send(200, evidence.package(repo, self.cfg))
                if path == "/api/evidence/xlsx":
                    with LOCK, tempfile.TemporaryDirectory() as td:
                        out = evidence.export_xlsx(repo, self.cfg, Path(td) / "e.xlsx")
                        return self._send(200, out.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                          {"Content-Disposition": "attachment; filename=ASPICE_Evidence_Package.xlsx"})
                if path == "/api/safety":
                    with LOCK:
                        return self._send(200, safety.overview(repo, self.cfg))
                if path == "/api/releases":
                    with LOCK:
                        return self._send(200, releases.overview(repo, self.cfg))
                if path == "/api/reuse":
                    qs = urllib.parse.parse_qs(p.query)
                    src = qs.get("project", [""])[0]
                    if not ws.exists(src) or ws.path(src) == root:
                        return self._send(400, {"error": "비교할 다른 프로젝트를 고르세요"})
                    with LOCK:
                        other = Repo(ws.path(src))
                        try:
                            return self._send(200, reuse.compare(repo, self.cfg, other, qs.get("scope", ["req"])[0]))
                        finally:
                            other.con.close()
                if path == "/api/units":
                    with LOCK:
                        return self._send(200, units.overview(repo, self.cfg))
                if path == "/api/gate":
                    qs = urllib.parse.parse_qs(p.query)
                    with LOCK:
                        g = gate.settings(self.cfg)
                        return self._send(200, {"settings": g, "labels": gate.RULES,
                                                "blockers": gate.check(repo, self.cfg, qs.get("id", [""])[0]) if qs.get("id") else []})
                if path == "/api/decisions":
                    qs = urllib.parse.parse_qs(p.query)
                    with LOCK:
                        return self._send(200, dynamic.decisions(repo, self.cfg, qs.get("canvas", [""])[0]))
                if path == "/api/dynamic":
                    qs = urllib.parse.parse_qs(p.query)
                    with LOCK:
                        return self._send(200, dynamic.scenarios(repo, self.cfg, qs.get("canvas", [""])[0]))
                if path == "/api/state":
                    with LOCK:
                        st = state_payload(repo, self.cfg)
                    st["me"] = _pub(user); st["auth"] = auth_on; st["project_id"] = pid
                    st["server"] = server_info()
                    return self._send(200, st)
                if path.startswith("/api/item/"):
                    iid = urllib.parse.unquote(path[len("/api/item/"):])
                    it = repo.get(iid)
                    if not it:
                        return self._send(404, {"error": "not found"})
                    return self._send(200, {"item": it, "history": repo.history(iid), "links": repo.links(iid)})
                if path.startswith("/api/stagedoc/"):
                    sid = path[len("/api/stagedoc/"):].split("?")[0]
                    mode = urllib.parse.parse_qs(p.query).get("mode", ["pam"])[0]
                    with LOCK:
                        return self._send(200, stage_doc(repo, self.cfg, sid, mode))
                if path.startswith("/api/export/docx/"):
                    sid = path[len("/api/export/docx/"):]
                    mode = urllib.parse.parse_qs(p.query).get("mode", ["pam"])[0]
                    from .export import export_stage_docx
                    with LOCK, tempfile.TemporaryDirectory() as td:
                        out = export_stage_docx(repo, self.cfg, sid, Path(td) / f"{sid}.docx", mode)
                        return self._send(200, out.read_bytes(),
                                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                          {"Content-Disposition": f"attachment; filename={sid}_PAM40.docx"})
                if path.startswith("/api/artifact/"):
                    iid = urllib.parse.unquote(path[len("/api/artifact/"):])
                    with LOCK:
                        return self._send(200, arch.artifact_json(repo, self.cfg, iid))
                if path.startswith("/api/arch/") and path.endswith((".svg", ".xmi")):
                    sid, kind = path[len("/api/arch/"):].rsplit(".", 1)
                    if not any(x["id"] == sid and x.get("canvas") for x in self.cfg["stages"]):
                        return self._send(404, {"error": "블록도가 있는 단계가 아닙니다"})
                    with LOCK:
                        text = arch.export_svg(repo, self.cfg, sid) if kind == "svg" else arch.export_ea_xmi(repo, self.cfg, sid)
                    return self._send(200, text.encode("utf-8"), "image/svg+xml; charset=utf-8" if kind == "svg" else "application/xml; charset=utf-8",
                                      {"Content-Disposition": f"attachment; filename={sid}_block_diagram.{'svg' if kind == 'svg' else 'xml'}"})
                if path.startswith("/api/arch/"):
                    sid = path[len("/api/arch/"):]
                    with LOCK:
                        data = json.dumps(arch.export_arch(repo, self.cfg, sid), ensure_ascii=False, indent=2).encode()
                    return self._send(200, data, "application/json; charset=utf-8",
                                      {"Content-Disposition": f"attachment; filename={sid}_architecture.json"})
                if path == "/api/ai/status":
                    return self._send(200, assistant.status(self.cfg))
                if path == "/api/audit":
                    with LOCK:
                        return self._send(200, run_audit(repo, self.cfg))
                if path == "/api/export/xlsx":
                    with LOCK, tempfile.TemporaryDirectory() as td:
                        out = export_excel(repo, self.cfg, Path(td) / "alm_export.xlsx")
                        return self._send(200, out.read_bytes(),
                                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                          {"Content-Disposition": "attachment; filename=alm_export.xlsx"})
                return self._send(404, {"error": "not found"})
            except KeyError as e:
                return self._send(404, {"error": str(e).strip("'")})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                return self._send(500, {"error": str(e)})

        def do_POST(self):
            try:
                path = urllib.parse.urlparse(self.path).path
                if path == "/api/shutdown":
                    # Only from this PC and only with the app's own header (a web page cannot send it cross-site):
                    # the launcher stops a server left running from before an update, then starts the new code.
                    if not is_loopback(self.client_address[0]) or self.headers.get("X-ECUALM") != "1":
                        return self._send(403, {"error": "이 PC 에서만 종료할 수 있습니다"})
                    self._send(200, {"stopping": True, "pid": os.getpid()})
                    if SERVER["httpd"]:
                        threading.Thread(target=SERVER["httpd"].shutdown, daemon=True).start()
                    return None
                cfg = self.cfg
                who, how = (None, "") if path in PUBLIC_POST else self._who()
                if path not in PUBLIC_POST:
                    if not who:
                        return self._send(401, {"error": "로그인이 필요합니다", "login": True})
                    if how == "cookie" and self.headers.get("X-ECUALM") != "1":
                        return self._send(403, {"error": "잘못된 요청 출처"})
                    need = POST_ROLE.get(path, "engineer")
                    if rank(who["role"]) < rank(need):
                        return self._send(403, {"error": f"권한이 없습니다 ({ROLE_LABEL[need]} 이상 필요)"})
                    if who.get("must_change") and path not in ("/api/auth/password", "/api/auth/logout"):
                        return self._send(403, {"error": "임시 비밀번호입니다. 먼저 비밀번호를 바꾸세요", "must_change": True})
                user = who["username"] if who else ""
                if path.startswith("/api/auth/") or path.startswith("/api/users"):
                    r = self._auth_post(path, self._json_body(), who)
                    return r if r is not None else self._send(404, {"error": "not found"})
                if path == "/api/convert/pdf2docx":      # no project data involved: runs outside the lock
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 100 * 1024 * 1024:
                        return self._send(413, {"error": "PDF 는 100MB 이하만 변환할 수 있습니다"})
                    data = self.rfile.read(n)
                    if not data.startswith(b"%PDF"):
                        return self._send(400, {"error": "PDF 파일이 아닙니다"})
                    from . import pdf2docx
                    name = Path(urllib.parse.unquote(self.headers.get("X-Filename", "document.pdf"))).name or "document.pdf"
                    with tempfile.TemporaryDirectory() as td:
                        src = Path(td) / "in.pdf"; src.write_bytes(data)
                        out = Path(td) / "out.docx"
                        st = (pdf2docx.convert_layout if self.headers.get("X-Convert-Mode") == "layout" else pdf2docx.convert)(src, out)
                        fn = urllib.parse.quote(Path(name).stem + ".docx")
                        return self._send(200, out.read_bytes(),
                                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                          {"Content-Disposition": f"attachment; filename*=UTF-8''{fn}",
                                           "X-Convert-Stats": json.dumps(st)})
                if path == "/api/comply/plan":      # history lookup under the lock, the AI step in a background job
                    b = self._json_body()
                    pids = [x for x in dict.fromkeys(b.get("projects") or []) if ws.exists(x) and ws.path(x) != root][:200]
                    with LOCK:      # earlier projects come from the history index: unchanged ones open no database
                        srcs = [comply_ai.load_history(ws.root / ".alm" / "history", x, load_config(ws.path(x)).get("project") or x,
                                                       ws.path(x), cfg) for x in pids]
                        plan = comply_ai.plan_local(repo, cfg, srcs, bool(b.get("answered", True)))
                    plan["history"]["cached"] = sum(1 for x in srcs if x.get("cached"))
                    plan["ai_ready"] = assistant.status(cfg)["mode"] == "llm"
                    return self._send(200, {"job": comply_ai.start(cfg, plan, bool(b.get("ai", True)))})
                if path == "/api/derive/plan":      # decisions under the lock, the AI step in a background job
                    b = self._json_body()
                    with LOCK:
                        plan = derive_ai.plan_local(repo, cfg, b.get("ids"), b.get("include_open"))
                    plan["ai_ready"] = assistant.status(cfg)["mode"] == "llm"
                    return self._send(200, {"job": derive_ai.start(cfg, plan, bool(b.get("ai", True)))})
                if path == "/api/presence":      # who else has this view open, and which cell they are in
                    b = self._json_body()
                    now, me = time.time(), (user, str(b.get("tab", ""))[:24])
                    with plock:
                        for k in [k for k, v in presence.items() if now - v["t"] > 12]:
                            del presence[k]
                        if b.get("view"):
                            presence[me] = {"t": now, "user": user, "name": who.get("name") or user, "view": str(b["view"])[:20],
                                            "cell": str(b.get("cell") or "")[:120], "editing": bool(b.get("editing"))}
                            presence[me]["view"] = str(b["view"])[:40]
                        else:
                            presence.pop(me, None)
                        others = [{k2: v[k2] for k2 in ("user", "name", "view", "cell", "editing")} for k, v in presence.items()
                                  if k != me]
                    with LOCK:      # a cheap fingerprint of the project data: changes whenever anyone saves something
                        ver = compliance.version(repo)
                        h = repo.con.execute("SELECT coalesce(max(rowid), 0) FROM history").fetchone()[0]
                        l = repo.con.execute("SELECT count(*), coalesce(sum(suspect), 0), coalesce(sum(state='proposed'), 0), "
                                             "coalesce(max(created), 0) FROM links").fetchone()
                        n = repo.con.execute("SELECT count(*) FROM imports").fetchone()[0]
                    return self._send(200, {"others": others, "version": ver, "data": f"{h}:{l[0]}:{l[1]}:{l[2]}:{l[3]}:{n}"})
                if path.startswith("/api/projects/"):
                    b = self._json_body()
                    pick = lambda p: {"Set-Cookie": f"{PROJ_COOKIE}={urllib.parse.quote(p)}; SameSite=Strict; Path=/; Max-Age=31536000"}
                    if path == "/api/projects/switch":
                        if not ws.exists(b.get("id", "")):
                            return self._send(404, {"error": "프로젝트를 찾을 수 없습니다"})
                        return self._send(200, {"current": b["id"]}, headers=pick(b["id"]))
                    with LOCK:
                        if path == "/api/projects/create":
                            info = ws.create(b.get("name", ""), b.get("id", ""), pid if b.get("copy_settings") else "")
                            return self._send(200, {"current": info["id"], "project": info}, headers=pick(info["id"]))
                        if path == "/api/projects/rename":
                            return self._send(200, ws.rename(pid, b.get("name", "")))
                    return self._send(404, {"error": "not found"})
                if path.startswith("/api/plan/"):
                    b = self._json_body()
                    with LOCK:
                        if path == "/api/plan/task":
                            return self._send(200, schedule.save_task(repo, b, who))
                        if path == "/api/plan/task/delete":
                            return self._send(200, schedule.delete_task(repo, b["id"], who))
                        if path == "/api/plan/baseline":
                            return self._send(200, schedule.set_baseline(repo, b.get("name", ""), b.get("note", ""), who))
                        if path == "/api/plan/template":
                            return self._send(200, schedule.template(repo, b.get("start", ""), who, bool(b.get("replace"))))
                        if path == "/api/plan/meta":
                            return self._send(200, schedule.set_meta(repo, b, user))
                    return self._send(404, {"error": "not found"})
                if path == "/api/changes/analyze":     # local analysis under the lock, the slow AI part outside it
                    b = self._json_body()
                    with LOCK:
                        rep = changes.analyze_local(repo, cfg, b.get("summary") or {})
                    rep = changes.enrich(cfg, rep, bool(b.get("ai", True)))
                    if b.get("save") and not rep.get("dry_run"):
                        with LOCK:
                            changes.save(repo, rep, user)
                    return self._send(200, rep)
                if path == "/api/changes/impact":      # impact analysis of a revision that is already imported
                    b = self._json_body()
                    with LOCK:
                        revs = changes.revision_imports(repo, b.get("doc", ""))
                        iid = b.get("import_id") or (revs[-1]["import_id"] if revs else "")
                        if not iid:
                            raise ValueError("개정으로 바뀐 요구사항이 없습니다 — 문서의 새 개정을 가져온 뒤에 분석할 수 있습니다")
                        rep = changes.analyze_local(repo, cfg, changes.summary_from_history(repo, cfg, iid))
                    rep = changes.enrich(cfg, rep, bool(b.get("ai", True)))
                    with LOCK:
                        changes.save(repo, rep, user)
                    return self._send(200, rep)
                if path == "/api/changes/cr":
                    b = self._json_body()
                    with LOCK:
                        return self._send(200, changes.to_cr(repo, cfg, b["import_id"], b.get("ids") or [], who, b.get("title", "")))
                if path.startswith("/api/agent/"):
                    b = self._json_body()
                    me = who or {"username": "local", "name": "local", "role": "admin"}       # sign-in off: this PC's user
                    if path == "/api/agent/start":
                        # a clear typed command, or no LLM connected: answered at once, as before
                        q = str((b.get("messages") or [{}])[-1].get("content", ""))
                        llm_on = assistant.status(cfg)["mode"] == "llm"
                        cmd = None
                        if not llm_on or assistant.is_single_command(q):      # several parts or conditions: the agent plans it
                            with LOCK:
                                cmd = assistant.command(repo, cfg, q, b.get("context") or {})
                        if cmd:
                            return self._send(200, {"instant": cmd})
                        if not llm_on:
                            return self._send(200, {"instant": assistant.chat(repo, cfg, b.get("messages", []), b.get("context") or {})})
                        return self._send(200, {"job": agent.start(repo, cfg, LOCK, me, b.get("messages", []), b.get("context") or {},
                                                                    bool(b.get("confirm_all")))})
                    if path == "/api/agent/decide":
                        return self._send(200, agent.decide(b.get("job", ""), bool(b.get("approve")), user))
                    if path == "/api/agent/stop":
                        return self._send(200, agent.stop(b.get("job", ""), user))
                    return self._send(404, {"error": "not found"})
                if path == "/api/chat":     # read-only and possibly slow (LLM): do not hold the write lock
                    b = self._json_body()
                    return self._send(200, assistant.chat(repo, cfg, b.get("messages", []), b.get("context") or {}))
                if path == "/api/ai/settings":
                    return self._send(200, _save_ai_settings(root, self._json_body()))
                with LOCK:
                    if path.startswith("/api/source/") and path.endswith("/attach"):
                        n = int(self.headers.get("Content-Length") or 0)
                        if n > 80 * 1024 * 1024:
                            return self._send(413, {"error": "파일이 너무 큽니다"})
                        return self._send(200, sources.attach(repo, path.split("/")[3], urllib.parse.unquote(self.headers.get("X-Filename", "")),
                                                              self.rfile.read(n)))
                    if path == "/api/compliance/import":
                        n = int(self.headers.get("Content-Length") or 0)
                        if n > 30 * 1024 * 1024:
                            return self._send(413, {"error": "파일은 30MB 이하만 올릴 수 있습니다"})
                        data = self.rfile.read(n)
                        with tempfile.TemporaryDirectory() as td:
                            f = Path(td) / (Path(urllib.parse.unquote(self.headers.get("X-Filename", "matrix.xlsx"))).name or "matrix.xlsx")
                            f.write_bytes(data)
                            return self._send(200, compliance.import_xlsx(repo, cfg, f, user, apply=self.headers.get("X-Apply") == "1"))
                    if path == "/api/evidence":
                        n = int(self.headers.get("Content-Length") or 0)
                        if n > testruns.MAX_EVIDENCE:
                            return self._send(413, {"error": "파일은 50MB 이하만 올릴 수 있습니다"})
                        data = self.rfile.read(n)
                        h = lambda k: urllib.parse.unquote(self.headers.get(k, ""))
                        return self._send(200, testruns.add_evidence(repo, h("X-Session"), h("X-Case"), h("X-Filename"), data, h("X-Note"), who))
                    if path == "/api/import":
                        name = urllib.parse.unquote(self.headers.get("X-Filename", "upload.docx"))
                        n = int(self.headers.get("Content-Length") or 0)
                        data = self.rfile.read(n)
                        upl = repo.dir / "uploads"
                        upl.mkdir(exist_ok=True)
                        f = upl / Path(name).name
                        f.write_bytes(data)
                        res = import_document(repo, cfg, f, doc=urllib.parse.unquote(self.headers.get("X-Doc", "")) or None,
                                              rev=urllib.parse.unquote(self.headers.get("X-Rev", "")),
                                              mode=self.headers.get("X-Mode", "srs"),
                                              dry_run=self.headers.get("X-Dry-Run") == "1", user=user)
                        return self._send(200, res)
                    b = self._json_body()
                    if path.startswith("/api/item/") and path.endswith("/reclassify"):
                        iid = urllib.parse.unquote(path[len("/api/item/"):-len("/reclassify")])
                        return self._send(200, ops.reclassify(repo, cfg, iid, b["type"], b.get("domain"), user))
                    if path.startswith("/api/item/"):
                        iid = urllib.parse.unquote(path[len("/api/item/"):])
                        return self._send(200, ops.edit_item(repo, cfg, iid, b.get("text"), b.get("status"),
                                                             b.get("custom"), user, b.get("attrs")))
                    if path == "/api/item":
                        return self._send(200, ops.create_item(repo, cfg, b["type"], b["text"], b.get("domain"),
                                                               b.get("doc", ""), b.get("section", ""), b.get("after"),
                                                               user=user))
                    if path == "/api/link":
                        ops.link(repo, cfg, b["src"], b["role"], b["dst"])
                        return self._send(200, {"ok": True})
                    if path == "/api/link/delete":
                        n = repo.remove_link(b["src"], b["role"], b["dst"]); repo.commit()
                        return self._send(200, {"removed": n})
                    if path == "/api/notify/seen":
                        return self._send(200, {"at": notify.mark_seen(repo, "local" if how == "open" else user)})
                    if path == "/api/approve":
                        return self._send(200, gate.approve(repo, cfg, b.get("ids") or [], user or "local",
                                                            who["role"] if who else "admin", b.get("reason", "")))
                    if path == "/api/units/record":
                        return self._send(200, units.record(repo, cfg, b["id"], b, user or "local"))
                    if path == "/api/link/review":
                        pairs = [(x["src"], x["role"], x["dst"]) for x in b.get("links") or []]
                        n = repo.review_links(pairs, user or "local", undo=bool(b.get("undo"))); repo.commit()
                        return self._send(200, {"reviewed": n})
                    if path == "/api/dynamic":
                        return self._send(200, dynamic.save(repo, cfg, b, user or "local"))
                    if path == "/api/decisions":
                        return self._send(200, dynamic.save_decision(repo, cfg, b, user or "local"))
                    if path == "/api/decisions/delete":
                        return self._send(200, {"deleted": dynamic.delete_decision(repo, b["id"])})
                    if path == "/api/dynamic/delete":
                        return self._send(200, {"deleted": dynamic.delete(repo, b["id"])})
                    if path == "/api/link/clear-suspect":
                        n = repo.clear_suspect(b.get("src"), b.get("dst")); repo.commit()
                        return self._send(200, {"cleared": n})
                    if path == "/api/suggest":
                        return self._send(200, suggest_links(repo, cfg, b["src_type"], b["dst_type"],
                                                             float(b.get("min", 0.2)), int(b.get("top", 2))))
                    if path == "/api/comply/apply":
                        return self._send(200, comply_ai.apply(repo, cfg, b.get("rows") or [], user))
                    if path == "/api/derive/apply":
                        return self._send(200, derive_ai.apply(repo, cfg, b.get("rows") or [], b.get("gaps") or [], user,
                                                              b.get("mode", "ai")))
                    if path == "/api/derive":
                        return self._send(200, derive(repo, cfg, b["from"], b["to"], b.get("ids"), user))
                    if path.startswith("/api/sup/"):
                        a = path[len("/api/sup/"):]
                        if a == "create":
                            return self._send(200, sup.create(repo, cfg, b.get("kind", ""), b, who))
                        if a == "update":
                            return self._send(200, sup.update(repo, cfg, b["id"], b, who))
                        if a == "transition":
                            return self._send(200, sup.transition(repo, cfg, b["id"], b["to"], b.get("comment", ""), who))
                        if a == "comment":
                            return self._send(200, sup.comment(repo, cfg, b["id"], b.get("text", ""), who))
                        if a == "escalate":
                            return self._send(200, sup.escalate(repo, cfg, b["id"], b.get("to", ""), b.get("comment", ""), who))
                        if a == "impact/save":
                            return self._send(200, sup.save_impact(repo, cfg, b["id"], who))
                        if a == "qa/evaluate":
                            return self._send(200, sup.evaluate_checklist(repo, cfg, b["id"], who))
                        if a == "qa/check":
                            return self._send(200, sup.set_check(repo, cfg, b["id"], int(b["idx"]), b.get("result", ""), b.get("comment", ""), who))
                        if a == "qa/findings":
                            return self._send(200, sup.findings_from_checklist(repo, cfg, b["id"], who))
                        if a == "from-test":
                            return self._send(200, sup.problem_from_test(repo, cfg, b["session"], b["tc"], who, b))
                        if a == "cr-from-pr":
                            return self._send(200, sup.cr_from_problem(repo, cfg, b["id"], who))
                        return self._send(404, {"error": "not found"})
                    if path == "/api/tests/session":
                        return self._send(200, testruns.create_session(repo, cfg, b, who))
                    if path == "/api/tests/session/update":
                        return self._send(200, testruns.update_session(repo, cfg, b["id"], b, who))
                    if path == "/api/tests/record":
                        return self._send(200, testruns.record(repo, cfg, b["session"], b, who))
                    if path == "/api/evidence/delete":
                        return self._send(200, testruns.delete_evidence(repo, int(b["id"]), who))
                    if path == "/api/compliance/set":
                        return self._send(200, compliance.set_rows(repo, cfg, b.get("ids") or [], b.get("values") or {}, user))
                    if path == "/api/table/bulk":
                        return self._send(200, workproducts.bulk_set(repo, cfg, b["stage"], b.get("ids") or [], b["key"], b.get("value"),
                                                                     user, bool(b.get("only_empty", True))))
                    if path == "/api/reuse/apply":
                        src = b.get("project", "")
                        if not ws.exists(src) or ws.path(src) == root:
                            raise ValueError("비교할 다른 프로젝트를 고르세요")
                        other = Repo(ws.path(src))
                        try:
                            return self._send(200, reuse.apply(repo, cfg, other, src, ws.info(src)["name"], b.get("ids") or [],
                                                               b.get("scope", "req"), user or "reuse"))
                        finally:
                            other.con.close()
                    if path == "/api/table/cell":
                        return self._send(200, workproducts.set_cell(repo, cfg, b["id"], b["key"], b.get("value"), user))
                    if path == "/api/wpcol":
                        return self._send(200, workproducts.add_column(repo, cfg, b["stage"], b.get("label", ""), b.get("type", "text"),
                                                                       b.get("options"), b.get("required", False), b.get("help", ""), user))
                    if path == "/api/wpcol/update":
                        return self._send(200, workproducts.update_column(repo, b["stage"], b["key"], b.get("label"), b.get("required"),
                                                                          b.get("options"), b.get("help")))
                    if path == "/api/wpcol/delete":
                        return self._send(200, workproducts.delete_column(repo, b["stage"], b["key"]))
                    if path == "/api/layout":
                        return self._send(200, {"moved": arch.set_layout(repo, b["positions"])})
                    if path == "/api/block":
                        return self._send(200, arch.create_block(repo, cfg, b["canvas"], b["title"], b.get("text", ""),
                                                                 b.get("domain", "GEN"), b.get("x", 40), b.get("y", 40), user=user))
                    if path == "/api/interface":
                        return self._send(200, arch.create_interface(repo, cfg, b["canvas"], b["from"], b["to"], b.get("name", ""),
                                                                     b.get("signal_class", "digital"), b.get("signals"), user=user))
                    if path == "/api/results":
                        return self._send(200, arch.ingest_results(repo, cfg, b, user=user or "ci"))
                    if path == "/api/arch/import":
                        return self._send(200, arch.import_arch(repo, cfg, b, user=user))
                    if path == "/api/sample/hw":
                        return self._send(200, arch.load_sample(repo, cfg, user=user))
                    if path == "/api/baseline":
                        return self._send(200, repo.create_baseline(b["name"], b.get("note", "")))
                return self._send(404, {"error": "not found"})
            except AuthError as e:
                return self._send(e.code, {"error": str(e)})
            except PermissionError as e:
                return self._send(403, {"error": str(e)})
            except gate.GateError as e:
                return self._send(409, {"error": str(e), "gate": {"id": e.item_id, "blockers": e.blockers}})
            except (KeyError, ValueError, json.JSONDecodeError) as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                return self._send(500, {"error": str(e)})

    return H


def _save_ai_settings(root: Path, b: dict) -> dict:
    """Provider / model / URL go to alm.json; the API key only to .alm/secrets.json (local, git-ignored)."""
    from .config import write_default_config
    from .llm import SECRETS
    p = write_default_config(root)
    data = json.loads(p.read_text(encoding="utf-8"))
    llm = data.setdefault("llm", {})
    prov = b.get("provider", llm.get("provider", "none"))
    if prov not in ("none", "anthropic", "openai_compatible"):
        raise ValueError("provider 는 none | anthropic | openai_compatible")
    llm["provider"] = prov
    for k in ("model", "base_url"):
        if k in b:
            llm[k] = str(b[k]).strip()
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    sec = root / SECRETS
    if b.get("clear_key") and sec.exists():
        sec.unlink()
    elif b.get("api_key"):
        sec.parent.mkdir(parents=True, exist_ok=True)
        sec.write_text(json.dumps({"api_key": str(b["api_key"]).strip()}), encoding="utf-8")
    return assistant.status(load_config(root))


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second process bind the same port silently, so an old server
    # keeps answering after a "restart". Refuse instead, so a stale server is noticed.
    allow_reuse_address = sys.platform != "win32"


def _stop_old_server(host: str, port: int) -> str:
    """If an ECU-ALM server already holds the port (typically started before an update), ask it to stop.
    Returns what happened, for the console."""
    import urllib.request
    base = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    try:
        with urllib.request.urlopen(base + "/api/version", timeout=2) as r:
            info = json.loads(r.read().decode() or "{}")
        if info.get("app") != "ecu-alm":
            return "other"
    except Exception:
        return "unknown"            # not ECU-ALM, or an ECU-ALM from before this check existed
    try:
        req = urllib.request.Request(base + "/api/shutdown", data=b"{}", method="POST",
                                     headers={"X-ECUALM": "1", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        return "refused"
    return "stopped"


def serve(root: Path, host: str = "127.0.0.1", port: int = 8765):
    httpd = None
    for attempt in range(2):
        try:
            httpd = _Server((host, port), make_handler(Path(root)))
            break
        except OSError as e:
            if attempt == 0:
                what = _stop_old_server(host, port)
                if what == "stopped":
                    print(f"포트 {port} 에서 실행 중이던 이전 ECU-ALM 서버를 종료하고 새로 시작합니다...")
                    for _ in range(20):
                        time.sleep(0.25)
                        try:
                            httpd = _Server((host, port), make_handler(Path(root)))
                            break
                        except OSError:
                            continue
                    if httpd:
                        break
            raise SystemExit(f"포트 {port} 를 열 수 없습니다 ({e}). 이미 ECU-ALM 서버가 떠 있으면 그 창(검은 명령 창)을 닫고 다시 실행하거나, "
                             f"--port 로 다른 포트를 쓰세요.")
    SERVER["httpd"] = httpd
    print(f"ECU-ALM web UI: http://{host}:{port}  (Ctrl+C 로 종료)")
    cfg = load_config(Path(root))
    if cfg.get("auth", {}).get("enabled", True):
        if not Auth(Repo(Path(root)), cfg).count():
            print("  로그인: 아직 계정이 없습니다. 이 PC의 브라우저에서 열어 첫 관리자 계정을 만드세요 (또는 ecualm user add).")
    else:
        print("  로그인: 꺼짐 (alm.json auth.enabled=false)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()                  # free the port at once for the server that replaces this one
