"""
High-level operations, each aligned with how the product itself behaves.

Execution modes, chosen automatically per profile:

  LIVE     IDE running, language server reachable.
           delete  -> DeleteCascadeTrajectory (the IDE's own delete), then sweep leftovers
           revive  -> LoadTrajectory, which makes the IDE list the conversation
  OFFLINE  product closed. Files, list index and every trace are edited directly.
  RUNNING  agy running. agy has no reachable API, but it re-lists conversation files on
           every start, so files of conversations that are not open may change freely.
           Its shared files (index, history, caches) are left alone; the ids are queued
           and ``clean`` finishes them once every agy process has exited.
  BLOCKED  IDE / legacy app running but unreachable: index writes are refused, because
           the product would silently overwrite them from memory.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import agyfiles, archive, crumbs, index as index_mod, inventory, live, models, profiles, wire
from .convdb import read_meta


class OpError(RuntimeError):
    pass


def find_agy():
    """Path of the agy executable, or None."""
    exe = shutil.which("agy")
    if exe:
        return exe
    exe = os.path.join(profiles.localappdata(), "agy", "bin", "agy.exe")
    return exe if os.path.isfile(exe) else None


def default_backup_root():
    return os.path.join(profiles.home(), "CLISessionManager_Backups")


@dataclass
class Result:
    ok: bool
    cid: str
    message: str
    details: list = field(default_factory=list)


def _exists_anywhere(cid):
    """Does any Antigravity app still hold data of *cid* (presence locks do not count)?"""
    return any(os.path.lexists(p) for prof in profiles.ALL
               for key, pl in prof.per_conversation_paths(cid).items() if key != "presence"
               for p in pl)


class Pending:
    """Ids whose shared-file clean-up waits until the product is closed."""

    def __init__(self, profile):
        self.path = os.path.join(profiles.state_dir(), f"pending-{profile.key}.json")

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                return set(json.load(fh))
        except (OSError, ValueError):
            return set()

    def save(self, ids):
        if not ids:
            if os.path.exists(self.path):
                os.remove(self.path)
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(sorted(ids), fh)
        os.replace(tmp, self.path)

    def add(self, ids):
        self.save(self.load() | set(ids))


class Manager:
    def __init__(self, profile, backup_root=None, allow_live=True):
        self.profile = profile
        self.backup_root = backup_root or default_backup_root()
        self.allow_live = allow_live
        self.snap = live.snapshot_processes()
        self.running = live.ide_running(profile, self.snap)
        self.session = None
        if allow_live and self.running and not profile.reindexes_on_start:
            self.session = live.connect(profile, self.snap)
        self.pending = Pending(profile)
        self._idx = None
        self._reindexed = None

    # -- state ---------------------------------------------------------------
    @property
    def mode(self):
        if self.session:
            return "live"
        if self.running:
            return "running" if self.profile.reindexes_on_start else "blocked"
        return "offline"

    @property
    def shared_writable(self):
        """May the product's shared files (list index, history, caches) be edited now?"""
        return not self.running

    def index(self, reload=False):
        if self._idx is None or reload:
            self._idx = index_mod.open_index(self.profile)
        return self._idx

    def scan(self):
        convs, idx, sidebar = inventory.scan(self.profile, self.session, self.index(reload=True))
        self._idx = idx
        return convs

    def _dir(self, *parts):
        p = os.path.join(self.backup_root, *parts)
        os.makedirs(p, exist_ok=True)
        return p

    def _state_dir(self):
        return self._dir("_state", self.profile.key)

    def _require_index_write(self):
        if self.running and not self.profile.reindexes_on_start:
            raise OpError(
                f"{self.profile.name} is running but could not be reached, so its conversation "
                "list cannot be changed safely. Close it (or wait until it has fully started) "
                "and try again.")

    def _wait_sidebar(self, cid, present, timeout=10.0):
        if not self.session:
            return None
        deadline = time.time() + timeout
        while True:
            try:
                bar = self.session.sidebar()
            except live.LiveError:
                return None
            if bar is None:
                return None
            if (cid in bar) == present:
                return True
            if time.time() > deadline:
                return False
            time.sleep(0.4)

    def _agy_reindex(self):
        """Let agy re-index its conversation files, which it does whenever its language
        server starts. `agy models` starts it without opening a conversation or generating
        anything; agy coordinates with any other agy process itself. Runs once per Manager."""
        if self._reindexed is None:
            exe = find_agy() if self.profile.key == "agy" else None
            self._reindexed = False
            if exe:
                try:
                    subprocess.run([exe, "models"], cwd=tempfile.gettempdir(), capture_output=True,
                                   stdin=subprocess.DEVNULL, timeout=90,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    self._reindexed = True
                except (OSError, subprocess.SubprocessError):
                    pass
            self._idx = None
        return self._reindexed

    @staticmethod
    def _refuse_active(conv, action):
        if inventory.ACTIVE in conv.flags:
            return Result(False, conv.id, f"open in a running agy session right now; exit that session "
                                          f"before you {action} it")
        return None

    # -- backup --------------------------------------------------------------
    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6,
               stable_name=True, progress=None):
        if conv.status == inventory.LINKED:
            return Result(False, conv.id, f"its data belongs to another app ({conv.data_dir}); back it "
                                          "up from that tool")
        out_dir = out_dir or self._dir(self.profile.key)
        os.makedirs(out_dir, exist_ok=True)
        if stable_name:
            existing = archive.find_existing(out_dir, conv.id)
            target = os.path.join(out_dir, archive.archive_name(conv))
            if incremental and existing:
                m = archive.read_manifest(existing)
                if m and m.get("fingerprint") == archive.fingerprint(self.profile, conv.id, include_recordings):
                    return Result(True, conv.id, f"unchanged, kept {os.path.basename(existing)}",
                                  [existing])
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = os.path.join(out_dir, f"{stamp}_{archive.archive_name(conv)}")
            existing = None
        idx = self.index()
        row = idx.summary_row(conv.id)
        if row is None and self.session:
            try:
                bar = self.session.sidebar() or {}
                if conv.id in bar and bar[conv.id].raw:
                    row = wire.b64e(bar[conv.id].raw)
            except live.LiveError:
                pass
        manifest = archive.create(self.profile, conv, target, index_row=row,
                                  crumbs=idx.crumbs(conv.id), include_recordings=include_recordings,
                                  level=level, progress=progress)
        if existing and os.path.abspath(existing) != os.path.abspath(target):
            os.remove(existing)            # title changed -> file renamed
        return Result(True, conv.id,
                      f"{len(manifest['files'])} files, {manifest['total_bytes']:,} bytes -> "
                      f"{os.path.basename(target)}", [target])

    # -- revive (make the product list it) -------------------------------------
    def revive(self, conv, index_row=None, crumbs=None, rewrite=None):
        if not conv.store:
            return Result(False, conv.id, "no conversation store on disk — restore it from a backup first")
        if conv.status == inventory.INTERNAL:
            return Result(False, conv.id, "sub-agent conversation: agy keeps these out of /resume by design. "
                                          f"Open it with: agy --conversation {conv.id}")
        if conv.status in (inventory.VISIBLE, inventory.LINKED) and index_row is None:
            return Result(True, conv.id, "already listed")
        if self.profile.reindexes_on_start:
            if self._agy_reindex() and conv.id in self.index(reload=True).summaries:
                return Result(True, conv.id, "now listed by agy (re-indexed by agy itself)")
            return Result(True, conv.id, "on disk; agy lists it again by itself the next time it starts "
                                         f"(or open it now: agy --conversation {conv.id})")
        if self.session:
            try:
                self.session.load(conv.id)
            except live.LiveError as e:
                return Result(False, conv.id, f"IDE refused to load it: {e}")
            seen = self._wait_sidebar(conv.id, True)
            if seen is False:
                return Result(False, conv.id, "IDE loaded the conversation but did not list it")
            return Result(True, conv.id, "now listed in the IDE sidebar (live)")
        self._require_index_write()
        idx = self.index()
        row = index_row
        if row is None:
            if conv.store != "db":
                return Result(False, conv.id,
                              "encrypted .pb store: start the IDE and run revive again "
                              "(its language server can read it)")
            row = wire.b64e(models.build_summary(read_meta(
                self.profile.per_conversation_paths(conv.id)["db"][0])))
        idx.put(conv.id, row)
        idx.save(self._state_dir(), restore_crumbs={conv.id: crumbs} if crumbs else None, rewrite=rewrite)
        return Result(True, conv.id, "added to the conversation list; it appears when the app starts")

    # -- delete ----------------------------------------------------------------
    def delete(self, conv, backup_first=False):
        """Remove a conversation everywhere: files, the product's list and every trace.

        No backup is made unless *backup_first* is requested explicitly.
        """
        cid = conv.id
        refused = self._refuse_active(conv, "delete")
        if refused:
            return refused
        details = []
        if backup_first and conv.store and conv.status != inventory.LINKED:
            r = self.backup(conv, incremental=False, stable_name=False)
            details.append(f"backup written: {r.details[0]}")

        # 1. the IDE forgets it (live) — only for conversations the IDE actually knows
        known_live = bool(conv.store) or bool(conv.in_live_sidebar)
        if self.session and known_live:
            try:
                self.session.delete(cid)
                details.append("removed through the IDE (DeleteCascadeTrajectory)")
            except live.LiveError as e:
                return Result(False, cid, f"IDE refused the delete: {e}", details)
            if self._wait_sidebar(cid, False) is False:
                details.append("warning: IDE still lists it; reload the IDE window")
        elif not self.session:
            self._require_index_write()

        # 2. every file and folder the conversation owns (in this product's data dir)
        removed_files, leftovers = 0, []
        for plist in self.profile.per_conversation_paths(cid).values():
            for p in plist:
                if os.path.lexists(p):
                    if archive.remove_path(p):
                        removed_files += 1
                    else:
                        leftovers.append(p)
        details.append(f"removed {removed_files} file/folder item(s) from {self.profile.data_dir}")
        if conv.status == inventory.LINKED:
            details.append(f"its data lives in {conv.data_dir} and was left alone; delete it with that "
                           "app's profile if wanted")
        if leftovers:
            details.append("could not remove (in use?): " + "; ".join(leftovers))

        # 3. traces in the product's shared state, and in other apps that list it
        details += self._purge_traces({cid})
        details += self._purge_elsewhere({cid})

        # 4. prove it
        return self._verdict(cid, details)

    def _verdict(self, cid, details):
        residue = self.traces(cid)
        pending = [t for t in residue if t.startswith(("IDE ", "shared:"))]
        hard = [t for t in residue if t not in pending]
        if hard:
            details += [f"remaining: {t}" for t in hard]
        elif pending:
            details.append(f"remaining references are removed by Clean up once {self.profile.name} "
                           "is closed")
        else:
            details.append("verified: no trace left")
        ok = not hard
        return Result(ok, cid, "deleted" if ok else "partially deleted", details)

    def _purge_elsewhere(self, ids):
        """agy also lists conversations stored by other Antigravity apps: once a conversation's
        data is gone everywhere, drop it from every other app's list index and shared files."""
        gone = {cid for cid in ids if not _exists_anywhere(cid)}
        out = []
        for prof in profiles.ALL:
            if not gone or prof is self.profile or prof.index_kind != "jetbox" or not prof.exists:
                continue
            other = Manager(prof, self.backup_root, allow_live=False)
            theirs = {cid for cid in gone if cid in other.index().ids() or cid in agyfiles.refs(prof)}
            if theirs:
                out += [f"{prof.name}: {d}" for d in other._purge_traces(theirs)]
        return out

    def _purge_traces(self, ids):
        if self.profile.index_kind == "jetbox":
            if not self.shared_writable:
                self.pending.add(ids)
                return [f"deferred while {self.profile.name} runs: its list index and history"]
            idx = self.index(reload=True)
            touched = [cid for cid in ids if idx.remove(cid)]
            if touched:
                idx.save(self._state_dir())
            n = agyfiles.purge(self.profile, ids)
            self._idx = None
            self.pending.save(self.pending.load() - set(ids))
            out = ["removed from the conversation list"] if touched else []
            if n:
                out.append(f"removed {n} history/cache reference(s)")
            return out
        copy = index_mod.backup_file(self.profile.state_db, self._state_dir(), "state.vscdb") \
            if not self.running else None
        n, deferred = crumbs.purge(self.profile, ids, global_ok=not self.running,
                                   open_workspace_ids=live.open_workspace_ids(self.profile, self.snap))
        index_mod.drop_copy(copy)
        self._idx = None
        out = [f"removed {n} IDE reference(s) (sidebar, artifact review, notifications, tabs, history)"] if n else []
        out += [f"deferred while the IDE runs: {d}" for d in deferred]
        return out

    def traces(self, cid):
        """Everything that still refers to *cid*: files, list index, product crumbs."""
        out = []
        for group, plist in self.profile.per_conversation_paths(cid).items():
            out += [f"file {p}" for p in plist if os.path.lexists(p)]
        if self.session:
            try:
                if cid in (self.session.sidebar() or {}):
                    out.append("IDE sidebar (live)")
            except live.LiveError:
                pass
        if self.profile.index_kind == "statedb":
            for place in crumbs.all_refs(self.profile).get(cid, []):
                out.append(f"IDE reference in {place}")
            if not out:
                dbs = crumbs.with_backup(self.profile.state_db)
                for db in crumbs.workspace_dbs(self.profile):
                    dbs += crumbs.with_backup(db)
                for db in dbs:
                    if crumbs.raw_contains(db, {cid}):
                        out.append(f"IDE deleted-data residue in {os.path.relpath(db, self.profile.user_dir)}")
        else:
            if cid in self.index(reload=True).ids():
                out.append("shared: conversation list index")
            for place in agyfiles.refs(self.profile).get(cid, []):
                out.append(f"shared: {place}")
        return out

    def stale_ids(self):
        """Ids whose clean-up is still outstanding.

        IDE: ids referenced by IDE state whose conversation no longer exists anywhere
        (deleted while the IDE ran); ghost sidebar entries are excluded.
        agy / legacy: ids queued by deletes made while the product was running, plus cache
        entries pointing at conversations that exist nowhere. History-only (unsaved)
        sessions are not stale: their prompts are still the user's data."""
        if self.profile.index_kind != "statedb":
            stale = set(self.pending.load())
            hist = agyfiles.history(self.profile)
            listed = set(self.index(reload=True).ids())
            for cid, places in agyfiles.refs(self.profile).items():
                if cid in listed or cid in hist or _exists_anywhere(cid):
                    continue
                stale.add(cid)
            return stale
        refs = crumbs.all_refs(self.profile)
        listed = set(self.index(reload=True).ids())
        return {cid for cid in refs if cid not in listed and not _exists_anywhere(cid)}

    def clean_stale(self):
        stale = self.stale_ids()
        if not stale:
            return Result(True, "-", "nothing to clean")
        if self.profile.index_kind == "jetbox" and not self.shared_writable:
            return Result(False, "-", f"{len(stale)} clean-up(s) pending; close every {self.profile.name} "
                                      "process and run Clean up again")
        details = self._purge_traces(stale)
        return Result(True, "-", f"cleaned references to {len(stale)} deleted conversation(s)", details)

    # -- restore ---------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        cid = manifest["conversation"]["id"]
        src_data_dir = (manifest.get("source") or {}).get("data_dir")
        paths = self.profile.per_conversation_paths(cid)
        present = any(os.path.exists(p) for p in paths["db"][:1] + paths["pb"])
        details = []
        if present and overwrite and agyfiles.is_held(paths["presence"][0]):
            return Result(False, cid, "open in a running agy session; exit it before replacing it")
        if present and not overwrite:
            details.append("conversation already on disk; files left untouched "
                           "(choose 'replace existing' to overwrite it)")
        else:
            if self.session and present:
                # the language server may hold the old store open
                try:
                    self.session.delete(cid)
                    details.append("replaced the loaded copy through the IDE")
                except live.LiveError:
                    pass
            trash = self._dir("_replaced", datetime.now().strftime("%Y%m%d-%H%M%S")) if overwrite else None
            written = archive.extract(path, self.profile, manifest, overwrite=overwrite, trash_dir=trash)
            details.append(f"restored {len(written)} item(s) into {self.profile.data_dir}")
            if trash and os.listdir(trash):
                details.append(f"replaced items kept in {trash}")
            self.pending.save(self.pending.load() - {cid})
        if not register:
            return Result(True, cid, "files restored (not registered)", details)

        conv = next((c for c in self.scan() if c.id == cid), None)
        if conv is None:
            return Result(False, cid, "restored files but conversation not found afterwards", details)
        if self.profile.reindexes_on_start:
            r = self.revive(conv)
            r.details = details + r.details
            return r
        rewrite = None
        if src_data_dir and os.path.normcase(src_data_dir) != os.path.normcase(self.profile.data_dir):
            rewrite = (_vscode_uri(src_data_dir), _vscode_uri(self.profile.data_dir))
        r = self.revive(conv, index_row=manifest.get("index_row"), crumbs=manifest.get("crumbs"),
                        rewrite=rewrite)
        r.details = details + r.details
        return r

    def import_from_dir(self, data_dir, cid, overwrite=False):
        """Bring a conversation in from another data folder (e.g. a stray copy found by
        discovery). It goes through a verified temporary archive, exactly like a
        backup + restore, so nothing in *data_dir* is modified."""
        src = profiles.relocated(self.profile, data_dir)
        hits = [x for x in inventory.discover_ids(src) if x.startswith(cid.lower())]
        if len(hits) != 1:
            return Result(False, cid, f"{'no' if not hits else 'more than one'} session matching '{cid}' "
                                      f"in {data_dir}")
        cid = hits[0]
        conv = inventory._describe(src, cid, None)
        if not conv.store and not conv.size:
            return Result(False, cid, f"nothing for {cid} in {data_dir}")
        tmp = tempfile.mkdtemp(prefix="clisessionmanager_import_")
        try:
            path = os.path.join(tmp, archive.archive_name(conv))
            archive.create(src, conv, path)
            r = self.restore(path, overwrite=overwrite)
            r.details.insert(0, f"imported from {data_dir}")
            return r
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # -- maintenance -------------------------------------------------------------
    def purge_ghost(self, conv):
        if conv.status != inventory.GHOST:
            return Result(False, conv.id, "not a ghost entry")
        if self.session:
            try:
                self.session.delete(conv.id)
            except live.LiveError as e:
                return Result(False, conv.id, f"IDE refused: {e}")
            return Result(True, conv.id, "removed from the IDE sidebar (live)")
        self._require_index_write()
        details = self._purge_traces({conv.id})
        return Result(True, conv.id, "removed broken list entry" if self.shared_writable else "queued", details)


def _vscode_uri(path):
    """Match how the IDE spells file URIs in state.vscdb: file:///c%3A/Users/..."""
    p = os.path.abspath(path).replace("\\", "/")
    if len(p) > 1 and p[1] == ":":
        p = p[0].lower() + "%3A" + p[2:]
    return "file:///" + p.lstrip("/")
