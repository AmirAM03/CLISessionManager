"""Claude Code as a CLISessionManager provider."""

import glob
import os
from datetime import datetime, timezone

from .. import base
from ..base import Action, Finding, Mode, State
from ..antigravity.provider import ARCHIVE_ID, _around, _human
from . import ops, store as st

STATES = [
    State(ops.RESUMABLE, "resumable", "green", "offered by /resume when Claude Code runs in its project folder"),
    State(ops.HIDDEN, "hidden", "cyan", "started by a script (claude -p, the Agent SDK) or a background daemon, so "
          "/resume never lists it; it still opens by its id", "Open it with the command under 'open with'"),
    State(ops.STRANDED, "stranded", "yellow", "its project folder no longer exists (moved, renamed or deleted), so "
          "/resume never offers it", "Move it to the folder where the project lives now"),
    State(ops.MISPLACED, "misplaced", "yellow", "its transcript is filed under another project's folder, so /resume "
          "in its own project does not offer it", "Move it back to its own project"),
    State(ops.EMPTY, "empty", "grey", "saved, but not a single prompt reached the model (only slash commands)",
          "Delete it", listed=False),
    State(ops.DELETED, "deleted", "red", "the transcript is gone (Claude Code deletes sessions after its clean-up "
          "period, or it was deleted by hand); only the prompts typed into it remain in history.jsonl",
          "Restore it from a backup if there is one; otherwise read its prompts here", listed=False),
    State(ops.UNSAVED, "unsaved", "grey", "only slash commands were run, so Claude Code never saved it; they remain "
          "in history.jsonl", "Delete it to forget them", listed=False),
    State(ops.ORPHAN, "orphan", "magenta", "only leftover per-session files remain (checkpoints, environment, "
          "debug log...)", "Back it up or delete it"),
]

FLAGS = {
    ops.ACTIVE: State(ops.ACTIVE, "● active", "green", "open in a running Claude Code session; CLISessionManager will not "
                      "modify it"),
    ops.EXPIRING: State(ops.EXPIRING, "⏳ expiring", "yellow", "Claude Code will delete it automatically within a "
                        "week (clean-up period without activity)"),
    ops.DAMAGED: State(ops.DAMAGED, "⚠ damaged lines", "red", "its transcript has unreadable lines, typically "
                       "written during a crash or power loss; the rest is intact"),
}


