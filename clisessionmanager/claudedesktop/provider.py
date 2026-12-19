"""Claude Desktop (Code tab + Cowork) as a CLISessionManager provider."""

import glob
import os
import re

from .. import base
from ..base import Action, Finding, Mode, State
from ..antigravity.provider import _around, _human
from ..claudecode import store as cc
from ..claudecode.provider import ENTRYPOINTS
from . import ops, store as st

STATES = [
    State(ops.LISTED, "listed", "green", "in Claude Desktop's list (Code tab or Cowork) and opens there"),
    State(ops.ARCHIVED, "archived", "blue", "in Claude Desktop's archive; its conversation is kept",
          "Revive it to bring it back to the list (Claude Desktop has no unarchive for Cowork tasks)"),
    State(ops.BACKGROUND, "background", "cyan", "a session Cowork runs for itself (Dispatch orchestrator or one of "
          "its tasks, radar); the app never lists it", "", listed=False),
    State(ops.UNSTARTED, "unstarted", "grey", "created, but not a single turn ran, so there is no conversation",
          "Delete it", listed=False),
    State(ops.LOST, "lost", "red", "Claude Desktop lists it, but its conversation is gone (transcript or task "
          "folder deleted), so it cannot be opened", "Restore it from a backup, or delete it"),
    State(ops.UNREADABLE, "unreadable", "red", "its record is damaged or too large, so Claude Desktop skips it",
          "Back it up, then delete it"),
    State(ops.ORPHAN, "orphan", "magenta", "a Cowork task folder whose record is gone; Claude Desktop cannot show "
          "it", "Back it up or delete it"),
]

FLAGS = {
    ops.ACTIVE: State(ops.ACTIVE, "● active", "green", "Claude Desktop, or this session's Claude Code process, is "
                      "running; CLISessionManager will not modify it"),
    ops.CODE_TAB: State(ops.CODE_TAB, "Code", "blue", "a session of Claude Desktop's Code tab"),
    ops.COWORK_TAB: State(ops.COWORK_TAB, "Cowork", "magenta", "a Cowork task"),
    ops.SCHEDULED: State(ops.SCHEDULED, "⏰ scheduled", "cyan", "a run of a scheduled Cowork task"),
    ops.STARRED: State(ops.STARRED, "★ starred", "yellow", "starred in Claude Desktop"),
}

COWORK_TYPES = {"scheduled": "scheduled task run", "chat": "chat", "dispatch_child": "Dispatch task",
                "agent": "Dispatch orchestrator", "radar": "radar"}


