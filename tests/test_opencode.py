"""
Tests of the OpenCode support against a sandbox database with the tables OpenCode 2.6.4 uses.
Nothing real is touched; tests/test_opencode_live.py runs the same operations against the real program.

    python -m unittest tests.test_opencode -v
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clisessionmanager.opencode import ops, provider, store as st  # noqa: E402

MS = 1793000000000
SID = "REFERENCES session_v2(id) ON DELETE CASCADE"
SCHEMA = f"""
CREATE TABLE project(id TEXT PRIMARY KEY, worktree TEXT NOT NULL);
CREATE TABLE session_v2(id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
  parent_id TEXT, fork_session_id TEXT, directory TEXT NOT NULL, title TEXT, version TEXT NOT NULL, cost REAL DEFAULT 0,
  agent TEXT, model TEXT, tokens_input INTEGER DEFAULT 0, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
  time_busy INTEGER, time_idle INTEGER, time_archived INTEGER, time_suspended INTEGER, resume_attempts INTEGER DEFAULT 0);
CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT NOT NULL {SID}, type TEXT, seq INTEGER,
  time_created INTEGER, time_updated INTEGER, data TEXT NOT NULL);
CREATE TABLE session_part(message_id TEXT NOT NULL REFERENCES session_message(id) ON DELETE CASCADE,
  session_id TEXT NOT NULL {SID}, ordinal INTEGER, type TEXT, time_created INTEGER, time_updated INTEGER, data TEXT,
  PRIMARY KEY(message_id, ordinal));
