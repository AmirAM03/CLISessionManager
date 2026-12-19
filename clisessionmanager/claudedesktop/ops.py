"""
Claude Desktop sessions (Code tab and Cowork): inventory and operations.

Rules that follow from how Desktop works (see store.py):

* Nothing is changed while Claude Desktop runs: it holds every record in memory and would
  overwrite or recreate them. Reading and backing up are fine.
* A Code-tab session's conversation is a Claude Code transcript in ~/.claude; deleting the
  session removes it with every per-session Claude Code file, like Claude Code's own delete
  (history.jsonl waits while a Claude Code process runs).
* Records keep every key CLISessionManager does not know; unarchive flips the flags Desktop flips.
* Git worktrees are never removed (they may hold uncommitted work), and nothing on
  claude.ai (cloud copies) is touched.
"""

import hashlib
import json
import os
import shutil
import socket
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import __version__
from ..antigravity import archive
from ..antigravity.ops import OpError, Result, default_backup_root
from ..claudecode import ops as cc_ops, store as cc
from . import store as st

KEY = "desktop"

# states
LISTED = "listed"           # shown in Desktop (Code tab or Cowork) and opens
ARCHIVED = "archived"       # in Desktop's archive
BACKGROUND = "background"   # Cowork's own sessions (Dispatch, radar); never listed
UNSTARTED = "unstarted"     # record of a session that never ran a turn
LOST = "lost"               # listed, but its conversation is gone
UNREADABLE = "unreadable"   # record Desktop cannot read, so it skips it
ORPHAN = "orphan"           # Cowork task folder with no record
# flags
ACTIVE = "active"           # Desktop (or the session's Claude Code process) is running
STARRED = "starred"
CODE_TAB = "code"
COWORK_TAB = "cowork"
SCHEDULED = "scheduled"

ARCHIVE_ID = r"__((?:local|orphan)_[A-Za-z0-9_-]+)\.agcm$"


@dataclass
class Session:
    id: str
    kind: str = ""
    title: str = ""
    title_source: str = ""
    status: str = ""
    store: str = ""                  # "record" when a readable record exists
    record: st.Record = None
    info: cc.Transcript = None       # its Claude Code transcript, when found
    transcript: str = ""
    cli_folders: dict = field(default_factory=dict)   # cli id -> project folder in ~/.claude
    task_dir: str = ""
    step_count: int = 0
    created: datetime = None
    modified: datetime = None
    workspace: str = ""
    parent_id: str = ""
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
        return self.id.split("_", 1)[-1][:8]

    @property
    def data(self):
        return (self.record.data if self.record else None) or {}


def _ms(value):
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    return None


def _size(path):
    if os.path.isdir(path):
        from ..antigravity.inventory import dir_size
        return dir_size(path)
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def item_depth(rel):
    """Archive items under desktop/: a record or folder in an account folder (4 parts),
    one level deeper in agent/, waiting-input/, imported-staging/; document-baselines/<h>."""
    parts = rel.split("/")
    if parts[0] == "document-baselines":
        return 2
    return 5 if len(parts) > 4 and parts[3] in ("agent", "waiting-input", "imported-staging") else 4


