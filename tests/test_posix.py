"""Detecting running tools on Linux and macOS, where there is no PowerShell and no Windows lock to probe."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clisessionmanager.antigravity import agyfiles, live, profiles  # noqa: E402
from clisessionmanager.deepseekharness import store as dsh  # noqa: E402


@unittest.skipIf(os.name == "nt", "POSIX only")
class Posix(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="clisessionmanager_posix_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_holding(self, name, path):
        """A process called *name* that has *path* open."""
        with open(path, "w") as fh:
            p = subprocess.Popen([name, "-c", "import time; print(flush=True); time.sleep(60)"], executable=sys.executable,
                                 stdin=fh, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        p.stdout.readline()                         # it runs
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_running_agy_and_its_lock(self):
        lock = os.path.join(self.tmp, "x.lock")
        open(lock, "w").close()
        self.assertFalse(agyfiles.is_held(lock))
        p = self.run_holding("agy", lock)
        self.assertTrue(agyfiles.is_held(lock))
        self.assertEqual(profiles.holders(lock), {p.pid})
        self.assertIn({"pid": p.pid, "name": "agy.exe"}, live.snapshot_processes().ide_processes)

    def test_open_dsh_session(self):
        lock = os.path.join(self.tmp, "session.lock")
        self.assertFalse(dsh.session_open(self.tmp))
        self.run_holding("dsh", lock)
        self.assertTrue(dsh.session_open(self.tmp))
        self.assertTrue(dsh.app_running())

    def test_state_dir(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/x"}):
            os.environ.pop("CLISESSIONMANAGER_STATE_DIR", None)
            self.assertEqual(profiles.state_dir(), "/x/clisessionmanager")


if __name__ == "__main__":
    unittest.main()
