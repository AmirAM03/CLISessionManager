"""
End-to-end tests of the Claude Code support, against a sandbox config folder
($CLAUDE_CONFIG_DIR) with one session in every state:

  ok        resumable, with sub-agent transcript, tool result, checkpoints, plan, scratch
  stranded  its project folder was renamed (gone-app -> GoneApp)
  misplaced filed under ok's project folder although started in another project
  empty     only slash commands, no prompt to the model
  deleted   transcript gone, typed prompts left in history.jsonl
  unsaved   only /status in history.jsonl
  orphan    only a file-history folder

Nothing real is touched.

    python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def rec(kind, sid, cwd, text=None, **extra):
    r = {"parentUuid": None, "isSidechain": False, "type": kind, "uuid": str(uuid.uuid4()),
         "timestamp": "2026-10-20T10:00:00.000Z", "cwd": cwd, "sessionId": sid, "version": "2.1.310",
         "gitBranch": "main"}
    if kind == "user":
        r["message"] = {"role": "user", "content": text}
    elif kind == "assistant":
        r["message"] = {"model": "claude-opus-5-5", "role": "assistant", "content": [{"type": "text", "text": text}]}
    r.update(extra)
    return r


def write_jsonl(path, records, raw_tail=b""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        fh.write(raw_tail)


class ClaudeSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="clisessionmanager_claude_test_")
        t = self.tmp
        self.root = os.path.join(t, "config")
        self.temp = os.path.join(t, "temp")
        self.backups = os.path.join(t, "backups")
        self.env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "TEMP", "CLISESSIONMANAGER_STATE_DIR", "USERPROFILE",
                                                   "APPDATA", "LOCALAPPDATA")}
        home = os.path.join(t, "home")                      # keeps the other tools away from real data
        os.environ["USERPROFILE"] = home
        os.environ["APPDATA"] = os.path.join(home, "AppData", "Roaming")
        os.environ["LOCALAPPDATA"] = os.path.join(home, "AppData", "Local")
        os.environ["CLAUDE_CONFIG_DIR"] = self.root
        os.environ["TEMP"] = self.temp
        os.environ["CLISESSIONMANAGER_STATE_DIR"] = os.path.join(t, "state")
        from clisessionmanager.claudecode import store as st
        self.st = st

        self.proj = os.path.join(t, "proj")                 # existing project
        self.other = os.path.join(t, "other")               # another existing project
        self.renamed = os.path.join(t, "GoneApp")           # where gone-app lives now
        for d in (self.proj, os.path.join(self.proj, "sub"), self.other, self.renamed):
            os.makedirs(d, exist_ok=True)
        self.gone = os.path.join(t, "gone-app")
        self.ok, self.stranded, self.misplaced, self.empty, self.deleted, self.unsaved, self.orphan = (
            str(uuid.uuid4()) for _ in range(7))
        P = os.path.join(self.root, "projects")
        pf = st.encode(self.proj)

        # ok: two prompts, a reply that mentions a needle, a later cwd in a sub-folder
        write_jsonl(os.path.join(P, pf, self.ok + ".jsonl"), [
            {"type": "permission-mode", "permissionMode": "default", "sessionId": self.ok},
            rec("user", self.ok, self.proj, "first prompt of ok", slug="happy-blue-fox"),
            rec("assistant", self.ok, self.proj, "the haystack holds a NEEDLE here", slug="happy-blue-fox"),
            rec("user", self.ok, os.path.join(self.proj, "sub"), [{"type": "text", "text": "second prompt"}]),
            {"type": "custom-title", "customTitle": "My OK session", "sessionId": self.ok},
            {"type": "cost-state", "sessionId": self.ok, "totalCostUSD": 1.25},
        ])
        write_jsonl(os.path.join(P, pf, self.ok, "subagents", "agent-a1.jsonl"),
                    [rec("assistant", self.ok, self.proj, "sub-agent found a pebble", isSidechain=True)])
        self._file(os.path.join(P, pf, self.ok, "tool-results", "toolu_1.txt"), "big tool output")
        self._file(os.path.join(self.root, "file-history", self.ok, "abc@v1"), "old file content")
        self._file(os.path.join(self.root, "session-env", self.ok, "env"), "X=1")
        self._file(os.path.join(self.root, "debug", self.ok + ".txt"), "debug")
        self._file(os.path.join(self.root, "plans", "happy-blue-fox.md"), "# plan with a compass")
        self._file(os.path.join(self.temp, "claude", pf, self.ok, "scratch.txt"), "scratch")
        self._file(os.path.join(P, pf, "memory", "MEMORY.md"), "- memory of proj")

        # stranded: started in gone-app (now renamed); records in a sub-folder too; very old
        gf = st.encode(self.gone)
        sp = os.path.join(P, gf, self.stranded + ".jsonl")
        write_jsonl(sp, [rec("user", self.stranded, self.gone, "prompt in gone app"),
                         rec("assistant", self.stranded, self.gone, "reply"),
                         rec("user", self.stranded, self.gone + os.sep + "lib", "deeper prompt")])
        write_jsonl(os.path.join(P, gf, self.stranded, "subagents", "agent-b.jsonl"),
                    [rec("assistant", self.stranded, self.gone, "sub reply", isSidechain=True)])
        self._file(os.path.join(P, gf, "memory", "MEMORY.md"), "- memory of gone app")
        old = time.time() - 40 * 86400
        os.utime(sp, (old, old))

        # misplaced: started in "other" but filed under proj; with an unreadable line
        write_jsonl(os.path.join(P, pf, self.misplaced + ".jsonl"),
                    [rec("user", self.misplaced, self.other, "misplaced prompt"),
                     rec("assistant", self.misplaced, self.other, "reply")],
                    raw_tail=b'{"parentUuid":"x","message":\x00\x00\x00\n')

        # empty: only a slash command
        write_jsonl(os.path.join(P, pf, self.empty + ".jsonl"), [
            rec("user", self.empty, self.proj, "<command-name>/status</command-name>\n<command-args></command-args>"),
            rec("user", self.empty, self.proj, "<local-command-stdout>ok</local-command-stdout>")])

        # history.jsonl for everybody
        hist = [(self.ok, "first prompt of ok", 1792000000000), (self.deleted, "a prompt whose session is gone", 1791000000000),
                (self.deleted, "/compact", 1791000001000), (self.unsaved, "/status", 1791500000000),
                (self.ok, "second prompt", 1792000005000), (self.stranded, "prompt in gone app", 1790000000000)]
        with open(os.path.join(self.root, "history.jsonl"), "w", encoding="utf-8") as fh:
            for sid, text, ts in sorted(hist, key=lambda x: x[2]):
                fh.write(json.dumps({"display": text, "pastedContents": {}, "timestamp": ts,
                                     "project": self.proj, "sessionId": sid}) + "\n")
        self._file(os.path.join(self.root, "file-history", self.orphan, "x@v1"), "leftover")
        with open(os.path.join(self.root, "settings.json"), "w", encoding="utf-8") as fh:
            json.dump({"theme": "dark", "permissions": {"allow": ["Bash(ls)"]}}, fh)
        from clisessionmanager.claudecode.provider import ClaudeCodeProvider
        self.p = ClaudeCodeProvider()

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

    def mgr(self):
        return self.p.open(self.backups)

    def sessions(self):
        return {c.id: c for c in self.mgr().scan()}

    def set_running(self, sid):
        path = os.path.join(self.root, "sessions", "4242.json")
        if sid is None:
            if os.path.exists(path):
                os.remove(path)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "sessionId": sid, "cwd": self.proj, "startedAt": 1793010158724,
                       "status": "busy"}, fh)

    def history_ids(self):
        with open(os.path.join(self.root, "history.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line)["sessionId"] for line in fh if line.strip()]

    # ------------------------------------------------------------------------------
    def test_scan_states_titles_and_flags(self):
        s = self.sessions()
        self.assertEqual({k: s[k].status for k in (self.ok, self.stranded, self.misplaced, self.empty, self.deleted,
                                                    self.unsaved, self.orphan)},
                         {self.ok: "resumable", self.stranded: "stranded", self.misplaced: "misplaced",
                          self.empty: "empty", self.deleted: "deleted", self.unsaved: "unsaved",
                          self.orphan: "orphan"})
        ok = s[self.ok]
        self.assertEqual((ok.title, ok.title_source), ("My OK session", "renamed"))
        self.assertEqual(ok.workspace, self.proj)
        self.assertEqual(ok.step_count, 3)
        self.assertEqual([p["text"] for p in ok.prompts], ["first prompt of ok", "second prompt"])
        for group in ("transcript", "session folder", "file-history", "session-env", "debug", "plan", "scratchpad"):
            self.assertGreater(ok.sizes[group], 0, group)
        self.assertIn("expiring", s[self.stranded].flags)
        self.assertIn("damaged", s[self.misplaced].flags)
        self.assertEqual(s[self.misplaced].info.bad_lines, 1)
        self.assertEqual(s[self.deleted].title, "a prompt whose session is gone")
        self.assertTrue(s[self.unsaved].title.startswith("(commands only: /status"))
        self.assertEqual(self.p.session_ops(ok), {"backup", "delete", "move"})
        self.set_running(self.ok)
        s = self.sessions()
        self.assertIn("active", s[self.ok].flags)
        self.assertEqual(self.p.session_ops(s[self.ok]), {"backup"})
        self.assertEqual(self.p.mode(self.mgr()).key, "running")

    def test_doctor_offers_fixes(self):
        m = self.mgr()
        found = {a.op: a for f in self.p.doctor(m, m.scan()) for a in f.actions}
        moves = [a for f in self.p.doctor(m, m.scan()) for a in f.actions if a.op == "move"]
        self.assertIn({"to": self.renamed}, [a.params for a in moves])
        self.assertIn({"to": self.other}, [a.params for a in moves])
        self.assertEqual(found["retention"].params, {"days": 365})
        self.assertIn("filter", found)
        rows = dict(self.p.details(m, self.sessions()[self.stranded]))
        self.assertEqual(rows["project now at?"], self.renamed)
        self.assertIn(f"claude --resume {self.ok}", dict(self.p.details(m, self.sessions()[self.ok]))["open with"])

    def test_search(self):
        m = self.mgr()
        ok = self.sessions()[self.ok]
        self.assertEqual(self.p.search(m, ok, "needle"), [])
        hits = self.p.search(m, ok, "needle", deep=True)
        self.assertEqual(hits[0][0], "assistant")
        self.assertTrue(any(w == "sub-agent" for w, _ in self.p.search(m, ok, "pebble", deep=True)))
        self.assertTrue(any(w == "plan" for w, _ in self.p.search(m, ok, "compass", deep=True)))
        self.assertTrue(self.p.search(m, ok, "second prompt"))

    def test_backup_delete_restore(self):
        m = self.mgr()
        ok = self.sessions()[self.ok]
        r = m.backup(ok)
        self.assertTrue(r.ok, r)
        path = r.details[0]
        self.assertTrue(os.path.basename(os.path.dirname(path)) == "claude")
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            man = json.loads(zf.read("manifest.json"))
        pf = self.st.encode(self.proj)
        for want in (f"data/projects/{pf}/{self.ok}.jsonl", f"data/projects/{pf}/{self.ok}/subagents/agent-a1.jsonl",
                     f"data/file-history/{self.ok}/abc@v1", "data/plans/happy-blue-fox.md", f"data/debug/{self.ok}.txt"):
            self.assertIn(want, names)
        self.assertEqual(len(man["history"]), 2)
        self.assertEqual(man["source"]["profile"], "claude")
        self.assertIn("unchanged", m.backup(self.sessions()[self.ok]).message)

        # refused while it runs; then deleted everywhere
        self.set_running(self.ok)
        self.assertFalse(self.mgr().delete(self.sessions()[self.ok]).ok)
        self.set_running(None)
        superseded = os.path.join(self.root, "projects", pf, f"{self.ok}.jsonl.superseded-1700000000000")
        open(superseded, "w").close()
        r = self.mgr().delete(self.sessions()[self.ok], backup_first=True)
        self.assertTrue(r.ok, r)
        self.assertTrue(r.details[0].startswith("backup written"), r.details)
        self.assertFalse(os.path.exists(superseded))
        self.assertIn("verified: no trace left", r.details)
        self.assertNotIn(self.ok, self.history_ids())
        self.assertFalse(os.path.exists(os.path.join(self.root, "plans", "happy-blue-fox.md")))
        self.assertFalse(os.path.exists(os.path.join(self.temp, "claude", pf, self.ok)))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "projects", pf, "memory", "MEMORY.md")))
        self.assertNotIn(self.ok, self.sessions())

        r = self.mgr().restore(path)
        self.assertTrue(r.ok, r)
        ok = self.sessions()[self.ok]
        self.assertEqual((ok.status, ok.title), ("resumable", "My OK session"))
        self.assertEqual(ok.sizes["file-history"] > 0, True)
        ids = self.history_ids()
        self.assertEqual(ids.count(self.ok), 2)
        with open(os.path.join(self.root, "history.jsonl"), encoding="utf-8") as fh:
            ts = [json.loads(line)["timestamp"] for line in fh]
        self.assertEqual(ts, sorted(ts))
        # restoring over the existing session needs "replace existing"
        self.assertIn("left untouched", " ".join(self.mgr().restore(path).details))
        r = self.mgr().restore(path, overwrite=True)
        self.assertTrue(any("replaced items kept" in d for d in r.details), r.details)

    def test_history_changes_wait_while_running(self):
        self.set_running(str(uuid.uuid4()))             # some other session is open
        m = self.mgr()
        r = m.delete(self.sessions()[self.deleted])
        self.assertTrue(r.ok, r)
        self.assertIn(self.deleted, self.history_ids())
        self.assertEqual(m.stale_ids(), {self.deleted})
        self.assertFalse(m.clean_stale().ok)
        self.set_running(None)
        r = self.mgr().clean_stale()
        self.assertTrue(r.ok, r)
        self.assertNotIn(self.deleted, self.history_ids())
        self.assertEqual(self.mgr().stale_ids(), set())

    def test_move_stranded_and_misplaced(self):
        m = self.mgr()
        r = m.move(self.sessions()[self.stranded], self.renamed, with_memory=True)
        self.assertTrue(r.ok, r)
        s = self.sessions()[self.stranded]
        self.assertEqual((s.status, s.workspace), ("resumable", self.renamed))
        nf = self.st.encode(self.renamed)
        with open(s.transcript, encoding="utf-8") as fh:
            cwds = [json.loads(line)["cwd"] for line in fh]
        self.assertEqual(cwds, [self.renamed, self.renamed, self.renamed + os.sep + "lib"])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "projects", nf, self.stranded, "subagents",
                                                    "agent-b.jsonl")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "projects", nf, "memory", "MEMORY.md")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "projects", self.st.encode(self.gone))))

        r = m.move(self.sessions()[self.misplaced], self.other)
        self.assertTrue(r.ok, r)
        s = self.sessions()[self.misplaced]
        self.assertEqual(s.status, "resumable")
        self.assertEqual(s.info.bad_lines, 1)             # the damaged line is carried over as is
        self.assertFalse(m.move(self.sessions()[self.ok], os.path.join(self.tmp, "nope")).ok)

    @unittest.skipUnless(os.name == "nt", "folder names only collide on case-insensitive file systems")
    def test_move_into_same_folder_name(self):
        """gone-app -> Gone_App encodes to the same folder (case aside): only the recorded
        project path changes."""
        target = os.path.join(self.tmp, "Gone_App")
        os.makedirs(target)
        folder = self.sessions()[self.stranded].folder
        r = self.mgr().move(self.sessions()[self.stranded], target)
        self.assertTrue(r.ok, r)
        s = self.sessions()[self.stranded]
        self.assertEqual((s.status, s.workspace, s.folder), ("resumable", target, folder))

    def test_long_names_hidden_relocated_and_set_aside(self):
        # folder names over 200 characters: cut + base-36 Java string hash (vectors from Claude Code's JS)
        self.assertEqual(self.st.encode("C:\\" + "Z" * 400)[-7:], "-w0v6jp")
        self.assertEqual(self.st.encode("x\U0001F600y"), "x--y")
        long_path = "/home/u/" + "q" * 210
        self.assertTrue(self.st.folder_matches(self.st.encode(long_path)[:201] + "oldhash", long_path))

        P = os.path.join(self.root, "projects")
        pf = self.st.encode(self.proj)
        sdk, moved = str(uuid.uuid4()), str(uuid.uuid4())
        write_jsonl(os.path.join(P, pf, sdk + ".jsonl"),
                    [rec("user", sdk, self.proj, "scripted prompt", entrypoint="sdk-py"),
                     rec("assistant", sdk, self.proj, "reply", entrypoint="sdk-py")])
        # Claude Code moved this one from "other" to proj while it ran
        write_jsonl(os.path.join(P, pf, moved + ".jsonl"),
                    [rec("user", moved, self.other, "started in other"), rec("assistant", moved, self.other, "reply"),
                     {"type": "relocated", "sessionId": moved, "relocatedCwd": self.proj},
                     rec("user", moved, self.proj, "continued in proj")])
        self._file(os.path.join(P, pf, moved + ".orphaned-1793000000000-ab12cd34.jsonl"), "{}\n")
        s = self.sessions()
        self.assertEqual(s[sdk].status, "hidden")
        self.assertEqual(dict(self.p.details(self.mgr(), s[sdk]))["started from"], "Agent SDK (Python)")
        self.assertEqual((s[moved].status, s[moved].workspace), ("resumable", self.proj))
        self.assertEqual(len(s[moved].paths["transcript"]), 2)

        r = self.mgr().move(s[moved], self.renamed)
        self.assertTrue(r.ok, r)
        s = self.sessions()[moved]
        self.assertEqual((s.status, s.workspace), ("resumable", self.renamed))
        with open(s.transcript, encoding="utf-8") as fh:
            recs = [json.loads(line) for line in fh]
        self.assertEqual([x.get("cwd") or x.get("relocatedCwd") for x in recs],
                         [self.other, self.other, self.renamed, self.renamed])
        self.assertTrue(self.mgr().delete(self.sessions()[sdk]).ok)
        r = self.mgr().delete(s)
        self.assertIn("verified: no trace left", r.details)
        self.assertFalse(os.path.exists(os.path.join(P, pf, moved + ".orphaned-1793000000000-ab12cd34.jsonl")))

    def test_retention(self):
        m = self.mgr()
        self.assertEqual(m.retention(), (30, False))
        r = m.set_retention(365)
        self.assertTrue(r.ok)
        with open(os.path.join(self.root, "settings.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data, {"theme": "dark", "permissions": {"allow": ["Bash(ls)"]}, "cleanupPeriodDays": 365})
        self.assertNotIn("expiring", self.sessions()[self.stranded].flags)
        from clisessionmanager.antigravity.ops import OpError
        with self.assertRaises(OpError):
            m.set_retention(0)

    def test_import_from_stray_copy_and_discovery(self):
        copy_root = os.path.join(self.tmp, "old-pc", ".claude")
        m = self.mgr()
        ok = self.sessions()[self.ok]
        shutil.copytree(os.path.join(self.root, "projects"), os.path.join(copy_root, "projects"))
        m.delete(ok)
        self.assertNotIn(self.ok, self.sessions())

        from clisessionmanager import discovery
        doc = discovery.scan([self.tmp])
        locs = {os.path.normcase(l["path"]): l for l in doc["locations"] if l["kind"] == "data"}
        self.assertEqual(locs[os.path.normcase(copy_root)]["guess"], "claude")
        self.assertIsNone(locs[os.path.normcase(copy_root)]["tool"])
        self.assertEqual(locs[os.path.normcase(self.root)]["tool"], "claude")
        self.assertIn(self.ok, locs[os.path.normcase(copy_root)]["stores"])

        r = self.mgr().import_from_dir(copy_root, self.ok)
        self.assertTrue(r.ok, r)
        self.assertEqual(self.sessions()[self.ok].title, "My OK session")

    def test_web_interface(self):
        from clisessionmanager.web.server import Server
        srv = Server(port=0, backup_root=self.backups)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def call(path, body=None):
            req = urllib.request.Request(srv.url + path.lstrip("/"),
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"X-CLISessionManager-Token": srv.token, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)

        def job(name, body):
            code, j = call(f"/api/ops/{name}", body)
            self.assertEqual(code, 200, j)
            for _ in range(600):
                j = call(f"/api/jobs/{j['id']}")[1]
                if j["status"] in ("done", "failed"):
                    return j
                time.sleep(0.05)
            self.fail("job did not finish")

        code, o = call("/api/overview")
        t = next(x for x in o["tools"] if x["key"] == "claude")
        self.assertTrue(t["detected"])
        self.assertIn("move", t["capabilities"])
        self.assertEqual(t["backup_skip"][0], "Skip /rewind checkpoints")
        self.assertEqual(t["counts"]["stranded"], 1)
        by = {x["id"]: x for x in call("/api/tools/claude/sessions")[1]["sessions"]}
        self.assertEqual(by[self.ok]["ops"], ["backup", "delete", "move"])
        d = call(f"/api/tools/claude/sessions/{self.stranded}")[1]
        self.assertIn("project now at?", [r["label"] for r in d["rows"]])

        self.assertEqual(call("/api/ops/move", {"tool": "claude", "ids": [self.stranded], "to": ""})[0], 400)
        j = job("move", {"tool": "claude", "ids": [self.stranded], "to": self.renamed, "with_memory": True})
        self.assertEqual((j["ok"], j["failed"]), (1, 0), j)
        self.assertEqual(call(f"/api/tools/claude/sessions/{self.stranded}")[1]["status"], "resumable")
        j = job("retention", {"tool": "claude", "days": 90})
        self.assertEqual(j["ok"], 1, j)
        self.assertEqual(call("/api/ops/retention", {"tool": "claude", "days": 0})[0], 400)
        j = job("backup", {"tool": "claude", "all": True})
        self.assertEqual(j["failed"], 0, j)
        backed = {r["id"] for r in j["results"]}
        self.assertTrue({self.ok, self.stranded, self.misplaced, self.orphan} <= backed, backed)
        self.assertNotIn(self.unsaved, backed)
        code, b = call("/api/backups")
        self.assertTrue(all(a["source"] == "claude" for a in b["archives"]))
        j = job("delete", {"tool": "claude", "ids": [self.ok]})
        self.assertEqual(j["failed"], 0, j)
        path = next(a["path"] for a in call("/api/backups")[1]["archives"] if a["id"] == self.ok)
        j = job("restore", {"paths": [path]})
        self.assertEqual(j["failed"], 0, j)
        self.assertEqual(call(f"/api/tools/claude/sessions/{self.ok}")[1]["title"], "My OK session")


if __name__ == "__main__":
    unittest.main()
