"""OpenCode as a CLISessionManager provider."""

import glob
import json
import os
import re

from .. import base
from ..base import Action, Finding, Mode, State
from ..antigravity.provider import _around
from . import ops, store as st

STATES = [
    State(ops.LISTED, "listed", "green", "in OpenCode's session list when it runs in the session's folder"),
    State(ops.ARCHIVED, "archived", "blue", "archived in OpenCode; its conversation is kept", "Unarchive it"),
    State(ops.STRANDED, "stranded", "yellow", "its folder no longer exists (moved, renamed or deleted), so no project "
          "offers it", "Move it to the folder where the project lives now"),
    State(ops.SUBAGENT, "sub-agent", "cyan", "a sub-agent run; OpenCode shows it inside its parent session, and CLISessionManager "
          "backs it up and deletes it together with the parent", "", listed=False),
    State(ops.ORPHAN, "orphan", "red", "a sub-agent run whose parent session is gone, so OpenCode never lists it",
          "Back it up or delete it"),
]

FLAGS = {
    ops.ACTIVE: State(ops.ACTIVE, "● active", "green", "its agent is working right now; CLISessionManager will not modify it"),
    ops.SUSPENDED: State(ops.SUSPENDED, "⏸ suspended", "yellow", "interrupted in the middle of its work; OpenCode "
                         "resumes it by itself the next time its server starts"),
    ops.PINNED: State(ops.PINNED, "📌 pinned", "yellow", "pinned in OpenCode"),
}


