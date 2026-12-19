"""
End-to-end tests against a sandbox copy of real AntiGravity data.

A throwaway USERPROFILE/APPDATA is created, one real conversation plus a copy
of the real state.vscdb are placed in it, and live-IDE detection is disabled,
so the offline code paths run for real without touching the user's data.

    python -m unittest discover -s tests -v
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REAL_HOME = os.environ.get("USERPROFILE") or os.path.expanduser("~")
REAL_APPDATA = os.environ.get("APPDATA")
REAL_LOCALAPPDATA = os.environ.get("LOCALAPPDATA")
REAL_DATA = os.path.join(REAL_HOME, ".gemini", "antigravity-ide")
REAL_STATE = os.path.join(REAL_APPDATA or "", "Antigravity IDE", "User", "globalStorage", "state.vscdb")


def pick_sample():
    """Smallest conversation that has a .db, a brain folder and a sidebar row."""
    from clisessionmanager.antigravity import index, profiles
    idx = index.open_index(profiles.IDE)
    best = None
    for cid in idx.ids():
        db = os.path.join(REAL_DATA, "conversations", cid + ".db")
        if os.path.isfile(db) and os.path.isdir(os.path.join(REAL_DATA, "brain", cid)):
            size = os.path.getsize(db)
            if best is None or size < best[0]:
                best = (size, cid)
    return best[1] if best else None


@unittest.skipUnless(os.path.isfile(REAL_STATE) and os.path.isdir(REAL_DATA), "no Antigravity IDE data on this machine")
class SandboxRoundTrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cid = pick_sample()
        if not cls.cid:
            raise unittest.SkipTest("no suitable sample conversation")
        cls.tmp = tempfile.mkdtemp(prefix="clisessionmanager_test_")
        home = os.path.join(cls.tmp, "home")
        appdata = os.path.join(home, "AppData", "Roaming")
        os.environ["USERPROFILE"], os.environ["APPDATA"] = home, appdata
        os.environ["LOCALAPPDATA"] = os.path.join(home, "AppData", "Local")

        from clisessionmanager.antigravity import convdb, live, profiles
        live.snapshot_processes = lambda: live.ProcessSnapshot([], [])   # IDE "closed"
        cls.p = profiles.IDE
        os.makedirs(os.path.join(cls.p.data_dir, "conversations"))
        os.makedirs(os.path.dirname(cls.p.state_db))
        convdb.snapshot(os.path.join(REAL_DATA, "conversations", cls.cid + ".db"),
                        os.path.join(cls.p.conversations_dir, cls.cid + ".db"))
        shutil.copytree(os.path.join(REAL_DATA, "brain", cls.cid), os.path.join(cls.p.brain_dir, cls.cid))
        src = sqlite3.connect(f"file:{REAL_STATE}?mode=ro", uri=True)
        dst = sqlite3.connect(cls.p.state_db)
        src.backup(dst)
        dst.close()
        src.close()
        # a notification crumb to prove delete cleans it
        con = sqlite3.connect(cls.p.state_db)
        con.execute("INSERT OR REPLACE INTO ItemTable VALUES(?, 'true')", (f"antigravity.notification.99{cls.cid}",))
        con.commit()
        con.close()
        shutil.copy2(cls.p.state_db, cls.p.state_db + ".backup")      # VS Code's recovery twin
        cls.make_workspace()

    @classmethod
    def make_workspace(cls):
        """A closed workspace whose state references the conversation's artifacts."""
        import json
        ws = os.path.join(cls.p.workspace_storage, "0123abcd")
        os.makedirs(ws)
        with open(os.path.join(ws, "workspace.json"), "w") as fh:
            json.dump({"folder": "file:///c%3A/Work/demo"}, fh)
        art = f"file:///c%3A/Users/x/.gemini/antigravity-ide/brain/{cls.cid}/task.md"
        other = "file:///c%3A/Work/demo/main.py"
        editors = [
            {"id": "workbench.editors.files.fileEditorInput", "value": json.dumps({"resourceJSON": {"external": other}})},
            {"id": "antigravity.artifactsEditorInput", "value": json.dumps({"ari": json.dumps({"sourceUri": art})})},
            {"id": "workbench.editors.files.fileEditorInput", "value": json.dumps({"resourceJSON": {"external": other + "2"}})},
        ]
        part = {"editorpart.state": {"serializedGrid": {"root": {"type": "branch", "data": [
            {"type": "leaf", "data": {"id": 0, "editors": editors, "mru": [1, 2, 0], "preview": 2, "sticky": 2}}]}}}}
        con = sqlite3.connect(os.path.join(ws, "state.vscdb"))
        con.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        con.executemany("INSERT INTO ItemTable VALUES(?, ?)", [
            ("history.entries", json.dumps([{"editor": {"resource": other}}, {"editor": {"resource": art}}])),
            ("memento/antigravity.jetskiArtifactsEditor", json.dumps({"jetskiArtifactsEditor.viewState": [[art, {"0": {}}]]})),
            ("memento/workbench.parts.editor", json.dumps(part)),
        ])
        con.commit()
        con.close()
        cls.ws_db = os.path.join(ws, "state.vscdb")

    @classmethod
    def tearDownClass(cls):
        os.environ["USERPROFILE"] = REAL_HOME
        if REAL_APPDATA:
            os.environ["APPDATA"] = REAL_APPDATA
        if REAL_LOCALAPPDATA:
            os.environ["LOCALAPPDATA"] = REAL_LOCALAPPDATA
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def mgr(self):
        from clisessionmanager.antigravity.ops import Manager
        return Manager(self.p, backup_root=os.path.join(self.tmp, "backups"))

    def conv(self, m):
        return next(c for c in m.scan() if c.id == self.cid)

    def row(self):
        from clisessionmanager.antigravity import index
        return index.open_index(self.p).summary_row(self.cid)

    def notif_count(self):
        con = sqlite3.connect(f"file:{self.p.state_db}?mode=ro", uri=True)
        try:
            return con.execute("SELECT COUNT(*) FROM ItemTable WHERE key LIKE ?", (f"%{self.cid}%",)).fetchone()[0]
        finally:
            con.close()

    def check_workspace_cleaned(self):
        import json
        con = sqlite3.connect(f"file:{self.ws_db}?mode=ro", uri=True)
        vals = dict(con.execute("SELECT key, value FROM ItemTable"))
        con.close()
        for v in vals.values():
            self.assertNotIn(self.cid, v)
        self.assertEqual(len(json.loads(vals["history.entries"])), 1)
        leaf = json.loads(vals["memento/workbench.parts.editor"])["editorpart.state"]["serializedGrid"]["root"]["data"][0]["data"]
        # editors [a, X, b] mru [X, b, a] preview b sticky 2  ->  editors [a, b] mru [b, a] preview b sticky 1
        self.assertEqual(len(leaf["editors"]), 2)
        self.assertEqual(leaf["mru"], [1, 0])
        self.assertEqual(leaf["preview"], 1)
        self.assertEqual(leaf["sticky"], 1)

    def check_twin_cleaned(self):
        from clisessionmanager.antigravity import crumbs
        con = sqlite3.connect(f"file:{self.p.state_db}.backup?mode=ro", uri=True)
        try:
            self.assertNotIn(self.cid, crumbs.global_refs(con))
            n = con.execute("SELECT COUNT(*) FROM ItemTable WHERE key LIKE ?", (f"%{self.cid}%",)).fetchone()[0]
            self.assertEqual(n, 0)
            from clisessionmanager.antigravity import models, wire
            v = con.execute("SELECT value FROM ItemTable WHERE key=?", (crumbs.KEY_SUMMARIES,)).fetchone()[0]
            self.assertNotIn(self.cid, models.parse_topic(wire.b64d(v)))
        finally:
            con.close()

    def test_full_cycle(self):
        from clisessionmanager.antigravity import archive, inventory
        m = self.mgr()
        self.assertEqual(m.mode, "offline")
        c = self.conv(m)
        self.assertEqual(c.status, inventory.VISIBLE)
        original_row = self.row()
        self.assertIsNotNone(original_row)

        # backup + verify + incremental skip
        r = m.backup(c)
        self.assertTrue(r.ok, r.message)
        path = r.details[0]
        manifest = archive.open_manifest(path)
        self.assertEqual(manifest["conversation"]["id"], self.cid)
        self.assertEqual(manifest["index_row"], original_row)
        self.assertTrue(any(f["path"] == f"conversations/{self.cid}.db" for f in manifest["files"]))
        r2 = m.backup(c)
        self.assertIn("unchanged", r2.message)

        # delete (offline): files, sidebar row and every IDE trace gone; NO backup written
        archives_before = sorted(os.listdir(os.path.join(self.tmp, "backups", self.p.key)))
        r = m.delete(c)
        self.assertTrue(r.ok, r.details)
        self.assertIn("verified: no trace left", " ".join(r.details))
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "backups", self.p.key))), archives_before)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "backups", "_safety")))
        self.assertFalse(os.path.exists(os.path.join(self.p.conversations_dir, self.cid + ".db")))
        self.assertFalse(os.path.exists(os.path.join(self.p.brain_dir, self.cid)))
        self.assertIsNone(self.row())
        self.assertEqual(self.notif_count(), 0)
        self.assertEqual(self.mgr().traces(self.cid), [])
        self.assertFalse(any(x.id == self.cid for x in self.mgr().scan()))
        self.check_workspace_cleaned()
        self.check_twin_cleaned()

        # restore: files back, identical sidebar row, visible again
        r = self.mgr().restore(path)
        self.assertTrue(r.ok, (r.message, r.details))
        self.assertEqual(self.row(), original_row)
        c = self.conv(self.mgr())
        self.assertEqual(c.status, inventory.VISIBLE)
        from clisessionmanager.antigravity import convdb
        self.assertTrue(convdb.integrity_ok(os.path.join(self.p.conversations_dir, self.cid + ".db")))

        # restoring again without --force leaves files alone
        r = self.mgr().restore(path)
        self.assertTrue(r.ok)
        self.assertIn("already on disk", " ".join(r.details))

    def test_revive_hidden_rebuilds_summary(self):
        from clisessionmanager.antigravity import index, inventory, models, wire
        idx = index.open_index(self.p)
        original = idx.summaries.get(self.cid)
        if original is None:
            self.skipTest("sample not indexed (previous test order)")
        idx.remove(self.cid)
        idx.save(os.path.join(self.tmp, "backups", "_state"))
        m = self.mgr()
        c = self.conv(m)
        self.assertEqual(c.status, inventory.HIDDEN)
        r = m.revive(c)
        self.assertTrue(r.ok, r.message)
        rebuilt = models.Summary.parse(wire.b64d(self.row()))
        self.assertEqual(rebuilt.trajectory_id, original.trajectory_id)
        self.assertEqual(rebuilt.step_count, original.step_count)
        self.assertEqual(rebuilt.workspaces, original.workspaces)
        self.assertEqual(self.conv(self.mgr()).status, inventory.VISIBLE)

    def test_orphan_delete_while_ide_runs_then_clean(self):
        import uuid
        from clisessionmanager.antigravity import inventory
        oid = str(uuid.uuid4())
        os.makedirs(os.path.join(self.p.brain_dir, oid, "scratch"))
        with open(os.path.join(self.p.brain_dir, oid, "scratch", "x.js"), "w") as fh:
            fh.write("x")
        con = sqlite3.connect(self.p.state_db)
        con.execute("INSERT INTO ItemTable VALUES(?, 'true')", (f"antigravity.notification.12{oid}",))
        con.commit()
        con.close()

        class Session:                      # a running IDE that must not be asked to delete
            calls = []
            def delete(self, cid): self.calls.append(cid)
            def sidebar(self): return {}

        m = self.mgr()
        m.running, m.session = True, Session()
        c = next(x for x in m.scan() if x.id == oid)
        self.assertEqual(c.status, inventory.ORPHAN)
        r = m.delete(c)
        self.assertTrue(r.ok, r.details)
        self.assertEqual(Session.calls, [])                               # IDE not bothered
        self.assertFalse(os.path.exists(os.path.join(self.p.brain_dir, oid)))
        self.assertIn("deferred while the IDE runs: IDE global state", r.details)
        self.assertIn(oid, m.stale_ids())

        m2 = self.mgr()                                                   # IDE closed again
        self.assertEqual(m2.mode, "offline")
        r = m2.clean_stale()
        self.assertTrue(r.ok)
        self.assertNotIn(oid, m2.stale_ids())
        self.assertEqual(m2.traces(oid), [])

    def test_live_ide_without_server_blocks_index_writes(self):
        from clisessionmanager.antigravity import ops
        m = self.mgr()
        m.running, m.session = True, None
        self.assertEqual(m.mode, "blocked")
        c = self.conv(m)
        self.assertEqual(m.revive(c).message, "already listed")     # no write needed
        c.status = "hidden"
        with self.assertRaises(ops.OpError):
            m.revive(c)


