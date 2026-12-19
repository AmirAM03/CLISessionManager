"""DeepSeek Harness as a CLISessionManager provider."""

import glob
import os
import re

from .. import base
from ..base import Action, Finding, Mode, State
from ..antigravity.provider import _around, _human
from . import ops, store as st

STATES = [
    State(ops.LISTED, "listed", "green", "in DeepSeek Harness's session list"),
    State(ops.ARCHIVED, "archived", "blue", "in DeepSeek Harness's archive; its conversation is kept",
          "Revive it to unarchive it"),
    State(ops.UNLISTED, "unlisted", "yellow", "its conversation is on disk, but no project lists it, so DeepSeek "
          "Harness never shows it", "Revive it to put it back into its project's list"),
    State(ops.SUBAGENT, "sub-agent", "cyan", "a sub-agent run; DeepSeek Harness shows it inside its parent session, "
          "and CLISessionManager backs it up and deletes it together with the parent", "", listed=False),
    State(ops.MISSING, "missing", "red", "the session list names it, but its conversation is gone",
          "Restore it from a backup, or run Clean up to drop it from the list"),
    State(ops.UNREADABLE, "unreadable", "red", "a session folder whose log has no readable first line",
          "Back it up, then delete it"),
]

FLAGS = {
    ops.ACTIVE: State(ops.ACTIVE, "● active", "green", "being written right now by DeepSeek Harness or its CLI; CLISessionManager "
                      "will not modify it"),
    ops.PINNED: State(ops.PINNED, "📌 pinned", "yellow", "pinned in DeepSeek Harness"),
}


