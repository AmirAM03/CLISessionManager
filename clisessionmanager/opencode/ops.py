"""
OpenCode sessions: inventory and operations.

Rules that follow from how OpenCode works (see store.py):

* While its background server runs, OpenCode makes the changes itself, through its API. With no
  server, CLISessionManager changes the database in one transaction. It never starts OpenCode to do so: a
  starting server resumes suspended sessions. An OpenCode running without the background server
  cannot be asked, so nothing is changed then.
* A session whose agent is working is never modified; backing it up is fine.
* A sub-agent session belongs to its parent: backing up or deleting the parent takes it along.
* A restored session must not start working by itself: interrupted work, queued wake-ups and jobs
  are not brought back, and its automations come back paused.
"""

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import __version__
from ..antigravity import archive
from ..antigravity.ops import OpError, Result, default_backup_root
from ..claudecode import ops as cc_ops
from . import store as st

KEY = "opencode"

# states
LISTED = "listed"           # offered by OpenCode in its project folder
ARCHIVED = "archived"
STRANDED = "stranded"       # its folder no longer exists
SUBAGENT = "sub-agent"      # a sub-agent run, shown inside its parent
ORPHAN = "orphan"           # a sub-agent run whose parent is gone; OpenCode never lists it
# flags
ACTIVE = "active"
SUSPENDED = "suspended"     # OpenCode resumes it by itself at its next start
PINNED = "pinned"

ARCHIVE_ID = r"__(ses_[0-9A-Za-z]+)\.agcm$"
# content-addressed rows that several sessions can share, and the project a session belongs to
SHARED = ("project", "instruction_blob", "blob", "blob_v2", "codemode_repl_blob")
# records OpenCode keeps when it deletes the session that made them
KEPT = ("automation", "artifact")


@dataclass
class Session:
    id: str
    title: str = ""
    title_source: str = ""
    status: str = ""
    store: str = "db"
    step_count: int = 0
    created: datetime = None
    modified: datetime = None
    workspace: str = ""
    parent_id: str = ""
    children: list = field(default_factory=list)
    sizes: dict = field(default_factory=dict)
    flags: set = field(default_factory=set)
    prompts: list = field(default_factory=list)
    data_dir: str = ""
    in_live_sidebar: bool = None
    archived: bool = False
    pinned: bool = False
    row: dict = field(default_factory=dict)

    @property
    def size(self):
        return sum(self.sizes.values())

    @property
    def short(self):
        return self.id[-8:]             # ids start with the time, so only the end tells them apart


def _ms(value):
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc) if value else None


def _iso(dt):
    return dt.isoformat() if dt else None


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def _tables(con, schema="main"):
    """table -> column names, without the search index OpenCode derives by itself."""
    names = [r[0] for r in con.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name NOT LIKE "
                                       "'sqlite_%' AND name NOT LIKE 'session_search%'")]
    return {n: [r[1] for r in con.execute(f"PRAGMA {schema}.table_info({_q(n)})")] for n in names}


def _filters(con, tables):
    """(table, WHERE clause) for every row of the database "live" that belongs to the sessions in temp.tree."""
    tree = "(SELECT id FROM temp.tree)"
    out = [("project", f"id IN (SELECT project_id FROM live.session_v2 WHERE id IN {tree})"),
           ("session_v2", f"id IN {tree}"),
           ("event_sequence", f"aggregate_id IN {tree}"), ("event", f"aggregate_id IN {tree}")]
    if "instruction_state" in tables:
        hashes = set()
        for r in con.execute(f"SELECT * FROM live.instruction_state WHERE session_id IN {tree}"):
            hashes |= set(re.findall(r"\b[0-9a-f]{64}\b", " ".join(str(v) for v in tuple(r))))
        con.execute("CREATE TEMP TABLE hashes(hash TEXT PRIMARY KEY)")
        con.executemany("INSERT INTO temp.hashes VALUES (?)", [(h,) for h in hashes])
        out.append(("instruction_blob", "hash IN (SELECT hash FROM temp.hashes)"))
    for blob, key, ref, ref_key in (("blob", "hash", "blob_ref", "hash"), ("blob_v2", "id", "blob_ref_v2", "blob_id"),
                                    ("codemode_repl_blob", "hash", "codemode_repl_blob_ref", "hash")):
        if ref in tables:
            own = f" OR session_id IN {tree}" if "session_id" in tables.get(blob, ()) else ""
            out.append((blob, f"{key} IN (SELECT {ref_key} FROM live.{ref} WHERE session_id IN {tree}){own}"))
    done = {t for t, _ in out}
    out += [(t, f"session_id IN {tree}") for t, cols in tables.items() if "session_id" in cols and t not in done]
    return [(t, w) for t, w in out if t in tables]


