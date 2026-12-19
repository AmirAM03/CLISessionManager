"""
End-to-end tests of the Antigravity CLI (agy) support, against a sandbox built from
copies of real agy conversations.

The sandbox is a throwaway USERPROFILE/LOCALAPPDATA holding:
  * one real conversation, listed in both index copies (pb + conversation_summaries.db)
  * a second real conversation marked as a sub-agent run (is_internal)
  * a third real conversation on disk but in neither index (unindexed)
  * a ghost row (indexed, no data) and an unsaved session (history.jsonl + lock only)
agy is reported as not running unless a test says otherwise; nothing real is touched.

    python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REAL_ENV = {k: os.environ.get(k) for k in ("USERPROFILE", "APPDATA", "LOCALAPPDATA")}
REAL_DATA = os.path.join(REAL_ENV["USERPROFILE"] or os.path.expanduser("~"), ".gemini", "antigravity-cli")


def real_samples(n=3):
    """The *n* smallest real agy conversations that have steps."""
    from clisessionmanager.antigravity import convdb
    out = []
    conv_dir = os.path.join(REAL_DATA, "conversations")
    for name in os.listdir(conv_dir) if os.path.isdir(conv_dir) else []:
        if not name.endswith(".db"):
            continue
        path = os.path.join(conv_dir, name)
        try:
            if convdb.read_meta(path).step_count > 0:
                out.append((os.path.getsize(path), name[:-3]))
        except Exception:
            continue
    return [cid for _, cid in sorted(out)[:n]] if len(out) >= n else []


def fake_processes(running):
    from clisessionmanager.antigravity import live
    ide = [{"pid": 4242, "name": "agy.exe"}] if running else []
    return lambda: live.ProcessSnapshot([], ide)


@unittest.skipUnless(os.path.isdir(REAL_DATA), "no Antigravity CLI data on this machine")
class AgySandbox(unittest.TestCase):
    def setUp(self):
        samples = real_samples()
        if not samples:
            self.skipTest("need three real agy conversations with steps")
        self.listed, self.internal, self.unindexed = samples
        self.ghost, self.unsaved = str(uuid.uuid4()), str(uuid.uuid4())
        self.tmp = tempfile.mkdtemp(prefix="clisessionmanager_agy_test_")
        home = os.path.join(self.tmp, "home")
        os.environ["USERPROFILE"] = home
        os.environ["APPDATA"] = os.path.join(home, "AppData", "Roaming")
        os.environ["LOCALAPPDATA"] = os.path.join(home, "AppData", "Local")

        from clisessionmanager.antigravity import convdb, live, models, ops, profiles, wire
        self._orig_snapshot = live.snapshot_processes
        self._orig_find_agy = ops.find_agy
        live.snapshot_processes = fake_processes(False)
        ops.find_agy = lambda: None             # never launch the real agy here (see test_agy_live.py)
        self.p = profiles.CLI
        d = self.p.data_dir
        for sub in ("conversations", "brain", "presence", "cache", "annotations"):
            os.makedirs(os.path.join(d, sub))
        for cid in samples:
            convdb.snapshot(os.path.join(REAL_DATA, "conversations", cid + ".db"),
                            os.path.join(self.p.conversations_dir, cid + ".db"))
            brain = os.path.join(REAL_DATA, "brain", cid)
            if os.path.isdir(brain):
                shutil.copytree(brain, os.path.join(self.p.brain_dir, cid))
            else:
                os.makedirs(os.path.join(self.p.brain_dir, cid, "scratch"))
            open(os.path.join(self.p.presence_dir, cid + ".lock"), "w").close()
        with open(os.path.join(self.p.annotations_dir, self.listed + ".pbtxt"), "w") as fh:
            fh.write('title:"Sandbox title"\n')

        # index: listed + internal + ghost in both copies; unindexed in neither
        rows = {}
        for cid in (self.listed, self.internal):
            meta = convdb.read_meta(os.path.join(self.p.conversations_dir, cid + ".db"))
            rows[cid] = models.build_summary(meta)
        rows[self.ghost] = models.build_summary(convdb.ConvMeta(title="Vanished chat", step_count=3))
        pb = b"".join(wire.field_len(1, wire.field_len(1, cid) + wire.field_len(2, raw)) for cid, raw in rows.items())
        pb += wire.field_len(2, wire.field_len(1, self.listed + ".db"))     # a file_mod_times entry
        with open(self.p.pb_index, "wb") as fh:
            fh.write(pb)
        con = sqlite3.connect(self.p.summaries_db)
        con.execute("CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text NOT NULL "
                    "DEFAULT '', step_count integer NOT NULL DEFAULT 0, app_data_dir text NOT NULL DEFAULT '', "
                    "raw_summary blob)")
        con.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, 'antigravity-cli', ?)",
                        [(cid, "", 0, raw) for cid, raw in rows.items()])
        con.commit()
        con.close()

        hist = [
            {"display": "first prompt of the listed chat", "timestamp": 1790000000000, "workspace": "C:\\w",
             "conversationId": self.listed},
            {"display": "/resume", "timestamp": 1790000001000, "workspace": "C:\\w", "type": "slash_command"},
            {"display": "a prompt that was never saved", "timestamp": 1790000002000, "workspace": "C:\\w",
             "conversationId": self.unsaved},
        ]
        with open(self.p.history_file, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(h) + "\n" for h in hist))
        open(os.path.join(self.p.presence_dir, self.unsaved + ".lock"), "w").close()
        with open(os.path.join(d, "cache", "last_conversations.json"), "w") as fh:
            json.dump({"C:\\w": self.listed}, fh)
        with open(os.path.join(d, "cache", "conversation_metadata.json"), "w") as fh:
            json.dump({"conversations": {self.internal: {"is_internal": True},
                                         self.listed: {"summary": {"ID": self.listed}}}}, fh)

    def tearDown(self):
        from clisessionmanager.antigravity import live, ops
        live.snapshot_processes = self._orig_snapshot
        ops.find_agy = self._orig_find_agy
        for k, v in REAL_ENV.items():
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------------
    def mgr(self, running=False):
        from clisessionmanager.antigravity import live
        from clisessionmanager.antigravity.ops import Manager
        live.snapshot_processes = fake_processes(running)
        return Manager(self.p, backup_root=os.path.join(self.tmp, "backups"))

    def convs(self, m=None):
        return {c.id: c for c in (m or self.mgr()).scan()}

    def pb_ids(self):
        from clisessionmanager.antigravity import index
        return set(index.open_index(self.p).entries)

    def db_ids(self):
        con = sqlite3.connect(self.p.summaries_db)
        try:
            return {r[0] for r in con.execute("SELECT conversation_id FROM conversation_summaries")}
        finally:
            con.close()

    def history_ids(self):
        from clisessionmanager.antigravity import agyfiles
        return set(agyfiles.history(self.p))

    # -- tests -----------------------------------------------------------------
    def test_states(self):
        from clisessionmanager.antigravity import inventory as inv
        cs = self.convs()
        self.assertEqual(cs[self.listed].status, inv.VISIBLE)
        self.assertEqual(cs[self.internal].status, inv.INTERNAL)
        self.assertEqual(cs[self.unindexed].status, inv.HIDDEN)
        self.assertEqual(cs[self.ghost].status, inv.GHOST)
        self.assertEqual(cs[self.unsaved].status, inv.UNSAVED)
        self.assertEqual(cs[self.unsaved].title, "a prompt that was never saved")
        self.assertEqual(len(cs[self.listed].prompts), 1)
        self.assertEqual(self.mgr().mode, "offline")
        self.assertEqual(self.mgr(running=True).mode, "running")

    def test_scan_leaves_no_files(self):
        before = sorted(os.listdir(self.p.conversations_dir))
        self.convs()
        self.assertEqual(sorted(os.listdir(self.p.conversations_dir)), before)

    def test_active_session_is_untouchable(self):
        import msvcrt
        from clisessionmanager.antigravity import inventory as inv
        fd = os.open(os.path.join(self.p.presence_dir, self.listed + ".lock"), os.O_RDWR)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)          # what a running agy does
            m = self.mgr(running=True)
            c = self.convs(m)[self.listed]
            self.assertIn(inv.ACTIVE, c.flags)
            r = m.delete(c)
            self.assertFalse(r.ok)
            self.assertTrue(os.path.isfile(os.path.join(self.p.conversations_dir, self.listed + ".db")))
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
        self.assertNotIn(inv.ACTIVE, self.convs()[self.listed].flags)

    def test_backup_delete_restore_offline(self):
        from clisessionmanager.antigravity import archive, inventory as inv
        m = self.mgr()
        c = self.convs(m)[self.listed]
        r = m.backup(c)
        self.assertTrue(r.ok, r.message)
        path = r.details[0]
        self.assertEqual(archive.open_manifest(path)["conversation"]["id"], self.listed)

        r = self.mgr().delete(self.convs()[self.listed])
        self.assertTrue(r.ok, r.details)
        self.assertIn("verified: no trace left", r.details)
        for p in self.p.per_conversation_paths(self.listed).values():
            for x in p:
                self.assertFalse(os.path.lexists(x), x)
        self.assertNotIn(self.listed, self.pb_ids())
        self.assertNotIn(self.listed, self.db_ids())
        self.assertNotIn(self.listed, self.history_ids())
        self.assertIn(self.unsaved, self.history_ids())              # other sessions untouched
        with open(os.path.join(self.p.data_dir, "cache", "last_conversations.json")) as fh:
            self.assertEqual(json.load(fh), {})
        self.assertIn(self.ghost, self.pb_ids())                     # other rows untouched
        self.assertIn(self.ghost, self.db_ids())
        self.assertNotIn(self.listed, self.convs())

        r = self.mgr().restore(path)
        self.assertTrue(r.ok, (r.message, r.details))
        self.assertIn("agy lists it again by itself", r.message)
        self.assertEqual(self.convs()[self.listed].status, inv.HIDDEN)   # agy re-lists on start

    def test_delete_while_running_defers_then_clean(self):
        m = self.mgr(running=True)
        r = m.delete(self.convs(m)[self.listed])
        self.assertTrue(r.ok, r.details)
        self.assertFalse(os.path.exists(os.path.join(self.p.conversations_dir, self.listed + ".db")))
        self.assertIn(self.listed, self.pb_ids())                    # shared files left alone
        self.assertIn(self.listed, self.history_ids())
        self.assertIn(self.listed, m.stale_ids())
        self.assertFalse(m.clean_stale().ok)                         # still running

        m2 = self.mgr()
        self.assertTrue(m2.clean_stale().ok)
        self.assertNotIn(self.listed, self.pb_ids())
        self.assertNotIn(self.listed, self.db_ids())
        self.assertNotIn(self.listed, self.history_ids())
        self.assertEqual(m2.stale_ids(), set())
        self.assertEqual(m2.traces(self.listed), [])

    def test_legacy_delete_cleans_agy_listing_and_leaves_no_copies(self):
        """agy lists conversations the legacy app stores: deleting one there drops it from agy
        too, compacts the summaries database and keeps no safety copy of the old index."""
        from clisessionmanager.antigravity import index, models, ops, profiles, wire
        cid, leg = self.unindexed, profiles.LEGACY
        os.makedirs(leg.conversations_dir)
        os.replace(os.path.join(self.p.conversations_dir, cid + ".db"), os.path.join(leg.conversations_dir, cid + ".db"))
        os.makedirs(leg.brain_dir)
        os.replace(os.path.join(self.p.brain_dir, cid), os.path.join(leg.brain_dir, cid))
        raw = models.build_summary(__import__("clisessionmanager.antigravity.convdb", fromlist=["x"]).read_meta(
            os.path.join(leg.conversations_dir, cid + ".db")))
        with open(self.p.pb_index, "ab") as fh:
            fh.write(wire.field_len(1, wire.field_len(1, cid) + wire.field_len(2, raw)))
        con = sqlite3.connect(self.p.summaries_db)
        con.execute("INSERT INTO conversation_summaries VALUES (?, 'Legacy chat', 1, 'antigravity', ?)", (cid, raw))
        con.commit()
        con.close()
        meta = os.path.join(self.p.data_dir, "cache", "conversation_metadata.json")
        with open(meta) as fh:
            d = json.load(fh)
        d["conversations"][cid] = {"summary": {"ID": cid, "AppDataDir": "antigravity"}}
        with open(meta, "w") as fh:
            json.dump(d, fh)

        self.mgr()                                       # installs the "nothing running" snapshot
        lm = ops.Manager(leg, backup_root=os.path.join(self.tmp, "backups"))
        conv = {c.id: c for c in lm.scan()}[cid]
        r = lm.delete(conv)
        self.assertTrue(r.ok, r.details)
        self.assertNotIn(cid, self.pb_ids())
        self.assertNotIn(cid, self.db_ids())
        with open(meta) as fh:
            self.assertNotIn(cid, json.load(fh)["conversations"])
        with open(self.p.summaries_db, "rb") as fh:
            self.assertNotIn(cid.encode(), fh.read())   # compacted: no deleted row in free pages
        self.assertIn(self.listed, self.pb_ids())        # agy's own rows untouched
        left = [f for _, _, fs in os.walk(os.path.join(self.tmp, "backups", "_state")) for f in fs]
        self.assertEqual(left, [])                       # safety copies dropped after the writes

    def test_purge_ghost_both_index_copies(self):
        m = self.mgr()
        r = m.purge_ghost(self.convs(m)[self.ghost])
        self.assertTrue(r.ok, r.details)
        self.assertNotIn(self.ghost, self.pb_ids())
        self.assertNotIn(self.ghost, self.db_ids())
        self.assertIn(self.listed, self.pb_ids())
        with open(self.p.pb_index, "rb") as fh:
            self.assertIn((self.listed + ".db").encode(), fh.read())  # file_mod_times kept

    def test_unsaved_delete_forgets_prompts_only(self):
        m = self.mgr()
        r = m.delete(self.convs(m)[self.unsaved])
        self.assertTrue(r.ok, r.details)
        self.assertNotIn(self.unsaved, self.history_ids())
        self.assertIn(self.listed, self.history_ids())
        with open(self.p.history_file, encoding="utf-8") as fh:
            self.assertIn("/resume", fh.read())                      # id-less lines kept

    def test_internal_revive_explains(self):
        m = self.mgr()
        r = m.revive(self.convs(m)[self.internal])
        self.assertFalse(r.ok)
        self.assertIn("agy --conversation", r.message)

    def test_import_from_stray_copy(self):
        stray = os.path.join(self.tmp, "old_copy", "antigravity-cli")
        os.makedirs(os.path.join(stray, "conversations"))
        shutil.copy2(os.path.join(self.p.conversations_dir, self.unindexed + ".db"),
                     os.path.join(stray, "conversations"))
        self.mgr().delete(self.convs()[self.unindexed])
        self.assertNotIn(self.unindexed, self.convs())
        r = self.mgr().import_from_dir(stray, self.unindexed)
        self.assertTrue(r.ok, (r.message, r.details))
        self.assertTrue(os.path.isfile(os.path.join(stray, "conversations", self.unindexed + ".db")))
        self.assertIn(self.unindexed, self.convs())

    def test_web_interface(self):
        """The web server end to end: security checks, reads, and jobs that change data."""
        import threading
        import time
        import urllib.error
        import urllib.request
        from clisessionmanager.web.server import Server

        srv = Server(port=0, backup_root=os.path.join(self.tmp, "backups"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call(path, body=None, token=srv.token, headers=None):
            req = urllib.request.Request(srv.url + path.lstrip("/"),
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"X-CLISessionManager-Token": token, "Content-Type": "application/json",
                                                  **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        def job(name, body):
            code, j = call(f"/api/ops/{name}", body)
            self.assertEqual(code, 200, j)
            for _ in range(600):
                code, j = call(f"/api/jobs/{j['id']}")
                if j["status"] in ("done", "failed"):
                    return j
                time.sleep(0.05)
            self.fail("job did not finish")

        # security: token, host and origin are enforced; the page carries the token
        self.assertEqual(call("/api/overview", token="wrong")[0], 403)
        self.assertEqual(call("/api/overview", headers={"Host": "evil.example:80"})[0], 403)
        self.assertEqual(call("/api/overview", headers={"Origin": "http://evil.example"})[0], 403)
        with urllib.request.urlopen(srv.url, timeout=10) as r:
            html = r.read().decode()
        self.assertIn(srv.token, html)
        self.assertIn("Content-Security-Policy", r.headers)
        for asset in ("app.js", "app.css", "icon.svg"):
            with urllib.request.urlopen(srv.url + asset, timeout=10) as r:
                self.assertEqual(r.status, 200)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(srv.url + "..%2f..%2fserver.py", timeout=10)

        # reads
        code, o = call("/api/overview")
        self.assertEqual(code, 200, o)
        agy = next(t for t in o["tools"] if t["key"] == "agy")
        self.assertTrue(agy["detected"])
        self.assertEqual(agy["mode"]["key"], "offline")
        self.assertEqual(agy["counts"].get("ghost"), 1)
        ops_offered = {a["op"] for f in agy["findings"] for a in f["actions"]}
        self.assertTrue({"purge-ghosts", "revive", "filter"} <= ops_offered, ops_offered)
        code, d = call("/api/tools/agy/sessions")
        by = {x["id"]: x for x in d["sessions"]}
        self.assertEqual(by[self.unsaved]["status"], "unsaved")
        self.assertIn("never saved", by[self.unsaved]["prompt_text"])
        code, d = call(f"/api/tools/agy/sessions/{self.listed}")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["prompts"][0]["text"], "first prompt of the listed chat")
        self.assertTrue(any(p["kind"] == "db" for p in d["paths"]))
        self.assertIn("agy --conversation", " ".join(r["value"] for r in d["rows"]))
        self.assertEqual(call("/api/tools/agy/sessions/00000000-0000-0000-0000-000000000000")[0], 404)
        self.assertEqual(call("/api/tools/nope/sessions")[0], 404)
        self.assertEqual(call("/api/discovery")[0], 200)
        code, b = call("/api/browse")
        self.assertTrue(b["entries"])

        j = job("search", {"query": "never saved", "tools": ["agy"]})
        self.assertEqual([h["id"] for h in j["data"]["hits"]], [self.unsaved])

        # changes: backup -> verify -> delete -> restore, revive, purge, delete unsaved
        j = job("backup", {"tool": "agy", "ids": [self.listed]})
        self.assertEqual((j["status"], j["failed"]), ("done", 0), j)
        code, b = call("/api/backups")
        self.assertEqual([a["id"] for a in b["archives"]], [self.listed])
        self.assertEqual(b["archives"][0]["present_in"], ["agy"])
        path = b["archives"][0]["path"]
        j = job("verify", {"paths": [path]})
        self.assertEqual((j["ok"], j["failed"]), (1, 0), j)
        j = job("delete", {"tool": "agy", "ids": [self.listed]})
        self.assertEqual(j["failed"], 0, j)
        self.assertNotIn(self.listed, {x["id"] for x in call("/api/tools/agy/sessions")[1]["sessions"]})
        self.assertEqual(call("/api/backups")[1]["archives"][0]["present_in"], [])
        j = job("restore", {"paths": [os.path.dirname(path)]})
        self.assertEqual(j["failed"], 0, j)
        sessions = {x["id"]: x for x in call("/api/tools/agy/sessions")[1]["sessions"]}
        self.assertEqual(sessions[self.listed]["title"], "Sandbox title")
        j = job("revive", {"tool": "agy", "ids": [self.unindexed]})
        self.assertEqual(j["failed"], 0, j)
        j = job("purge-ghosts", {"tool": "agy", "ids": [self.ghost]})
        self.assertEqual(j["failed"], 0, j)
        j = job("delete", {"tool": "agy", "ids": [self.unsaved, "11111111-2222-3333-4444-555555555555"]})
        self.assertEqual((j["ok"], j["failed"]), (1, 1), j)
        sessions = {x["id"] for x in call("/api/tools/agy/sessions")[1]["sessions"]}
        self.assertNotIn(self.ghost, sessions)
        self.assertNotIn(self.unsaved, sessions)
        self.assertEqual(call("/api/ops/delete", {"tool": "agy", "ids": []})[0], 400)
        self.assertEqual(call("/api/ops/nope", {})[0], 404)
        code, jobs = call("/api/jobs")
        self.assertGreaterEqual(len(jobs["jobs"]), 8)

if __name__ == "__main__":
    unittest.main()
