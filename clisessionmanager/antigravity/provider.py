"""Antigravity products (IDE, agy CLI, legacy app) as CLISessionManager providers."""

import glob
import os
import re

from .. import base
from ..base import Action, Finding, Mode, State
from . import convdb, inventory as inv, live, profiles
from .models import uri_to_path
from .ops import Manager

ARCHIVE_ID = re.compile(r"__([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.agcm$")

IDE_STATES = [
    State(inv.VISIBLE, "visible", "green", "on disk and listed in the IDE sidebar"),
    State(inv.HIDDEN, "hidden", "yellow", "complete on disk but missing from the IDE sidebar",
          "Revive it to put it back in the sidebar"),
    State(inv.GHOST, "ghost", "red", "listed in the sidebar but its data is gone",
          "Restore it from a backup, or purge the broken entry"),
    State(inv.ORPHAN, "orphan", "magenta", "only leftover artifact / recording folders remain",
          "Back it up or delete it"),
]

LEGACY_STATES = [
    State(inv.VISIBLE, "visible", "green", "on disk and listed by the app"),
    State(inv.HIDDEN, "hidden", "yellow", "complete on disk but missing from the app's list",
          "Revive it to put it back in the list"),
    State(inv.GHOST, "ghost", "red", "listed by the app but its data is gone",
          "Restore it from a backup, or purge the broken entry"),
    State(inv.ORPHAN, "orphan", "magenta", "only leftover artifact / annotation files remain",
          "Back it up or delete it"),
]

AGY_STATES = [
    State(inv.VISIBLE, "listed", "green", "on disk and offered by /resume"),
    State(inv.HIDDEN, "unindexed", "yellow", "on disk but not in agy's index yet; agy re-lists it by "
          "itself the next time it starts", "Revive it now, or open it: agy --conversation <id>"),
    State(inv.INTERNAL, "sub-agent", "cyan", "run by a sub-agent of another conversation; agy keeps "
          "these out of /resume on purpose", "Open it with: agy --conversation <id>"),
    State(inv.LINKED, "linked", "blue", "listed by agy, but its data is stored by another Antigravity app"),
    State(inv.GHOST, "ghost", "red", "in agy's index but its data is gone",
          "Restore it from a backup, or purge the broken entry"),
    State(inv.ORPHAN, "orphan", "magenta", "only leftover brain / annotation files remain",
          "Back it up or delete it"),
    State(inv.UNSAVED, "unsaved", "grey", "session was started but never saved; only the prompts "
          "typed into it remain (history.jsonl)", "Read its prompts here, or delete it to forget them",
          listed=False),
]

AGY_FLAGS = {inv.ACTIVE: State(inv.ACTIVE, "● active", "green",
                               "open in a running agy session; CLISessionManager will not modify it")}


