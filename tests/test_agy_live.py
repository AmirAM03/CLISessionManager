"""
Integration test against the real agy executable (opt-in: set CLISESSIONMANAGER_LIVE_AGY=1).

A sandbox USERPROFILE holds copies of two real agy conversations. agy is then started
for real with `agy models` — which boots its language server (and its startup index
reconciliation) without opening a conversation or generating anything — to prove that
agy itself accepts what CLISessionManager does:

  unindexed -> revive (agy re-indexes it) -> backup -> delete -> agy restart does not
  bring it back -> restore -> listed again -> ghost purge survives an agy restart

    set CLISESSIONMANAGER_LIVE_AGY=1 && python -m unittest tests.test_agy_live -v
"""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_agy import REAL_DATA, REAL_ENV, real_samples  # noqa: E402


@unittest.skipUnless(os.environ.get("CLISESSIONMANAGER_LIVE_AGY") == "1", "set CLISESSIONMANAGER_LIVE_AGY=1 to run against the real agy")
class AgyLive(unittest.TestCase):
    def setUp(self):
        from clisessionmanager.antigravity import convdb, live, ops, profiles
        self.agy = ops.find_agy()
        if not self.agy:
            self.skipTest("agy is not installed")
        samples = real_samples(2)
        if not samples:
            self.skipTest("need two real agy conversations with steps")
        self.cid, self.other = samples
        self.tmp = tempfile.mkdtemp(prefix="clisessionmanager_agy_live_")
        home = os.path.join(self.tmp, "home")
        # only the home folder moves: agy keeps its sign-in under the real APPDATA/LOCALAPPDATA
        os.environ.update(USERPROFILE=home, HOME=home, CLISESSIONMANAGER_STATE_DIR=os.path.join(self.tmp, "clisessionmanager_state"))
        # no agy process uses this sandbox home; the user's own agy sessions are irrelevant here
        self._orig_snapshot = live.snapshot_processes
        live.snapshot_processes = lambda: live.ProcessSnapshot([], [])
        self.p = profiles.CLI
        os.makedirs(self.p.conversations_dir)
        for name in ("settings.json", "installation_id", "jetski_state.pbtxt"):
            if os.path.isfile(os.path.join(REAL_DATA, name)):
                shutil.copy2(os.path.join(REAL_DATA, name), self.p.data_dir)
        for cid in samples:
            convdb.snapshot(os.path.join(REAL_DATA, "conversations", cid + ".db"),
                            os.path.join(self.p.conversations_dir, cid + ".db"))
        self.start_agy()          # agy builds its index from the two files

    def tearDown(self):
        from clisessionmanager.antigravity import live
        live.snapshot_processes = self._orig_snapshot
        for k, v in REAL_ENV.items():
            if v is not None:
                os.environ[k] = v
        os.environ.pop("HOME", None)
        os.environ.pop("CLISESSIONMANAGER_STATE_DIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start_agy(self):
        r = subprocess.run([self.agy, "models"], cwd=self.tmp, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def mgr(self):
        from clisessionmanager.antigravity.ops import Manager
        return Manager(self.p, backup_root=os.path.join(self.tmp, "backups"))

    def conv(self, cid):
        return next((c for c in self.mgr().scan() if c.id == cid), None)

    def indexed(self, cid):
        from clisessionmanager.antigravity import index
        idx = index.open_index(self.p)
        con = sqlite3.connect(self.p.summaries_db)
        try:
            in_db = con.execute("SELECT 1 FROM conversation_summaries WHERE conversation_id=?", (cid,)).fetchone()
        finally:
            con.close()
        return cid in idx.entries, bool(in_db)

    def test_cycle_accepted_by_agy(self):
        from clisessionmanager.antigravity import inventory as inv, index
        self.assertEqual(self.indexed(self.cid), (True, True), "agy did not index the sandbox")
        title = self.conv(self.cid).title

        # make it unindexed, then revive through agy itself
        idx = index.open_index(self.p)
        idx.remove(self.cid)
        idx.save(os.path.join(self.tmp, "state"))
        self.assertEqual(self.indexed(self.cid), (False, False))
        self.assertEqual(self.conv(self.cid).status, inv.HIDDEN)
        r = self.mgr().revive(self.conv(self.cid))
        self.assertTrue(r.ok, r.message)
        self.assertIn("re-indexed by agy", r.message)
        self.assertEqual(self.indexed(self.cid), (True, True))

        # backup, delete, and agy must not resurrect it
        path = self.mgr().backup(self.conv(self.cid)).details[0]
        r = self.mgr().delete(self.conv(self.cid))
        self.assertTrue(r.ok, r.details)
        self.start_agy()
        self.assertEqual(self.indexed(self.cid), (False, False))
        self.assertIsNone(self.conv(self.cid))
        self.assertEqual(self.conv(self.other).status, inv.VISIBLE)

        # restore: agy lists it again, with its title
        r = self.mgr().restore(path)
        self.assertTrue(r.ok, (r.message, r.details))
        self.assertEqual(self.indexed(self.cid), (True, True))
        c = self.conv(self.cid)
        self.assertEqual(c.status, inv.VISIBLE)
        self.assertEqual(c.title, title)

        # ghost: data removed behind agy's back, purge it, agy restart keeps it purged
        os.remove(os.path.join(self.p.conversations_dir, self.other + ".db"))
        self.assertEqual(self.conv(self.other).status, inv.GHOST)
        r = self.mgr().purge_ghost(self.conv(self.other))
        self.assertTrue(r.ok, r.details)
        self.start_agy()
        self.assertEqual(self.indexed(self.other), (False, False))
        self.assertEqual(self.mgr().traces(self.other), [])


if __name__ == "__main__":
    unittest.main()
