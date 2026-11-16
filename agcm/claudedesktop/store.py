"""
Claude Desktop's on-disk layout (Windows), read from the code of version 2.42304.

  <data>/                                    %APPDATA%\\Claude, or for the Microsoft Store app
                                             %LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude
    claude-code-sessions/<account>/<org>/    the Code tab
      local_<uuid>.json                      one record per session (compact JSON). Its
                                             cliSessionId (+ priorCliSessionIds) names the Claude
                                             Code transcript in ~/.claude/projects, where the
                                             Desktop-run CLI writes like the terminal one
                                             (entrypoint "claude-desktop")
      waiting-input/<id>.json, <id>/         unsent input
      imported-staging/<cli>.jsonl           imported transcript not resumed yet
      deleted_<id>                           tombstone: keeps a deleted transcript out of the list
      archived-sessions.idx                  hint for loading; rebuilt from the records
    local-agent-mode-sessions/<account>/<org>/   Cowork
      local_<uuid>.json                      one record per task (2-space JSON); the Dispatch
      agent/local_*.json                     orchestrator's records sit in agent/
      local_<uuid>/ or <first 8 hex>/        the task's folder: outputs/, uploads/, a whole
                                             Claude Code config in .claude/ (transcript in
                                             .claude/projects/<slug>/<cliSessionId>.jsonl),
                                             audit.jsonl. New tasks get the short name.
      scheduled-tasks.json, spaces.json...   account files, not sessions
    document-baselines/<sha256(id)[:32]>/    Cowork document baselines
    scratch-workspaces/<account>/<org>/...   working folder of Code sessions started without one
    vm_bundles/, claude-code-vm/             the Cowork VM and its CLI (never touched)

Desktop loads every record once at start, keeps them in memory, saves them from memory and
does not watch the folders: anything changed while it runs is overwritten. Records are
written to <file>.tmp and renamed over the original. Unknown keys must be kept.
"""

import glob
import hashlib
import json
import os
import re
from dataclasses import dataclass

from . import procs

ACCOUNT_RE = re.compile(r"^[0-9a-fA-F-]{8,36}$")
RECORD_RE = re.compile(r"^local_[A-Za-z0-9_-]+\.json$")
SHORT_RE = re.compile(r"^local_([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_RECORD = 10 * 1024 * 1024                 # Desktop skips larger records
CODE, COWORK = "code", "cowork"
HIDDEN_TYPES = {"agent", "dispatch_child", "radar"}   # Cowork sessions the app never lists


def roots():
    """Claude Desktop's data folders that exist (classic install, Microsoft Store install)."""
    out = []
    if os.environ.get("APPDATA"):
        out.append(os.path.join(os.environ["APPDATA"], "Claude"))
    if os.environ.get("LOCALAPPDATA"):
        out += sorted(glob.glob(os.path.join(os.environ["LOCALAPPDATA"], "Packages", "Claude_*", "LocalCache",
                                             "Roaming", "Claude")))
    return [r for r in out if os.path.isdir(os.path.join(r, "claude-code-sessions"))
            or os.path.isdir(os.path.join(r, "local-agent-mode-sessions"))]


@dataclass
class Record:
    kind: str            # CODE or COWORK
    path: str            # the record file
    data: dict           # None when it cannot be read (Desktop skips it)
    root: str            # Desktop's data folder
    account: str
    org: str

    @property
    def id(self):
        return os.path.basename(self.path)[:-5]

    @property
    def account_dir(self):
        return os.path.join(self.root, BASES[self.kind], self.account, self.org)

    @property
    def cli_ids(self):
        d = self.data or {}
        ids = [d.get("cliSessionId")] + list(d.get("priorCliSessionIds") or [])
        return [i for i in dict.fromkeys(ids) if isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9_-]+", i)]


BASES = {CODE: "claude-code-sessions", COWORK: "local-agent-mode-sessions"}


def read_record(path):
    try:
        if os.path.getsize(path) > MAX_RECORD:
            return None
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("sessionId"), str) else None


def write_record(rec, data):
    """Write *data* the way Desktop does: tmp file renamed over the record, compact JSON
    for the Code tab and 2-space JSON for Cowork."""
    text = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) if rec.kind == CODE
            else json.dumps(data, ensure_ascii=False, indent=2))
    tmp = rec.path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.replace(tmp, rec.path)


def _subdirs(path):
    try:
        return sorted(e.name for e in os.scandir(path) if e.is_dir() and ACCOUNT_RE.match(e.name))
    except OSError:
        return []


class Store:
    def __init__(self, root):
        self.root = root

    def account_dirs(self, kind):
        base = os.path.join(self.root, BASES[kind])
        return [(a, o, os.path.join(base, a, o)) for a in _subdirs(base) for o in _subdirs(os.path.join(base, a))]

    def records(self):
        out = []
        for kind in (CODE, COWORK):
            for account, org, d in self.account_dirs(kind):
                for folder in (d, os.path.join(d, "agent")) if kind == COWORK else (d,):
                    try:
                        names = sorted(n for n in os.listdir(folder) if RECORD_RE.match(n))
                    except OSError:
                        continue
                    for n in names:
                        p = os.path.join(folder, n)
                        out.append(Record(kind, p, read_record(p), self.root, account, org))
        return out

    # -- Cowork ------------------------------------------------------------------------
    @staticmethod
    def task_dir(rec):
        """The task folder: local_<uuid> if it exists, else the short <8 hex> one."""
        parent = os.path.dirname(rec.path)
        full = os.path.join(parent, rec.id)
        m = SHORT_RE.match(rec.id)
        if not os.path.isdir(full) and m and os.path.isdir(os.path.join(parent, m.group(1))):
            return os.path.join(parent, m.group(1))
        return full

    @staticmethod
    def task_transcript(task_dir, cli_id):
        """.claude/projects/<slug>/<cli>.jsonl inside a task folder ("session" slug first)."""
        base = os.path.join(task_dir, ".claude", "projects")
        first = os.path.join(base, "session", cli_id + ".jsonl")
        if os.path.isfile(first):
            return first
        for p in sorted(glob.glob(os.path.join(glob.escape(base), "*", glob.escape(cli_id) + ".jsonl"))):
            return p
        return None

    def baseline_dir(self, session_id):
        return os.path.join(self.root, "document-baselines", hashlib.sha256(session_id.encode()).hexdigest()[:32])

    def task_folders(self):
        """(account, org, folder) of every folder that holds a Cowork task's data."""
        out = []
        for account, org, d in self.account_dirs(COWORK):
            for parent in (d, os.path.join(d, "agent")):
                try:
                    entries = list(os.scandir(parent))
                except OSError:
                    continue
                for e in entries:
                    if e.is_dir() and (os.path.isdir(os.path.join(e.path, ".claude"))
                                       or os.path.isdir(os.path.join(e.path, "outputs"))):
                        out.append((account, org, e.path))
        return out

    # -- Code tab ------------------------------------------------------------------------
    @staticmethod
    def waiting_input(rec):
        d = os.path.join(rec.account_dir, "waiting-input")
        return [os.path.join(d, rec.id + ".json"), os.path.join(d, rec.id)]

    @staticmethod
    def tombstones(rec, ids):
        return [os.path.join(rec.account_dir, "deleted_" + i) for i in ids]


def running():
    return bool(procs.desktop_pids())