class AntigravityProvider(base.Provider):
    family = "Antigravity"
    capabilities = frozenset({base.BACKUP, base.RESTORE, base.REVIVE, base.DELETE, base.CLEAN,
                              base.PURGE_GHOSTS, base.SEARCH})

    def __init__(self, profile, states, flags=None):
        self.profile = profile
        self.key = profile.key
        self.name = profile.name
        self.aliases = profile.aliases
        self.states = states
        self.flags = flags or {}

    def detected(self):
        return self.profile.exists

    def locations(self):
        p = self.profile
        out = [("data", p.data_dir)]
        out += [("list index", path) for path in p.index_paths if path]
        if p.index_kind == "jetbox" and os.path.isfile(p.history_file):
            out.append(("prompt history", p.history_file))
        return out

    def open(self, backup_root=None):
        return Manager(self.profile, backup_root=backup_root)

    backup_skip = ("Skip browser recordings", "they can be very large")
    backup_note = "Each session becomes one verified .agcm archive (conversation, artifacts, recordings, list entry)."

    def session_ops(self, c):
        out = set()
        if (c.store or c.size) and c.status not in (inv.GHOST, inv.LINKED, inv.UNSAVED):
            out.add("backup")
        if c.status == inv.HIDDEN:
            out.add("revive")
        if c.status == inv.GHOST:
            out.add("purge-ghosts")
        if inv.ACTIVE not in c.flags:
            out.add("delete")
        return out

    def mode(self, mgr):
        n = len(live.running_pids(self.profile, mgr.snap))
        if mgr.mode == "live":
            s = mgr.session
            return Mode("live", "green", f"LIVE — running; changes go through its language server "
                                         f"(pid {s.pid}, port {s.port}) and show immediately")
        if mgr.mode == "running":
            return Mode("running", "yellow", f"RUNNING — {n} agy process(es); open sessions are read-only, "
                                             "index/history clean-up waits until agy is closed")
        if mgr.mode == "blocked":
            return Mode("blocked", "red", "BLOCKED — running but its language server is not reachable; "
                                          "list changes are disabled")
        return Mode("offline", "cyan", "OFFLINE — not running; changes apply on next start")

    # -- show ------------------------------------------------------------------
    def details(self, mgr, c):
        rows = []
        if c.data_dir and os.path.normcase(c.data_dir) != os.path.normcase(self.profile.data_dir):
            rows.append(("stored by", c.data_dir))
        if self.profile.index_kind == "jetbox" and c.store:
            rows.append(("open with", f"agy --conversation {c.id}" if self.key == "agy"
                         else f"(in {self.name})"))
        if c.parent_id:
            rows.append(("parent", c.parent_id))
        for group, plist in self.profile.per_conversation_paths(c.id).items():
            for p in plist:
                if os.path.exists(p):
                    rows.append((f"path:{group}", p))
        backups = self._archives(mgr).get(c.id)
        if backups:
            rows.append(("backups", "\n".join(backups)))
        return rows

    # -- search ----------------------------------------------------------------
    def search(self, mgr, c, query, deep=False):
        q = query.lower()
        hits = []
        for label, value in (("title", c.title), ("id", c.id), ("workspace", uri_to_path(c.workspace))):
            if value and q in value.lower():
                hits.append((label, value))
        for e in c.prompts:
            if q in e["text"].lower():
                hits.append(("prompt", _around(e["text"], q)))
                if len(hits) > 4:
                    break
        if deep:
            paths = _at(self.profile, c.data_dir or self.profile.data_dir).per_conversation_paths(c.id)
            if c.store == "db":
                try:
                    for idx, snip in convdb.search_steps(paths["db"][0], query):
                        hits.append((f"step {idx}", snip))
                except Exception:
                    pass
            brain = paths["brain"][0]
            for f in _text_files(brain):
                try:
                    with open(f, encoding="utf-8", errors="ignore") as fh:
                        text = fh.read()
                except OSError:
                    continue
                if q in text.lower():
                    hits.append((os.path.relpath(f, brain), _around(text, q)))
                    if len(hits) > 8:
                        break
        return hits

    # -- doctor ----------------------------------------------------------------
    def _archives(self, mgr):
        """id -> archive paths found under the backup root (all profiles)."""
        out = {}
        for path in glob.glob(os.path.join(mgr.backup_root, "*", "*.agcm")):
            m = ARCHIVE_ID.search(os.path.basename(path))
            if m:
                out.setdefault(m.group(1), []).append(path)
        return out

    def doctor(self, mgr, convs):
        out = []
        by = {}
        for c in convs:
            by.setdefault(c.status, []).append(c)
        archives = self._archives(mgr)
        known = {c.id for c in convs}

        def ids(cs):
            return [c.id for c in cs]

        if mgr.mode == "blocked":
            out.append(Finding("warn", f"{self.name} is running but unreachable; list changes are blocked",
                               "Wait until it has fully started, or close it, then refresh."))
        hidden = by.get(inv.HIDDEN, [])
        if hidden:
            if self.profile.reindexes_on_start:
                out.append(Finding("info", f"{len(hidden)} conversation(s) on disk are not indexed yet; agy "
                                           "re-lists them by itself on its next start", "", ids(hidden),
                                   [Action("revive", "Re-index now", ids(hidden))]))
            else:
                out.append(Finding("warn", f"{len(hidden)} hidden conversation(s): complete on disk but not "
                                           "listed", "Revive them to make them show up again.", ids(hidden),
                                   [Action("revive", "Revive all hidden", ids(hidden))]))
        ghosts = by.get(inv.GHOST, [])
        if ghosts:
            restorable = [c for c in ghosts if c.id in archives]
            acts = []
            if restorable:
                acts.append(Action("restore", f"Restore {len(restorable)} from backup", ids(restorable),
                                   [archives[c.id][0] for c in restorable]))
            acts.append(Action("purge-ghosts", "Purge broken entries", ids(ghosts), danger=True))
            out.append(Finding("error", f"{len(ghosts)} ghost entr(y/ies): listed but the data is gone"
                               + (f" ({len(restorable)} have a backup)" if restorable else ""),
                               "Restore them from a backup, or purge the broken entries.", ids(ghosts), acts))
        orphans = by.get(inv.ORPHAN, [])
        if orphans:
            size = sum(c.size for c in orphans)
            out.append(Finding("warn", f"{len(orphans)} orphan(s): only leftover files remain "
                                       f"({_human(size)})", "Back them up if they matter, otherwise delete them.",
                               ids(orphans), [Action("backup", "Back up", ids(orphans)),
                                              Action("delete", "Delete", ids(orphans), danger=True)]))
        empty = [c for c in convs if c.store and c.step_count == 0 and c.status != inv.LINKED]
        if empty:
            out.append(Finding("info", f"{len(empty)} empty conversation(s) with no steps", "", ids(empty),
                               [Action("delete", "Delete empty", ids(empty), danger=True)]))
        unsaved = by.get(inv.UNSAVED, [])
        if unsaved:
            with_text = [c for c in unsaved if not c.title.startswith("(commands only")]
            out.append(Finding("info", f"{len(unsaved)} session(s) were never saved; "
                                       f"{len(with_text)} still have typed prompts in history", "", ids(unsaved),
                               [Action("filter", "Show them", params={"state": inv.UNSAVED})]))
        if by.get(inv.INTERNAL):
            out.append(Finding("info", f"{len(by[inv.INTERNAL])} sub-agent conversation(s) (kept out of "
                                       "/resume by agy on purpose)", "", ids(by[inv.INTERNAL]),
                               [Action("filter", "Show them", params={"state": inv.INTERNAL})]))
        if by.get(inv.LINKED):
            out.append(Finding("info", f"{len(by[inv.LINKED])} conversation(s) listed here are stored by "
                                       "another Antigravity app", "", ids(by[inv.LINKED]),
                               [Action("filter", "Show them", params={"state": inv.LINKED})]))
        stale = mgr.stale_ids()
        if stale:
            out.append(Finding("warn", f"{len(stale)} deleted conversation(s) still referenced by "
                                       f"{self.name}'s own files",
                               f"Close {self.name} first, then clean up." if mgr.running else "",
                               sorted(stale), [Action("clean", "Clean up", sorted(stale))]))
        if self.profile.index_kind == "jetbox":
            idx = mgr.index()
            pb_only = set(idx.entries) - idx.mirror
            db_only = idx.mirror - set(idx.entries) - set(idx.foreign)
            if os.path.isfile(self.profile.summaries_db) and (pb_only or db_only):
                out.append(Finding("info", f"index copies differ ({len(pb_only)} only in the .pb file, "
                                           f"{len(db_only)} only in conversation_summaries.db); "
                                           f"{self.name} re-syncs them when it starts", "",
                                   sorted(pb_only | db_only)))
        folder = os.path.join(mgr.backup_root, self.key)
        backup_only = sorted(cid for cid, paths in archives.items()
                             if cid not in known and any(os.sep + self.key + os.sep in p for p in paths))
        if backup_only:
            out.append(Finding("warn", f"{len(backup_only)} conversation(s) exist only in backups ({folder})",
                               "Restore them to bring them back.", backup_only,
                               [Action("restore", "Restore all", backup_only,
                                       [archives[cid][0] for cid in backup_only])]))
        if not out:
            out.append(Finding("ok", "no problems found"))
        return out


def _human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _around(text, q, width=60):
    i = text.lower().find(q)
    if i < 0:
        return " ".join(text.split())[:2 * width]
    s = text[max(0, i - width): i + len(q) + width]
    return " ".join(s.split())


def _text_files(root):
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.endswith((".md", ".jsonl", ".txt", ".json")) and not f.endswith(".metadata.json"):
                yield os.path.join(dirpath, f)


def _at(profile, data_dir):
    """The profile owning *data_dir* (a linked conversation lives in another app)."""
    for p in profiles.ALL:
        if os.path.normcase(p.data_dir) == os.path.normcase(data_dir):
            return p
    return profile


PROVIDERS = [
    AntigravityProvider(profiles.CLI, AGY_STATES, AGY_FLAGS),
    AntigravityProvider(profiles.IDE, IDE_STATES),
    AntigravityProvider(profiles.LEGACY, LEGACY_STATES),
]
