"""
End-to-end tests of the DeepSeek Harness support against a sandbox $DSH_HOME laid out as
DeepSeek Harness 0.2.1 writes it:

  listed (with two sub-agents), archived + pinned... , unlisted (on disk, in no project),
  missing (listed, folder gone), unreadable (log without a header), and a session list
  rewritten by PowerShell (byte-order mark), which the app cannot read.

Nothing real is touched.

    python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agcm.deepseekharness import ops, store as st  # noqa: E402

try:
    import zstandard
except ImportError:
    zstandard = None

MS = 1793000000000


def write_log(folder, events):
    """A session log as the app writes it: one zstd frame per batch (here: per event)."""
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "session.v4.jsonl.zstd"), "wb") as fh:
        for e in events:
            fh.write(zstandard.ZstdCompressor().compress((json.dumps(e) + "\n").encode()))


def header(sid, cwd, parent=None):
    h = {"type": "session", "version": 4, "id": sid, "createdAt": MS, "cwd": cwd, "isSeeded": False,
         "delegationDepth": 1 if parent else 0, "agentPreset": "standard"}
    if parent:
        h.update(parentSession=parent, origin="subagent")
    return h


def user(text, seq):
    return {"type": "user/message", "seq": seq, "time": MS + seq,
            "data": {"content": [{"type": "text", "text": text}], "source": {"kind": "user"}, "role": "user"}}


def reply(text, seq):
    return {"type": "assistant/message", "seq": seq, "time": MS + seq,
            "data": {"turn": 1, "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}}


@unittest.skipUnless(zstandard and st.FRAME, "needs a zstd decoder (zstandard package or Python 3.14)")
class DshSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = t = tempfile.mkdtemp(prefix="agcm_dsh_test_")
        self.env = {k: os.environ.get(k) for k in ("DSH_HOME", "AGCM_STATE_DIR")}
        os.environ.update(DSH_HOME=os.path.join(t, "dsh"), AGCM_STATE_DIR=os.path.join(t, "state"))
        self.home = os.environ["DSH_HOME"]
        self.proj = os.path.realpath(tempfile.mkdtemp(dir=t))
        self.other = os.path.realpath(tempfile.mkdtemp(dir=t))
        self.backups = os.path.join(t, "backups")
        P = os.path.join(self.home, "sessions", "--proj--")
        self.ok, self.arch, self.loose, self.gone = (f"session-{uuid.uuid4()}" for _ in range(4))
        self.kid, self.grandkid = str(uuid.uuid4()), str(uuid.uuid4())
        write_log(os.path.join(P, self.ok), [header(self.ok, self.proj), user("build the CVE archive", 1),
                                              reply("done, with a NEEDLE inside", 2)])
        write_log(os.path.join(P, self.kid), [header(self.kid, self.proj, self.ok), user("analyse the code", 1)])
        write_log(os.path.join(P, self.grandkid), [header(self.grandkid, self.proj, self.kid), user("look deeper", 1)])
        write_log(os.path.join(P, self.arch), [header(self.arch, self.proj), user("old work", 1)])
        write_log(os.path.join(self.home, "sessions", "--other--", self.loose),
                  [header(self.loose, self.other), user("forgotten one", 1)])
        self.broken = os.path.join(P, "session-broken")
        os.makedirs(self.broken)
        with open(os.path.join(self.broken, "session.v4.jsonl.zstd"), "wb") as fh:
            fh.write(b"not zstd at all")
        self._cache(self.ok, "Scalable CVE archive", steps=3)
        self._cache(self.gone, "A deleted one")
        with open(os.path.join(self.home, "storages", "session_projcache", "sessions", self.ok + ".json.bak.202610270101"),
                  "w") as fh:
            fh.write("{}")
        self.wid = str(uuid.uuid4())
        self.doc = {"unit": {"name": "workspace", "version": 2},
                    "global": {"initialized": True, "defaultWorkspaceId": self.wid, "workspaceIds": [self.wid],
                               "archivedSessionIds": [self.arch], "pinnedSessionIds": [self.ok],
                               "someFutureKey": {"keep": True}},
                    "tables": {"workspaces": {self.wid: {
                        "path": self.proj, "title": "proj", "sessionIds": [self.ok, self.arch, self.gone],
                        "createdAt": "2026-10-25T14:23:35.510Z", "updatedAt": "2026-10-25T14:23:35.553Z"}}}}
        self._registry(self.doc)
        self.archive_path = None

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cache(self, sid, title, steps=1):
        p = os.path.join(self.home, "storages", "session_projcache", "sessions", sid + ".json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        rows = {"title": {"ver": 1, "seq": 9, "val": title},
                "sessionStats": {"ver": 1, "seq": 9, "val": {"turns": 1, "steps": steps}}}
        with open(p, "w", encoding="utf-8") as fh:
            json.dump({"version": 7, "record": {"identity": {}, "rows": rows}}, fh)

    def _registry(self, doc, text=None):
        p = os.path.join(self.home, "storages", "workspace.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(text if text is not None else (json.dumps(doc, indent=2) + "\n").encode())
        return p

    def _read_registry(self):
        with open(os.path.join(self.home, "storages", "workspace.json"), "rb") as fh:
            raw = fh.read()
        return raw, json.loads(raw)

    def mgr(self, running=False):
        with mock.patch.object(st, "app_running", return_value=running):
            return ops.Manager(self.backups)

    def sessions(self):
        return {c.id: c for c in self.mgr().scan()}

    def test_scan_states(self):
        s = self.sessions()
        self.assertEqual({k: v.status for k, v in s.items()},
                         {self.ok: "listed", self.arch: "archived", self.loose: "unlisted", self.kid: "sub-agent",
                          self.grandkid: "sub-agent", self.gone: "missing", "session-broken": "unreadable"})
        ok = s[self.ok]
        self.assertEqual((ok.title, ok.title_source, ok.step_count), ("Scalable CVE archive", "DeepSeek Harness", 3))
        self.assertEqual(ok.children, [self.kid])
        self.assertIn("pinned", ok.flags)
        self.assertEqual(len(ok.paths["sub-agents"]), 4)              # two folders, two (absent) caches
        self.assertEqual(len(ok.paths["cache"]), 2)                   # the cache and its set-aside copy
        self.assertEqual([p["text"] for p in s[self.arch].prompts], ["old work"])
        self.assertEqual(s[self.gone].title, "A deleted one")

    def test_powershell_rewrite_is_broken_and_clean_repairs_it(self):
        text = ("﻿" + json.dumps(self.doc, indent=4).replace("\n", "\r\n")).encode("utf-8")
        self._registry(self.doc, text)
        m = self.mgr()
        m.scan()
        from agcm.deepseekharness.provider import DeepSeekHarnessProvider
        p = DeepSeekHarnessProvider()
        self.assertEqual(p.mode(m).key, "broken")
        self.assertEqual(p.doctor(m, m.scan())[0].level, "error")
        self.assertFalse(self.mgr(running=True).clean_stale().ok)
        r = self.mgr().clean_stale()
        self.assertTrue(r.ok, r)
        raw, doc = self._read_registry()
        self.assertFalse(raw.startswith(st.BOM))
        self.assertEqual(raw, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode())   # the app's format
        self.assertEqual(doc["global"]["someFutureKey"], {"keep": True})
        self.assertNotIn(self.gone, doc["tables"]["workspaces"][self.wid]["sessionIds"])       # gone: dropped
        self.assertIn(self.ok, doc["tables"]["workspaces"][self.wid]["sessionIds"])

    def test_unparseable_list_is_set_aside_for_the_app_to_rebuild(self):
        self._registry(None, b'{"unit": {"name": "workspace"')
        r = self.mgr().clean_stale()
        self.assertTrue(r.ok, r)
        self.assertFalse(os.path.exists(os.path.join(self.home, "storages", "workspace.json")))
        self.assertEqual(len([n for n in os.listdir(os.path.join(self.home, "storages"))
                              if n.startswith("workspace.json.broken-")]), 1)

    def test_backup_delete_restore_round_trip(self):
        s = self.sessions()
        r = self.mgr().backup(s[self.ok])
        self.assertTrue(r.ok, r)
        with zipfile.ZipFile(r.details[0]) as zf:
            names = zf.namelist()
            manifest = json.loads(zf.read("manifest.json"))
        self.assertTrue(any(self.grandkid in n for n in names))                     # sub-agents of sub-agents too
        self.assertEqual(manifest["listing"], {"workspace": self.proj, "workspace_title": "proj", "archived": False,
                                               "pinned": True})
        self.assertFalse(self.mgr(running=True).delete(s[self.ok]).ok)
        r = self.mgr().delete(s[self.ok])
        self.assertTrue(r.ok, r)
        self.assertIn("verified: no trace left", r.details)
        s = self.sessions()
        for gone in (self.ok, self.kid, self.grandkid):
            self.assertNotIn(gone, s)
        _, doc = self._read_registry()
        self.assertNotIn(self.ok, doc["tables"]["workspaces"][self.wid]["sessionIds"])
        self.assertNotIn(self.ok, doc["global"]["pinnedSessionIds"])
        r = self.mgr().restore(self._only_archive())
        self.assertTrue(r.ok, r)
        s = self.sessions()
        self.assertEqual((s[self.ok].status, s[self.kid].status, s[self.grandkid].status),
                         ("listed", "sub-agent", "sub-agent"))
        _, doc = self._read_registry()
        self.assertEqual(doc["tables"]["workspaces"][self.wid]["sessionIds"][0], self.ok)
        self.assertEqual(doc["global"]["pinnedSessionIds"], [self.ok])

    def _only_archive(self):
        folder = os.path.join(self.backups, ops.KEY)
        return os.path.join(folder, os.listdir(folder)[0])

    def test_revive_lists_unlisted_and_unarchives(self):
        s = self.sessions()
        self.assertFalse(self.mgr(running=True).revive(s[self.loose]).ok)
        r = self.mgr().revive(s[self.loose])
        self.assertTrue(r.ok, r)
        r = self.mgr().revive(s[self.arch])
        self.assertTrue(r.ok, r)
        s = self.sessions()
        self.assertEqual((s[self.loose].status, s[self.arch].status), ("listed", "listed"))
        _, doc = self._read_registry()
        new = [w for w in doc["tables"]["workspaces"].values() if w["path"] == self.other][0]
        self.assertEqual((new["sessionIds"], new["title"]), ([self.loose], os.path.basename(self.other)))
        self.assertEqual(len(doc["global"]["workspaceIds"]), 2)
        self.assertEqual(doc["global"]["archivedSessionIds"], [])

    def test_never_writes_an_inconsistent_list(self):
        reg = st.Registry(os.path.join(self.home, "storages", "workspace.json"))
        reg.workspaces[self.wid]["sessionIds"].append(self.ok)
        with self.assertRaises(ValueError):
            reg.save()

    def test_web(self):
        from agcm.web.service import Service
        svc = Service(self.backups)
        with mock.patch.object(st, "app_running", return_value=False):
            data = svc.sessions("dsh")
            d = svc.session("dsh", self.ok)
        self.assertEqual(len(data["sessions"]), 7)
        self.assertIn(("project", f"proj ({self.proj})"), [(r["label"], r["value"]) for r in d["rows"]])
        from agcm.web.server import Handler
        path = f"/api/tools/dsh/sessions/{self.ok}"
        self.assertTrue(any(m == "GET" and rx.fullmatch(path) for m, rx, _ in Handler.routes))


if __name__ == "__main__":
    unittest.main()