class OpenCodeProvider(base.Provider):
    key = ops.KEY
    name = "OpenCode"
    family = "OpenCode"
    aliases = ("oc",)
    states = STATES
    flags = FLAGS
    capabilities = frozenset({base.BACKUP, base.RESTORE, base.REVIVE, base.DELETE, base.SEARCH, base.MOVE, base.CLEAN})
    revive_label = "Unarchive"
    backup_note = "Each session becomes one verified .agcm archive: its conversation, its sub-agent sessions and the " \
                  "command outputs they name. A restored session never starts working by itself."

    def __init__(self, data=None, state=None):
        self._dirs = data, state

    @property
    def store(self):
        return st.Store(*self._dirs)         # resolved per call: $XDG_DATA_HOME may change

    def detected(self):
        return self.store.exists

    def locations(self):
        s = self.store
        return [("sessions", s.db), ("command outputs", os.path.join(s.root, "shell")), ("state", s.state)]

    def open(self, backup_root=None):
        return ops.Manager(backup_root, self.store)

    def mode(self, mgr):
        if mgr.problem:
            return Mode("broken", "red", f"NOT READABLE — {mgr.problem}")
        if mgr.server:
            return Mode("live", "green", "LIVE — OpenCode's background server is running and makes the changes itself; "
                                         "they apply at once")
        if mgr.blocked:
            return Mode("blocked", "yellow", "RUNNING — OpenCode runs without its background server: CLISessionManager only reads and "
                                             "backs up. Quit it to change sessions")
        return Mode("offline", "cyan", "OFFLINE — OpenCode is not running; every change applies at once")

    def session_ops(self, s):
        if ops.ACTIVE in s.flags:
            return {"backup"}
        out = {"backup", "delete"}
        if s.status == ops.ARCHIVED:
            out.add("revive")
        if not s.parent_id:
            out.add("move")
        return out

    # -- show ----------------------------------------------------------------------
    def details(self, mgr, c):
        r = c.row
        command = f"opencode --session {c.id}"
        rows = [("open with", f'cd "{c.workspace}"; {command}' if os.path.isdir(c.workspace) else command)]
        if c.parent_id:
            rows.append(("parent session", c.parent_id))
        if r.get("fork_session_id"):
            rows.append(("forked from", r["fork_session_id"]))
        if c.children:
            rows.append(("sub-agent sessions", ", ".join(c.children)))
        if r.get("agent"):
            rows.append(("agent", r["agent"]))
        try:
            m = json.loads(r.get("model") or "{}")
            if m.get("id"):
                rows.append(("model", f'{m.get("providerID")}/{m["id"]}'))
        except (ValueError, AttributeError):
            pass
        rows.append(("tokens", f'{r.get("tokens_input") or 0:,} in, {r.get("tokens_output") or 0:,} out, '
                               f'{r.get("tokens_cache_read") or 0:,} from cache'))
        if r.get("cost"):
            rows.append(("cost", f'${r["cost"]:.2f}'))
        rows.append(("OpenCode version", r.get("version") or "?"))
        rows.append(("path:database (all sessions)", mgr.store.db))
        backups = _archives(mgr).get(c.id)
        if backups:
            rows.append(("backups", "\n".join(backups)))
        return rows

    # -- search --------------------------------------------------------------------
    def search(self, mgr, c, query, deep=False):
        q = query.lower()
        hits = [(label, _around(value, q)) for label, value in (("title", c.title), ("id", c.id), ("folder", c.workspace))
                if value and q in value.lower()]
        hits += [("prompt", _around(e["text"], q)) for e in c.prompts if q in e["text"].lower()][:4]
        if deep:
            con = mgr.store.read()
            try:
                for sql in ("SELECT type, data FROM session_part WHERE session_id=? ORDER BY time_created",
                            "SELECT type, data FROM session_message WHERE session_id=? AND type<>'user' ORDER BY seq"):
                    for kind, data in con.execute(sql, (c.id,)):
                        text = next((t for t in _strings(data) if q in t.lower()), None)
                        if text:
                            hits.append((kind, _around(text, q)))
                            if len(hits) > 8:
                                return hits
            finally:
                con.close()
        return hits

    # -- doctor --------------------------------------------------------------------
    def doctor(self, mgr, convs):
        if mgr.problem:
            return [Finding("error", f"CLISessionManager cannot read OpenCode's sessions: {mgr.problem}")]
        out, by = [], {}
        for c in convs:
            by.setdefault(c.status, []).append(c)

        def ids(cs):
            return [c.id for c in cs]

        if mgr.blocked:
            out.append(Finding("info", "OpenCode runs without its background server: CLISessionManager only reads and backs up",
                               "Quit it to change sessions."))
        folders = {}
        for c in by.get(ops.STRANDED, []):
            folders.setdefault(c.workspace, []).append(c)
        for folder, cs in sorted(folders.items()):
            to = _moved_to(folder, convs)
            out.append(Finding("warn", f"{len(cs)} session(s) belong to {folder}, which no longer exists",
                               f"It looks like {to} now." if to else "Move them to where the project lives now.", ids(cs),
                               [Action("move", f"Move to {to}", ids(cs), params={"to": to})] if to else []))
        suspended = [c for c in convs if ops.SUSPENDED in c.flags]
        if suspended:
            out.append(Finding("info", f"{len(suspended)} session(s) were interrupted in the middle of their work",
                               "OpenCode resumes them by itself the next time its server starts.", ids(suspended)))
        orphans = by.get(ops.ORPHAN, [])
        if orphans:
            out.append(Finding("warn", f"{len(orphans)} sub-agent session(s) lost their parent, so OpenCode never lists "
                                       "them", "Back them up or delete them.", ids(orphans)))
        stale = mgr.store.ui_ids() - {c.id for c in convs}
        if stale:
            out.append(Finding("info", f"{len(stale)} open tab(s) or pin(s) name a deleted session",
                               "Close OpenCode, then run Clean up.", actions=[Action("clean", "Clean up")]))
        archived = by.get(ops.ARCHIVED, [])
        if archived:
            out.append(Finding("info", f"{len(archived)} archived session(s); their conversations are kept", "",
                               ids(archived), [Action("filter", "Show them", params={"state": ops.ARCHIVED}),
                                               Action("revive", "Unarchive all", ids(archived))]))
        archives, known = _archives(mgr), {c.id for c in convs}
        only = sorted(i for i in archives if i not in known)
        if only:
            out.append(Finding("warn", f"{len(only)} session(s) exist only in backups", "Restore them to bring them back.",
                               only, [Action("restore", "Restore all", only, [archives[i][0] for i in only])]))
        if not [f for f in out if f.level not in ("info", "ok")]:
            out.insert(0, Finding("ok", "no problems found"))
        return out


def _strings(data):
    """Every text inside a JSON value."""
    try:
        todo = [json.loads(data)]
    except ValueError:
        return
    while todo:
        v = todo.pop()
        if isinstance(v, str):
            yield v
        elif isinstance(v, (dict, list)):
            todo += v.values() if isinstance(v, dict) else v


def _moved_to(folder, convs):
    """The one existing folder with the same name that other sessions use."""
    name = os.path.basename(os.path.normpath(folder)).lower()
    found = {c.workspace for c in convs if os.path.basename(os.path.normpath(c.workspace)).lower() == name
             and os.path.isdir(c.workspace)}
    return found.pop() if len(found) == 1 else None


def _archives(mgr):
    out = {}
    for path in glob.glob(os.path.join(glob.escape(mgr.backup_root), ops.KEY, "*.agcm")):
        m = re.search(ops.ARCHIVE_ID, os.path.basename(path))
        if m:
            out.setdefault(m.group(1), []).append(path)
    return out


PROVIDERS = [OpenCodeProvider()]
