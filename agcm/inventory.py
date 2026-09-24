"""
Builds the complete picture of every conversation in a profile by merging:
  * trajectory stores   conversations/<id>.db | <id>.pb   (the conversation itself)
  * sidebar index        what the IDE lists (offline copy, or live when IDE runs)
  * satellite data       brain/<id>/, browser_recordings/<id>/, annotations/<id>.pbtxt
"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import convdb, index as index_mod

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

VISIBLE = "visible"   # store on disk + listed in sidebar
HIDDEN = "hidden"     # store on disk, missing from sidebar -> revivable
GHOST = "ghost"       # listed in sidebar, store missing -> broken entry
ORPHAN = "orphan"     # only leftover brain/recording data


@dataclass
class Conversation:
    id: str
    title: str = ""
    title_source: str = ""
    status: str = ""
    store: str = ""                  # "db" | "pb" | ""
    in_index: bool = False
    in_live_sidebar: bool = None     # None when the IDE is not running
    step_count: int = 0
    created: datetime = None
    modified: datetime = None
    workspace: str = ""
    parent_id: str = ""
    archived: bool = False
    pinned: bool = False
    sizes: dict = field(default_factory=dict)
    meta: object = None              # convdb.ConvMeta when readable
    summary: object = None           # models.Summary from the index

    @property
    def size(self):
        return sum(self.sizes.values())

    @property
    def short(self):
        return self.id[:8]


def dir_size(path):
    total = 0
    stack = [path]
    while stack:
        p = stack.pop()
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def transcript_title(brain_dir):
    path = os.path.join(brain_dir, ".system_generated", "logs", "transcript.jsonl")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "USER_INPUT":
                    text = d.get("content", "")
                    m = re.search(r"<USER_REQUEST>(.*?)(</USER_REQUEST>|$)", text, re.S)
                    text = " ".join((m.group(1) if m else text).split())
                    return (text[:77] + "...") if len(text) > 80 else text
    except OSError:
        pass
    return ""


def discover_ids(profile):
    ids = set()
    for name in _listdir(profile.conversations_dir):
        stem = name.split(".", 1)[0]
        if UUID_RE.match(stem):
            ids.add(stem)
    for root in (profile.brain_dir, profile.recordings_dir):
        ids.update(n for n in _listdir(root) if UUID_RE.match(n))
    return ids


def _describe(profile, cid, idx_summary):
    c = Conversation(id=cid)
    paths = profile.per_conversation_paths(cid)
    db = paths["db"][0]
    pb = paths["pb"][0]
    if os.path.isfile(db):
        c.store = "db"
    elif os.path.isfile(pb):
        c.store = "pb"

    c.sizes = {
        "store": sum(_file_size(p) for p in paths["db"] + paths["pb"]),
        "brain": dir_size(paths["brain"][0]) if os.path.isdir(paths["brain"][0]) else 0,
        "recordings": dir_size(paths["recordings"][0]) if os.path.isdir(paths["recordings"][0]) else 0,
        "annotations": _file_size(paths["annotations"][0]),
    }

    if c.store == "db":
        try:
            c.meta = convdb.read_meta(db)
        except Exception:
            c.meta = None

    s = idx_summary
    c.summary = s
    if s is not None:
        c.title, c.title_source = s.display_title, "index"
        c.step_count = s.step_count
        c.created, c.modified = s.created, s.last_modified
        c.workspace = s.workspaces[0] if s.workspaces else ""
        c.parent_id = s.parent_id
        c.archived, c.pinned = s.annotations.archived, s.annotations.pinned
    if c.meta is not None:
        m = c.meta
        if not c.title and m.title:
            c.title, c.title_source = m.title, "db"
        # the store is the source of truth for progress made after the index was saved
        c.step_count = max(c.step_count, m.step_count)
        c.created = c.created or m.created
        if m.last_modified and (not c.modified or m.last_modified > c.modified):
            c.modified = m.last_modified
        c.workspace = c.workspace or (m.workspaces[0] if m.workspaces else "")
        c.parent_id = c.parent_id or m.parent_id
    if not c.title:
        t = transcript_title(paths["brain"][0])
        if t:
            c.title, c.title_source = t, "transcript"
    if not c.title:
        c.title = "(untitled)"
    if not c.modified:
        stamps = [os.path.getmtime(p) for p in paths["db"] + paths["pb"] + paths["brain"] if os.path.exists(p)]
        if stamps:
            c.modified = datetime.fromtimestamp(max(stamps), tz=timezone.utc)
    return c


def scan(profile, live_session=None, idx=None):
    """Return (conversations sorted newest first, index, live_sidebar_or_None)."""
    idx = idx or index_mod.open_index(profile)
    sidebar = None
    if live_session is not None:
        try:
            sidebar = live_session.sidebar()
        except Exception:
            sidebar = None

    listed = dict(idx.summaries)
    if sidebar is not None:
        # while the IDE runs, its in-memory sidebar is authoritative
        listed = dict(sidebar)

    ids = discover_ids(profile) | set(listed)
    with ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4) * 2)) as ex:
        convs = list(ex.map(lambda cid: _describe(profile, cid, listed.get(cid)), sorted(ids)))

    for c in convs:
        c.in_index = c.id in idx.summaries
        c.in_live_sidebar = (c.id in sidebar) if sidebar is not None else None
        shown = c.id in listed
        if c.store and shown:
            c.status = VISIBLE
        elif c.store:
            c.status = HIDDEN
        elif shown:
            c.status = GHOST
        else:
            c.status = ORPHAN

    epoch = datetime.fromtimestamp(0, tz=timezone.utc)
    convs.sort(key=lambda c: c.modified or epoch, reverse=True)
    return convs, idx, sidebar


def resolve(convs, token):
    """Match a user-supplied reference: list number (1-based), full id or unique prefix."""
    token = token.strip().lower()
    # "#12" or a short number is a list position; anything else is an id (prefix)
    if token.startswith("#") or (token.isdigit() and len(token) <= 4):
        n = int(token.lstrip("#"))
        if 1 <= n <= len(convs):
            return convs[n - 1]
        raise LookupError(f"no conversation #{n}")
    hits = [c for c in convs if c.id.startswith(token)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise LookupError(f"no conversation matches '{token}'")
    raise LookupError(f"'{token}' is ambiguous: " + ", ".join(c.short for c in hits))
