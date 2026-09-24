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
REAL_DATA = os.path.join(REAL_HOME, ".gemini", "antigravity-ide")
REAL_STATE = os.path.join(REAL_APPDATA or "", "Antigravity IDE", "User", "globalStorage", "state.vscdb")


def pick_sample():
    """Smallest conversation that has a .db, a brain folder and a sidebar row."""
    from agcm import index, profiles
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
        cls.tmp = tempfile.mkdtemp(prefix="agcm_test_")
        home = os.path.join(cls.tmp, "home")
        appdata = os.path.join(home, "AppData", "Roaming")
        os.environ["USERPROFILE"], os.environ["APPDATA"] = home, appdata

        from agcm import convdb, live, profiles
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

    @classmethod
    def tearDownClass(cls):
        os.environ["USERPROFILE"] = REAL_HOME
        if REAL_APPDATA:
            os.environ["APPDATA"] = REAL_APPDATA
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def mgr(self):
        from agcm.ops import Manager
        return Manager(self.p, backup_root=os.path.join(self.tmp, "backups"))

    def conv(self, m):
        return next(c for c in m.scan() if c.id == self.cid)

    def row(self):
        from agcm import index
        return index.open_index(self.p).summary_row(self.cid)

    def notif_count(self):
        con = sqlite3.connect(f"file:{self.p.state_db}?mode=ro", uri=True)
        try:
            return con.execute("SELECT COUNT(*) FROM ItemTable WHERE key LIKE ?", (f"%{self.cid}%",)).fetchone()[0]
        finally:
            con.close()

    def test_full_cycle(self):
        from agcm import archive, inventory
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

        # delete (offline): files, sidebar row and crumbs gone; safety backup written
        r = m.delete(c)
        self.assertTrue(r.ok, r.details)
        self.assertFalse(os.path.exists(os.path.join(self.p.conversations_dir, self.cid + ".db")))
        self.assertFalse(os.path.exists(os.path.join(self.p.brain_dir, self.cid)))
        self.assertIsNone(self.row())
        self.assertEqual(self.notif_count(), 0)
        self.assertTrue(os.listdir(os.path.join(self.tmp, "backups", "_safety")))
        self.assertFalse(any(x.id == self.cid for x in self.mgr().scan()))

        # restore: files back, identical sidebar row, visible again
        r = self.mgr().restore(path)
        self.assertTrue(r.ok, (r.message, r.details))
        self.assertEqual(self.row(), original_row)
        c = self.conv(self.mgr())
        self.assertEqual(c.status, inventory.VISIBLE)
        from agcm import convdb
        self.assertTrue(convdb.integrity_ok(os.path.join(self.p.conversations_dir, self.cid + ".db")))

        # restoring again without --force leaves files alone
        r = self.mgr().restore(path)
        self.assertTrue(r.ok)
        self.assertIn("already on disk", " ".join(r.details))

    def test_revive_hidden_rebuilds_summary(self):
        from agcm import index, inventory, models, wire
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

    def test_live_ide_without_server_blocks_index_writes(self):
        from agcm import ops
        m = self.mgr()
        m.running, m.session = True, None
        self.assertEqual(m.mode, "blocked")
        with self.assertRaises(ops.OpError):
            m.revive(self.conv(m))


class WireFormat(unittest.TestCase):
    def test_topic_roundtrip(self):
        from agcm import models
        rows = {"a": models.TopicRow("a", "QUJD", None), "b": models.TopicRow("b", "", 7)}
        self.assertEqual(models.parse_topic(models.encode_topic(rows)), rows)

    def test_timestamp(self):
        from datetime import datetime, timezone
        from agcm import wire
        dt = datetime(2026, 9, 24, 12, 0, 1, 500000, tzinfo=timezone.utc)
        self.assertEqual(wire.decode_timestamp(wire.encode_timestamp(dt)), dt)

    def test_resolve(self):
        from agcm import inventory
        cs = [inventory.Conversation(id="13df08e3-a2d3-41cb-81fe-937f5feecd55"),
              inventory.Conversation(id="14cd0630-8db9-483d-95d9-9fa5cecaa97a")]
        self.assertEqual(inventory.resolve(cs, "2").id, cs[1].id)
        self.assertEqual(inventory.resolve(cs, "13df").id, cs[0].id)
        with self.assertRaises(LookupError):
            inventory.resolve(cs, "1x")


if __name__ == "__main__":
    unittest.main()
