"""
System-wide discovery of agent sessions outside the places the tools look.

Walks the given roots (default: the user's home folder plus every other fixed drive)
and records:

  * data folders  - any folder laid out like an Antigravity data dir (``conversations/``
                    with <uuid>.db|.pb, or ``brain/<uuid>/``) or like a Claude Code config
                    folder (``projects/<project>/<uuid>.jsonl``): the live ones of each
                    installed tool, and stray copies (old backups, moved profiles...)
  * archives      - CLISessionManager backups (*.agcm) and archives of the pre-2.0 tool
                    (<uuid>_global_backup.zip)

The result is saved to %LOCALAPPDATA%\\clisessionmanager\\discovery.json so later commands can tell
where else a session exists without walking the disks again.
"""

import json
import os
import re
import string
import time
from datetime import datetime, timezone

from .antigravity import profiles

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_RE = re.compile(f"^{UUID}$")
ARCHIVE_RE = re.compile(f"({UUID}|ses_[0-9A-Za-z]+)(?:\\.agcm|_global_backup\\.zip)$")

SKIP_DIRS = {"node_modules", ".git", "$recycle.bin", "system volume information", "windows",
             "program files", "program files (x86)", "programdata", "__pycache__", ".venv", "venv",
             "site-packages", "winsxs", "$windows.~bt", "$windows.~ws", "recovery", "msocache"}


def index_path():
    return os.path.join(profiles.state_dir(), "discovery.json")


def default_roots():
    roots = [profiles.home()]
    if os.name == "nt":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        sysdrive = (os.environ.get("SystemDrive") or "C:").upper()
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask & (1 << i):
                continue
            root = f"{letter}:\\"
            if ctypes.windll.kernel32.GetDriveTypeW(root) == 3 and f"{letter}:" != sysdrive:
                roots.append(root)
    return roots


def _ids_in(path, files_only_ext=None):
    out = set()
    try:
        for name in os.listdir(path):
            stem = name.split(".", 1)[0]
            if UUID_RE.match(stem) and (files_only_ext is None or name.endswith(files_only_ext)):
                out.add(stem)
    except OSError:
        pass
    return out


def _data_dir_ids(path):
    stores = _ids_in(os.path.join(path, "conversations"), (".db", ".pb"))
    brain = _ids_in(os.path.join(path, "brain"))
    return stores, brain


def _claude_ids(path):
    """Session ids of a Claude Code config folder (projects/<project>/<uuid>.jsonl)."""
    out = set()
    try:
        folders = [e.path for e in os.scandir(os.path.join(path, "projects")) if e.is_dir()]
    except OSError:
        return out
    for f in folders:
        out |= _ids_in(f, ".jsonl")
    return out


def _tool_keys():
    from . import registry
    return {p.key for p in registry.PROVIDERS}


def _guess_tool(path, names):
    """Which product a stray data folder most likely came from."""
    if "jetbox_summaries_proto.pb" in names or "history.jsonl" in names:
        return "agy"
    if "agyhub_summaries_proto.pb" in names:
        return "legacy"
    base = os.path.basename(os.path.normpath(path)).lower()
    for p in profiles.ALL:
        if base == p.app_data_dir:
            return p.key
    return None


def _archive_entry(e):
    m = ARCHIVE_RE.search(e.name)
    if not m:
        return None
    return {"kind": "archive", "path": e.path, "tool": None, "stores": [m.group(1)], "brain_only": [],
            "size": e.stat(follow_symlinks=False).st_size}


def _known(path):
    from .claudecode.store import Store
    here = os.path.normcase(os.path.abspath(path))
    for p in profiles.ALL:
        if os.path.normcase(os.path.abspath(p.data_dir)) == here:
            return p.key
    if os.path.normcase(os.path.abspath(Store().root)) == here:
        return "claude"
    return None


def scan(roots=None, progress=None):
    """Walk *roots*; returns the discovery document (also saved to index_path())."""
    roots = roots or default_roots()
    started = time.time()
    locations = []
    seen = set()
    dirs_walked = 0
    for root in roots:
        stack = [root]
        while stack:
            d = stack.pop()
            key = os.path.normcase(os.path.abspath(d))
            if key in seen:
                continue
            seen.add(key)
            dirs_walked += 1
            if progress and dirs_walked % 500 == 0:
                progress(d, dirs_walked)
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            names = {e.name for e in entries}
            is_data = False
            if "conversations" in names or "brain" in names:
                stores, brain = _data_dir_ids(d)
                if stores or brain:
                    is_data = True
                    known = _known(d)
                    locations.append({"kind": "data", "path": d, "tool": known,
                                      "guess": known or _guess_tool(d, names),
                                      "stores": sorted(stores), "brain_only": sorted(brain - stores)})
            if "projects" in {n.lower() for n in names} and not is_data:
                ids = _claude_ids(d)
                if ids:
                    is_data = True
                    known = _known(d)
                    locations.append({"kind": "data", "path": d, "tool": known, "guess": "claude",
                                      "stores": sorted(ids), "brain_only": []})
            for e in entries:
                try:
                    if e.is_dir(follow_symlinks=False):
                        # a data folder's own sub-folders are not walked
                        if not is_data and e.name.lower() not in SKIP_DIRS:
                            stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        a = _archive_entry(e)
                        if a:
                            locations.append(a)
                except OSError:
                    continue
    keys = _tool_keys()
    for loc in locations:
        if loc["kind"] == "archive":
            parent = os.path.basename(os.path.dirname(loc["path"]))
            loc["tool"] = parent if parent in keys else None
    doc = {
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "seconds": round(time.time() - started, 1),
        "roots": roots,
        "folders_walked": dirs_walked,
        "locations": locations,
    }
    save(doc)
    return doc


def save(doc):
    path = index_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, path)


def load():
    try:
        with open(index_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def copies(doc):
    """id -> [location dicts] for every place a session was found."""
    out = {}
    for loc in (doc or {}).get("locations", []):
        for cid in loc["stores"] + loc["brain_only"]:
            out.setdefault(cid, []).append(loc)
    return out
