"""
Claude Code's on-disk layout, as written by Claude Code 2.1.x.

  <config>/                          ~/.claude, or $CLAUDE_CONFIG_DIR
    projects/<enc>/<id>.jsonl        the transcript: one JSON record per line, appended while
                                     the session runs. <enc> is the folder the session was
                                     started in, every character outside [A-Za-z0-9] turned
                                     into "-" (D:\\Projects\\my_app -> D--Projects-my-app)
    projects/<enc>/<id>/             sub-agent transcripts, large tool results, workflows
    projects/<enc>/memory/           the project's auto-memory (per project, not per session)
    file-history/<id>/               file snapshots behind /rewind
    session-env/<id>/                environment captured for the session
    uploads/<id>/, tasks/<id>/, image-cache/<id>/   files attached to / task lists of the session
    debug/<id>.txt, <id>.1.txt       debug log
    usage-data/{facets,session-meta}/<id>.json, startup-perf/<id>.{txt,json}   telemetry
    todos/<id>-agent-*.json          todo lists (older versions)
    plans/<slug>.md                  plan-mode plan; <slug> is recorded in the transcript
    history.jsonl                    every prompt typed into any session (shared, appended)
    sessions/<pid>.json              one file per running Claude Code process
    settings.json                    cleanupPeriodDays: transcripts not written to for that
                                     many days (default 30) are deleted when Claude Code starts
  %TEMP%/claude/<enc>/<id>/          the session's scratch folder

Nothing indexes sessions: /resume lists the transcripts in the folder that belongs to the
current directory, so a session is only offered from the folder it was started in. It also
leaves out sessions started by `claude -p` or the Agent SDK and background-daemon sessions
(entrypoint sdk-cli / sdk-ts / sdk-py, sessionKind daemon / daemon-worker).

When Claude Code itself moves a running session to another folder it moves the transcript
and appends {"type":"relocated","relocatedCwd":...}; the last such record is the session's
folder from then on. A job transcript Claude Code sets aside is renamed
<id>.orphaned-<ms>-<hex>.jsonl next to the original.
"""

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..antigravity import profiles

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
QUARANTINED_RE = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.orphaned-.+\.jsonl$")
DEFAULT_RETENTION = 30
SKIP_PREFIXES = ("<local-command", "<bash-stdout", "<bash-stderr", "<task-notification", "<system-reminder",
                 "Caveat:", "[Request interrupted")
CASE_INSENSITIVE = os.name == "nt"
MAX_NAME = 200                                            # longer folder names are cut and get a hash
HIDDEN_ENTRYPOINTS = {"sdk-cli", "sdk-ts", "sdk-py"}      # not listed by /resume
HIDDEN_KINDS = {"daemon", "daemon-worker"}
# files next to a transcript: remote tip, pre-compaction copy, pre-import copy, Claude Desktop's release marker
SIDECARS = (".ccr-tip.json", ".precompact.json", ".jsonl.pre-import", ".desktop-released.json")