class DeepSeekHarnessProvider(base.Provider):
    key = ops.KEY
    name = "DeepSeek Harness"
    family = "DeepSeek"
    aliases = ("deepseek", "deepseek-harness", "harness")
    states = STATES
    flags = FLAGS
    capabilities = frozenset({base.BACKUP, base.RESTORE, base.REVIVE, base.DELETE, base.SEARCH, base.CLEAN})
    backup_note = "Each session becomes one verified .agcm archive: its log, its cache and its sub-agent sessions, " \
                  "plus where the session list showed it."

    def __init__(self, root=None):
        self._root = root

    @property
    def store(self):
        return st.Store(self._root)          # resolved per call: $DSH_HOME may change

    def detected(self):
        return self.store.exists

    def locations(self):
        s = self.store
        return [("sessions", s.sessions), ("session list", s.registry_file), ("session cache", s.cache_dir)]

    def open(self, backup_root=None):
        return ops.Manager(backup_root, self.store)

    def mode(self, mgr):
        if mgr.registry.problem:
            return Mode("broken", "red", f"BROKEN — DeepSeek Harness cannot read its session list: "
                                         f"{mgr.registry.problem}. Quit it and run Clean up")
        if mgr.app_running:
            return Mode("running", "yellow", "RUNNING — DeepSeek Harness is open and keeps its session list in memory: "
                                             "CLISessionManager only reads and backs up. Quit it (also from the tray) to change "
                                             "sessions")
        return Mode("offline", "cyan", "OFFLINE — DeepSeek Harness is not running; every change applies at once")

    def session_ops(self, s):
        if ops.ACTIVE in s.flags:
            return {"backup"}
        out = {"delete"}
        if s.store or s.status == ops.UNREADABLE:
            out.add("backup")
        if s.status in (ops.ARCHIVED, ops.UNLISTED):
            out.add("revive")
        return out

    # -- show ----------------------------------------------------------------------
    def details(self, mgr, c):
        rows = []
        c_ = c.cache
        wid = mgr.registry.owner(c.id)
        if wid:
            w = mgr.registry.workspaces[wid]
            rows.append(("project", f'{w.get("title")} ({w.get("path")})'))
        if c.parent_id:
            rows.append(("parent session", c.parent_id))
        if c.children:
            rows.append(("sub-agent sessions", ", ".join(c.children)))
        stats = c_.get("sessionStats") or {}
        if stats:
            rows.append(("turns", f'{stats.get("turns", 0)} turn(s), {stats.get("steps", 0)} step(s)'))
        if c.header and c.header.get("agentPreset"):
            rows.append(("agent preset", c.header["agentPreset"]))
        if c_.get("sandboxMode"):
            rows.append(("sandbox", str(c_["sandboxMode"])))
        if c.log and c.log.endswith(".zstd") and st.FRAME is None:
            rows.append(("note", "install the zstandard package (or use Python 3.14) to read the prompts"))
        for group, plist in c.paths.items():
            for p in plist:
                if os.path.exists(p):
                    rows.append((f"path:{group}", p))
        backups = _archives(mgr).get(c.id)
        if backups:
            rows.append(("backups", "\n".join(backups)))
        return rows

    # -- search --------------------------------------------------------------------
    def search(self, mgr, c, query, deep=False):
        q = query.lower()
        hits = []
        for label, value in (("title", c.title), ("id", c.id), ("folder", c.workspace)):
            if value and q in value.lower():
                hits.append((label, _around(value, q)))
        for e in c.prompts:
            if q in e["text"].lower():
                hits.append(("prompt", _around(e["text"], q)))
                if len(hits) > 4:
                    break
        if deep and c.log:
            for e in st.iter_events(c.log):
                kind = e.get("type")
                if kind in ("user/message", "assistant/message"):
                    text = st.message_text(e)
                    if q in text.lower():
                        hits.append((kind.split("/")[0], _around(text, q)))
                        if len(hits) > 8:
                            break
        return hits

    # -- doctor --------------------------------------------------------------------
    def doctor(self, mgr, convs):
        out = []
        by = {}
        for c in convs:
            by.setdefault(c.status, []).append(c)
        archives = _archives(mgr)

        def ids(cs):
            return [c.id for c in cs]

        if mgr.registry.problem:
            out.append(Finding("error", f"DeepSeek Harness cannot read its session list: {mgr.registry.problem}",
                               "Quit DeepSeek Harness (also from the tray), then run Clean up: CLISessionManager rewrites the "
                               "list the way the app writes it, or sets an unreadable one aside so the app rebuilds it.",
                               actions=[Action("clean", "Repair the session list")]))
        if mgr.app_running:
            out.append(Finding("info", "DeepSeek Harness is running: CLISessionManager only reads and backs up",
                               "Quit it (also from the tray) to revive, restore or delete."))
        if st.FRAME is None:
            out.append(Finding("warn", "zstd is not available, so sessions cannot be read",
                               "Install the zstandard package (pip install zstandard) or use Python 3.14."))
        missing = by.get(ops.MISSING, [])
        if missing:
            restorable = [c for c in missing if c.id in archives]
            acts = [Action("clean", "Drop them from the list")]
            if restorable:
                acts.insert(0, Action("restore", f"Restore {len(restorable)} from backup", ids(restorable),
                                      [archives[c.id][0] for c in restorable]))
            out.append(Finding("warn", f"{len(missing)} session(s) are in the session list but their conversation is "
                                       "gone", "", ids(missing), acts))
        unlisted = by.get(ops.UNLISTED, [])
        if unlisted:
            out.append(Finding("warn", f"{len(unlisted)} session(s) are on disk but no project lists them, so DeepSeek "
                                       "Harness never shows them", "", ids(unlisted),
                               [Action("revive", "Put them back into the list", ids(unlisted))]))
        unreadable = by.get(ops.UNREADABLE, [])
        if unreadable:
            out.append(Finding("warn", f"{len(unreadable)} session folder(s) cannot be read "
                                       f"({_human(sum(c.size for c in unreadable))})",
                               "Back them up, then delete them.", ids(unreadable),
                               [Action("backup", "Back them up", ids(unreadable))]))
        archived = by.get(ops.ARCHIVED, [])
        if archived:
            out.append(Finding("info", f"{len(archived)} archived session(s); their conversations are kept", "",
                               ids(archived), [Action("filter", "Show them", params={"state": ops.ARCHIVED}),
                                               Action("revive", "Unarchive all", ids(archived))]))
        known = {c.id for c in convs if c.status != ops.MISSING}
        backup_only = sorted(cid for cid in archives if cid not in known)
        if backup_only:
            out.append(Finding("warn", f"{len(backup_only)} session(s) exist only in backups", "Restore them to "
                                       "bring them back.", backup_only,
                               [Action("restore", "Restore all", backup_only, [archives[i][0] for i in backup_only])]))
        if not [f for f in out if f.level not in ("info", "ok")]:
            out.insert(0, Finding("ok", "no problems found"))
        return out


def _archives(mgr):
    out = {}
    for path in glob.glob(os.path.join(glob.escape(mgr.backup_root), ops.KEY, "*.agcm")):
        m = re.search(ops.ARCHIVE_ID, os.path.basename(path))
        if m:
            out.setdefault(m.group(1), []).append(path)
    return out


PROVIDERS = [DeepSeekHarnessProvider()]
