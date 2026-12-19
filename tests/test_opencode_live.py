"""
Runs the OpenCode support against the real OpenCode, in a throwaway home with a made-up session: no
real session, no credentials, no model call. It shows that CLISessionManager's own delete leaves exactly what
OpenCode's delete leaves, and that OpenCode reads a restored session as it was.

    CLISESSIONMANAGER_LIVE_OPENCODE=1 python -m unittest tests.test_opencode_live -v
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clisessionmanager.opencode import ops, store as st  # noqa: E402

EXE = shutil.which("opencode") or os.path.expanduser("~/.opencode/bin/opencode")


@unittest.skipUnless(os.environ.get("CLISESSIONMANAGER_LIVE_OPENCODE") and os.path.exists(EXE), "set CLISESSIONMANAGER_LIVE_OPENCODE=1")
class LiveOpenCode(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="clisessionmanager_oc_live_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = None
        dirs = {k: os.path.join(self.tmp, k.split("_")[1].lower()) for k in (
            "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME")}
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("OPENCODE") and "API_KEY" not in k}
        dead = "http://127.0.0.1:9"                             # nothing can reach a model provider
        self.env.update(dirs, HOME=self.tmp, OPENCODE_TEST_HOME=self.tmp, HTTP_PROXY=dead, HTTPS_PROXY=dead,
                        http_proxy=dead, https_proxy=dead, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        self.store = st.Store(os.path.join(dirs["XDG_DATA_HOME"], "opencode"), os.path.join(dirs["XDG_STATE_HOME"], "opencode"))
        self.old, self.new = (os.path.join(self.tmp, n) for n in ("old-project", "new-project"))
        for d in list(dirs.values()) + [self.old, self.new]:
            os.makedirs(d, exist_ok=True)
        self.addCleanup(self.stop)

    def start(self):
        self.proc = subprocess.Popen([EXE, "serve", "--service", "--port", "0"], env=self.env, cwd=self.tmp,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(120):
            if self.store.server():
                return self.store.server()
            time.sleep(0.25)
        self.fail("OpenCode's server did not start")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(20)
            self.proc = None

    def mgr(self):
        return ops.Manager(os.path.join(self.tmp, "backups"), self.store)

    def rows(self):
        con = sqlite3.connect(self.store.db)
        try:
            return {t: sorted(con.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr) for t in ops._tables(con)}
        finally:
            con.close()

    def sql(self, sql, *args):
        con = sqlite3.connect(self.store.db)
        with con:
            con.execute(sql, args)
        con.close()

    def test_everything(self):
        srv = self.start()
        here = {"location": {"directory": self.old}}
        parent = srv.call("POST", "/api/session", dict(here, title="Made up"))["data"]["id"]
        child = srv.call("POST", "/api/session", {"parentID": parent, "title": "helper", **here})["data"]["id"]
        other = srv.call("POST", "/api/session", dict(here, title="Bystander"))["data"]["id"]
        srv.call("POST", f"/api/session/{parent}/prompt", {"text": "hello there", "resume": False})
        exported = srv.call("GET", f"/api/experimental/session/{parent}/export")["data"]
        self.stop()

        # a conversation, written the way OpenCode stores it
        now = int(time.time() * 1000)
        for seq, (kind, data) in enumerate((("user", {"time": {"created": now}, "text": "made-up prompt"}),
                                            ("assistant", {"time": {"created": now, "completed": now}, "agent": "build",
                                                           "model": {"id": "m", "providerID": "p"}, "content": [
                                                               {"type": "text", "text": "made-up reply"}]})), 50):
            self.sql("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", f"msg_madeup{seq}", parent, kind, seq, now, now,
                     json.dumps(data))
        self.sql("UPDATE event_sequence SET seq=60 WHERE aggregate_id=?", parent)

        # the same delete, once by CLISessionManager and once by OpenCode, from the same starting point
        m = self.mgr()
        self.assertEqual((m.mode, m.find(child).status, m.find(parent).prompts[0]["text"]),
                         ("offline", "sub-agent", "made-up prompt"))
        backup = m.backup(m.find(parent)).details[0]
        start = os.path.join(self.tmp, "start.db")
        src, dst = sqlite3.connect(self.store.db), sqlite3.connect(start)
        src.backup(dst)
        src.close(), dst.close()
        r = m.delete(m.find(parent))
        self.assertTrue(r.ok, r)
        by_clisessionmanager = self.rows()
        for suffix in ("-wal", "-shm"):
            if os.path.exists(self.store.db + suffix):
                os.remove(self.store.db + suffix)
        shutil.copyfile(start, self.store.db)
        srv = self.start()
        before = srv.call("GET", f"/api/experimental/session/{parent}/export")["data"]
        self.assertEqual(before["messages"][-1]["content"][0]["text"], "made-up reply")
        self.assertEqual(before["info"]["title"], exported["info"]["title"])
        m = self.mgr()
        self.assertEqual(m.mode, "live")
        r = m.delete(m.find(parent))
        self.assertTrue(r.ok, r)
        by_opencode = self.rows()
        for table in by_clisessionmanager:
            if table not in ("kv", "space", "migration"):
                self.assertEqual(by_clisessionmanager[table], by_opencode[table], table)
        self.assertEqual({c.id for c in m.scan()}, {other})

        # restored while OpenCode runs: it serves the same conversation, idle
        r = m.restore(backup)
        self.assertTrue(r.ok, r)
        after = srv.call("GET", f"/api/experimental/session/{parent}/export")["data"]
        self.assertEqual(after, before)
        self.assertEqual(srv.active(), set())
        listed = srv.call("GET", "/api/session")["data"]
        self.assertEqual({s["id"] for s in listed}, {parent, child, other})

        # the project folder moved away: OpenCode re-homes the session
        shutil.rmtree(self.old)
        self.assertEqual(m.find(parent).status, "stranded")
        r = m.move(m.find(parent), self.new)
        self.assertTrue(r.ok, r)
        self.assertEqual(srv.call("GET", f"/api/session/{parent}")["data"]["location"]["directory"], self.new)

        # archive and revive
        srv.call("PATCH", f"/api/session/{other}", {"archived": True})
        self.assertEqual(m.find(other).status, "archived")
        self.assertTrue(m.revive(m.find(other)).ok)

        # an interrupted session comes back disarmed, so a starting server leaves it alone
        self.stop()
        self.sql("UPDATE session_v2 SET time_suspended=?, time_busy=?, time_idle=NULL WHERE id=?", now, now, parent)
        m = self.mgr()
        self.assertIn("suspended", m.find(parent).flags)
        path = m.backup(m.find(parent)).details[0]
        self.assertTrue(m.delete(m.find(parent)).ok)
        self.assertTrue(m.restore(path).ok)
        count = len(self.rows()["session_message"])
        srv = self.start()
        time.sleep(2)
        self.assertEqual((srv.active(), len(self.rows()["session_message"])), (set(), count))


if __name__ == "__main__":
    unittest.main()
