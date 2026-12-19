"""
DeepSeek Harness sessions: inventory and operations.

Rules that follow from how DeepSeek Harness works (see store.py):

* The session list (workspace.json) is only changed while the app is closed, and is
  always written the way the app writes it, keeping every key CLISessionManager does not know.
* A session being written (its lock is held) is never modified; backing it up is fine.
* A sub-agent session belongs to its parent: backing up or deleting the parent takes its
  sub-agents along.
* Attachments are shared by every session and are never touched.
"""

import hashlib
import json
import os
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import __version__
from ..antigravity import archive
from ..antigravity.ops import OpError, Result, default_backup_root
from ..claudecode import ops as cc_ops, store as cc
from . import store as st

_HEADERS, _PROMPTS = cc._Cache(), cc._Cache()        # one value per file each

KEY = "dsh"

# states
LISTED = "listed"           # in DeepSeek Harness's session list
ARCHIVED = "archived"       # in its archive
UNLISTED = "unlisted"       # on disk, but no workspace lists it, so the app never shows it
SUBAGENT = "sub-agent"      # a sub-agent run, shown inside its parent session
MISSING = "missing"         # the list names it, but its session folder is gone
UNREADABLE = "unreadable"   # a session folder whose log has no readable header
# flags
ACTIVE = "active"           # being written right now (its lock is held)
PINNED = "pinned"

ARCHIVE_ID = r"__([A-Za-z0-9._~-]+)\.agcm$"


@dataclass
class Session:
    id: str
    title: str = ""
    title_source: str = ""
    status: str = ""
    store: str = ""                  # "log" when the session's log exists
    folder: str = ""                 # its session folder
    log: str = ""
    header: dict = None
    cache: dict = field(default_factory=dict)
    step_count: int = 0
    created: datetime = None
    modified: datetime = None
    workspace: str = ""
    parent_id: str = ""
    children: list = field(default_factory=list)    # sub-agent session ids (direct)
    sizes: dict = field(default_factory=dict)
    flags: set = field(default_factory=set)
    prompts: list = field(default_factory=list)
    paths: dict = field(default_factory=dict)
    data_dir: str = ""
    in_live_sidebar: bool = None
    archived: bool = False
    pinned: bool = False

    @property
    def size(self):
        return sum(self.sizes.values())

    @property
    def short(self):
        return self.id.removeprefix("session-")[:8]


def _ms(value):
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc) if isinstance(value, (int, float)) and value > 0 else None


def _prompts(log):
    """[{time, text, slash}] of what the user typed, from the session log."""
    out = []
    for e in st.iter_events(log):
        if e.get("type") == "user/message" and ((e.get("data") or {}).get("source") or {}).get("kind") == "user":
            text = st.message_text(e).strip()
            if text:
                out.append({"time": _iso(_ms(e.get("time"))), "text": text, "slash": text.startswith("/")})
    return out


def item_depth(rel):
    """Archive items: sessions/<project>/<session> and storages/session_projcache/sessions/<file>."""
    return 3 if rel.startswith("sessions/") else 4


