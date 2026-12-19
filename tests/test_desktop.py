"""
End-to-end tests of the Claude Desktop support (Code tab + Cowork) against a sandbox
%APPDATA%\\Claude and $CLAUDE_CONFIG_DIR, laid out as Claude Desktop 2.42304 writes them:

  Code tab   listed (transcript in the Claude Code folder), archived (kept worktree),
             lost (transcript gone), unstarted (no turn), unreadable record
  Cowork     listed task (short <8 hex> folder), Dispatch orchestrator (background),
             task folder without a record (orphan), two records sharing one short folder

Nothing real is touched.

    python -m unittest discover -s tests -v
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_claude import rec, write_jsonl  # noqa: E402

ACCOUNT, ORG = str(uuid.uuid4()), str(uuid.uuid4())
MS = 1792000000000


class DesktopSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = t = tempfile.mkdtemp(prefix="clisessionmanager_desktop_test_")
        self.env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "TEMP", "CLISESSIONMANAGER_STATE_DIR", "USERPROFILE",
                                                   "APPDATA", "LOCALAPPDATA")}
        home = os.path.join(t, "home")
        os.environ.update(USERPROFILE=home, APPDATA=os.path.join(home, "AppData", "Roaming"),
                          LOCALAPPDATA=os.path.join(home, "AppData", "Local"), CLAUDE_CONFIG_DIR=os.path.join(t, "cc"),
                          TEMP=os.path.join(t, "temp"), CLISESSIONMANAGER_STATE_DIR=os.path.join(t, "state"))
        from clisessionmanager.claudecode import store as cc
        self.cc_root = os.environ["CLAUDE_CONFIG_DIR"]
        self.root = os.path.join(os.environ["APPDATA"], "Claude")
        self.code_dir = os.path.join(self.root, "claude-code-sessions", ACCOUNT, ORG)
        self.cw_dir = os.path.join(self.root, "local-agent-mode-sessions", ACCOUNT, ORG)
        self.backups = os.path.join(t, "backups")
        self.proj = os.path.join(t, "proj")
        os.makedirs(self.proj)
        u = [str(uuid.uuid4()) for _ in range(8)]
        self.c_ok, self.c_arch, self.c_lost, self.c_new = (f"local_{x}" for x in u[:4])
        self.cli_ok, self.cli_arch, self.cli_lost = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

        # Code tab: records are compact JSON
        self._record(self.code_dir, self.c_ok, cliSessionId=self.cli_ok, cwd=self.proj, originCwd=self.proj,
                     title="Fix the login form", model="claude-opus-5-5", someFutureKey={"x": 1})
        self._record(self.code_dir, self.c_arch, cliSessionId=self.cli_arch, cwd=self.proj, title="Old refactor",
                     isArchived=True, keptDirtyWorktree=True, keptDirtyAt=MS)
        self._record(self.code_dir, self.c_lost, cliSessionId=self.cli_lost, cwd=self.proj, title="Gone one")
        self._record(self.code_dir, self.c_new, cwd=self.proj, title="Never started")
        with open(os.path.join(self.code_dir, "local_broken.json"), "w") as fh:
            fh.write('{"sessionId":"local_broken", ')
        with open(os.path.join(self.code_dir, "archived-sessions.idx"), "w") as fh:
            json.dump({"v": 1, "archived": [self.c_arch]}, fh)
        self._file(os.path.join(self.code_dir, "waiting-input", self.c_ok + ".json"), "{}")
        P = os.path.join(self.cc_root, "projects", cc.encode(self.proj))
        for cli, text in ((self.cli_ok, "please fix the login form"), (self.cli_arch, "refactor the parser")):
            write_jsonl(os.path.join(P, cli + ".jsonl"),
                        [rec("user", cli, self.proj, text, entrypoint="claude-desktop"),
                         rec("assistant", cli, self.proj, f"done: {text} with a NEEDLE", entrypoint="claude-desktop")])
        self._file(os.path.join(self.cc_root, "file-history", self.cli_ok, "f@v1"), "old")
        self._file(os.path.join(P, self.cli_ok + ".precompact.json"), "{}")
        with open(os.path.join(self.cc_root, "history.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"display": "please fix the login form", "timestamp": MS, "project": self.proj,
                                 "sessionId": self.cli_ok}) + "\n")

        # Cowork: records are 2-space JSON, task folders use the short name
        self.w_ok, self.w_twin = f"local_{u[4]}", f"local_{u[4][:8]}-0000-4000-8000-000000000000"
        self.cli_w = str(uuid.uuid4())
        self._record(self.cw_dir, self.w_ok, kind="cowork", cliSessionId=self.cli_w, processName="calm-brave-curie",
                     cwd="/sessions/calm-brave-curie", title="Summarise the reports", userSelectedFolders=[self.proj])
        self.task = os.path.join(self.cw_dir, u[4][:8])
        write_jsonl(os.path.join(self.task, ".claude", "projects", "session", self.cli_w + ".jsonl"),
                    [rec("user", self.cli_w, "/sessions/calm-brave-curie", "summarise the reports",
                         entrypoint="local-agent")])
        self._file(os.path.join(self.task, "outputs", "summary.md"), "# summary")
        self._file(os.path.join(self.task, "uploads", "in.pdf"), "pdf")
        self.baseline = os.path.join(self.root, "document-baselines",
                                     hashlib.sha256(self.w_ok.encode()).hexdigest()[:32])
        self._file(os.path.join(self.baseline, "doc"), "baseline")
        self.ditto = f"local_ditto_{ORG}"
        cli_d = str(uuid.uuid4())
        self._record(os.path.join(self.cw_dir, "agent"), self.ditto, kind="cowork", cliSessionId=cli_d,
                     processName="dispatch", cwd="/sessions/dispatch", sessionType="agent")
        write_jsonl(os.path.join(self.cw_dir, "agent", self.ditto, ".claude", "projects", "session", cli_d + ".jsonl"),
                    [rec("user", cli_d, "/sessions/dispatch", "orchestrate")])
        self._file(os.path.join(self.cw_dir, "deadbeef", "outputs", "lost.txt"), "lost work")
        self._file(os.path.join(self.cw_dir, "scheduled-tasks.json"), '{"scheduledTasks": []}')

        from clisessionmanager.claudedesktop.provider import ClaudeDesktopProvider
        self.p = ClaudeDesktopProvider()

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _file(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _record(self, folder, sid, kind="code", **fields):
        data = {"sessionId": sid, "createdAt": MS, "lastActivityAt": MS + 1000, **fields}
        text = json.dumps(data, separators=(",", ":")) if kind == "code" else json.dumps(data, indent=2)
        self._file(os.path.join(folder, sid + ".json"), text)

    def mgr(self):
        m = self.p.open(self.backups)
        m.app_running = False                     # whatever runs on the test machine
        return m

    def sessions(self):
        return {c.id: c for c in self.mgr().scan()}

    # ------------------------------------------------------------------------------
    def test_scan_states(self):
        self.assertTrue(self.p.detected())
        s = self.sessions()
        self.assertEqual({k: s[k].status for k in (self.c_ok, self.c_arch, self.c_lost, self.c_new, "local_broken",
                                                    self.w_ok, self.ditto)},
                         {self.c_ok: "listed", self.c_arch: "archived", self.c_lost: "lost", self.c_new: "unstarted",
                          "local_broken": "unreadable", self.w_ok: "listed", self.ditto: "background"})
        orphans = [c for c in s.values() if c.status == "orphan"]
        self.assertEqual([os.path.basename(c.task_dir) for c in orphans], ["deadbeef"])
        ok = s[self.c_ok]
        self.assertEqual((ok.title, ok.workspace, ok.step_count), ("Fix the login form", self.proj, 2))
        self.assertIn("code", ok.flags)
        self.assertGreater(ok.sizes["file-history"], 0)
        rows = dict(self.p.details(self.mgr(), ok))
        self.assertEqual(rows["started from"], "Claude Desktop, Code tab")
        self.assertIn(f"claude --resume {self.cli_ok}", rows["open with"])
        w = s[self.w_ok]
        self.assertEqual((w.task_dir, w.title, w.workspace), (self.task, "Summarise the reports", self.proj))
        self.assertGreater(w.sizes["document baselines"], 0)
        self.assertEqual(self.p.session_ops(s[self.c_arch]), {"backup", "delete", "revive"})
        self.assertTrue(self.p.search(self.mgr(), ok, "needle", deep=True))
        acts = {a.op for f in self.p.doctor(self.mgr(), list(s.values())) for a in f.actions}
        self.assertTrue({"revive", "delete", "backup"} <= acts, acts)

        # the Claude Code tool sees the same transcript, labelled with its origin
        from clisessionmanager.claudecode.provider import ClaudeCodeProvider
        cp = ClaudeCodeProvider()
        cm = cp.open(self.backups)
        self.assertEqual(dict(cp.details(cm, cm.find(self.cli_ok)))["started from"], "Claude Desktop, Code tab")

    def test_refuses_changes_while_desktop_runs(self):
        m = self.mgr()
        m.app_running = True
        s = {c.id: c for c in m.scan()}
        self.assertEqual(self.p.session_ops(s[self.c_ok]), {"backup"})
        self.assertFalse(m.delete(s[self.c_ok]).ok)
        self.assertFalse(m.revive(s[self.c_arch]).ok)
        self.assertTrue(os.path.exists(s[self.c_ok].record.path))
        self.assertTrue(m.backup(s[self.c_ok]).ok)

    def test_code_session_backup_delete_restore(self):
        m = self.mgr()
        r = m.backup(self.sessions()[self.c_ok])
        self.assertTrue(r.ok, r)
        path = r.details[0]
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            man = json.loads(zf.read("manifest.json"))
        self.assertIn(f"data/desktop/claude-code-sessions/{ACCOUNT}/{ORG}/{self.c_ok}.json", names)
        self.assertIn(f"data/desktop/claude-code-sessions/{ACCOUNT}/{ORG}/waiting-input/{self.c_ok}.json", names)
        self.assertTrue(any(n.startswith("data/claude/projects/") and n.endswith(self.cli_ok + ".jsonl") for n in names))
        self.assertIn(f"data/claude/file-history/{self.cli_ok}/f@v1", names)
        self.assertEqual(len(man["history"]), 1)
        self.assertIn("unchanged", self.mgr().backup(self.sessions()[self.c_ok]).message)

        ok = self.sessions()[self.c_ok]
        r = self.mgr().delete(ok)
        self.assertTrue(r.ok, r)
        self.assertIn("verified: no trace left", r.details)
        self.assertFalse(os.path.exists(ok.transcript))
        self.assertFalse(os.path.exists(os.path.join(self.cc_root, "file-history", self.cli_ok)))
        with open(os.path.join(self.cc_root, "history.jsonl"), encoding="utf-8") as fh:
            self.assertNotIn(self.cli_ok, fh.read())
        self.assertNotIn(self.c_ok, self.sessions())

        self._file(os.path.join(self.code_dir, "deleted_" + self.cli_ok), "1792000000000")     # Desktop's tombstone
        r = self.mgr().restore(path)
        self.assertTrue(r.ok, r)
        ok = self.sessions()[self.c_ok]
        self.assertEqual((ok.status, ok.title, ok.data["someFutureKey"]), ("listed", "Fix the login form", {"x": 1}))
        self.assertFalse(os.path.exists(os.path.join(self.code_dir, "deleted_" + self.cli_ok)))
        with open(os.path.join(self.cc_root, "history.jsonl"), encoding="utf-8") as fh:
            self.assertIn(self.cli_ok, fh.read())
        self.assertIn("left untouched", " ".join(self.mgr().restore(path).details))

    def test_cowork_backup_delete_restore(self):
        r = self.mgr().backup(self.sessions()[self.w_ok], include_recordings=False)
        self.assertTrue(r.ok, r)
        with zipfile.ZipFile(r.details[0]) as zf:
            names = set(zf.namelist())
        short = os.path.basename(self.task)
        self.assertIn(f"data/desktop/local-agent-mode-sessions/{ACCOUNT}/{ORG}/{short}/.claude/projects/session/"
                      f"{self.cli_w}.jsonl", names)
        self.assertFalse(any("/outputs/" in n for n in names))        # task files skipped on request
        r = self.mgr().backup(self.sessions()[self.w_ok], incremental=False, stable_name=False)
        path = r.details[0]

        r = self.mgr().delete(self.sessions()[self.w_ok])
        self.assertTrue(r.ok, r)
        for p in (self.task, self.baseline, os.path.join(self.cw_dir, self.w_ok + ".json")):
            self.assertFalse(os.path.exists(p), p)
        self.assertTrue(os.path.exists(os.path.join(self.cw_dir, "scheduled-tasks.json")))
        r = self.mgr().restore(path)
        self.assertTrue(r.ok, r)
        w = self.sessions()[self.w_ok]
        self.assertEqual(w.status, "listed")
        self.assertTrue(os.path.isfile(os.path.join(self.task, "outputs", "summary.md")))
        with open(w.record.path, encoding="utf-8") as fh:
            self.assertTrue(fh.read().startswith('{\n  "sessionId"'))

    def test_shared_short_folder_survives_delete(self):
        self._record(self.cw_dir, self.w_twin, kind="cowork", cliSessionId=str(uuid.uuid4()), processName="twin",
                     cwd="/sessions/twin")
        s = self.sessions()
        self.assertNotIn("task folder", s[self.w_twin].paths)
        r = self.mgr().delete(s[self.w_twin])
        self.assertTrue(r.ok, r)
        self.assertTrue(os.path.isdir(self.task))
        self.assertEqual(self.sessions()[self.w_ok].status, "listed")

    def test_unarchive_keeps_unknown_keys(self):
        r = self.mgr().revive(self.sessions()[self.c_arch])
        self.assertTrue(r.ok, r)
        s = self.sessions()[self.c_arch]
        self.assertEqual(s.status, "listed")
        with open(s.record.path, encoding="utf-8") as fh:
            text = fh.read()
        d = json.loads(text)
        self.assertNotIn(" ", text.replace("Old refactor", ""))          # compact, as Desktop writes it
        self.assertEqual((d["isArchived"], d["autoArchiveExempt"], "keptDirtyWorktree" in d), (False, True, False))
        self.assertFalse(os.path.exists(os.path.join(self.code_dir, "archived-sessions.idx")))
        self.assertFalse(self.mgr().revive(self.sessions()[self.c_ok]).ok)

    def test_orphan_and_lost(self):
        s = self.sessions()
        orphan = next(c for c in s.values() if c.status == "orphan")
        self.assertTrue(self.mgr().backup(orphan).ok)
        r = self.mgr().delete(orphan)
        self.assertTrue(r.ok, r)
        self.assertFalse(os.path.exists(os.path.join(self.cw_dir, "deadbeef")))
        r = self.mgr().delete(s[self.c_lost])
        self.assertTrue(r.ok, r)
        self.assertNotIn(self.c_lost, self.sessions())

    def test_web_interface(self):
        from clisessionmanager.web.service import Service
        svc = Service(self.backups)
        t = next(x for x in svc.overview()["tools"] if x["key"] == "desktop")
        self.assertTrue(t["detected"])
        self.assertEqual(t["counts"]["lost"], 1)
        by = {x["id"]: x for x in svc.sessions("desktop")["sessions"]}
        self.assertEqual(by[self.c_arch]["ops"], ["backup", "delete", "revive"])


if __name__ == "__main__":
    unittest.main()
