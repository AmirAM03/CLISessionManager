"""
OpenCode's on-disk layout, read from the code of OpenCode 2.6.4 and checked against the
running program (tests/test_opencode_live.py).

  <data>/                             $XDG_DATA_HOME/opencode, or ~/.local/share/opencode (Windows too)
    opencode.db                       every session of every project, in one SQLite (WAL) database;
                                      $OPENCODE_DB names another file
      session_v2                      one row per session: project, folder, title, cost, parent_id (sub-agents),
                                      time_archived, time_busy / time_idle, time_suspended
      session_message, session_part   the conversation; rows go with their session (ON DELETE CASCADE)
      event_sequence, event           per-session event counter (aggregate_id = session id); no foreign key
      instruction_state               names its system-prompt texts by hash, stored once in instruction_blob
      session_inbox, job, automation  work that is queued or scheduled
    shell/<project>/sh_<id>.out       full output of shell commands; a conversation names the ones it cut short
    tool-output/tool_<id>             the same for other tools (OpenCode deletes them after 7 days)
  <state>/                            $XDG_STATE_HOME/opencode, or ~/.local/state/opencode
    service.json                      the background server: url, pid, password
    session.json                      pinned session ids
    latest/tui/tabs.json              open tabs per folder
    prompt-history.jsonl              the last 50 prompts, without session ids

When a server starts, it resumes by itself every session with time_suspended set, every inbox
message with wake_on_restart, and unfinished jobs; active automations fire when due.
OpenCode 1.x kept sessions in a table called "session"; 2.x migrates it at its first start.
"""

import base64
import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request

from ..antigravity import profiles
from ..claudedesktop.procs import _image_paths

OUTPUT_RE = re.compile(r"\b(?:sh|tool)_[0-9A-Za-z]{20,40}\b")


class ServerError(OSError):
    """The running OpenCode server refused or did not answer."""


class Server:
    """OpenCode's background server, the owner of the sessions while it runs."""

    def __init__(self, url, pid, password):
        self.url, self.pid = url.rstrip("/"), pid
        self._auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()

    def call(self, method, path, body=None, timeout=60):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": self._auth, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never through a proxy
        try:
            with opener.open(req, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise ServerError(f"OpenCode answered {e.code}: {e.read()[:300].decode('utf-8', 'replace')}") from None
        except (OSError, ValueError) as e:
            raise ServerError(f"OpenCode's server did not answer: {e}") from None

    def active(self):
        """Ids of the sessions whose agent is working right now in this server."""
        return set((self.call("GET", "/api/session/active", timeout=10) or {}).get("data") or {})


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


class Store:
    def __init__(self, data=None, state=None):
        home = os.path.expanduser("~")
        self.root = data or os.path.join(
            os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "opencode")
        self.state = state or os.path.join(
            os.environ.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state"), "opencode")
        self.db = os.path.join(self.root, (None if data else os.environ.get("OPENCODE_DB")) or "opencode.db")

    @property
    def exists(self):
        return os.path.isfile(self.db)

    def _uri(self, mode):
        return "file:" + urllib.parse.quote(os.path.abspath(self.db).replace("\\", "/"), safe="/:") + "?mode=" + mode

    def read_uri(self):
        """Reads without leaving a trace: with no -wal there is nothing pending, and opening the
        database as immutable keeps SQLite from creating -wal and -shm files."""
        return self._uri("ro") + ("" if os.path.exists(self.db + "-wal") else "&immutable=1")

    def read(self):
        con = sqlite3.connect(self.read_uri(), uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    def write(self):
        """A connection for one change; the caller commits."""
        con = sqlite3.connect(self._uri("rw"), uri=True, timeout=15, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    # -- processes -------------------------------------------------------------------
    def server(self):
        """The running background server, or None."""
        info = _read_json(os.path.join(self.state, "service.json"))
        if not isinstance(info, dict) or not info.get("password"):
            return None
        url = urllib.parse.urlsplit(str(info.get("url")))
        if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1"):
            return None                                     # the password only ever goes to this machine
        s = Server(info["url"], info.get("pid"), info["password"])
        try:
            return s if (s.call("GET", "/api/info", timeout=5) or {}).get("pid") == s.pid else None
        except ServerError:
            return None

    def users(self):
        """Process ids that have the database open (on Windows: of every OpenCode process)."""
        if os.name == "nt":
            return {pid for pid, _ in _image_paths("opencode.exe")}
        return profiles.holders(self.db)

    # -- files a conversation names ----------------------------------------------------
    def output_files(self, names):
        """rel path -> full path of the shell / tool outputs called *names* that still exist."""
        out = {}
        if not names:
            return out
        for top in ("shell", "tool-output"):
            for dirpath, _, files in os.walk(os.path.join(self.root, top)):
                for f in files:
                    if f.split(".")[0] in names:
                        p = os.path.join(dirpath, f)
                        out[os.path.relpath(p, self.root).replace(os.sep, "/")] = p
        return out

    # -- tabs and pins -------------------------------------------------------------------
    def _ui_files(self):
        return [os.path.join(self.state, "session.json"), os.path.join(self.state, "latest", "tui", "tabs.json")]

    def ui_ids(self):
        """Session ids that tabs and pins refer to."""
        out = set()
        for p in self._ui_files():
            out |= set(re.findall(r'"(ses_[0-9A-Za-z]+)"', json.dumps(_read_json(p))))
        return out

    def forget(self, ids):
        """Drop *ids* from the tabs and pins (only while no OpenCode runs: it keeps them in memory)."""
        def prune(v):
            if isinstance(v, dict):
                return {k: prune(x) for k, x in v.items() if k not in ids}
            if isinstance(v, list):
                return [prune(x) for x in v
                        if not (x in ids if isinstance(x, str) else isinstance(x, dict) and x.get("sessionID") in ids)]
            return v
        changed = 0
        for p in self._ui_files():
            doc = _read_json(p)
            new = prune(doc)
            if new != doc:
                tmp = p + ".clisessionmanager-tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(new, fh, indent=2, ensure_ascii=False)
                os.replace(tmp, p)
                changed += 1
        return changed