class Manager:
    def __init__(self, backup_root=None, store=None):
        self.store = store or st.Store()
        self.backup_root = backup_root or default_backup_root()
        self.app_running = st.app_running()
        self.registry = st.Registry(self.store.registry_file)

    @property
    def running(self):
        return self.app_running

    @property
    def mode(self):
        return "running" if self.app_running else "offline"

    # -- inventory -------------------------------------------------------------------
    def scan(self):
        self.registry = reg = st.Registry(self.store.registry_file)
        found = {}
        for folder, log in self.store.session_dirs():
            conv = self._from_folder(folder, log)
            found.setdefault(conv.id, conv)
        for c in found.values():
            if c.parent_id in found:
                found[c.parent_id].children.append(c.id)
        archived = set(reg.state.get("archivedSessionIds", []))
        pinned = set(reg.state.get("pinnedSessionIds", []))
        for c in found.values():
            c.archived, c.pinned = c.id in archived, c.id in pinned
            if c.pinned:
                c.flags.add(PINNED)
            if st.session_open(c.folder):
                c.flags.add(ACTIVE)
            if c.status:
                continue                                  # unreadable
            if c.parent_id:
                c.status = SUBAGENT
            elif reg.owner(c.id) is None:
                c.status = UNLISTED
            else:
                c.status = ARCHIVED if c.archived else LISTED
        for c in found.values():
            self._measure(c, found)
        for sid in reg.listed_ids() - set(found):
            found[sid] = self._missing(sid)
        return sorted(found.values(), key=lambda c: c.modified or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)

    def _from_folder(self, folder, log):
        h = _HEADERS.get(log, st.read_header) if log else None
        sid = h["id"] if h else os.path.basename(folder)
        conv = Session(id=sid, folder=folder, log=log, header=h, data_dir=self.store.root,
                       store="log" if log else "")
        conv.modified = cc.file_time(log or folder)
        if not h:
            conv.status = UNREADABLE
            conv.title, conv.title_source = f"(unreadable session {sid})", "none"
            return conv
        conv.workspace = h.get("cwd") or ""
        conv.parent_id = h.get("parentSession") or ""
        conv.created = _ms(h.get("createdAt"))
        conv.cache = c = self.store.cache(sid)
        conv.step_count = ((c.get("sessionStats") or {}).get("steps")) or 0
        conv.prompts = _PROMPTS.get(log, _prompts) if st.FRAME or not log.endswith(".zstd") else []
        first = ((c.get("titleInput") or {}).get("first") or {}).get("text") or \
            next((p["text"] for p in conv.prompts if not p["slash"]), "")
        if c.get("title"):
            conv.title, conv.title_source = cc_ops._first_line(c["title"]), "DeepSeek Harness"
        elif first:
            conv.title, conv.title_source = cc_ops._first_line(first), "first prompt"
        else:
            conv.title, conv.title_source = "(no prompt)", "none"
        return conv

    def _missing(self, sid):
        conv = Session(id=sid, status=MISSING, data_dir=self.store.root, cache=self.store.cache(sid))
        title = conv.cache.get("title") or ((conv.cache.get("titleInput") or {}).get("first") or {}).get("text")
        conv.title, conv.title_source = (cc_ops._first_line(title), "cache") if title else ("(gone)", "none")
        conv.archived = sid in self.registry.state.get("archivedSessionIds", [])
        wid = self.registry.owner(sid)
        conv.workspace = self.registry.workspaces[wid]["path"] if wid else ""
        conv.paths = {"cache": [p for p in self.store.cache_files(sid) if os.path.exists(p)]}
        conv.sizes = {"cache": sum(os.path.getsize(p) for p in conv.paths["cache"])}
        return conv

    def _measure(self, conv, found):
        conv.paths = {"session folder": [conv.folder], "cache": self.store.cache_files(conv.id), "sub-agents": []}
        todo = list(conv.children)
        while todo:                                   # sub-agents of sub-agents too
            child = found.get(todo.pop())
            if child:
                conv.paths["sub-agents"] += [child.folder] + self.store.cache_files(child.id)
                todo += child.children
        conv.sizes = {g: sum(cc_ops._size(p) for p in pl) for g, pl in conv.paths.items()}

    def find(self, cid):
        return next((c for c in self.scan() if c.id == cid), None)

    def subtree(self, conv):
        """conv and every sub-agent below it."""
        by = {c.id: c for c in self.scan()}
        out, todo = [], [conv.id]
        while todo:
            c = by.get(todo.pop())
            if c:
                out.append(c)
                todo += c.children
        return out

    # -- guards ------------------------------------------------------------------------
    def _refuse(self, conv, action):
        if self.app_running:
            return Result(False, conv.id, f"DeepSeek Harness is running; quit it (also from the tray) before you "
                                          f"{action} sessions — it keeps the session list in memory and would "
                                          "overwrite the change")
        if ACTIVE in conv.flags:
            return Result(False, conv.id, f"it is being written right now; stop it before you {action} it")
        return None

    def _need_registry(self):
        if not self.registry.usable:
            raise OpError(f"DeepSeek Harness cannot read its session list ({self.registry.problem}); "
                          "run Clean up first")

    # -- backup ------------------------------------------------------------------------
    def sources(self, conv):
        out = []
        for plist in conv.paths.values():
            for p in plist:
                for full in _files(p):
                    out.append((full, os.path.relpath(full, self.store.root).replace(os.sep, "/")))
        return out

    def fingerprint(self, conv):
        h = hashlib.sha256()
        for abs_path, rel in self.sources(conv):
            try:
                s = os.stat(abs_path)
            except OSError:
                continue
            h.update(f"{rel}|{s.st_size}|{s.st_mtime_ns}\n".encode())
        h.update(json.dumps(self._listing(conv), sort_keys=True).encode())
        return h.hexdigest()

    def _listing(self, conv):
        """Where the session list shows *conv*, so a restore can list it again."""
        wid = self.registry.owner(conv.id)
        w = self.registry.workspaces.get(wid) or {}
        ids = w.get("sessionIds") or []
        i = ids.index(conv.id) if conv.id in ids else 0
        return {"workspace": w.get("path"), "workspace_title": w.get("title"), "archived": conv.archived,
                "pinned": conv.pinned, "after": ids[i - 1] if i > 0 else None}

    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6, stable_name=True,
               progress=None):
        """One .agcm archive: the session's log, its cache and its sub-agents, plus where the
        list showed it."""
        out_dir = out_dir or os.path.join(self.backup_root, KEY)
        os.makedirs(out_dir, exist_ok=True)
        existing = archive.find_existing(out_dir, conv.id) if stable_name else None
        name = archive.archive_name(conv)
        target = os.path.join(out_dir, name if stable_name else f"{datetime.now():%Y%m%d-%H%M%S}_{name}")
        fp = self.fingerprint(conv)
        if incremental and existing:
            m = archive.read_manifest(existing)
            if m and m.get("fingerprint") == fp:
                return Result(True, conv.id, f"unchanged, kept {os.path.basename(existing)}", [existing])
        sources = self.sources(conv)
        if not sources:
            raise archive.ArchiveError(f"{conv.id}: nothing on disk to back up")
        manifest = archive.write_files(target, sources, {
            "format": archive.FORMAT, "version": archive.FORMAT_VERSION,
            "tool": f"CLISessionManager {__version__}",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source": {"profile": KEY, "product": "DeepSeek Harness", "data_dir": self.store.root,
                       "machine": socket.gethostname()},
            "conversation": {"id": conv.id, "title": conv.title, "store": conv.store, "status_at_backup": conv.status,
                             "step_count": conv.step_count, "created": _iso(conv.created),
                             "modified": _iso(conv.modified), "workspace": conv.workspace,
                             "parent_id": conv.parent_id, "sub_agents": len(conv.children)},
            "listing": self._listing(conv),
            "include_recordings": True,
            "fingerprint": fp,
        }, level, progress)
        if existing and os.path.abspath(existing) != os.path.abspath(target):
            os.remove(existing)
        return Result(True, conv.id, f"{len(manifest['files'])} files, {manifest['total_bytes']:,} bytes -> "
                                     f"{os.path.basename(target)}", [target])

    # -- restore -----------------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        if (manifest.get("source") or {}).get("profile") != KEY:
            raise OpError("not a DeepSeek Harness backup")
        cid = manifest["conversation"]["id"]
        if self.app_running:
            return Result(False, cid, "DeepSeek Harness is running; quit it (also from the tray) first")
        current = self.find(cid)
        details = []
        if current and current.store and not overwrite:
            details.append("session already on disk; files left untouched (choose 'replace existing' to overwrite)")
        else:
            if current and ACTIVE in current.flags:
                return Result(False, cid, "it is being written right now; stop it first")
            trash = os.path.join(self.backup_root, "_replaced", datetime.now().strftime("%Y%m%d-%H%M%S"))
            written = archive.extract(path, cc_ops._Root(self.store.root), manifest, overwrite=True, trash_dir=trash,
                                      item_depth=item_depth)
            details.append(f"restored {len(written)} item(s) into {self.store.root}")
            if os.path.isdir(trash) and os.listdir(trash):
                details.append(f"replaced items kept in {trash}")
        conv = self.find(cid)
        if conv is None:
            return Result(False, cid, "restored, but the session is not found afterwards", details)
        listing = manifest.get("listing") or {}
        if register and conv.status == UNLISTED and listing.get("workspace"):
            details += self._list(conv, listing)
            conv = self.find(cid) or conv
        return Result(True, cid, f"restored ({conv.status})", details)

    def _list(self, conv, listing):
        """Put an unlisted session back into the session list."""
        if self.registry.doc is None and not self.registry.problem:
            return ["listed by DeepSeek Harness itself when it builds its session list at its next start"]
        self._need_registry()
        cwd = conv.workspace
        if not cwd or not os.path.isdir(cwd):
            return [f"not listed: its project folder {cwd or '(none)'} no longer exists"]
        reg = self.registry
        where = reg.attach(conv.id, cwd, after=listing.get("after"))
        if listing.get("archived"):
            reg.set_archived(conv.id, True)
        elif listing.get("pinned"):
            reg.set_pinned(conv.id)
        reg.save()
        return [f"listed again under {where}" + (" (archived)" if listing.get("archived") else "")]

    # -- revive ------------------------------------------------------------------------
    def revive(self, conv):
        refused = self._refuse(conv, "revive")
        if refused:
            return refused
        if conv.status == ARCHIVED:
            self._need_registry()
            self.registry.set_archived(conv.id, False)
            self.registry.save()
            return Result(True, conv.id, "unarchived", ["it is back in its project's list the next time "
                                                        "DeepSeek Harness starts"])
        if conv.status == UNLISTED:
            details = self._list(conv, {})
            ok = details[0].startswith("listed")
            return Result(ok, conv.id, "listed" if ok else "not listed", details)
        return Result(False, conv.id, f"nothing to revive ({conv.status})")

    # -- delete ------------------------------------------------------------------------
    def delete_groups(self, targets):
        """Group selected descendants under their outermost selected ancestor."""
        selected = {conv.id: conv for conv in targets}
        parents = {conv.id: conv.parent_id for conv in self.scan()}
        groups = {}
        for conv in targets:
            root = conv.id
            parent = parents.get(root)
            while parent:
                if parent in selected:
                    root = parent
                parent = parents.get(parent)
            covered = groups.setdefault(root, [])
            if conv.id != root:
                covered.append(conv)
        return [(selected[root], covered) for root, covered in groups.items()]

    def delete(self, conv, backup_first=False):
        """Remove a session everywhere: its folder, its cache, its sub-agents and its place
        in the session list. No backup unless *backup_first*."""
        refused = self._refuse(conv, "delete")
        if refused:
            return refused
        tree = self.subtree(conv) if conv.folder else [conv]
        busy = [c.id for c in tree if ACTIVE in c.flags]
        if busy:
            return Result(False, conv.id, f"sub-agent {busy[0]} is being written right now; stop it first")
        if self.registry.listed_ids() & {c.id for c in tree}:
            self._need_registry()
        details = []
        if backup_first and conv.size:
            r = self.backup(conv, incremental=False, stable_name=False)
            details.append(f"backup written: {r.details[0]}")
        removed, leftovers = 0, []
        for plist in conv.paths.values():
            for p in plist:
                if os.path.lexists(p):
                    if archive.remove_path(p):
                        removed += 1
                    else:
                        leftovers.append(p)
        if removed:
            details.append(f"removed {removed} file/folder item(s)")
        if leftovers:
            details.append("could not remove (in use?): " + "; ".join(leftovers))
        ids = {c.id for c in tree}
        if self.registry.listed_ids() & ids:
            self.registry.drop(ids)
            self.registry.save()
            details.append("removed from the session list")
        if len(tree) > 1:
            details.append(f"with its {len(tree) - 1} sub-agent session(s)")
        details.append("attachments are shared by every session and are kept")
        hard = self.traces(conv.id, conv)
        details += [f"remaining: {t}" for t in hard] or ["verified: no trace left"]
        return Result(not hard, conv.id, "deleted" if not hard else "partially deleted", details)

    def traces(self, cid, conv=None):
        conv = conv or self.find(cid) or Session(id=cid)
        out = [f"file {p}" for pl in conv.paths.values() for p in pl if os.path.lexists(p)]
        if cid in st.Registry(self.store.registry_file).listed_ids():
            out.append("listed in storages\\workspace.json")
        return out

    # -- clean up: the session list itself ------------------------------------------------
    def stale_ids(self):
        on_disk = {c.id for c in self.scan() if c.status != MISSING}
        return self.registry.listed_ids() - on_disk

    def clean_stale(self):
        """Make the session list readable for the app again and drop sessions that are gone."""
        if self.app_running:
            return Result(False, "-", "DeepSeek Harness is running; quit it (also from the tray) and run Clean up again")
        reg = st.Registry(self.store.registry_file)
        if reg.doc is None and not reg.problem:
            return Result(True, "-", "no session list yet; DeepSeek Harness builds it at its next start")
        if not reg.usable:
            aside = f"{reg.path}.broken-{datetime.now():%Y%m%d-%H%M%S}"
            os.replace(reg.path, aside)
            return Result(True, "-", "set the unreadable session list aside; DeepSeek Harness rebuilds it from the "
                                     "sessions at its next start",
                          [f"why: {reg.problem}", f"kept as {aside}", "archived and pinned marks and custom project "
                                                                       "titles are rebuilt from scratch"])
        details = [f"fixed: {reg.problem}"] if reg.problem else []
        self.registry = reg
        gone = self.stale_ids()
        if gone:
            reg.drop(gone)
            details.append(f"dropped {len(gone)} session(s) whose files are gone: " + ", ".join(sorted(gone)))
        if not details:
            return Result(True, "-", "the session list is fine")
        reg.save()
        return Result(True, "-", "session list repaired", details)


def _files(path):
    if os.path.isfile(path):
        yield path
    elif os.path.isdir(path):
        for dirpath, dirnames, files in os.walk(path):
            dirnames.sort()
            for f in sorted(files):
                yield os.path.join(dirpath, f)


def _iso(dt):
    return dt.isoformat() if dt else None
