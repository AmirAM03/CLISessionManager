"""
DeepSeek Harness's on-disk layout, read from the code of DeepSeek Harness 0.2.1-rc.3 (the
@deepseek-ai/dsh-* runtime packages inside its app.asar).

  <home>/                                 $DSH_HOME, or ~/.dsh
    sessions/<project>/<session>/session.v4.jsonl.zstd
                                          one session: an append-only log of zstd frames,
                                          one JSON event per line. The first line is the
                                          header {"type":"session", id, createdAt (ms), cwd,
                                          parentSession (sub-agents), ...}. <project> is the
                                          cwd with \\ / : turned into "-", wrapped in "--";
                                          older format generations (session.jsonl,
                                          session.v1...) may sit beside the current one
    storages/workspace.json               the session list: workspaces (path, title, ordered
                                          sessionIds), their order, archivedSessionIds,
                                          pinnedSessionIds
    storages/session_projcache/sessions/<id>.json
                                          per-session cache (title, first prompt, turn
                                          outline, stats), rebuilt from the log when missing;
                                          <id>.json.bak.<stamp> are its set-aside copies
    attachments/v1/                       files shared by every session (content-addressed)

The session list is strict: the app does not start it when workspace.json is not plain
JSON (a UTF-8 byte-order mark is enough) or breaks an invariant (a session in two
workspaces, a path claimed twice, the order list and the table disagreeing). It is built
from the session headers once; afterwards a session only shows if a workspace lists it.
Sub-agent sessions are never listed; they show inside their parent. The app keeps the
list in memory and rewrites the file from it, so the list is only edited while the app
is closed. A session being written holds the named semaphore
Local\\dsh-session-lock-<sha256 of its lower-cased session.lock path>.
"""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone

from ..antigravity import profiles
from ..claudedesktop.procs import _image_paths

LOG_RE = re.compile(r"^session(?:\.v(\d+))?\.jsonl(\.zstd)?$")
APP_EXE = "deepseek harness.exe"
BOM = b"\xef\xbb\xbf"


def _frame_decoder():
    """A factory of one-frame zstd decoders (Python 3.14+, or the zstandard package)."""
    try:
        from compression.zstd import ZstdDecompressor
        return ZstdDecompressor
    except ImportError:
        pass
    try:
        import zstandard
        return lambda: zstandard.ZstdDecompressor().decompressobj()
    except ImportError:
        return None


FRAME = _frame_decoder()


def read_log(path, header_only=False):
    """A session log's text: every complete zstd frame in order (a frame cut short by a
    crash ends it). None when zstd cannot be decoded here."""
    with open(path, "rb") as fh:
        raw = fh.read(65536) if header_only else fh.read()
    if not path.endswith(".zstd"):
        return raw
    if FRAME is None:
        return None
    out, data = [], raw
    while data:
        d = FRAME()
        try:
            out.append(d.decompress(data))
        except Exception:                     # zstandard and compression.zstd raise their own errors
            break
        if not d.eof or (header_only and b"\n" in out[-1]):
            break
        data = d.unused_data
    return b"".join(out)


def read_header(path):
    data = read_log(path, header_only=True)
    if not data:
        return None
    try:
        h = json.loads(data.split(b"\n", 1)[0])
    except ValueError:
        return None
    return h if isinstance(h, dict) and h.get("type") == "session" and isinstance(h.get("id"), str) else None


def iter_events(path):
    for line in (read_log(path) or b"").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            yield r