class Manager:
    def __init__(self, backup_root=None, roots=None, cc_store=None):
        self.roots = st.roots() if roots is None else roots
        self.stores = [st.Store(r) for r in self.roots]
        self.backup_root = backup_root or default_backup_root()
        self.cc = cc_ops.Manager(self.backup_root, cc_store or cc.Store())
        self.app_running = st.running()

    # -- state -------------------------------------------------------------------------
    @property
    def running(self):
        return self.app_running

    @property
    def mode(self):
        return "running" if self.app_running else "offline"

    def scan(self):
        cc_index = {cid: (path, folder) for cid, path, folder in self.cc.store.transcripts()}
        live_cli = set(self.cc.live)
        out = []
        owned_dirs = set()
        for s in self.stores:
            recs = s.records()
            cwd_use = {}
            for r in recs:
                if r.data and r.kind == st.CODE and r.data.get("cwd"):
                    cwd_use[os.path.normcase(r.data["cwd"])] = cwd_use.get(os.path.normcase(r.data["cwd"]), 0) + 1
            task_owner = {}
            for r in recs:
                if r.kind == st.COWORK:
                    task_owner.setdefault(os.path.normcase(s.task_dir(r)), []).append(r.id)
            for r in recs:
                conv = self._from_record(s, r, cc_index, cwd_use, task_owner)
                if r.data and (live_cli & set(r.cli_ids)):
                    conv.flags.add(ACTIVE)
                if conv.task_dir:
                    owned_dirs.add(os.path.normcase(conv.task_dir))
                out.append(conv)
            for account, org, folder in s.task_folders():
                if os.path.normcase(folder) not in owned_dirs:
                    out.append(self._orphan(s, account, org, folder))
        if self.app_running:
            for c in out:
                c.flags.add(ACTIVE)
        return sorted(out, key=lambda c: c.modified or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    def _from_record(self, s, r, cc_index, cwd_use, task_owner):
        d = r.data or {}
        conv = Session(id=d.get("sessionId") or r.id, kind=r.kind, record=r, data_dir=s.root,
                       store="record" if r.data else "")
        conv.flags.add(CODE_TAB if r.kind == st.CODE else COWORK_TAB)
        paths = {"record": [r.path, r.path + ".tmp"]}
        if r.data is None:
            conv.status, conv.title, conv.title_source = UNREADABLE, f"(unreadable record {r.id})", "none"
            conv.modified = cc.file_time(r.path)
            conv.paths = paths
            conv.sizes = {"record": _size(r.path)}
            return conv
        conv.created, conv.modified = _ms(d.get("createdAt")), _ms(d.get("lastActivityAt"))
        conv.archived, conv.pinned = bool(d.get("isArchived")), bool(d.get("isStarred"))
        if conv.pinned:
            conv.flags.add(STARRED)
        if r.kind == st.CODE:
            conv.workspace = d.get("originCwd") or d.get("cwd") or ""
            paths["waiting input"] = s.waiting_input(r)
            staged = d.get("stagedTranscriptPath")
            for cli in r.cli_ids:
                hit = cc_index.get(cli)
                conv.cli_folders[cli] = hit[1] if hit else None
                if hit and not conv.transcript:
                    conv.transcript = hit[0]
                for group, plist in self.cc.store.session_paths(cli, conv.cli_folders[cli]).items():
                    paths.setdefault(group, []).extend(plist)
            if staged:
                paths.setdefault("transcript", []).append(staged)
                if not conv.transcript and os.path.isfile(staged):
                    conv.transcript = staged
            cwd = d.get("cwd") or ""
            scratch = os.path.join(s.root, "scratch-workspaces")
            if cwd and os.path.normcase(cwd).startswith(os.path.normcase(scratch) + os.sep) \
                    and cwd_use.get(os.path.normcase(cwd)) == 1:
                paths["scratch workspace"] = [cwd]
        else:
            folders = d.get("userSelectedFolders") or []
            conv.workspace = folders[0] if folders and isinstance(folders[0], str) else ""
            conv.parent_id = d.get("parentSessionId") or ""
            conv.task_dir = s.task_dir(r)
            owners = task_owner.get(os.path.normcase(conv.task_dir), [])
            if len(owners) <= 1:             # a short folder name can be shared; never delete another's
                paths["task folder"] = [conv.task_dir]
            paths["document baselines"] = [s.baseline_dir(conv.id)]
            if d.get("cliSessionId"):
                conv.transcript = s.task_transcript(conv.task_dir, d["cliSessionId"]) or ""
            if d.get("sessionType") == "scheduled":
                conv.flags.add(SCHEDULED)
        if conv.transcript:
            try:
                conv.info = cc.read_transcript(conv.transcript)
            except OSError:
                conv.info = None
        t = conv.info
        if t:
            conv.step_count = t.messages
            conv.prompts = [dict(p, workspace="") for p in t.prompts]
        title = d.get("title") or (t and (t.custom_title or t.ai_title)) or d.get("initialMessage") \
            or (t and t.real_prompts and t.real_prompts[0]["text"]) or ""
        conv.title = cc_ops._first_line(title) if title else "(untitled)"
        conv.title_source = "Desktop" if d.get("title") else "transcript" if t else "none"
        if not r.cli_ids:
            conv.status = UNSTARTED
        elif not conv.transcript or (r.kind == st.COWORK and not os.path.isdir(conv.task_dir)):
            conv.status = LOST
        elif r.kind == st.COWORK and d.get("sessionType") in st.HIDDEN_TYPES:
            conv.status = BACKGROUND
        elif conv.archived:
            conv.status = ARCHIVED
        else:
            conv.status = LISTED
        conv.paths = paths
        conv.sizes = {g: sum(_size(p) for p in pl) for g, pl in paths.items()}
        return conv

    def _orphan(self, s, account, org, folder):
        cid = "orphan_" + hashlib.sha1(os.path.normcase(folder).encode()).hexdigest()[:16]
        conv = Session(id=cid, kind=st.COWORK, status=ORPHAN, data_dir=s.root, task_dir=folder,
                       title=f"(Cowork task folder without a record: {os.path.basename(folder)})", title_source="none")
        conv.flags.add(COWORK_TAB)
        conv.paths = {"task folder": [folder]}
        conv.sizes = {"task folder": _size(folder)}
        conv.modified = cc.file_time(folder)
        return conv

    def find(self, cid):
        for c in self.scan():
            if c.id == cid:
                return c
        return None

    def _refuse(self, conv, action):
        if self.app_running:
            return Result(False, conv.id, f"Claude Desktop is running; quit it (also from the tray) before you "
                                          f"{action} sessions — it would overwrite the change")
        if ACTIVE in conv.flags:
            return Result(False, conv.id, f"its Claude Code process is running; stop it before you {action} it")
        return None

    def _store_for(self, root):
        for s in self.stores:
            if os.path.normcase(s.root) == os.path.normcase(root):
                return s
        return st.Store(root)

    # -- backup ------------------------------------------------------------------------
    def sources(self, conv, include_files=True):
        """(abs path, archive path) of every file: desktop/<rel to Desktop's folder> and
        claude/<rel to ~/.claude>."""
        out = []
        for group, plist in conv.paths.items():
            if group in ("scratchpad", "usage data", "scratch workspace") or (group == "file-history"
                                                                               and not include_files):
                continue
            for p in plist:
                if p.endswith((".tmp", ".desktop-released.json")):
                    continue
                for full in _files(p):
                    if not include_files and group == "task folder" and os.path.relpath(full, p).split(os.sep)[0] in (
                            "outputs", "uploads", "uploads-tmp", "doc-export-out"):
                        continue
                    arc = self._arc_path(full, conv)
                    if arc:
                        out.append((full, arc))
        return out

    def _arc_path(self, path, conv):
        for prefix, root in (("desktop", conv.data_dir), ("claude", self.cc.store.root)):
            try:
                rel = os.path.relpath(path, root)
            except ValueError:           # another drive
                continue
            if not rel.startswith(".."):
                return f"{prefix}/{rel.replace(os.sep, '/')}"
        return None

    def fingerprint(self, conv, include_files=True):
        h = hashlib.sha256()
        for abs_path, rel in self.sources(conv, include_files):
            try:
                s = os.stat(abs_path)
            except OSError:
                continue
            h.update(f"{rel}|{s.st_size}|{s.st_mtime_ns}\n".encode())
        h.update(b"files=1" if include_files else b"files=0")
        return h.hexdigest()

    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6,
               stable_name=True, progress=None):
        """One .agcm archive per session. *include_recordings* keeps the task's outputs and
        uploads and the /rewind checkpoints."""
        out_dir = out_dir or os.path.join(self.backup_root, KEY)
        os.makedirs(out_dir, exist_ok=True)
        existing = archive.find_existing(out_dir, conv.id) if stable_name else None
        target = os.path.join(out_dir, archive.archive_name(conv) if stable_name
                              else f"{datetime.now():%Y%m%d-%H%M%S}_{archive.archive_name(conv)}")
        if incremental and existing:
            m = archive.read_manifest(existing)
            if m and m.get("fingerprint") == self.fingerprint(conv, include_recordings):
                return Result(True, conv.id, f"unchanged, kept {os.path.basename(existing)}", [existing])
        manifest = self.write_archive(conv, target, include_recordings, level, progress)
        if existing and os.path.abspath(existing) != os.path.abspath(target):
            os.remove(existing)
        return Result(True, conv.id, f"{len(manifest['files'])} files, {manifest['total_bytes']:,} bytes -> "
                                     f"{os.path.basename(target)}", [target])

    def write_archive(self, conv, out_path, include_files=True, level=6, progress=None):
        sources = self.sources(conv, include_files)
        if not sources:
            raise archive.ArchiveError(f"{conv.id}: nothing on disk to back up")
        hist = [r for cli in (conv.record.cli_ids if conv.record and conv.kind == st.CODE else [])
                for r in self.cc.history_lines(cli)]
        part = out_path + ".part"
        snap = tempfile.mkdtemp(prefix="clisessionmanager_snap_")
        files = []
        try:
            with zipfile.ZipFile(part, "w", allowZip64=True) as zf:
                for abs_path, rel in sources:
                    src = abs_path
                    if abs_path.endswith(".jsonl"):
                        src = os.path.join(snap, "t.jsonl")
                        cc_ops.complete_lines(abs_path, src)     # a running session may be mid-write
                    entry = archive.write_member(zf, src, "data/" + rel, level)
                    entry["mtime"] = os.stat(abs_path).st_mtime
                    files.append(entry)
                    if progress:
                        progress(entry["size"])
                manifest = {
                    "format": archive.FORMAT, "version": archive.FORMAT_VERSION,
                    "tool": f"CLISessionManager {__version__}",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "source": {"profile": KEY, "product": "Claude Desktop", "data_dir": conv.data_dir,
                               "claude_dir": self.cc.store.root, "machine": socket.gethostname()},
                    "conversation": {"id": conv.id, "title": conv.title, "kind": conv.kind, "store": conv.store,
                                     "status_at_backup": conv.status, "step_count": conv.step_count,
                                     "created": _iso(conv.created), "modified": _iso(conv.modified),
                                     "workspace": conv.workspace,
                                     "cli_ids": conv.record.cli_ids if conv.record else []},
                    "history": hist,
                    "include_recordings": include_files,
                    "fingerprint": self.fingerprint(conv, include_files),
                    "total_bytes": sum(f["size"] for f in files),
                    "files": files,
                }
                zf.writestr("manifest.json", json.dumps(manifest, indent=1, ensure_ascii=False),
                            compress_type=zipfile.ZIP_DEFLATED)
            os.replace(part, out_path)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        finally:
            shutil.rmtree(snap, ignore_errors=True)
        return manifest

    # -- restore -----------------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        if (manifest.get("source") or {}).get("profile") != KEY:
            raise OpError("not a Claude Desktop backup")
        if self.app_running:
            return Result(False, manifest["conversation"]["id"], "Claude Desktop is running; quit it (also from "
                                                                 "the tray) first")
        cid = manifest["conversation"]["id"]
        current = self.find(cid)
        details = []
        if current and current.status not in (LOST, ORPHAN) and not overwrite:
            details.append("session already on disk; files left untouched (choose 'replace existing' to overwrite)")
        else:
            if current and ACTIVE in current.flags:
                return Result(False, cid, "its Claude Code process is running; stop it first")
            root = (manifest.get("source") or {}).get("data_dir")
            root = root if root and os.path.normcase(root) in {os.path.normcase(r) for r in self.roots} \
                else (self.roots[0] if self.roots else root)
            if not root:
                raise OpError("Claude Desktop's data folder was not found; start Claude Desktop once first")
            trash = os.path.join(self.backup_root, "_replaced", datetime.now().strftime("%Y%m%d-%H%M%S"))
            for prefix, dest, depth in (("desktop/", root, item_depth),
                                        ("claude/", self.cc.store.root, cc_ops.item_depth)):
                part = dict(manifest, files=[dict(f, path=f["path"][len(prefix):], member="data/" + f["path"])
                                             for f in manifest["files"] if f["path"].startswith(prefix)])
                if part["files"]:
                    written = archive.extract(path, cc_ops._Root(dest), part, overwrite=True, trash_dir=trash,
                                              item_depth=depth)
                    details.append(f"restored {len(written)} item(s) into {dest}")
            if os.path.isdir(trash) and os.listdir(trash):
                details.append(f"replaced items kept in {trash}")
        conv = self.find(cid)
        if conv and conv.record:
            cli = conv.record.cli_ids
            for p in st.Store.tombstones(conv.record, [conv.id.split("_", 1)[-1]] + cli):
                if os.path.exists(p):
                    os.remove(p)                          # Desktop would hide the transcript again
            for c in cli:
                for p in self.cc.store.session_paths(c, conv.cli_folders.get(c))["sidecars"]:
                    if p.endswith(".desktop-released.json") and os.path.exists(p):
                        os.remove(p)
        added = self.cc.add_history(manifest.get("history") or [])
        if added:
            details.append(added)
        if conv is None:
            return Result(False, cid, "restored, but the session is not found afterwards", details)
        return Result(True, cid, f"restored ({conv.status})", details)

    # -- revive (unarchive) ---------------------------------------------------------------
    def revive(self, conv):
        refused = self._refuse(conv, "unarchive")
        if refused:
            return refused
        if conv.status != ARCHIVED:
            return Result(False, conv.id, f"not archived ({conv.status})")
        data = dict(conv.record.data, isArchived=False)
        if conv.kind == st.CODE:
            data.pop("keptDirtyWorktree", None)
            data.pop("keptDirtyAt", None)
            data["autoArchiveExempt"] = True             # what Desktop's own unarchive sets
            data["lastFocusedAt"] = int(time.time() * 1000)
            idx = os.path.join(conv.record.account_dir, "archived-sessions.idx")
            if os.path.exists(idx):
                os.remove(idx)                           # a loading hint; Desktop rebuilds it
        st.write_record(conv.record, data)
        return Result(True, conv.id, "unarchived", [f"it is back in the {'Code tab' if conv.kind == st.CODE else 'Cowork'}"
                                                    " list the next time Claude Desktop starts"])

    # -- delete --------------------------------------------------------------------------
    def delete(self, conv, backup_first=False):
        refused = self._refuse(conv, "delete")
        if refused:
            return refused
        details = []
        if backup_first and conv.size:
            r = self.backup(conv, incremental=False, stable_name=False)
            details.append(f"backup written: {r.details[0]}")
        removed, leftovers = 0, []
        for group, plist in sorted(conv.paths.items(), key=lambda kv: kv[0] == "record"):   # record last
            if group == "record" and leftovers:
                break                    # keep the record so the delete can be retried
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
        if conv.kind == st.CODE and conv.record:
            details += self.cc.purge_history(set(conv.record.cli_ids))
            for folder in conv.cli_folders.values():
                self.cc._drop_empty_folder(folder)
        wt = conv.data.get("worktreePath")
        if wt and os.path.isdir(wt):
            details.append(f"its git worktree is kept: {wt} (remove it with git worktree remove when done)")
        if conv.data.get("outboundCCRRemoteId") or conv.data.get("cloudSessionId"):
            details.append("its copy on claude.ai is not touched; delete it there")
        hard = [p for pl in conv.paths.values() for p in pl if os.path.lexists(p)]
        details += [f"remaining: {p}" for p in hard] or ["verified: no trace left"]
        return Result(not hard, conv.id, "deleted" if not hard else "partially deleted", details)

    def traces(self, cid, conv=None):
        conv = conv or self.find(cid)
        return [f"file {p}" for pl in (conv.paths.values() if conv else []) for p in pl if os.path.lexists(p)]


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