class ClaudeCodeProvider(base.Provider):
    key = ops.KEY
    name = "Claude Code"
    family = "Anthropic"
    aliases = ("claude-code", "claudecode", "cc")
    states = STATES
    flags = FLAGS
    capabilities = frozenset({base.BACKUP, base.RESTORE, base.DELETE, base.CLEAN, base.MOVE, base.MOVE_MEMORY,
                              base.RETENTION, base.SEARCH})
    backup_skip = ("Skip /rewind checkpoints", "file snapshots in file-history; can be large")
    backup_note = "Each session becomes one verified .agcm archive (transcript, sub-agents, tool results, " \
                  "/rewind checkpoints, plan, typed prompts)."

    def __init__(self, store=None):
        self._store = store

    @property
    def store(self):
        return self._store or st.Store()

    def detected(self):
        return self.store.exists

    def locations(self):
        s = self.store
        return [("sessions", s.projects), ("prompt history", s.history_file), ("settings", s.settings_file),
                ("scratch folders", s.temp_root)]

    def open(self, backup_root=None):
        return ops.Manager(backup_root, self.store)

    def mode(self, mgr):
        days, explicit = mgr.retention()
        keep = f"transcripts are kept {days} days after their last activity" + ("" if explicit else " (default)")
        if mgr.live:
            n = len(mgr.live)
            return Mode("running", "yellow", f"RUNNING — {n} Claude Code session(s) open; those are read-only and "
                                             f"prompt-history changes wait until Claude Code is closed · {keep}")
        return Mode("offline", "cyan", f"OFFLINE — Claude Code is not running; every change applies at once · {keep}")

    def session_ops(self, s):
        out = {"delete"} if ops.ACTIVE not in s.flags else set()
        if s.store or s.size or s.prompts:
            out.add("backup")
        if s.store and ops.ACTIVE not in s.flags:
            out.add("move")
        return out

    # -- show ----------------------------------------------------------------------
    def details(self, mgr, c):
        rows = []
        if c.store:
            rows.append(("open with", f'cd "{c.workspace}"; claude --resume {c.id}' if c.workspace
                         else f"claude --resume {c.id}"))
            rows.append(("project folder", c.folder))
        info = c.info
        if info:
            if info.entrypoint:
                rows.append(("started from", ENTRYPOINTS.get(info.entrypoint, info.entrypoint)))
            if info.entrypoint in ("claude-desktop", "claude-desktop-3p"):
                rows.append(("Claude Desktop", "it also has a record in Claude Desktop's Code tab; delete or back it "
                                               "up in the Claude Desktop tool to include that record"))
            if info.relocated:
                rows.append(("relocated", f"Claude Code moved it to {c.workspace} while it ran"))
            if info.tag:
                rows.append(("tag", info.tag))
            if info.custom_title and info.ai_title:
                rows.append(("AI title", info.ai_title))
            if info.version:
                rows.append(("Claude Code version", info.version))
            if info.models:
                rows.append(("models", ", ".join(sorted(info.models))))
            if info.git_branch:
                rows.append(("git branch", info.git_branch))
            if info.cost is not None:
                rows.append(("cost", f"${info.cost:,.2f}"))
            rows.append(("messages", f"{info.user_messages} prompt(s), {info.assistant_messages} repl(y/ies)"
                         + (f", compacted {info.compactions}×" if info.compactions else "")))
            if info.bad_lines:
                rows.append(("unreadable lines", str(info.bad_lines)))
        if c.expires and c.store:
            when = c.expires.astimezone().strftime("%Y-%m-%d")
            past = c.expires < datetime.now(timezone.utc)
            rows.append(("auto-delete", f"at the next Claude Code start (due {when})" if past else f"after {when}"
                         " unless it is used again"))
        if c.status == ops.STRANDED:
            guess = mgr.suggest_location(c.workspace)
            if guess:
                rows.append(("project now at?", guess))
        live = mgr.live.get(c.id)
        if live:
            rows.append(("running", f"pid {live.get('pid')}, {live.get('status', '?')}, since "
                         f"{st.parse_time(live.get('startedAt')).astimezone():%Y-%m-%d %H:%M}"))
        for other in c.copies:
            rows.append(("duplicate copy", other))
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
        for label, value in (("title", c.title), ("id", c.id), ("project", c.workspace)):
            if value and q in value.lower():
                hits.append((label, value))
        for e in c.prompts:
            if q in e["text"].lower():
                hits.append(("prompt", _around(e["text"], q)))
                if len(hits) > 4:
                    break
        if deep and c.store:
            files = [c.transcript] + glob.glob(os.path.join(c.paths["session folder"][0], "**", "*.jsonl"),
                                               recursive=True)
            for f in files:
                try:
                    for rec, raw in st.iter_records(f):
                        if rec is None or rec.get("type") not in ("user", "assistant"):
                            continue
                        if q.encode() not in raw.lower() and q not in raw.decode("utf-8", "replace").lower():
                            continue
                        text = st.message_text(rec)
                        if q in text.lower():
                            who = "sub-agent" if f != c.transcript else rec["type"]
                            hits.append((who, _around(text, q)))
                            if len(hits) > 8:
                                return hits
                except OSError:
                    continue
            plan = (c.paths.get("plan") or [None])[0]
            if plan and os.path.isfile(plan):
                with open(plan, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
                if q in text.lower():
                    hits.append(("plan", _around(text, q)))
        return hits

    # -- doctor --------------------------------------------------------------------
    def doctor(self, mgr, convs):
        out = []
        by = {}
        for c in convs:
            by.setdefault(c.status, []).append(c)
        archives = _archives(mgr)
        days, explicit = mgr.retention()

        def ids(cs):
            return [c.id for c in cs]

        stranded = by.get(ops.STRANDED, [])
        if stranded:
            acts = []
            groups = {}
            for c in stranded:
                groups.setdefault(c.workspace, []).append(c)
            for old, cs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                guess = mgr.suggest_location(old)
                movable = [c for c in cs if "move" in self.session_ops(c)]
                if guess and movable:
                    acts.append(Action("move", f"Move {len(movable)} from {os.path.basename(old)} to {guess}",
                                       ids(movable), params={"to": guess}))
            acts.append(Action("move", "Move to another folder…", ids(stranded)))
            folders = ", ".join(sorted(groups))
            out.append(Finding("warn", f"{len(stranded)} session(s) belong to project folders that no longer exist "
                                       f"({folders}); /resume cannot offer them",
                               "Move them to where each project lives now.", ids(stranded), acts))
        misplaced = by.get(ops.MISPLACED, [])
        if misplaced:
            acts = []
            for c in misplaced:
                if "move" in self.session_ops(c):
                    acts.append(Action("move", f"Move {c.short} back to {c.workspace}", [c.id],
                                       params={"to": c.workspace}))
            out.append(Finding("warn", f"{len(misplaced)} session(s) are filed under another project's folder, so "
                                       "/resume in their own project does not offer them", "", ids(misplaced),
                               acts[:6]))
        hidden = by.get(ops.HIDDEN, [])
        if hidden:
            out.append(Finding("info", f"{len(hidden)} session(s) were started by claude -p, the Agent SDK or a "
                                       "background daemon; /resume never lists them",
                               "Open one with: claude --resume <id> in its project folder.", ids(hidden),
                               [Action("filter", "Show them", params={"state": ops.HIDDEN})]))
        expiring = [c for c in convs if ops.EXPIRING in c.flags]
        if expiring:
            out.append(Finding("warn", f"{len(expiring)} session(s) will be deleted by Claude Code itself within a "
                                       f"week: it removes transcripts after {days} days without activity",
                               "Back them up, or make Claude Code keep transcripts longer.", ids(expiring),
                               [Action("backup", "Back them up", ids(expiring)),
                                Action("retention", "Keep transcripts for a year", params={"days": 365})]))
        elif not explicit:
            out.append(Finding("info", f"Claude Code deletes every session {days} days after its last activity "
                                       "(cleanupPeriodDays is not set)", "", [],
                               [Action("retention", "Keep transcripts for a year", params={"days": 365})]))
        deleted = by.get(ops.DELETED, [])
        if deleted:
            restorable = [c for c in deleted if c.id in archives]
            acts = [Action("filter", "Show them", params={"state": ops.DELETED})]
            if restorable:
                acts.insert(0, Action("restore", f"Restore {len(restorable)} from backup", ids(restorable),
                                      [archives[c.id][0] for c in restorable]))
            out.append(Finding("info" if not restorable else "warn",
                               f"{len(deleted)} session(s) were deleted (by Claude Code's automatic clean-up or by "
                               "hand); only their typed prompts remain"
                               + (f" — {len(restorable)} have a backup" if restorable else ""),
                               "", ids(deleted), acts))
        orphans = by.get(ops.ORPHAN, [])
        if orphans:
            size = sum(c.size for c in orphans)
            out.append(Finding("warn" if size else "info",
                               f"{len(orphans)} leftover set(s) of per-session files with no session ({_human(size)})",
                               "Back them up if they matter, otherwise delete them.", ids(orphans),
                               [Action("backup", "Back up", ids(orphans)) if size else None,
                                Action("delete", "Delete", ids(orphans), danger=True)]))
            out[-1].actions = [a for a in out[-1].actions if a]
        empty = by.get(ops.EMPTY, [])
        if empty:
            out.append(Finding("info", f"{len(empty)} empty session(s): saved, but no prompt ever reached the model",
                               "", ids(empty), [Action("delete", "Delete empty", ids(empty), danger=True)]))
        unsaved = by.get(ops.UNSAVED, [])
        if unsaved:
            out.append(Finding("info", f"{len(unsaved)} session(s) only ran slash commands and were never saved; "
                                       "they remain in history.jsonl", "", ids(unsaved),
                               [Action("filter", "Show them", params={"state": ops.UNSAVED}),
                                Action("delete", "Forget them", ids(unsaved), danger=True)]))
        damaged = [c for c in convs if ops.DAMAGED in c.flags]
        if damaged:
            out.append(Finding("warn", f"{len(damaged)} transcript(s) contain unreadable lines (written during a "
                                       "crash or power loss); everything else in them is intact",
                               "Back them up before anything else happens to them.", ids(damaged),
                               [Action("backup", "Back them up", ids(damaged))]))
        dupes = [c for c in convs if c.copies]
        if dupes:
            out.append(Finding("warn", f"{len(dupes)} session(s) are filed in two project folders; /resume shows "
                                       "a different copy depending on where it runs", "Delete removes every copy; "
                                       "back up first if unsure.", ids(dupes)))
        stale = mgr.stale_ids()
        if stale:
            out.append(Finding("warn", f"{len(stale)} prompt-history change(s) wait until Claude Code is closed",
                               "Close every Claude Code window first, then clean up." if mgr.running else "",
                               sorted(stale), [Action("clean", "Clean up", sorted(stale))]))
        known = {c.id for c in convs if c.store}
        folder = os.path.join(mgr.backup_root, self.key)
        backup_only = sorted(cid for cid, paths in archives.items()
                             if cid not in known and cid not in {c.id for c in deleted}
                             and any(os.sep + self.key + os.sep in p for p in paths))
        if backup_only:
            out.append(Finding("warn", f"{len(backup_only)} session(s) exist only in backups ({folder})",
                               "Restore them to bring them back.", backup_only,
                               [Action("restore", "Restore all", backup_only,
                                       [archives[cid][0] for cid in backup_only])]))
        if not [f for f in out if f.level != "info"]:
            out.insert(0, Finding("ok", "no problems found"))
        return out


def _archives(mgr):
    """id -> archives under the backup root (session ids are unique across tools)."""
    out = {}
    for path in glob.glob(os.path.join(mgr.backup_root, "*", "*.agcm")):
        m = ARCHIVE_ID.search(os.path.basename(path))
        if m:
            out.setdefault(m.group(1), []).append(path)
    return out


ENTRYPOINTS = {
    "cli": "Claude Code in a terminal",
    "sdk-cli": "claude -p (non-interactive)",
    "sdk-ts": "Agent SDK (TypeScript)",
    "sdk-py": "Agent SDK (Python)",
    "claude-vscode": "VS Code extension",
    "claude-desktop": "Claude Desktop, Code tab",
    "claude-desktop-3p": "Claude Desktop, Code tab (third-party model provider)",
    "local-agent": "Claude Desktop, Cowork",
    "ssh-remote": "Claude Desktop, SSH session",
    "remote": "Claude Code on the web",
    "mcp": "claude mcp serve",
    "claude-code-github-action": "GitHub Action",
}


PROVIDERS = [ClaudeCodeProvider()]
