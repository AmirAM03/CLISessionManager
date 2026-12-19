"""
Local web server for the CLISessionManager interface.

Binds to 127.0.0.1 only. Every API call must carry the per-launch token (sent by the
page in the ``X-CLISessionManager-Token`` header, which other web sites cannot add), and the
``Host`` header must name this server, which defeats DNS-rebinding attacks.

    python -m clisessionmanager [--port 8765] [--no-browser] [--backup-root DIR]
"""

import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import __version__
from ..antigravity import profiles
from .service import ApiError, Service

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DEFAULT_PORT = 8765
MAX_BODY = 1 << 20


def instance_path():
    return os.path.join(profiles.state_dir(), "server.json")


class Handler(BaseHTTPRequestHandler):
    server_version = f"clisessionmanager/{__version__}"
    routes = []                           # (method, regex, function name)

    # -- plumbing ------------------------------------------------------------------
    def log_message(self, format, *args):
        pass

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ApiError("request too large", 413)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            raise ApiError("invalid JSON")

    def _dispatch(self, method):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        url = urllib.parse.urlsplit(self.path)
        if not url.path.startswith("/api/"):
            if method != "GET":
                return self._send(405, {"error": "method not allowed"})
            return self._static(url.path)
        if not secrets.compare_digest(self.headers.get("X-CLISessionManager-Token", ""), self.server.token):
            return self._send(403, {"error": "missing or wrong token; reload the page"})
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            return self._send(403, {"error": "cross-origin request refused"})
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        for m, rx, name in self.routes:
            match = rx.fullmatch(url.path)
            if m == method and match:
                try:
                    body = self._body() if method == "POST" else {}
                    out = getattr(self, name)(*[urllib.parse.unquote(g) for g in match.groups()],
                                              query=query, body=body)
                    return self._send(200, out)
                except ApiError as e:
                    return self._send(e.status, {"error": str(e)})
                except Exception as e:
                    import traceback
                    traceback.print_exc()
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"error": "not found"})

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _static(self, path):
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as fh:
                html = fh.read().replace("{{TOKEN}}", self.server.token).replace("{{VERSION}}", __version__)
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                              {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                                          "style-src 'self'; script-src 'self'; "
                                                          "frame-ancestors 'none'"})
        rel = path.lstrip("/")
        full = os.path.normpath(os.path.join(STATIC, rel))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as fh:
            return self._send(200, fh.read(), ctype)

    # -- API -------------------------------------------------------------------------
    @property
    def svc(self):
        return self.server.service

    def api_ping(self, query, body):
        return {"app": "clisessionmanager", "version": __version__}

    def api_overview(self, query, body):
        return self.svc.overview(refresh=query.get("refresh") == "1")

    def api_tool(self, key, query, body):
        return self.svc.tool_info(self.svc.provider(key), refresh=query.get("refresh") == "1")

    def api_sessions(self, key, query, body):
        return self.svc.sessions(key, refresh=query.get("refresh") == "1")

    def api_session(self, key, cid, query, body):
        return self.svc.session(key, cid)

    def api_discovery(self, query, body):
        return self.svc.discovery_report()

    def api_backups(self, query, body):
        return self.svc.backups()

    def api_browse(self, query, body):
        return self.svc.browse(query.get("path"))

    def api_jobs(self, query, body):
        return {"jobs": self.svc.jobs()}

    def api_job(self, jid, query, body):
        return self.svc.job(jid)

    def api_op(self, name, query, body):
        return self.svc.run_op(name, body)

    def api_reveal(self, query, body):
        return self.svc.reveal(body.get("path", ""))

    def api_settings(self, query, body):
        if "backup_root" in body:
            self.svc.set_backup_root(body["backup_root"])
        return {"backup_root": self.svc.backup_root}

    def api_quit(self, query, body):
        threading.Thread(target=self.server.shutdown, daemon=True).start()
        return {"ok": True}


def _route(method, pattern, name):
    Handler.routes.append((method, re.compile(pattern), name))


_route("GET", r"/api/ping", "api_ping")
_route("GET", r"/api/overview", "api_overview")
_route("GET", r"/api/tools/([\w-]+)", "api_tool")
_route("GET", r"/api/tools/([\w-]+)/sessions", "api_sessions")
_route("GET", r"/api/tools/([\w-]+)/sessions/([\w.~-]+)", "api_session")
_route("GET", r"/api/discovery", "api_discovery")
_route("GET", r"/api/backups", "api_backups")
_route("GET", r"/api/browse", "api_browse")
_route("GET", r"/api/jobs", "api_jobs")
_route("GET", r"/api/jobs/(\w+)", "api_job")
_route("POST", r"/api/ops/([\w-]+)", "api_op")
_route("POST", r"/api/reveal", "api_reveal")
_route("POST", r"/api/settings", "api_settings")
_route("POST", r"/api/quit", "api_quit")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port=DEFAULT_PORT, backup_root=None, token=None):
        try:
            super().__init__(("127.0.0.1", port), Handler)
        except OSError:
            super().__init__(("127.0.0.1", 0), Handler)       # port taken: any free one
        self.token = token or secrets.token_urlsafe(24)
        self.service = Service(backup_root)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/"


def _running_instance():
    """URL of a CLISessionManager server already running for this user, or None."""
    try:
        with open(instance_path(), encoding="utf-8") as fh:
            info = json.load(fh)
        req = urllib.request.Request(info["url"] + "api/ping", headers={"X-CLISessionManager-Token": info["token"]})
        with urllib.request.urlopen(req, timeout=1.5) as r:
            if json.load(r).get("app") == "clisessionmanager":
                return info["url"]
    except Exception:
        return None
    return None


def run(port=DEFAULT_PORT, open_browser=True, backup_root=None):
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    existing = _running_instance() if backup_root is None else None
    if existing:
        print(f"CLISessionManager is already running at {existing}")
        if open_browser:
            webbrowser.open(existing)
        return 0
    srv = Server(port, backup_root)
    os.makedirs(profiles.state_dir(), exist_ok=True)
    # the token lets a program use CLISessionManager, so only this user may read it
    with open(os.open(instance_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump({"url": srv.url, "token": srv.token, "pid": os.getpid()}, fh)
    print(f"CLISessionManager {__version__}")
    print(f"open {srv.url} in your browser — close this window or press Ctrl+C to quit")
    if open_browser:
        threading.Timer(0.3, webbrowser.open, (srv.url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            os.remove(instance_path())
        except OSError:
            pass
    print("stopped")
    return 0