def encode(path):
    """Folder name Claude Code uses for a project path. Mirrors its sanitizePath: every
    UTF-16 unit outside [A-Za-z0-9] becomes "-", and a name over 200 characters is cut to
    200 plus "-" and the base-36 Java string hash of the path."""
    name = re.sub(r"[^A-Za-z0-9]", lambda m: "--" if ord(m.group()) > 0xFFFF else "-", path)
    if len(name) <= MAX_NAME:
        return name
    units = path.encode("utf-16-le")
    h = 0
    for i in range(0, len(units), 2):
        h = (h * 31 + int.from_bytes(units[i:i + 2], "little")) & 0xFFFFFFFF
    h = abs(h - (1 << 32) if h >= 1 << 31 else h)
    digits = ""
    while True:
        h, r = divmod(h, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + digits
        if not h:
            break
    return f"{name[:MAX_NAME]}-{digits}"


def folder_matches(folder, path):
    """Does project folder *folder* belong to *path*? Like Claude Code, a cut long name
    also matches by its first 200 characters (older versions hashed differently)."""
    want = encode(path)
    if same_name(folder, want):
        return True
    return len(want) > MAX_NAME and same_name(folder[:MAX_NAME + 1], want[:MAX_NAME + 1])


def same_name(a, b):
    return a.lower() == b.lower() if CASE_INSENSITIVE else a == b


def parse_time(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def file_time(path):
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
    except OSError:
        return None


# --- transcripts --------------------------------------------------------------------

@dataclass
class Transcript:
    """What CLISessionManager needs from a transcript, read in one pass."""
    cwd: str = ""
    custom_title: str = ""
    ai_title: str = ""
    agent_name: str = ""
    summary: str = ""
    slug: str = ""
    version: str = ""
    git_branch: str = ""
    entrypoint: str = ""                             # what started it: cli, claude-vscode, sdk-py...
    session_kind: str = ""
    tag: str = ""
    relocated: bool = False                          # Claude Code moved it; cwd is the new folder
    session_ids: set = field(default_factory=set)
    prompts: list = field(default_factory=list)      # [{time, text, slash}]
    user_messages: int = 0
    assistant_messages: int = 0
    compactions: int = 0
    bad_lines: int = 0
    models: set = field(default_factory=set)
    cost: float = None
    created: datetime = None
    last: datetime = None

    @property
    def real_prompts(self):
        return [p for p in self.prompts if not p["slash"]]

    @property
    def hidden(self):
        """Left out of the /resume picker (scripted or background-daemon session)."""
        return self.entrypoint in HIDDEN_ENTRYPOINTS or self.session_kind in HIDDEN_KINDS

    @property
    def messages(self):
        return self.user_messages + self.assistant_messages


def prompt_of(rec):
    """(text, slash) of a user record the user typed, or None."""
    if rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isVisibleInTranscriptOnly"):
        return None
    msg = rec.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip():
        return None
    text = content.strip()
    if text.startswith("<command-name>"):
        name = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        cmd = (name.group(1).strip() if name else "").lstrip("/")
        return (f"/{cmd} {args.group(1).strip() if args else ''}".strip(), True)
    if text.startswith(SKIP_PREFIXES):
        return None
    if text.startswith("<bash-input>"):
        text = "!" + re.sub(r"</?bash-input>", "", text).strip()
    return (text, False)


def message_text(rec):
    """Plain text of a user/assistant record (prompts, replies, thinking excluded)."""
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            out.append(b.get("text", ""))
        elif b.get("type") == "tool_use":
            out.append(json.dumps(b.get("input", {}), ensure_ascii=False))
        elif b.get("type") == "tool_result":
            c = b.get("content")
            out.append(c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or []
                                                             if isinstance(x, dict)))
    return "\n".join(out)


def iter_records(path):
    """(record or None, raw line) for every line; None marks an unreadable line."""
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            if b"\x00" in raw:
                yield None, raw
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                yield None, raw
                continue
            yield (rec if isinstance(rec, dict) else None), raw


def read_transcript(path):
    t = Transcript()
    for rec, _raw in iter_records(path):
        if rec is None:
            t.bad_lines += 1
            continue
        kind = rec.get("type")
        if rec.get("sessionId"):
            t.session_ids.add(rec["sessionId"])
        if not t.cwd and rec.get("cwd"):
            t.cwd = rec["cwd"]
        ts = parse_time(rec.get("timestamp"))
        if ts:
            t.created = t.created or ts
            t.last = ts
        if kind == "custom-title":
            t.custom_title = rec.get("customTitle") or t.custom_title
        elif kind == "ai-title":
            t.ai_title = rec.get("aiTitle") or t.ai_title
        elif kind == "agent-name":
            t.agent_name = rec.get("agentName") or t.agent_name
        elif kind == "summary":
            t.summary = rec.get("summary") or t.summary
        elif kind == "tag":
            t.tag = rec.get("tag") or ""
        elif kind == "relocated" and rec.get("relocatedCwd"):
            t.cwd, t.relocated = rec["relocatedCwd"], True
        elif kind == "cost-state":
            t.cost = rec.get("totalCostUSD", t.cost)
        elif kind == "system" and rec.get("subtype") == "compact_boundary":
            t.compactions += 1
        elif kind in ("user", "assistant") and not rec.get("isSidechain"):
            t.slug = rec.get("slug") or t.slug
            t.version = rec.get("version") or t.version
            t.git_branch = rec.get("gitBranch") or t.git_branch
            t.entrypoint = t.entrypoint or rec.get("entrypoint") or ""
            t.session_kind = t.session_kind or rec.get("sessionKind") or ""
            if kind == "assistant":
                t.assistant_messages += 1
                model = (rec.get("message") or {}).get("model")
                if model and not model.startswith("<"):
                    t.models.add(model)
            else:
                p = prompt_of(rec)
                if p:
                    t.user_messages += 1
                    t.prompts.append({"time": rec.get("timestamp"), "text": p[0], "slash": p[1]})
    return t


class _Cache:
    """Parsed files keyed by path, valid while size and mtime are unchanged."""

    def __init__(self):
        self._d = {}
        self._lock = threading.Lock()

    def get(self, path, reader):
        st = os.stat(path)
        key = (st.st_size, st.st_mtime_ns)
        with self._lock:
            hit = self._d.get(path)
        if hit and hit[0] == key:
            return hit[1]
        value = reader(path)
        with self._lock:
            self._d[path] = (key, value)
        return value


_CACHE = _Cache()


# --- running sessions ---------------------------------------------------------------

def _windows_process_start(pid):
    """Creation time of *pid* as a FILETIME integer, or None if it is not running."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
            return 0
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        k32.CloseHandle(h)


def pid_alive(pid, proc_start=None):
    """Is *pid* still the process that registered itself (guards against pid reuse)?"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if os.name == "nt":
        start = _windows_process_start(pid)
        if start is None:
            return False
        if proc_start and start:
            try:
                return abs(int(proc_start) - start) < 10_000_000      # within a second
            except ValueError:
                return True
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --- the store ------------------------------------------------------------------------

class Store:
    def __init__(self, root=None, temp_root=None):
        self.root = root or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(profiles.home(), ".claude")
        self.temp_root = temp_root or os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(), "claude")

    # -- places --
    @property
    def projects(self):
        return os.path.join(self.root, "projects")

    @property
    def history_file(self):
        return os.path.join(self.root, "history.jsonl")

    @property
    def settings_file(self):
        return os.path.join(self.root, "settings.json")

    @property
    def config_file(self):
        """~/.claude.json (inside the config folder when $CLAUDE_CONFIG_DIR is set)."""
        inside = os.path.join(self.root, ".claude.json")
        if os.path.isfile(inside) or os.environ.get("CLAUDE_CONFIG_DIR"):
            return inside
        return os.path.join(os.path.dirname(self.root), ".claude.json")

    @property
    def exists(self):
        return os.path.isdir(self.projects) or os.path.isfile(self.history_file)

    def project_folders(self):
        """name -> path of every project folder."""
        try:
            return {e.name: e.path for e in os.scandir(self.projects) if e.is_dir()}
        except OSError:
            return {}

    def folder_for(self, path):
        """Existing project folder name for *path* (case-insensitive on Windows), or the
        name Claude Code would create."""
        want = encode(path)
        for name in self.project_folders():
            if same_name(name, want):
                return name
        return want

    def transcripts(self):
        """[(id, path, folder name)] of every main transcript."""
        out = []
        for name, folder in self.project_folders().items():
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for e in entries:
                if e.name.endswith(".jsonl") and UUID_RE.match(e.name[:-6]) and e.is_file():
                    out.append((e.name[:-6], e.path, name))
        return out

    def transcript(self, path):
        return _CACHE.get(path, read_transcript)

    def session_paths(self, cid, folder=None, slug=""):
        """group -> [paths] of everything that belongs to session *cid* (existing or not).
        *folder* is its project folder name; without it every project folder is searched."""
        folders = [folder] if folder else [n for n in self.project_folders()
                                           if os.path.exists(os.path.join(self.projects, n, cid + ".jsonl"))
                                           or os.path.isdir(os.path.join(self.projects, n, cid))]
        out = {"transcript": [], "session folder": [], "sidecars": [], "file-history": [], "session-env": [],
               "uploads": [], "tasks": [], "image-cache": [], "debug": [], "todos": [], "plan": [],
               "usage data": [], "scratchpad": []}
        for f in folders:
            out["transcript"].append(os.path.join(self.projects, f, cid + ".jsonl"))
            out["session folder"].append(os.path.join(self.projects, f, cid))
            out["sidecars"] += [os.path.join(self.projects, f, cid + ext) for ext in SIDECARS]
            # shortcut: set-aside copies are only looked for next to a transcript or session folder
            try:
                out["transcript"] += [os.path.join(self.projects, f, n) for n in os.listdir(os.path.join(self.projects, f))
                                      if n.startswith(cid + ".orphaned-") and QUARANTINED_RE.match(n)
                                      or n.startswith(cid + ".jsonl.superseded-")]   # full copy left by a relocation
            except OSError:
                pass
        for group in ("file-history", "session-env", "uploads", "tasks", "image-cache"):
            out[group].append(os.path.join(self.root, group, cid))
        out["debug"] += [os.path.join(self.root, "debug", cid + ".txt"), os.path.join(self.root, "debug", cid + ".1.txt")]
        out["usage data"] += [os.path.join(self.root, "usage-data", "facets", cid + ".json"),
                              os.path.join(self.root, "usage-data", "session-meta", cid + ".json"),
                              os.path.join(self.root, "startup-perf", cid + ".txt"),
                              os.path.join(self.root, "startup-perf", cid + ".json")]
        todos = os.path.join(self.root, "todos")
        try:
            out["todos"] += [os.path.join(todos, n) for n in os.listdir(todos) if n.startswith(cid)]
        except OSError:
            pass
        if slug:
            out["plan"].append(os.path.join(self.root, "plans", slug + ".md"))
        try:
            for d in os.listdir(self.temp_root):
                p = os.path.join(self.temp_root, d, cid)
                if os.path.isdir(p):
                    out["scratchpad"].append(p)
        except OSError:
            pass
        return out

    def leftover_ids(self):
        """Ids that own per-session files outside the transcripts."""
        out = set()
        for sub in ("file-history", "session-env", "uploads", "tasks", "image-cache"):
            try:
                out |= {n for n in os.listdir(os.path.join(self.root, sub)) if UUID_RE.match(n)}
            except OSError:
                pass
        for sub, cut in (("debug", ".txt"), ("todos", "-agent-")):
            try:
                out |= {n.split(cut)[0] for n in os.listdir(os.path.join(self.root, sub))
                        if UUID_RE.match(n.split(cut)[0])}
            except OSError:
                pass
        for name, folder in self.project_folders().items():
            try:
                out |= {e.name for e in os.scandir(folder) if e.is_dir() and UUID_RE.match(e.name)}
            except OSError:
                pass
        return out

    # -- history.jsonl --
    def history(self):
        """id -> [entries] (time, text, slash, workspace) in typing order."""
        if not os.path.isfile(self.history_file):
            return {}
        return _CACHE.get(self.history_file, _read_history)

    # -- running sessions --
    def running(self):
        """id -> registry entry of every session open in a running Claude Code process."""
        out = {}
        folder = os.path.join(self.root, "sessions")
        try:
            names = [n for n in os.listdir(folder) if n.endswith(".json")]
        except OSError:
            return out
        for n in names:
            try:
                with open(os.path.join(folder, n), encoding="utf-8") as fh:
                    info = json.load(fh)
            except (OSError, ValueError):
                continue
            if info.get("sessionId") and pid_alive(info.get("pid"), info.get("procStart")):
                out[info["sessionId"]] = info
        return out

    # -- settings --
    def retention_days(self):
        """(days, explicitly set) for cleanupPeriodDays."""
        try:
            with open(self.settings_file, encoding="utf-8") as fh:
                v = json.load(fh).get("cleanupPeriodDays")
            if isinstance(v, (int, float)) and v > 0:
                return int(v), True
        except (OSError, ValueError, AttributeError):
            pass
        return DEFAULT_RETENTION, False

    def known_projects(self):
        """Project paths Claude Code remembers in ~/.claude.json."""
        try:
            with open(self.config_file, encoding="utf-8") as fh:
                return [os.path.normpath(p) for p in (json.load(fh).get("projects") or {})]
        except (OSError, ValueError, AttributeError):
            return []


def _read_history(path):
    out = {}
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            cid = r.get("sessionId") if isinstance(r, dict) else None
            if not cid:
                continue
            text = r.get("display") or ""
            out.setdefault(cid, []).append({"time": r.get("timestamp"), "text": text,
                                            "slash": text.startswith("/"), "workspace": r.get("project") or ""})
    return out