class ClaudeDesktopProvider(base.Provider):
    key = ops.KEY
    name = "Claude Desktop"
    family = "Anthropic"
    aliases = ("claude-desktop", "cowork", "ccd")
    states = STATES
    flags = FLAGS
    capabilities = frozenset({base.BACKUP, base.RESTORE, base.REVIVE, base.DELETE, base.SEARCH})
    backup_skip = ("Skip task files and checkpoints", "a Cowork task's outputs and uploads and the /rewind "
                                                      "checkpoints; can be large")
    backup_note = "Each session becomes one verified .agcm archive: Desktop's record, the conversation and every " \
                  "per-session file (Cowork task folder, or the Code tab's Claude Code files)."
    revive_label = "Unarchive"

    def __init__(self, roots=None):
        self._roots = roots

    @property
    def roots(self):
        return st.roots() if self._roots is None else self._roots

    def detected(self):
        return bool(self.roots)

    def locations(self):
        out = []
        for r in self.roots:
            out += [("Code tab sessions", os.path.join(r, "claude-code-sessions")),
                    ("Cowork tasks", os.path.join(r, "local-agent-mode-sessions"))]
        return out

    def open(self, backup_root=None):
        return ops.Manager(backup_root, self._roots)

    def mode(self, mgr):
        if mgr.app_running:
            return Mode("running", "yellow", "RUNNING — Claude Desktop is open and would overwrite changes: CLISessionManager only "
                                             "reads and backs up. Quit it (also from the tray) to change sessions")
        return Mode("offline", "cyan", "OFFLINE — Claude Desktop is not running; every change applies at once")

    def session_ops(self, s):
        if ops.ACTIVE in s.flags:
            return {"backup"} if s.size else set()
        out = {"delete"}
        if s.size:
            out.add("backup")
        if s.status == ops.ARCHIVED:
            out.add("revive")
        return out

    # -- show ----------------------------------------------------------------------
    def details(self, mgr, c):
        rows = []
        d = c.data
        if c.kind == st.CODE and c.record and c.record.cli_ids:
            cli = c.record.cli_ids[0]
            rows.append(("open with", f'cd "{d.get("cwd") or c.workspace}"; claude --resume {cli}'
                         if d.get("cwd") or c.workspace else f"claude --resume {cli}"))
            rows.append(("Claude Code session", ", ".join(c.record.cli_ids)))
        if c.kind == st.COWORK and d:
            rows.append(("kind", COWORK_TYPES.get(d.get("sessionType"), "task")))
            if d.get("userSelectedFolders"):
                rows.append(("folders", "\n".join(map(str, d["userSelectedFolders"]))))
            if d.get("scheduledTaskId"):
                rows.append(("scheduled task", d["scheduledTaskId"]))
            if c.parent_id:
                rows.append(("Dispatch parent", c.parent_id))
        if c.record:
            rows.append(("account", f"{c.record.account} / org {c.record.org}"))
        if d.get("originCwd") and d.get("cwd") and d["originCwd"] != d["cwd"]:
            rows.append(("working folder", d["cwd"]))
        if d.get("worktreePath"):
            rows.append(("git worktree", f'{d["worktreePath"]} (branch {d.get("branch") or "?"})'
                         + (" — kept with uncommitted changes" if d.get("keptDirtyWorktree") else "")))
        for label, key in (("model", "model"), ("permission mode", "permissionMode")):
            if d.get(key):
                rows.append((label, str(d[key])))
        if d.get("importedFrom"):
            rows.append(("imported from", d["importedFrom"]))
        if d.get("outboundCCRRemoteId") or d.get("cloudSessionId"):
            rows.append(("claude.ai copy", "yes — deleting here leaves it on claude.ai"))
        info = c.info
        if info:
            if info.entrypoint:
                rows.append(("started from", ENTRYPOINTS.get(info.entrypoint, info.entrypoint)))
            if info.models:
                rows.append(("models", ", ".join(sorted(info.models))))
            if info.cost is not None:
                rows.append(("cost", f"${info.cost:,.2f}"))
            rows.append(("messages", f"{info.user_messages} prompt(s), {info.assistant_messages} repl(y/ies)"))
            if info.bad_lines:
                rows.append(("unreadable lines", str(info.bad_lines)))
        if c.transcript:
            rows.append(("path:transcript", c.transcript))
        for group, plist in c.paths.items():
            for p in plist:
                if os.path.exists(p) and p != c.transcript:
                    rows.append((f"path:{group}", p))
        backups = _archives(mgr).get(c.id)
        if backups:
            rows.append(("backups", "\n".join(backups)))
        return rows

    # -- search --------------------------------------------------------------------
    def search(self, mgr, c, query, deep=False):
        q = query.lower()
        hits = []
        for label, value in (("title", c.title), ("id", c.id), ("folder", c.workspace),
                             ("first message", c.data.get("initialMessage") or "")):
            if value and q in value.lower():
                hits.append((label, _around(value, q)))
        for e in c.prompts:
            if q in e["text"].lower():
                hits.append(("prompt", _around(e["text"], q)))
                if len(hits) > 4:
                    break
        if deep and c.transcript:
            try:
                for rec, raw in cc.iter_records(c.transcript):
                    if rec is None or rec.get("type") not in ("user", "assistant"):
                        continue
                    if q.encode() not in raw.lower() and q not in raw.decode("utf-8", "replace").lower():
                        continue
                    text = cc.message_text(rec)
                    if q in text.lower():
                        hits.append((rec["type"], _around(text, q)))
                        if len(hits) > 8:
                            break
            except OSError:
                pass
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

        if mgr.app_running:
            out.append(Finding("info", "Claude Desktop is running: CLISessionManager only reads and backs up",
                               "Quit Claude Desktop (also from the tray) to unarchive, restore or delete."))
        lost = by.get(ops.LOST, [])
        if lost:
            restorable = [c for c in lost if c.id in archives]
            acts = [Action("delete", "Delete them", ids(lost), danger=True)]
            if restorable:
                acts.insert(0, Action("restore", f"Restore {len(restorable)} from backup", ids(restorable),
                                      [archives[c.id][0] for c in restorable]))
            out.append(Finding("warn", f"{len(lost)} session(s) are listed in Claude Desktop but their conversation is "
                                       "gone, so they cannot be opened", "", ids(lost), acts))
        unreadable = by.get(ops.UNREADABLE, [])
        if unreadable:
            out.append(Finding("warn", f"{len(unreadable)} record(s) cannot be read, so Claude Desktop skips them",
                               "Back them up, then delete them.", ids(unreadable),
                               [Action("backup", "Back them up", ids(unreadable))]))
        orphans = by.get(ops.ORPHAN, [])
        if orphans:
            out.append(Finding("warn", f"{len(orphans)} Cowork task folder(s) without a record "
                                       f"({_human(sum(c.size for c in orphans))})",
                               "Back them up if they matter, otherwise delete them.", ids(orphans),
                               [Action("backup", "Back up", ids(orphans)),
                                Action("delete", "Delete", ids(orphans), danger=True)]))
        archived = by.get(ops.ARCHIVED, [])
        if archived:
            out.append(Finding("info", f"{len(archived)} archived session(s); their conversations are kept", "",
                               ids(archived), [Action("filter", "Show them", params={"state": ops.ARCHIVED}),
                                               Action("revive", "Unarchive all", ids(archived))]))
        unstarted = by.get(ops.UNSTARTED, [])
        if unstarted:
            out.append(Finding("info", f"{len(unstarted)} session(s) never ran a turn", "", ids(unstarted),
                               [Action("delete", "Delete them", ids(unstarted), danger=True)]))
        kept = [c for c in convs if c.data.get("keptDirtyWorktree")]
        if kept:
            out.append(Finding("info", f"{len(kept)} archived Code session(s) keep a git worktree with uncommitted "
                                       "changes; Claude Desktop discards it after 30 days without use", "",
                               ids(kept)))
        known = {c.id for c in convs}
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
    for path in glob.glob(os.path.join(mgr.backup_root, ops.KEY, "*.agcm")):
        m = re.search(ops.ARCHIVE_ID, os.path.basename(path))
        if m:
            out.setdefault(m.group(1), []).append(path)
    return out


PROVIDERS = [ClaudeDesktopProvider()]
