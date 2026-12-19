"""
Claude Code sessions: inventory and operations.

Rules that follow from how Claude Code works (see store.py):

* A session that is open in a running Claude Code process is never modified (it keeps
  appending to its transcript); backing it up is fine.
* history.jsonl is shared by every session and appended to on every prompt. It is only
  rewritten while no Claude Code process runs; otherwise the change is queued and
  ``clean_stale`` (Clean up) finishes it later.
* ~/.claude.json is rewritten constantly by Claude Code itself and is never touched.
* Moving a session re-homes its transcript under the new project folder and rewrites the
  ``cwd`` recorded in it, so /resume offers it from the new location.
"""

import hashlib
import json
import os
import re
import shutil
import socket
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .. import __version__
from ..antigravity import archive, profiles
from ..antigravity.inventory import dir_size
from ..antigravity.ops import OpError, Result, default_backup_root
from . import store as st

KEY = "claude"

# states
RESUMABLE = "resumable"   # transcript in the folder of its (existing) project
HIDDEN = "hidden"         # resumable by id, but /resume never lists it (claude -p, Agent SDK, daemon)
STRANDED = "stranded"     # its project folder no longer exists
MISPLACED = "misplaced"   # transcript filed under another project's folder
EMPTY = "empty"           # transcript without a single prompt to the model
DELETED = "deleted"       # transcript gone; typed prompts remain in history.jsonl
UNSAVED = "unsaved"       # only slash commands were run; nothing was ever saved
ORPHAN = "orphan"         # only leftover per-session files remain
# flags
ACTIVE = "active"
EXPIRING = "expiring"
DAMAGED = "damaged"

HAS_TRANSCRIPT = (RESUMABLE, HIDDEN, STRANDED, MISPLACED, EMPTY)
EXPIRY_WARNING = timedelta(days=7)
BACKUP_GROUPS = ("transcript", "session folder", "sidecars", "file-history", "session-env", "uploads", "tasks",
                 "image-cache", "debug", "todos", "plan")


@dataclass
class Session:
    id: str
    title: str = ""
    title_source: str = ""
    status: str = ""
    store: str = ""                  # "jsonl" when the transcript exists
    folder: str = ""                 # project folder name under projects/
    transcript: str = ""
    info: st.Transcript = None
    step_count: int = 0
    created: datetime = None
    modified: datetime = None
    expires: datetime = None
    workspace: str = ""              # the project folder the session was started in
    parent_id: str = ""
    sizes: dict = field(default_factory=dict)
    flags: set = field(default_factory=set)
    prompts: list = field(default_factory=list)
    paths: dict = field(default_factory=dict)
    copies: list = field(default_factory=list)   # other transcripts with the same id
    data_dir: str = ""
    in_live_sidebar: bool = None
    archived: bool = False
    pinned: bool = False

    @property
    def size(self):
        return sum(self.sizes.values())

    @property
    def short(self):
        return self.id[:8]


def _iso_ms(value):
    t = st.parse_time(value)
    return t.isoformat() if t else None


def _size(path):
    if os.path.isdir(path):
        return dir_size(path)
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _first_line(text, n=90):
    line = " ".join(text.split())
    return line if len(line) <= n else line[:n - 1].rstrip() + "…"


def item_depth(rel):
    """Archive items: projects/<folder>/<id>.jsonl and projects/<folder>/<id> are one
    level deeper than file-history/<id>, debug/<id>.txt, plans/<slug>.md..."""
    return 3 if rel.startswith("projects/") else 2


class Pending:
    """history.jsonl changes waiting until no Claude Code process runs."""

    def __init__(self):
        self.path = os.path.join(profiles.state_dir(), f"pending-{KEY}.json")

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            return set(d.get("purge", [])), list(d.get("add", []))
        except (OSError, ValueError, AttributeError):
            return set(), []

    def save(self, purge, add):
        if not purge and not add:
            if os.path.exists(self.path):
                os.remove(self.path)
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"purge": sorted(purge), "add": add}, fh)
        os.replace(tmp, self.path)


