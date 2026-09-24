"""
High-level operations, each aligned with how the IDE itself behaves.

Two execution modes, chosen automatically:

  LIVE     the IDE is running and its language server is reachable.
           delete  -> DeleteCascadeTrajectory (the IDE's own delete), then sweep leftovers
           revive  -> LoadTrajectory, which makes the IDE list the conversation
  OFFLINE  the IDE is closed.
           delete  -> remove files + index row + every IDE trace (crumbs.py)
           revive  -> write a sidebar row (saved from the backup, or rebuilt from the .db)

If the IDE is running but its language server cannot be reached, index writes are
refused: the IDE would silently overwrite them from memory.
"""

import os
import time
from dataclasses import dataclass, field
from datetime import datetime

from . import archive, crumbs, index as index_mod, inventory, live, models, profiles, wire
from .convdb import read_meta


class OpError(RuntimeError):
    pass


def default_backup_root():
    return os.path.join(profiles.home(), "AGCM_Backups")


@dataclass
class Result:
    ok: bool
    cid: str
    message: str
    details: list = field(default_factory=list)


class Manager:
    def __init__(self, profile, backup_root=None, allow_live=True):
        self.profile = profile
        self.backup_root = backup_root or default_backup_root()
        self.allow_live = allow_live
        self.snap = live.snapshot_processes()
        self.running = live.ide_running(profile, self.snap)
        self.session = live.connect(profile, self.snap) if (allow_live and self.running) else None
        self._idx = None

    # -- state ---------------------------------------------------------------
    @property
    def mode(self):
        if self.session:
            return "live"
        return "blocked" if self.running else "offline"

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

    def _require_index_write(self):
        if self.running:
            raise OpError(
                f"{self.profile.name} is running but its language server could not be reached, so "
                "the sidebar cannot be changed safely. Close the IDE (or wait until it has fully "
                "started) and try again.")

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

    # -- backup --------------------------------------------------------------
    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6,
               stable_name=True, progress=None):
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

    # -- revive (register in sidebar) -------------------------------------
    def revive(self, conv, index_row=None, crumbs=None, rewrite=None):
        if not conv.store:
            return Result(False, conv.id, "no conversation store on disk — restore it from a backup first")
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
        bdir = idx.save(self._dir("_state"), restore_crumbs={conv.id: crumbs} if crumbs else None,
                        rewrite=rewrite)
        return Result(True, conv.id, "added to the sidebar index; it will appear when the IDE starts",
                      [f"previous index saved to {bdir}"] if bdir else [])

    # -- delete ----------------------------------------------------------------
    def delete(self, conv, backup_first=False):
        """Remove a conversation everywhere: files, IDE sidebar and every IDE-side trace.

        No backup is made unless *backup_first* is requested explicitly.
        """
        cid = conv.id
        details = []
        if backup_first and conv.status != inventory.GHOST:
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

        # 2. every file and folder the conversation owns
        removed_files, leftovers = 0, []
        for plist in self.profile.per_conversation_paths(cid).values():
            for p in plist:
                if os.path.lexists(p):
                    if archive.remove_path(p):
                        removed_files += 1
                    else:
                        leftovers.append(p)
        details.append(f"removed {removed_files} file/folder item(s) from {self.profile.data_dir}")
        if leftovers:
            details.append("could not remove (in use?): " + "; ".join(leftovers))

        # 3. IDE-side traces (sidebar row, review state, notifications, tabs, history)
        details += self._purge_traces({cid})

        # 4. prove it
        residue = self.traces(cid)
        pending = [t for t in residue if t.startswith("IDE ")]
        hard = [t for t in residue if not t.startswith("IDE ")]
        if hard:
            details += [f"remaining: {t}" for t in hard]
        elif pending:
            details.append("remaining IDE references are cleaned automatically the next time this "
                           "tool runs with the IDE closed (or run: agcm clean)")
        else:
            details.append("verified: no trace left on disk or in the IDE")
        ok = not hard
        return Result(ok, cid, "deleted" if ok else "partially deleted", details)

    def _purge_traces(self, ids):
        if not self.profile.index_kind == "statedb":
            idx = self.index()
            for cid in ids:
                idx.remove(cid)
            idx.save(self._dir("_state"))
            return ["removed from the sidebar index"]
        if not self.running:
            index_mod.backup_file(self.profile.state_db, self._dir("_state"), "state.vscdb")
        n, deferred = crumbs.purge(self.profile, ids, global_ok=not self.running,
                                   open_workspace_ids=live.open_workspace_ids(self.profile, self.snap))
        self._idx = None
        out = [f"removed {n} IDE reference(s) (sidebar, artifact review, notifications, tabs, history)"] if n else []
        out += [f"deferred while the IDE runs: {d}" for d in deferred]
        return out

    def traces(self, cid):
        """Everything that still refers to *cid*: files, sidebar, IDE crumbs."""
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
        elif cid in self.index(reload=True).ids():
            out.append("IDE reference in sidebar index")
        return out

    def stale_ids(self):
        """Ids still referenced by the IDE whose conversation no longer exists anywhere
        (e.g. deleted while the IDE was running). Ghost sidebar entries are excluded —
        those are reported separately and may be restored from a backup."""
        if self.profile.index_kind != "statedb":
            return set()
        refs = crumbs.all_refs(self.profile)
        listed = set(self.index(reload=True).ids())
        stale = set()
        for cid, places in refs.items():
            if cid in listed:
                continue
            if any(os.path.lexists(p) for prof in profiles.ALL
                   for pl in prof.per_conversation_paths(cid).values() for p in pl):
                continue            # still exists (in this or another installation)
            stale.add(cid)
        return stale

    def clean_stale(self):
        stale = self.stale_ids()
        if not stale:
            return Result(True, "-", "no stale IDE references")
        details = self._purge_traces(stale)
        return Result(True, "-", f"cleaned references to {len(stale)} deleted conversation(s)", details)

    # -- restore ---------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        cid = manifest["conversation"]["id"]
        src_data_dir = (manifest.get("source") or {}).get("data_dir")
        present = any(os.path.exists(p) for p in
                      self.profile.per_conversation_paths(cid)["db"][:1] + self.profile.per_conversation_paths(cid)["pb"])
        details = []
        if present and not overwrite:
            details.append("conversation already on disk; files left untouched (use --force to replace)")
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
        if not register:
            return Result(True, cid, "files restored (not registered)", details)

        conv = next((c for c in self.scan() if c.id == cid), None)
        if conv is None:
            return Result(False, cid, "restored files but conversation not found afterwards", details)
        rewrite = None
        if src_data_dir and os.path.normcase(src_data_dir) != os.path.normcase(self.profile.data_dir):
            rewrite = (_vscode_uri(src_data_dir), _vscode_uri(self.profile.data_dir))
        r = self.revive(conv, index_row=manifest.get("index_row"), crumbs=manifest.get("crumbs"),
                        rewrite=rewrite)
        r.details = details + r.details
        return r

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
        return Result(True, conv.id, "removed broken sidebar entry", self._purge_traces({conv.id}))


def _vscode_uri(path):
    """Match how the IDE spells file URIs in state.vscdb: file:///c%3A/Users/..."""
    p = os.path.abspath(path).replace("\\", "/")
    if len(p) > 1 and p[1] == ":":
        p = p[0].lower() + "%3A" + p[2:]
    return "file:///" + p.lstrip("/")