def _use_tree(con, ids):
    con.execute("CREATE TEMP TABLE tree(id TEXT PRIMARY KEY)")
    con.executemany("INSERT INTO temp.tree VALUES (?)", [(i,) for i in ids])


class Manager:
    def __init__(self, backup_root=None, store=None):
        self.store = store or st.Store()
        self.backup_root = backup_root or default_backup_root()
        self.server = self.store.server()
        self.others = self.store.users() - {self.server.pid if self.server else None}
        self.problem = self._problem()

    def _problem(self):
        try:
            con = self.store.read()
            try:
                return "" if "session_v2" in _tables(con) else \
                    "its database is from OpenCode 1.x; start the current OpenCode once to convert it"
            finally:
                con.close()
        except sqlite3.Error as e:
            return f"its database cannot be read ({e})"

    @property
    def running(self):
        return bool(self.server or self.others)

    @property
    def blocked(self):
        """OpenCode runs, but not as the background server CLISessionManager can talk to."""
        return bool(self.others and not self.server)

    @property
    def mode(self):
        return "live" if self.server else "blocked" if self.others else "offline"

    # -- inventory -------------------------------------------------------------------
    def scan(self):
        if self.problem:
            return []
        try:
            active = self.server.active() if self.server else set()
        except st.ServerError:
            active, self.server = set(), None               # it stopped meanwhile
            self.others = self.store.users()
        ui = st._read_json(os.path.join(self.store.state, "session.json"))
        pins = set((ui or {}).get("pinned") or []) if isinstance(ui, dict) else set()
        con = self.store.read()
        try:
            con.execute("BEGIN")
            rows = [dict(r) for r in con.execute("SELECT * FROM session_v2")]
            msgs = {r[0]: r for r in con.execute(
                "SELECT session_id, sum(type='assistant'), sum(length(CAST(data AS BLOB))) FROM session_message GROUP BY 1")}
            parts = dict(con.execute(
                "SELECT session_id, sum(length(CAST(data AS BLOB))) FROM session_part GROUP BY 1").fetchall())
            prompts = {}
            for sid, t, text in con.execute(
                    "SELECT session_id, time_created, json_extract(data,'$.text') FROM session_message "
                    "WHERE type='user' ORDER BY session_id, seq"):
                if text and text.strip():
                    prompts.setdefault(sid, []).append({"time": _iso(_ms(t)), "text": text, "slash": text.startswith("/")})
        finally:
            con.close()
        found = {}
        for r in rows:
            m = msgs.get(r["id"])
            c = Session(r["id"], row=r, workspace=r["directory"], parent_id=r["parent_id"] or "",
                        created=_ms(r["time_created"]), modified=_ms(r["time_updated"]), data_dir=self.store.root,
                        archived=bool(r.get("time_archived")), prompts=prompts.get(r["id"], []),
                        step_count=(m[1] if m else 0) or 0,
                        sizes={"conversation": ((m[2] if m else 0) or 0) + (parts.get(r["id"]) or 0)})
            first = next((p["text"] for p in c.prompts), "")
            if r["title"]:
                c.title, c.title_source = cc_ops._first_line(r["title"]), "OpenCode"
            elif first:
                c.title, c.title_source = cc_ops._first_line(first), "first prompt"
            else:
                c.title, c.title_source = "(no prompt)", "none"
            busy = (r.get("time_busy") or 0) > (r.get("time_idle") or 0)
            if c.id in active or (busy and self.others):
                c.flags.add(ACTIVE)                         # a busy mark left by a crash counts only if someone runs
            elif r.get("time_suspended"):
                c.flags.add(SUSPENDED)
            c.pinned = c.id in pins
            if c.pinned:
                c.flags.add(PINNED)
            found[c.id] = c
        for c in found.values():
            if c.parent_id:
                c.status = SUBAGENT if c.parent_id in found else ORPHAN
                if c.parent_id in found:
                    found[c.parent_id].children.append(c.id)
            elif c.archived:
                c.status = ARCHIVED
            else:
                c.status = LISTED if os.path.isdir(c.workspace) else STRANDED
        for c in found.values():
            c.sizes["sub-agents"] = sum(found[i].sizes["conversation"] for i in self._below(c, found))
        return sorted(found.values(), key=lambda c: c.modified or datetime.min.replace(tzinfo=timezone.utc),
                      reverse=True)

    @staticmethod
    def _below(conv, found):
        out, todo = [], list(conv.children)
        while todo:
            i = todo.pop()
            if i in found and i not in out:
                out.append(i)
                todo += found[i].children
        return out

    def find(self, cid):
        return next((c for c in self.scan() if c.id == cid), None)

    def subtree(self, conv):
        """conv and every sub-agent below it, fresh from the database."""
        by = {c.id: c for c in self.scan()}
        return [by[i] for i in [conv.id] + self._below(by[conv.id], by)] if conv.id in by else []

    # -- guards ----------------------------------------------------------------------
    def _refuse(self, conv, action):
        if self.blocked:
            return Result(False, conv.id, f"OpenCode is running without its background server, so CLISessionManager cannot ask it to "
                                          f"{action} sessions; quit it first")
        busy = next((c for c in self.subtree(conv) if ACTIVE in c.flags), None)
        if busy:
            who = "it" if busy.id == conv.id else f"its sub-agent {busy.id}"
            return Result(False, conv.id, f"{who} is working right now; stop it before you {action} it")
        return None

    def _change(self, fn):
        """Run fn(con) in one transaction; nothing is kept when it fails."""
        con = self.store.write()
        try:
            con.execute("BEGIN IMMEDIATE")
            out = fn(con)
            con.execute("COMMIT")
            return out
        except sqlite3.Error as e:
            raise OpError(f"the database refused the change, nothing was changed: {e}") from None
        finally:
            con.close()                                     # rolls an open transaction back

    # -- backup ----------------------------------------------------------------------
    def _outputs(self, con, ids):
        """Output files that the conversations of *ids* name."""
        names, marks = set(), ",".join("?" * len(ids))
        for table in ("session_message", "session_part"):
            for (data,) in con.execute(f"SELECT data FROM {table} WHERE session_id IN ({marks})", ids):
                names |= set(st.OUTPUT_RE.findall(data))
        return self.store.output_files(names)

    def _export(self, ids, path):
        """Copy every row of the sessions *ids* into a new database at *path*; returns the output files."""
        con = sqlite3.connect("file:" + urllib.parse.quote(path.replace("\\", "/"), safe="/:"), uri=True,
                              isolation_level=None)
        try:
            con.execute("ATTACH ? AS live", (self.store.read_uri(),))
            _use_tree(con, ids)
            con.execute("BEGIN")                            # one consistent view of a live database
            for table, where in _filters(con, _tables(con, "live")):
                con.execute(f"CREATE TABLE main.{_q(table)} AS SELECT * FROM live.{_q(table)} WHERE {where}")
            outputs = self._outputs(con, ids)
            con.execute("COMMIT")
            return outputs
        finally:
            con.close()

    def fingerprint(self, tree):
        """Changes whenever a session of *tree* or its conversation does."""
        h = hashlib.sha256()
        con = self.store.read()
        try:
            for c in sorted(tree, key=lambda c: c.id):
                h.update(json.dumps(c.row, sort_keys=True, default=str).encode())
                for table in ("session_message", "session_part"):
                    h.update(repr(tuple(con.execute(f"SELECT count(*), max(time_updated), sum(length(CAST(data AS BLOB))) "
                                                    f"FROM {table} WHERE session_id=?", (c.id,)).fetchone())).encode())
        finally:
            con.close()
        return h.hexdigest()

    def backup(self, conv, out_dir=None, include_recordings=True, incremental=True, level=6, stable_name=True,
               progress=None):
        """One .agcm archive: a small database with the session, its sub-agents and everything that belongs to
        them, plus the command outputs they name."""
        out_dir = out_dir or os.path.join(self.backup_root, KEY)
        os.makedirs(out_dir, exist_ok=True)
        tree = self.subtree(conv)
        if not tree:
            raise archive.ArchiveError(f"{conv.id}: no longer in OpenCode's database")
        existing = archive.find_existing(out_dir, conv.id) if stable_name else None
        name = archive.archive_name(conv)
        target = os.path.join(out_dir, name if stable_name else f"{datetime.now():%Y%m%d-%H%M%S}_{name}")
        fp = self.fingerprint(tree)
        if incremental and existing:
            m = archive.read_manifest(existing)
            if m and m.get("fingerprint") == fp:
                return Result(True, conv.id, f"unchanged, kept {os.path.basename(existing)}", [existing])
        tmp = tempfile.mkdtemp(prefix="clisessionmanager_oc_")
        try:
            db = os.path.join(tmp, "session.db")
            outputs = self._export([c.id for c in tree], db)
            manifest = archive.write_files(target, [(db, "session.db")] + [(p, rel) for rel, p in sorted(outputs.items())], {
                "format": archive.FORMAT, "version": archive.FORMAT_VERSION,
                "tool": f"CLISessionManager {__version__}",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "source": {"profile": KEY, "product": "OpenCode", "data_dir": self.store.root,
                           "machine": socket.gethostname(), "version": conv.row.get("version")},
                "conversation": {"id": conv.id, "title": conv.title, "store": conv.store, "status_at_backup": conv.status,
                                 "step_count": conv.step_count, "created": _iso(conv.created),
                                 "modified": _iso(conv.modified), "workspace": conv.workspace,
                                 "parent_id": conv.parent_id, "sub_agents": len(tree) - 1},
                "include_recordings": True,
                "fingerprint": fp,
            }, level, progress)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if existing and os.path.abspath(existing) != os.path.abspath(target):
            os.remove(existing)
        return Result(True, conv.id, f"{len(tree)} session(s), {len(outputs)} output file(s), "
                                     f"{manifest['total_bytes']:,} bytes -> {os.path.basename(target)}", [target])

    # -- restore ---------------------------------------------------------------------
    def restore(self, path, overwrite=False, register=True):
        manifest = archive.open_manifest(path)
        if (manifest.get("source") or {}).get("profile") != KEY:
            raise OpError("not an OpenCode backup")
        if self.problem:
            raise OpError(f"OpenCode: {self.problem}")
        cid = manifest["conversation"]["id"]
        if self.blocked:
            return Result(False, cid, "OpenCode is running without its background server; quit it first")
        current = self.find(cid)
        if current and not overwrite:
            return Result(True, cid, "already in OpenCode, left untouched",
                          ["choose 'replace existing' to put the backup in its place"])
        refused = current and self._refuse(current, "replace")
        if refused:
            return refused
        tmp = tempfile.mkdtemp(prefix="clisessionmanager_oc_")
        details = []
        try:
            archive.extract(path, cc_ops._Root(tmp), manifest)          # checks every hash
            db = os.path.join(tmp, "session.db")
            self._check(db, cid)
            if current:
                kept = self.backup(current, out_dir=os.path.join(self.backup_root, "_replaced"), incremental=False,
                                   stable_name=False)
                details.append(f"the replaced session is kept in {kept.details[0]}")
            details += self._replace(self.subtree(current) if current else [], db, kept.details[0] if current else None)
            files = 0
            for f in manifest["files"]:
                rel = archive._safe_rel(f["path"])
                dest = os.path.join(self.store.root, *rel.split("/"))
                if rel.startswith(("shell/", "tool-output/")) and not os.path.exists(dest):
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.move(os.path.join(tmp, *rel.split("/")), dest)
                    files += 1
            if files:
                details.append(f"restored {files} command output file(s)")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        conv = self.find(cid)
        if not conv:
            return Result(False, cid, "restored, but the session is not found afterwards", details)
        if conv.status == STRANDED:
            details.append(f"its folder {conv.workspace} does not exist here; move it to where the project lives")
        return Result(True, cid, f"restored ({conv.status})", details)

    def _replace(self, tree, db, kept):
        """Swap the sessions of *tree* (may be empty) for the ones in *db*, or change nothing."""
        ids = [c.id for c in tree]
        if not (tree and self.server):
            return self._change(lambda con: (self._delete_rows(con, ids), self._insert(con, db))[1])
        self._remove(tree)
        try:
            return self._change(lambda con: self._insert(con, db))
        except OpError as e:
            with tempfile.TemporaryDirectory(prefix="clisessionmanager_oc_") as tmp:
                archive.extract(kept, cc_ops._Root(tmp), archive.open_manifest(kept))
                self._change(lambda con: self._insert(con, os.path.join(tmp, "session.db")))
            raise OpError(f"{e}; the session that was there is back in place") from None

    @staticmethod
    def _check(db, cid):
        con = sqlite3.connect(db)
        try:
            ok = con.execute("PRAGMA quick_check").fetchone()[0] == "ok" and \
                con.execute("SELECT 1 FROM session_v2 WHERE id=?", (cid,)).fetchone()
        except sqlite3.Error:
            ok = False
        finally:
            con.close()
        if not ok:
            raise archive.ArchiveError("the session database in this archive is damaged")

    @staticmethod
    def _insert(con, path):
        """Disarm the archived rows, then add them to the live database."""
        src = sqlite3.connect(path, isolation_level=None)       # a throwaway copy
        details, lost = [], []
        try:
            con.execute("PRAGMA defer_foreign_keys=ON")
            live, old = _tables(con), _tables(src)
            # an archive may only bring what a backup holds, never permissions or credentials
            foreign = [t for t, cols in old.items()
                       if t not in SHARED + ("session_v2", "event", "event_sequence") and "session_id" not in cols]
            if foreign:
                raise OpError("not a genuine backup: it holds " + ", ".join(sorted(foreign)))
            for table, column, sql in (
                    ("session_v2", "time_suspended", "time_suspended=NULL"),
                    ("session_v2", "resume_attempts", "resume_attempts=0"),
                    ("session_v2", "time_busy", "time_busy=time_idle WHERE time_busy > coalesce(time_idle, 0)"),
                    ("session_inbox", "wake_on_restart", "wake_on_restart=0"),
                    ("automation", "status", "status='paused' WHERE status='active'")):
                if column in old.get(table, ()):
                    src.execute(f"UPDATE {table} SET {sql}")
            for table, old_cols in old.items():
                rows = src.execute(f"SELECT * FROM {_q(table)}").fetchall()
                if not rows:
                    continue
                if table == "job":
                    details.append(f"{len(rows)} unfinished job(s) were not restored")
                    continue
                if table not in live:
                    lost.append(table)
                    continue
                keep = [i for i, c in enumerate(old_cols) if c in live[table]]
                lost += [f"{table}.{c}" for i, c in enumerate(old_cols)
                         if i not in keep and any(r[i] is not None for r in rows)]
                verb = "INSERT OR IGNORE" if table in SHARED + KEPT else \
                    "INSERT OR REPLACE" if table == "event_sequence" else "INSERT"
                done = con.executemany(f"{verb} INTO main.{_q(table)} ({','.join(_q(old_cols[i]) for i in keep)}) "
                                f"VALUES ({','.join('?' * len(keep))})", [[r[i] for i in keep] for r in rows])
                if table == "automation" and done.rowcount:
                    details.append(f"{done.rowcount} automation(s) restored; active ones are paused")
            n = src.execute("SELECT count(*) FROM session_v2").fetchone()[0]
        finally:
            src.close()
        if lost:
            details.append("this OpenCode version has no place for: " + ", ".join(sorted(lost)))
        return [f"restored {n} session(s) into OpenCode's database"] + details

    # -- revive (unarchive) and move ---------------------------------------------------
    def revive(self, conv):
        if conv.status != ARCHIVED:
            return Result(False, conv.id, f"nothing to revive ({conv.status})")
        refused = self._refuse(conv, "unarchive")
        if refused:
            return refused
        if self.server:
            self.server.call("PATCH", f"/api/session/{conv.id}", {"archived": False})
        else:
            self._change(lambda con: con.execute("UPDATE session_v2 SET time_archived=NULL WHERE id=?", (conv.id,)))
        now = self.find(conv.id)
        ok = bool(now and not now.archived)
        return Result(ok, conv.id, "unarchived" if ok else "OpenCode did not unarchive it")

    def move(self, conv, target, with_memory=False):
        """Re-home a session under *target*. OpenCode does it: only it knows which project a folder belongs to."""
        target = os.path.realpath(os.path.expanduser(target.strip().strip('"')))
        if not os.path.isdir(target):
            return Result(False, conv.id, f"not an existing folder: {target}")
        if conv.parent_id:
            return Result(False, conv.id, "a sub-agent run stays with its parent; move the parent")
        if os.path.normcase(conv.workspace) == os.path.normcase(target):
            return Result(True, conv.id, "already in that folder")
        refused = self._refuse(conv, "move")
        if refused:
            return refused
        if not self.server:
            return Result(False, conv.id, "start OpenCode first (or run: opencode service start); only OpenCode can work "
                                          "out which project the folder belongs to")
        self.server.call("POST", f"/api/session/{conv.id}/move", {"directory": target})
        now = self.find(conv.id)
        if now and os.path.normcase(now.workspace) == os.path.normcase(target):
            return Result(True, conv.id, "moved", [f"open it with: opencode --session {conv.id}"])
        return Result(False, conv.id, "OpenCode accepted the move but has not applied it yet; refresh to check")

    # -- delete ----------------------------------------------------------------------
    def delete_groups(self, targets):
        """Group selected descendants under their outermost selected ancestor."""
        selected = {c.id: c for c in targets}
        parents = {c.id: c.parent_id for c in self.scan()}
        groups = {}
        for conv in targets:
            root, parent, seen = conv.id, parents.get(conv.id), set()
            while parent and parent not in seen:
                seen.add(parent)
                if parent in selected:
                    root = parent
                parent = parents.get(parent)
            covered = groups.setdefault(root, [])
            if conv.id != root:
                covered.append(conv)
        return [(selected[root], covered) for root, covered in groups.items()]

    def _remove(self, tree):
        """Remove the sessions of *tree* (parent first) from OpenCode."""
        if self.server:
            self.server.call("DELETE", f"/api/session/{tree[0].id}", timeout=300)      # takes sub-agents along
            return

        self._change(lambda con: self._delete_rows(con, [c.id for c in tree]))

    @staticmethod
    def _delete_rows(con, ids):
        _use_tree(con, ids)
        tables = _tables(con)
        # session_v2 takes the conversation along; the others have no foreign key to it
        for table, col in (("job", "session_id"), ("job", "child_session_id"), ("event_sequence", "aggregate_id"),
                           ("session_v2", "id")):
            if table in tables:
                con.execute(f"DELETE FROM main.{table} WHERE {col} IN (SELECT id FROM temp.tree)")

    def delete(self, conv, backup_first=False):
        """Remove a session, its sub-agents and the command outputs only they name. No backup unless
        *backup_first*."""
        refused = self._refuse(conv, "delete")
        if refused:
            return refused
        tree = self.subtree(conv)
        if not tree:
            return Result(False, conv.id, "no longer in OpenCode's database")
        ids = [c.id for c in tree]
        details = []
        if backup_first:
            details.append(f"backup written: {self.backup(conv, incremental=False, stable_name=False).details[0]}")
        con = self.store.read()
        try:
            outputs = self._outputs(con, ids)
            autos = con.execute("SELECT count(*) FROM automation WHERE status='active' AND session_id IN "
                                f"({','.join('?' * len(ids))})", ids).fetchone()[0] if "automation" in _tables(con) else 0
        finally:
            con.close()
        self._remove(tree)
        if autos:
            details.append(f"{autos} active automation(s) it set up stay scheduled, as OpenCode itself leaves them; "
                           "remove them in OpenCode if you no longer want them")
        if len(tree) > 1:
            details.append(f"with its {len(tree) - 1} sub-agent session(s)")
        hard = self.traces(ids)
        if outputs and not hard:
            con = self.store.read()
            try:                                            # a fork repeats its origin's messages
                others = self._outputs(con, [r[0] for r in con.execute("SELECT id FROM session_v2")])
            finally:
                con.close()
            gone = [p for rel, p in outputs.items() if rel not in others and archive.remove_path(p)]
            details.append(f"removed {len(gone)} command output file(s)")
        if self.store.ui_ids() & set(ids):
            if self.running:
                details.append("an open tab or pin still names it; run Clean up when OpenCode is closed")
            else:
                self.store.forget(set(ids))
                details.append("removed from the tabs and pins")
        details += [f"remaining: {t}" for t in hard] or ["verified: nothing left in the database"]
        return Result(not hard, conv.id, "deleted" if not hard else "partially deleted", details)

    def traces(self, cid):
        """Tables that still hold rows of the session(s) *cid*."""
        ids = [cid] if isinstance(cid, str) else list(cid)
        marks = ",".join("?" * len(ids))
        con = self.store.read()
        try:
            out = []
            for table, cols in _tables(con).items():
                col = "id" if table == "session_v2" else next(
                    (c for c in ("session_id", "aggregate_id") if c in cols), None)
                if col and table not in KEPT:
                    n = con.execute(f"SELECT count(*) FROM {_q(table)} WHERE {col} IN ({marks})", ids).fetchone()[0]
                    if n:
                        out.append(f"{n} row(s) in {table}")
            return out
        finally:
            con.close()

    # -- clean up: tabs and pins of sessions that are gone ---------------------------------
    def stale_ids(self):
        return set() if self.problem else self.store.ui_ids() - {c.id for c in self.scan()}

    def clean_stale(self):
        if self.problem:
            raise OpError(f"OpenCode: {self.problem}")
        gone = self.stale_ids()
        if not gone:
            return Result(True, "-", "tabs and pins are fine")
        if self.running:
            return Result(False, "-", "OpenCode is running and keeps its tabs in memory; close it and run Clean up again")
        self.store.forget(gone)
        return Result(True, "-", f"dropped {len(gone)} deleted session(s) from the tabs and pins")