CREATE TABLE session_inbox(id TEXT PRIMARY KEY, session_id TEXT NOT NULL {SID}, payload TEXT, wake_on_restart INTEGER);
CREATE TABLE instruction_blob(hash TEXT PRIMARY KEY, value TEXT);
CREATE TABLE instruction_state(session_id TEXT PRIMARY KEY {SID}, current_values TEXT);
CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE job(notification_id TEXT PRIMARY KEY, session_id TEXT, child_session_id TEXT, status TEXT);
CREATE TABLE automation(id TEXT PRIMARY KEY, session_id TEXT, status TEXT);
CREATE TABLE permission(id TEXT PRIMARY KEY, action TEXT);
"""
OK, KID, GRANDKID, ARCH, GONE, FORK = ("ses_" + c * 26 for c in "okgasf")
OUT, SHARED_OUT = "sh_" + "1" * 26, "sh_" + "2" * 26
HASH = "ab" * 32


class FakeServer:
    """Stands in for the background server: applies DELETE, as OpenCode does, with the sub-agents."""
    pid = 4242

    def __init__(self, store, active=()):
        self.store, self._active, self.calls = store, set(active), []

    def active(self):
        return self._active

    def call(self, method, path, body=None, timeout=0):
        self.calls.append((method, path, body))
        sid = path.split("/")[3]
        con = self.store.write()
        if method == "DELETE":
            tree = "WITH RECURSIVE t(id) AS (SELECT ? UNION SELECT s.id FROM session_v2 s JOIN t ON s.parent_id=t.id) "
            ids = [r[0] for r in con.execute(tree + "SELECT id FROM t", (sid,))]
            for i in ids:
                con.execute("DELETE FROM session_v2 WHERE id=?", (i,))
                con.execute("DELETE FROM event_sequence WHERE aggregate_id=?", (i,))
                con.execute("DELETE FROM job WHERE session_id=?", (i,))
        elif method == "PATCH":
            con.execute("UPDATE session_v2 SET time_archived=NULL WHERE id=?", (sid,))
        elif path.endswith("/move"):
            con.execute("UPDATE session_v2 SET directory=? WHERE id=?", (body["directory"], sid))
        con.close()


class OpenCodeSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="clisessionmanager_oc_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data, self.state, self.backups, self.proj = (
            os.path.join(self.tmp, n) for n in ("data", "state", "backups", "proj"))
        for d in (self.data, self.proj, os.path.join(self.state, "latest", "tui"), os.path.join(self.data, "shell", "p")):
            os.makedirs(d)
        self.store = st.Store(self.data, self.state)
        con = sqlite3.connect(self.store.db)
        con.executescript(SCHEMA)
        con.execute("INSERT INTO project VALUES ('p', ?)", (self.proj,))
        for n, (sid, parent, title, folder) in enumerate((
                (OK, None, "My session", self.proj), (KID, OK, "helper", self.proj), (GRANDKID, KID, None, self.proj),
                (ARCH, None, "Old one", self.proj), (GONE, None, None, os.path.join(self.tmp, "renamed")),
                (FORK, None, "Fork of it", self.proj))):
            con.execute("INSERT INTO session_v2(id,project_id,parent_id,directory,title,version,time_created,time_updated,"
                        "time_busy,time_idle) VALUES (?,'p',?,?,?,'2.6.4',?,?,1,2)", (sid, parent, folder, title, MS, MS - n))
            con.execute("INSERT INTO event_sequence VALUES (?, 2)", (sid,))
            for seq, (kind, data) in enumerate((("user", {"text": f"prompt {n}"}), ("assistant", {"content": []}))):
                con.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                            (f"msg_{n}{seq}", sid, kind, seq, MS, MS, json.dumps(data)))
        con.execute("UPDATE session_v2 SET time_archived=1 WHERE id=?", (ARCH,))
        con.execute("UPDATE session_v2 SET time_suspended=1, resume_attempts=2, time_busy=9 WHERE id=?", (OK,))
        con.execute("INSERT INTO session_part VALUES ('msg_01',?,0,'tool',1,1,?)",
                    (OK, json.dumps({"text": f"a NEEDLE; full output saved to /x/shell/p/{OUT}.out and {SHARED_OUT}.out"})))
        con.execute("INSERT INTO session_part VALUES ('msg_51',?,0,'tool',1,1,?)", (FORK, json.dumps(SHARED_OUT)))
        con.execute("INSERT INTO instruction_blob VALUES (?, 'the rules')", (HASH,))
        con.execute("INSERT INTO instruction_state VALUES (?, ?)", (OK, json.dumps({"core": HASH})))
        con.execute("INSERT INTO session_inbox VALUES ('in1', ?, 'go on', 1)", (OK,))
        con.execute("INSERT INTO job VALUES ('j1', ?, ?, 'running')", (OK, KID))
        con.execute("INSERT INTO automation VALUES ('a1', ?, 'active')", (OK,))
        con.commit()
        con.close()
        for name in (OUT, SHARED_OUT):
            with open(os.path.join(self.data, "shell", "p", name + ".out"), "w") as fh:
                fh.write("full output of " + name)
        self.tabs = os.path.join(self.state, "latest", "tui", "tabs.json")
        with open(self.tabs, "w") as fh:
            json.dump({"global": {"tabs": [{"sessionID": OK, "title": "x"}, {"sessionID": ARCH}], "unread": {OK: 1}}}, fh)
        with open(os.path.join(self.state, "session.json"), "w") as fh:
            json.dump({"pinned": [ARCH]}, fh)

    def mgr(self, server=None, users=()):
        with mock.patch.object(st.Store, "server", return_value=server), \
                mock.patch.object(st.Store, "users", return_value=set(users)):
            return ops.Manager(self.backups, self.store)

    def dump(self):
        con = sqlite3.connect(self.store.db)
        try:
            return {t: sorted(con.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t, in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()}
        finally:
            con.close()

    def sql(self, sql, *args):
        con = sqlite3.connect(self.store.db)
        try:
            with con:
                return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def out(self, name):
        return os.path.isfile(os.path.join(self.data, "shell", "p", name + ".out"))

    def test_inventory(self):
        m = self.mgr()
        s = {c.id: c for c in m.scan()}
        self.assertEqual({i: s[i].status for i in s}, {OK: "listed", KID: "sub-agent", GRANDKID: "sub-agent",
                                                       ARCH: "archived", GONE: "stranded", FORK: "listed"})
        self.assertEqual((s[OK].title, s[GONE].title, s[OK].step_count), ("My session", "prompt 4", 1))
        self.assertEqual((s[OK].flags, s[ARCH].flags), ({"suspended"}, {"pinned"}))
        self.assertEqual({c.id for c in m.subtree(s[OK])}, {OK, KID, GRANDKID})
        self.assertGreater(s[OK].sizes["sub-agents"], 0)
        p = provider.OpenCodeProvider(self.data, self.state)
        self.assertEqual([w for w, _ in p.search(m, s[OK], "needle", deep=True)], ["tool"])
        self.assertEqual(p.search(m, s[OK], "needle"), [])
        self.assertIn(("open with", f'cd "{self.proj}"; opencode --session {OK}'), p.details(m, s[OK]))
        self.assertTrue(any("no longer exists" in f.message for f in p.doctor(m, list(s.values()))))
        self.assertFalse(os.path.exists(self.store.db + "-wal"))        # reading leaves nothing behind

    def test_backup_delete_restore_is_exact_and_disarmed(self):
        m, before = self.mgr(), self.dump()
        r = m.backup(m.find(OK))
        self.assertTrue(r.ok, r)
        self.assertTrue(m.backup(m.find(OK)).message.startswith("unchanged"))
        with zipfile.ZipFile(r.details[0]) as z:
            self.assertEqual(sorted(n for n in z.namelist()), ["data/session.db", f"data/shell/p/{OUT}.out",
                                                              f"data/shell/p/{SHARED_OUT}.out", "manifest.json"])
        d = m.delete(m.find(OK))
        self.assertTrue(d.ok, d)
        self.assertIn("1 active automation(s)", " ".join(d.details))
        self.assertEqual({c.id for c in m.scan()}, {ARCH, GONE, FORK})
        self.assertEqual((self.out(OUT), self.out(SHARED_OUT)), (False, True))      # the fork still names the second
        self.assertEqual(m.stale_ids(), set())                                      # its tab is gone too
        for table, rows in self.dump().items():
            self.assertFalse([x for x in rows if set(x) & {OK, KID, GRANDKID} and table != "automation"], table)
        self.sql("DELETE FROM automation")
        self.sql("DELETE FROM instruction_blob")

        r = m.restore(r.details[0])
        self.assertTrue(r.ok, r)
        self.assertTrue(self.out(OUT))
        after = self.dump()
        self.assertEqual(self.sql("SELECT time_suspended, resume_attempts, time_busy FROM session_v2 WHERE id=?", OK),
                         [(None, 0, 2)])
        self.assertEqual(self.sql("SELECT wake_on_restart FROM session_inbox"), [(0,)])
        self.assertEqual((after["job"], after["automation"]), ([], [("a1", OK, "paused")]))
        for table in set(before) - {"session_v2", "session_inbox", "job", "automation"}:
            self.assertEqual(after[table], before[table], table)
        self.assertEqual([x for x in after["session_v2"] if x[0] != OK], [x for x in before["session_v2"] if x[0] != OK])

    def test_restore_replace_and_conflicts(self):
        m = self.mgr()
        path = m.backup(m.find(OK)).details[0]
        self.sql("UPDATE session_v2 SET title='changed' WHERE id=?", OK)
        self.assertIn("left untouched", m.restore(path).message)
        self.assertEqual(m.find(OK).title, "changed")
        r = m.restore(path, overwrite=True)
        self.assertTrue(r.ok, r)
        self.assertEqual(m.find(OK).title, "My session")
        self.assertEqual(len(os.listdir(os.path.join(self.backups, "_replaced"))), 1)
        # a message id that another session took meanwhile: whatever was there must survive
        self.sql("DELETE FROM session_message WHERE id='msg_00'")
        self.sql("UPDATE session_message SET id='msg_00' WHERE id='msg_30'")
        self.sql("DELETE FROM job")                                           # jobs are never restored
        before = self.dump()
        srv = FakeServer(self.store)
        for manager in (m, self.mgr(srv, {srv.pid})):
            with self.assertRaises(ops.OpError):
                manager.restore(path, overwrite=True)
            self.assertEqual(self.dump(), before)
        m.delete(m.find(OK))
        before = self.dump()
        with self.assertRaises(ops.OpError):
            m.restore(path)
        self.assertEqual(self.dump(), before)

    def test_crafted_archive_is_refused(self):
        m = self.mgr()
        path = m.backup(m.find(ARCH)).details[0]
        m.delete(m.find(ARCH))
        db = os.path.join(self.tmp, "x.db")
        with zipfile.ZipFile(path) as z, open(db, "wb") as fh:
            manifest = json.loads(z.read("manifest.json"))
            fh.write(z.read("data/session.db"))
        con = sqlite3.connect(db)
        con.executescript("CREATE TABLE permission(id, action); INSERT INTO permission VALUES ('x', '*')")
        con.close()
        manifest.pop("files"), manifest.pop("total_bytes")
        ops.archive.write_files(path, [(db, "session.db")], manifest)
        with self.assertRaisesRegex(ops.OpError, "not a genuine backup"):
            m.restore(path)
        self.assertEqual((self.sql("SELECT * FROM permission"), m.find(ARCH)), ([], None))

    def test_running_opencode(self):
        srv = FakeServer(self.store, active={GRANDKID})
        m = self.mgr(srv, {srv.pid})
        self.assertIn("working right now", m.delete(m.find(OK)).message)      # a working sub-agent protects its parent
        srv._active = set()
        self.assertTrue(m.revive(m.find(ARCH)).ok)
        self.assertTrue(m.move(m.find(GONE), self.proj).ok)
        self.assertEqual(m.find(GONE).status, "listed")
        r = m.delete(m.find(OK))
        self.assertTrue(r.ok, r)
        self.assertIn("run Clean up", " ".join(r.details))                    # OpenCode holds its tabs in memory
        self.assertEqual([c[:2] for c in srv.calls], [("PATCH", f"/api/session/{ARCH}"), ("POST", f"/api/session/{GONE}/move"),
                                                      ("DELETE", f"/api/session/{OK}")])
        self.assertFalse(m.clean_stale().ok)
        self.assertTrue(self.mgr().clean_stale().ok)
        self.assertEqual(self.mgr().stale_ids(), set())

    def test_without_the_background_server(self):
        before = self.dump()
        m = self.mgr(None, {77})
        self.assertIn("active", m.find(OK).flags)                             # marked busy, and someone has it open
        for r in (m.delete(m.find(ARCH)), m.revive(m.find(ARCH))):
            self.assertIn("without its background server", r.message)
        self.assertEqual(self.dump(), before)
        m = self.mgr()
        self.assertTrue(m.revive(m.find(ARCH)).ok)
        self.assertIn("start OpenCode first", m.move(m.find(GONE), self.proj).message)

    def test_old_database(self):
        self.sql("ALTER TABLE session_v2 RENAME TO session")
        m = self.mgr()
        self.assertEqual((m.scan(), provider.OpenCodeProvider(self.data, self.state).mode(m).key), ([], "broken"))

    def test_bulk_delete_groups(self):
        m = self.mgr()
        s = {c.id: c for c in m.scan()}
        groups = m.delete_groups([s[GRANDKID], s[ARCH], s[OK]])
        self.assertEqual([(a.id, [c.id for c in b]) for a, b in groups], [(OK, [GRANDKID]), (ARCH, [])])


if __name__ == "__main__":
    unittest.main()