def message_text(event):
    """Plain text of a user/message or assistant/message event."""
    d = event.get("data") or {}
    content = d.get("content") if "content" in d else (d.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def session_open(session_dir):
    """Is the session being written right now (its lock semaphore exists)?"""
    if os.name != "nt":
        return bool(profiles.holders(os.path.join(session_dir, "session.lock")))
    import ctypes
    lock = os.path.join(os.path.abspath(session_dir), "session.lock").lower()
    name = "Local\\dsh-session-lock-" + hashlib.sha256(lock.encode("utf-8")).hexdigest()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenSemaphoreW.restype = ctypes.c_void_p
    h = k32.OpenSemaphoreW(0x00100000, False, name)          # SYNCHRONIZE
    if h:
        k32.CloseHandle(ctypes.c_void_p(h))
    return bool(h)


def app_running():
    if os.name == "nt":
        return bool(_image_paths(APP_EXE))
    # shortcut: names guessed from the Windows build, check them when the app is first used on Linux or macOS
    return any(re.sub(r"[^a-z]", "", name.lower()) in ("dsh", "deepseekharness") for _, name, _ in profiles.processes())


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Registry:
    """storages/workspace.json. *problem* says why the app cannot read it ("" when fine);
    *doc* is None when it is missing or not JSON."""

    def __init__(self, path):
        self.path = path
        self.doc, self.problem, self.bom = None, "", False
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return                          # the app builds a new list from the session headers
        try:
            self.doc = json.loads(raw.decode("utf-8-sig"))
        except ValueError as e:             # UnicodeDecodeError is a ValueError
            self.problem = f"it is not valid JSON ({e})"
            return
        self.bom = raw.startswith(BOM)
        self.problem = _invariant_problem(self.doc) or ("it starts with a byte-order mark (BOM), which the app "
                                                         "cannot read" if self.bom else "")

    @property
    def usable(self):
        """Readable and consistent apart from a byte-order mark (which a save removes)."""
        return self.doc is not None and (not self.problem or self.bom and not _invariant_problem(self.doc))

    @property
    def workspaces(self):
        return self.doc["tables"]["workspaces"] if self.usable else {}     # a malformed list must not crash a scan

    @property
    def state(self):
        return self.doc["global"] if self.usable else {}

    def owner(self, sid):
        return next((wid for wid, w in self.workspaces.items() if sid in w.get("sessionIds", [])), None)

    def listed_ids(self):
        s = self.state
        return ({sid for w in self.workspaces.values() for sid in w.get("sessionIds", [])}
                | set(s.get("archivedSessionIds", [])) | set(s.get("pinnedSessionIds", [])))

    # -- changes (only while the app is closed) --
    def drop(self, ids):
        ids = set(ids)
        for w in self.workspaces.values():
            if ids & set(w["sessionIds"]):
                w["sessionIds"] = [s for s in w["sessionIds"] if s not in ids]
                w["updatedAt"] = iso_now()
        for key in ("archivedSessionIds", "pinnedSessionIds"):
            if key in self.state:
                self.state[key] = [s for s in self.state[key] if s not in ids]

    def attach(self, sid, cwd, after=None):
        """List *sid* in the workspace of *cwd* (right after *after* when it is still listed there,
        else first), creating that workspace like the app does (path = the folder's real path,
        title = its name). Returns the workspace path."""
        path = os.path.realpath(cwd)
        wid = next((k for k, w in self.workspaces.items() if os.path.normcase(w["path"]) == os.path.normcase(path)),
                   None)
        if wid is None:
            wid = str(uuid.uuid4())
            now = iso_now()
            self.workspaces[wid] = {"path": path, "title": os.path.basename(path) or path, "sessionIds": [],
                                    "createdAt": now, "updatedAt": now}
            self.state["workspaceIds"].append(wid)
        w = self.workspaces[wid]
        if sid not in w["sessionIds"]:
            ids = w["sessionIds"]
            ids.insert(ids.index(after) + 1 if after in ids else 0, sid)
            w["updatedAt"] = iso_now()
        return w["path"]

    def set_archived(self, sid, archived):
        s = self.state
        s["archivedSessionIds"] = [x for x in s.get("archivedSessionIds", []) if x != sid] + ([sid] if archived else [])
        if archived:                         # archiving drops the pin, as in the app
            s["pinnedSessionIds"] = [x for x in s.get("pinnedSessionIds", []) if x != sid]

    def set_pinned(self, sid):
        s = self.state
        s["pinnedSessionIds"] = [sid] + [x for x in s.get("pinnedSessionIds", []) if x != sid]

    def save(self):
        """Write the list exactly as the app does: JSON.stringify(doc, null, 2) + newline,
        UTF-8 without a byte-order mark, through a temporary file."""
        problem = _invariant_problem(self.doc)
        if problem:
            raise ValueError(f"refusing to write an inconsistent session list: {problem}")
        tmp = self.path + ".clisessionmanager.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(self.doc, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)
        self.problem, self.bom = "", False


def _invariant_problem(doc):
    """Why the app's start-up checks would reject *doc* ("" when they pass)."""
    if not isinstance(doc, dict):
        return "it is not a JSON object"
    unit = doc.get("unit")
    if not isinstance(unit, dict) or unit.get("name") != "workspace" or unit.get("version") != 2:
        return "its unit header is not workspace version 2"
    tables, state = doc.get("tables"), doc.get("global")
    if not isinstance(tables, dict) or not isinstance(tables.get("workspaces", {}), dict) or not isinstance(state, dict):
        return "its tables or global state are malformed"
    ws = tables.get("workspaces", {})
    order = state.get("workspaceIds")
    if not isinstance(order, list) or len(order) != len(set(order)):
        return "the workspace order repeats a workspace"
    if any(w not in ws for w in order):
        return "the workspace order names a workspace that does not exist"
    if state.get("initialized") and len(order) != len(ws):
        return "a workspace is missing from the workspace order"
    paths, owned = set(), set()
    for w in ws.values():
        if not isinstance(w, dict) or not isinstance(w.get("sessionIds"), list) or not isinstance(w.get("path"), str):
            return "a workspace record is malformed"
        if w["path"] in paths:
            return f"two workspaces claim {w['path']}"
        paths.add(w["path"])
        if owned & set(w["sessionIds"]) or len(w["sessionIds"]) != len(set(w["sessionIds"])):
            return "a session is listed twice"
        owned |= set(w["sessionIds"])
    return ""


class Store:
    def __init__(self, root=None):
        env = (os.environ.get("DSH_HOME") or "").strip()
        self.root = root or (os.path.abspath(os.path.expanduser(env)) if env else os.path.join(profiles.home(), ".dsh"))

    @property
    def sessions(self):
        return os.path.join(self.root, "sessions")

    @property
    def registry_file(self):
        return os.path.join(self.root, "storages", "workspace.json")

    @property
    def cache_dir(self):
        return os.path.join(self.root, "storages", "session_projcache", "sessions")

    @property
    def exists(self):
        return os.path.isdir(self.sessions) or os.path.isfile(self.registry_file)

    def session_dirs(self):
        """[(session folder, its newest log or "")] of every session folder."""
        out = []
        try:
            projects = [e.path for e in os.scandir(self.sessions) if e.is_dir()]
        except OSError:
            return out
        for p in projects:
            try:
                dirs = [e.path for e in os.scandir(p) if e.is_dir()]
            except OSError:
                continue
            for d in dirs:
                out.append((d, newest_log(d)))
        return out

    def cache_files(self, sid):
        base = os.path.join(self.cache_dir, sid + ".json")
        try:
            baks = [os.path.join(self.cache_dir, n) for n in os.listdir(self.cache_dir)
                    if n.startswith(sid + ".json.bak.")]
        except OSError:
            baks = []
        return [base] + baks

    def cache(self, sid):
        """The cached rows of a session ({} when there is no cache)."""
        try:
            with open(os.path.join(self.cache_dir, sid + ".json"), encoding="utf-8") as fh:
                rows = (json.load(fh).get("record") or {}).get("rows") or {}
        except (OSError, ValueError, AttributeError):
            return {}
        return {k: (v or {}).get("val") for k, v in rows.items() if isinstance(v, dict)}


def newest_log(folder):
    """The current-generation log in a session folder (highest vN), or ""."""
    best, best_v = "", -1
    try:
        names = os.listdir(folder)
    except OSError:
        return ""
    for n in names:
        m = LOG_RE.match(n)
        if m and int(m.group(1) or 0) > best_v:
            best, best_v = os.path.join(folder, n), int(m.group(1) or 0)
    return best