class WireFormat(unittest.TestCase):
    def test_topic_roundtrip(self):
        from clisessionmanager.antigravity import models
        rows = {"a": models.TopicRow("a", "QUJD", None), "b": models.TopicRow("b", "", 7)}
        self.assertEqual(models.parse_topic(models.encode_topic(rows)), rows)

    def test_timestamp(self):
        from datetime import datetime, timezone
        from clisessionmanager.antigravity import wire
        dt = datetime(2026, 9, 24, 12, 0, 1, 500000, tzinfo=timezone.utc)
        self.assertEqual(wire.decode_timestamp(wire.encode_timestamp(dt)), dt)

    def test_resolve(self):
        from clisessionmanager.antigravity import inventory
        cs = [inventory.Conversation(id="13df08e3-a2d3-41cb-81fe-937f5feecd55"),
              inventory.Conversation(id="14cd0630-8db9-483d-95d9-9fa5cecaa97a")]
        self.assertEqual(inventory.resolve(cs, "2").id, cs[1].id)
        self.assertEqual(inventory.resolve(cs, "13df").id, cs[0].id)
        self.assertEqual(inventory.resolve(cs, "#1").id, cs[0].id)
        with self.assertRaises(LookupError):
            inventory.resolve(cs, "1x")
        with self.assertRaises(LookupError):         # list number #1 and id prefix "1..." at once
            inventory.resolve(cs, "1")


if __name__ == "__main__":
    unittest.main()