class Manager:
    def __init__(self, backup_root=None, store=None):
        self.store = store or st.Store()
        self.backup_root = backup_root or default_backup_root()
        self.live = self.store.running()
        self.pending = Pending()

    # -- state ---------------------------------------------------------------
    @property
    def running(self):
        return bool(self.live)

    @property
    def mode(self):
        return "running" if self.live else "offline"

    def retention(self):
        return self.store.retention_days()

    def scan(self):
        """Every session, newest first."""
        s = self.store
        hist = s.history()
        days, _ = s.retention_days()
        now = datetime.now(timezone.utc)
        out = {}
        for cid, path, folder in s.transcripts():
            try:
                t = s.transcript(path)
            except OSError:
                continue
            conv = self._from_transcript(cid, path, folder, t, hist.get(cid, []))
            mtime = st.file_time(path)
            conv.expires = mtime + timedelta(days=days) if mtime else None
            if conv.expires and conv.expires - now < EXPIRY_WARNING:
                conv.flags.add(EXPIRING)
            prev = out.get(cid)
            if prev:                                    # the same session filed twice
                keep, other = (prev, conv) if (prev.modified or now) >= (conv.modified or now) else (conv, prev)
                keep.copies.append(other.transcript)
                out[cid] = keep
            else:
                out[cid] = conv
        for cid, entries in hist.items():
            if cid not in out:
                out[cid] = self._from_history(cid, entries)
        for cid in s.leftover_ids() - set(out):
            conv = Session(id=cid, status=ORPHAN, title="(leftover files only)", title_source="none",
                           data_dir=s.root)
            self._measure(conv)
            if conv.size or any(os.path.exists(p) for pl in conv.paths.values() for p in pl):
                out[cid] = conv
        for cid in self.live:
            if cid in out:
                out[cid].flags.add(ACTIVE)
        return sorted(out.values(), key=lambda c: c.modified or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)

    def _from_transcript(self, cid, path, folder, t, hist):
        conv = Session(id=cid, store="jsonl", folder=folder, transcript=path, info=t, data_dir=self.store.root)
        conv.workspace = t.cwd or (hist[0]["workspace"] if hist else "")
        conv.title, conv.title_source = self._title(t, hist)
        conv.step_count = t.messages
        conv.created = t.created
        conv.modified = t.last or st.file_time(path)
        conv.prompts = [dict(e, time=_iso_ms(e["time"])) for e in hist] or t.prompts
        if t.bad_lines:
            conv.flags.add(DAMAGED)
        if not t.real_prompts and not t.assistant_messages:
            conv.status = EMPTY
        elif t.cwd and not os.path.isdir(t.cwd):
            conv.status = STRANDED
        elif t.cwd and not st.folder_matches(folder, t.cwd):
            conv.status = MISPLACED
        elif t.hidden:
            conv.status = HIDDEN
        else:
            conv.status = RESUMABLE
        self._measure(conv)
        return conv

    def _from_history(self, cid, entries):
        real = [e for e in entries if not e["slash"]]
        conv = Session(id=cid, status=DELETED if real else UNSAVED, data_dir=self.store.root)
        if real:
            conv.title, conv.title_source = _first_line(real[0]["text"]), "first prompt"
        else:
            cmds = sorted({e["text"].split()[0] for e in entries if e["text"]})
            conv.title, conv.title_source = f"(commands only: {', '.join(cmds)[:60]})", "history"
        conv.workspace = entries[0]["workspace"]
        conv.prompts = [dict(e, time=_iso_ms(e["time"])) for e in entries]
        conv.created = st.parse_time(entries[0]["time"])
        conv.modified = st.parse_time(entries[-1]["time"])
        conv.step_count = len(real)
        self._measure(conv)
        return conv

    @staticmethod
    def _title(t, hist):
        for value, source in ((t.custom_title, "renamed"), (t.agent_name, "session name"),
                              (t.ai_title, "AI title"), (t.summary, "summary")):
            if value:
                return _first_line(value), source
        real = t.real_prompts or [e for e in hist if not e["slash"]]
        if real:
            return _first_line(real[0]["text"]), "first prompt"
        return "(no prompt)", "none"

    def _measure(self, conv):
        conv.paths = self.store.session_paths(conv.id, conv.folder or None,
                                              conv.info.slug if conv.info else "")
        conv.sizes = {g: sum(_size(p) for p in pl) for g, pl in conv.paths.items()}

    def find(self, cid):
        for c in self.scan():
            if c.id == cid:
                return c
        return None

    @staticmethod
    def _refuse_active(conv, action):
        if ACTIVE in conv.flags:
            return Result(False, conv.id, f"open in a running Claude Code session right now; exit that "
                                          f"session before you {action} it")
        return None

    def _dir(self, *parts):
        p = os.path.join(self.backup_root, *parts)
        os.makedirs(p, exist_ok=True)
        return p

    # -- backup ----------------------------------------------------------------
    def sources(self, conv, include_checkpoints=True):
        """(abs path, path relative to the config folder) of every file to archive."""
        out = []
        for group in BACKUP_GROUPS:
            if group == "file-history" and not include_checkpoints:
                continue
            for p in conv.paths.get(group, []):
                if os.path.isfile(p):
                    out.append((p, os.path.relpath(p, self.store.root)))
                elif os.path.isdir(p):
                    for dirpath, dirnames, files in os.walk(p):
                        dirnames.sort()
                        for f in sorted(files):
                            full = os.path.join(dirpath, f)
                            out.append((full, os.path.relpath(full, self.store.root)))
        return out

    def fingerprint(self, conv, include_checkpoints=True):
        h = hashlib.sha256()
        for abs_path, rel in self.sources(conv, include_checkpoints):
            try:
                s = os.stat(abs_path)
            except OSError:
                continue
            h.update(f"{rel}|{s.st_size}|{s.st_mtime_ns}\n".encode())
        h.update(json.dumps(self.store.history().get(conv.id, []), sort_keys=True).encode())
        h.update(b"cp=1" if include_checkpoints else b"cp=0")
        return h.hexdigest()

    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6,
               stable_name=True, progress=None):
        """One .agcm archive: transcript, session folder, checkpoints, plan... and the
        session's lines of history.jsonl. *include_recordings* means the /rewind
        checkpoints (file-history) here."""
        out_dir = out_dir or self._dir(KEY)
        os.makedirs(out_dir, exist_ok=True)
        if stable_name:
            existing = archive.find_existing(out_dir, conv.id)
            target = os.path.join(out_dir, archive.archive_name(conv))
            if incremental and existing:
                m = archive.read_manifest(existing)
                if m and m.get("fingerprint") == self.fingerprint(conv, include_recordings):
                    return Result(True, conv.id, f"unchanged, kept {os.path.basename(existing)}", [existing])
        else:
            existing = None
            target = os.path.join(out_dir, f"{datetime.now():%Y%m%d-%H%M%S}_{archive.archive_name(conv)}")
        manifest = self.write_archive(conv, target, include_recordings, level, progress)
        if existing and os.path.abspath(existing) != os.path.abspath(target):
            os.remove(existing)            # title changed -> file renamed
        return Result(True, conv.id, f"{len(manifest['files'])} files, {manifest['total_bytes']:,} bytes -> "
                                     f"{os.path.basename(target)}", [target])

    def write_archive(self, conv, out_path, include_checkpoints=True, level=6, progress=None):
        sources = self.sources(conv, include_checkpoints)
        hist = self.history_lines(conv.id)
        if not sources and not hist:
            raise archive.ArchiveError(f"{conv.id}: nothing on disk to back up")
        fp = self.fingerprint(conv, include_checkpoints)
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        part = out_path + ".part"
        snap = tempfile.mkdtemp(prefix="clisessionmanager_snap_")
        files = []
        try:
            with zipfile.ZipFile(part, "w", allowZip64=True) as zf:
                for abs_path, rel in sources:
                    src = abs_path
                    if abs_path.endswith(".jsonl"):
                        src = os.path.join(snap, "t.jsonl")
                        complete_lines(abs_path, src)    # a running session may be mid-write
                    entry = archive.write_member(zf, src, "data/" + rel.replace(os.sep, "/"), level)
                    entry["mtime"] = os.stat(abs_path).st_mtime
                    files.append(entry)
                    if progress:
                        progress(entry["size"])
                info = conv.info or st.Transcript()
                manifest = {
                    "format": archive.FORMAT,
                    "version": archive.FORMAT_VERSION,
                    "tool": f"CLISessionManager {__version__}",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "source": {"profile": KEY, "product": "Claude Code", "data_dir": self.store.root,
                               "machine": socket.gethostname()},
                    "conversation": {
                        "id": conv.id, "title": conv.title, "store": conv.store, "status_at_backup": conv.status,
                        "step_count": conv.step_count, "created": _iso(conv.created),
                        "modified": _iso(conv.modified), "workspace": conv.workspace, "folder": conv.folder,
                        "slug": info.slug, "version": info.version,
                    },
                    "history": hist,
                    "include_recordings": include_checkpoints,
                    "fingerprint": fp,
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

    def history_lines(self, cid):
        """The session's raw records in history.jsonl."""
        out = []
        try:
            with open(self.store.history_file, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("sessionId") == cid:
                        out.append(r)
        except OSError:
            pass
        return out

    # -- restore -----------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        if (manifest.get("source") or {}).get("profile") != KEY:
            raise OpError("not a Claude Code backup")
        cid = manifest["conversation"]["id"]
        current = self.find(cid)
        details = []
        if current and current.store and overwrite and ACTIVE in current.flags:
            return Result(False, cid, "open in a running Claude Code session; exit it before replacing it")
        if current and current.store and not overwrite:
            details.append("session already on disk; files left untouched "
                           "(choose 'replace existing' to overwrite it)")
        else:
            # without a transcript, leftovers (checkpoints, env...) are simply replaced
            overwrite = True
            trash = self._dir("_replaced", datetime.now().strftime("%Y%m%d-%H%M%S"))
            if current and current.store and current.folder != manifest["conversation"].get("folder"):
                # filed under another project folder (moved since the backup): replace that copy too
                for p in current.paths["transcript"] + current.paths["session folder"]:
                    if os.path.lexists(p):
                        dst = os.path.join(trash, "projects", current.folder, os.path.basename(p))
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.move(p, dst)
            written = archive.extract(path, _Root(self.store.root), manifest, overwrite=overwrite,
                                      trash_dir=trash, item_depth=item_depth)
            details.append(f"restored {len(written)} item(s) into {self.store.root}")
            if trash and os.listdir(trash):
                details.append(f"replaced items kept in {trash}")
        added = self.add_history(manifest.get("history") or [])
        if added:
            details.append(added)
        conv = self.find(cid)
        if conv is None:
            return Result(False, cid, "restored, but the session is not found afterwards", details)
        if conv.status == STRANDED:
            details.append(f"its project folder {conv.workspace} no longer exists; move the session to "
                           "where the project lives now")
        return Result(True, cid, f"restored ({conv.status})", details)

    def import_from_dir(self, data_dir, cid, overwrite=False):
        """Bring a session in from another Claude Code folder (a copy of ~/.claude found by
        discovery) through a verified temporary archive; *data_dir* is not modified."""
        src = Manager(self.backup_root, st.Store(data_dir, temp_root=os.path.join(data_dir, "_no_temp")))
        src.live = {}
        conv = src.find(cid)
        if conv is None or not conv.store:
            return Result(False, cid, f"no transcript of {cid} in {data_dir}")
        tmp = tempfile.mkdtemp(prefix="clisessionmanager_import_")
        try:
            path = os.path.join(tmp, archive.archive_name(conv))
            src.write_archive(conv, path)
            r = self.restore(path, overwrite=overwrite)
            r.details.insert(0, f"imported from {data_dir}")
            return r
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # -- delete -------------------------------------------------------------------
    def delete(self, conv, backup_first=False):
        """Remove a session everywhere: transcript, its folder, checkpoints, plan, scratch
        folder and its prompts in history.jsonl. No backup unless *backup_first*."""
        refused = self._refuse_active(conv, "delete")
        if refused:
            return refused
        details = []
        if backup_first and (conv.store or conv.size or conv.prompts):
            r = self.backup(conv, incremental=False, stable_name=False)
            details.append(f"backup written: {r.details[0]}")
        removed, leftovers = 0, []
        for group, plist in conv.paths.items():
            for p in plist + (conv.copies if group == "transcript" else []):
                if os.path.lexists(p):
                    if archive.remove_path(p):
                        removed += 1
                    else:
                        leftovers.append(p)
        if removed:
            details.append(f"removed {removed} file/folder item(s)")
        if leftovers:
            details.append("could not remove (in use?): " + "; ".join(leftovers))
        details += self.purge_history({conv.id})
        self._drop_empty_folder(conv.folder)
        return self._verdict(conv, details)

    def _drop_empty_folder(self, folder):
        if not folder:
            return
        path = os.path.join(self.store.projects, folder)
        try:
            if os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass

    def traces(self, cid, conv=None):
        conv = conv or Session(id=cid, paths=self.store.session_paths(cid))
        out = [f"file {p}" for pl in conv.paths.values() for p in pl if os.path.lexists(p)]
        if cid in self.store.history():
            out.append("shared: prompt history (history.jsonl)")
        return out

    def _verdict(self, conv, details):
        residue = self.traces(conv.id, conv)
        pending = [t for t in residue if t.startswith("shared:")]
        hard = [t for t in residue if t not in pending]
        if hard:
            details += [f"remaining: {t}" for t in hard]
        elif pending:
            details.append("its prompts are removed from history.jsonl by Clean up once every Claude Code "
                           "window is closed")
        else:
            details.append("verified: no trace left")
        return Result(not hard, conv.id, "deleted" if not hard else "partially deleted", details)

    # -- history.jsonl --------------------------------------------------------------
    def purge_history(self, ids):
        if not ids or not any(cid in self.store.history() for cid in ids):
            return []
        if self.running:
            purge, add = self.pending.load()
            self.pending.save(purge | set(ids), add)
            return ["prompt history clean-up queued until Claude Code is closed"]
        n = self._rewrite_history(drop=set(ids))
        purge, add = self.pending.load()
        self.pending.save(purge - set(ids), add)
        return [f"removed {n} prompt(s) from history.jsonl"] if n else []

    def add_history(self, records):
        """Put a restored session's prompts back into history.jsonl (in time order)."""
        have = self.store.history()
        records = [r for r in records if isinstance(r, dict) and r.get("sessionId")]
        if not records or records[0]["sessionId"] in have:
            return ""
        if self.running:
            purge, add = self.pending.load()
            self.pending.save(purge - {records[0]["sessionId"]}, add + records)
            return "its typed prompts go back into history.jsonl at the next Clean up (Claude Code is running)"
        n = self._rewrite_history(add=records)
        return f"put {n} typed prompt(s) back into history.jsonl" if n else ""

    def _rewrite_history(self, drop=(), add=()):
        """Rewrite history.jsonl without *drop* ids and with *add* records merged in by
        time. Returns the number of lines removed or added."""
        path = self.store.history_file
        lines = []
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                lines = fh.read().splitlines()
        keep, changed, last = [], 0, 0
        for raw in lines:
            if not raw.strip():
                continue
            try:
                r = json.loads(raw)
            except ValueError:
                r = None
            if isinstance(r, dict) and r.get("sessionId") in drop:
                changed += 1
                continue
            ts = r.get("timestamp") if isinstance(r, dict) else None
            last = ts if isinstance(ts, (int, float)) else last     # unreadable lines keep their place
            keep.append((last, raw))
        seen = {raw for _, raw in keep}
        for r in add:
            raw = json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if raw not in seen:
                ts = r.get("timestamp")
                keep.append((ts if isinstance(ts, (int, float)) else 0, raw))
                changed += 1
        if not changed:
            return 0
        keep.sort(key=lambda x: x[0])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".clisessionmanager.tmp"
        with open(tmp, "wb") as fh:
            fh.write(b"".join(raw + b"\n" for _, raw in keep))
        os.replace(tmp, path)
        return changed

    def stale_ids(self):
        purge, add = self.pending.load()
        return purge | {r["sessionId"] for r in add if r.get("sessionId")}

    def clean_stale(self):
        purge, add = self.pending.load()
        if not purge and not add:
            return Result(True, "-", "nothing to clean")
        if self.running:
            return Result(False, "-", f"{len(purge) + len({r.get('sessionId') for r in add})} history change(s) "
                                      "pending; close every Claude Code window and run Clean up again")
        n = self._rewrite_history(drop=purge, add=add)
        self.pending.save(set(), [])
        return Result(True, "-", f"history.jsonl updated ({n} line(s) removed or added)")

    # -- move ------------------------------------------------------------------------
    def move(self, conv, target, with_memory=False):
        """Re-home a session under the project folder of *target* (an existing folder):
        its transcript and session folder move, and every ``cwd`` it recorded under its
        old project folder is rewritten to *target*."""
        refused = self._refuse_active(conv, "move")
        if refused:
            return refused
        if not conv.store:
            return Result(False, conv.id, "no transcript to move")
        target = os.path.normpath(os.path.abspath(os.path.expanduser(target.strip().strip('"'))))
        if not os.path.isdir(target):
            return Result(False, conv.id, f"not an existing folder: {target}")
        target = os.path.realpath(target)        # Claude Code files a session under the resolved path
        old_root = conv.workspace
        folder = self.store.folder_for(target)
        dest_dir = os.path.join(self.store.projects, folder)
        same_folder = st.same_name(folder, conv.folder)
        if same_folder and old_root and st.same_name(os.path.normpath(old_root), target):
            return Result(True, conv.id, "already filed under that project")
        dest = os.path.join(dest_dir, conv.id + ".jsonl")
        if not same_folder and os.path.exists(dest):
            return Result(False, conv.id, f"{folder} already holds a session with this id")
        os.makedirs(dest_dir, exist_ok=True)
        details = []
        rewritten = 0
        tmp = dest + ".clisessionmanager.tmp"
        rewritten += _rewrite_cwd(conv.transcript, tmp, old_root, target)
        sub_src = os.path.join(self.store.projects, conv.folder, conv.id)
        sub_dst = os.path.join(dest_dir, conv.id)
        if os.path.isdir(sub_src):
            for dirpath, _dirs, files in os.walk(sub_src):
                for f in files:
                    if f.endswith(".jsonl"):
                        p = os.path.join(dirpath, f)
                        rewritten += _rewrite_cwd(p, p + ".clisessionmanager.tmp", old_root, target)
                        os.replace(p + ".clisessionmanager.tmp", p)
            if not same_folder:
                shutil.move(sub_src, sub_dst)
        os.replace(tmp, dest)
        if not same_folder:
            os.remove(conv.transcript)
            for p in conv.paths.get("transcript", []):          # set-aside copies go along
                if os.path.isfile(p) and not st.same_name(p, conv.transcript):
                    shutil.move(p, os.path.join(dest_dir, os.path.basename(p)))
            details.append(f"moved to projects\\{folder}")
        if rewritten:
            details.append(f"rewrote the project path in {rewritten} record(s): {old_root} -> {target}")
        if with_memory and not same_folder:
            details += self._move_memory(conv.folder, folder)
        self._drop_empty_folder(conv.folder)
        details.append(f"resume it from {target} with: claude --resume {conv.id}")
        return Result(True, conv.id, "moved", details)

    def _move_memory(self, old_folder, new_folder):
        src = os.path.join(self.store.projects, old_folder, "memory")
        dst = os.path.join(self.store.projects, new_folder, "memory")
        if not os.path.isdir(src):
            return []
        left = [n for n in os.listdir(os.path.dirname(src)) if n.endswith(".jsonl")]
        if left:
            return [f"project memory left in place: {len(left)} other session(s) still use {old_folder}"]
        if os.path.exists(dst):
            return [f"project memory left in place: {new_folder} already has its own memory"]
        shutil.move(src, dst)
        return [f"moved the project's memory to projects\\{new_folder}\\memory"]

    def suggest_location(self, old_path):
        """Where a project that no longer exists at *old_path* most likely lives now:
        a folder with the same name (ignoring case, spaces, - and _) next to where it was,
        or among the projects Claude Code knows."""
        if not old_path:
            return None
        norm = re.sub(r"[^a-z0-9]", "", os.path.basename(os.path.normpath(old_path)).lower())
        if not norm:
            return None
        candidates = []
        parent = os.path.dirname(os.path.normpath(old_path))
        try:
            candidates += [os.path.join(parent, n) for n in os.listdir(parent)]
        except OSError:
            pass
        candidates += self.store.known_projects()
        for t in self.scan_cwds():
            candidates.append(t)
        for c in candidates:
            if (re.sub(r"[^a-z0-9]", "", os.path.basename(os.path.normpath(c)).lower()) == norm
                    and os.path.isdir(c) and not st.same_name(os.path.normpath(c), os.path.normpath(old_path))):
                return os.path.normpath(c)
        return None

    def scan_cwds(self):
        out = []
        for _cid, path, _folder in self.store.transcripts():
            try:
                cwd = self.store.transcript(path).cwd
            except OSError:
                continue
            if cwd:
                out.append(cwd)
        return out

    # -- retention ----------------------------------------------------------------------
    def set_retention(self, days):
        """Set cleanupPeriodDays in Claude Code's user settings (other settings kept)."""
        days = int(days)
        if days < 1:
            raise OpError("keep transcripts for at least one day (0 would delete them all)")
        path = self.store.settings_file
        data = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except ValueError as e:
                raise OpError(f"{path} is not valid JSON ({e}); fix it first") from None
            if not isinstance(data, dict):
                raise OpError(f"{path} does not hold a JSON object")
        old = data.get("cleanupPeriodDays")
        data["cleanupPeriodDays"] = days
        tmp = path + ".clisessionmanager.tmp"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
        return Result(True, "-", f"Claude Code now keeps transcripts for {days} days without activity",
                      [f"cleanupPeriodDays: {old if old is not None else f'unset ({st.DEFAULT_RETENTION})'} -> {days}"
                       f" in {path}"])


class _Root:
    """What archive.extract needs to know about the destination."""

    def __init__(self, data_dir):
        self.data_dir = data_dir


def _iso(dt):
    return dt.isoformat() if dt else None


def complete_lines(src, dst):
    """Copy *src* up to its last complete line."""
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        tail = b""
        while True:
            buf = fi.read(archive.CHUNK)
            if not buf:
                break
            data = tail + buf
            cut = data.rfind(b"\n") + 1
            fo.write(data[:cut])
            tail = data[cut:]


def _rewrite_cwd(src, dst, old_root, new_root):
    """Copy *src* to *dst* with every "cwd" (and "relocatedCwd") at or below *old_root*
    re-rooted at *new_root*. Lines are edited as text so nothing else in them changes."""
    if not old_root:
        shutil.copyfile(src, dst)
        return 0
    old = json.dumps(os.path.normpath(old_root), ensure_ascii=False)[1:-1].encode("utf-8")
    new = json.dumps(new_root, ensure_ascii=False)[1:-1].encode("utf-8")
    pat = re.compile(rb'("(?:cwd|relocatedCwd)":")' + re.escape(old) + rb'(?=["\\/])',
                     re.I if st.CASE_INSENSITIVE else 0)
    n = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        for line in fi:
            line, k = pat.subn(lambda m: m.group(1) + new, line)
            n += k
            fo.write(line)
    return n
