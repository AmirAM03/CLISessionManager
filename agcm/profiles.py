"""
AntiGravity installations ("profiles") on this machine.

Each product keeps agent data under ``~/.gemini/<app_data_dir>`` (passed to the
language server as ``--app_data_dir``) and VS Code-style user state under
``%APPDATA%/<product name>``:

  * Antigravity IDE (current): ~/.gemini/antigravity-ide  +  %APPDATA%/Antigravity IDE
    sidebar index -> User/globalStorage/state.vscdb
                     key antigravityUnifiedStateSync.trajectorySummaries
  * Antigravity (legacy app):  ~/.gemini/antigravity      +  %APPDATA%/Antigravity
    sidebar index -> ~/.gemini/antigravity/agyhub_summaries_proto.pb
"""

import os
from dataclasses import dataclass


def home():
    return os.environ.get("USERPROFILE") or os.path.expanduser("~")


def appdata():
    return os.environ.get("APPDATA") or os.path.join(home(), "AppData", "Roaming")


def localappdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local")


@dataclass
class Profile:
    key: str               # short id used on the command line
    name: str              # product name
    app_data_dir: str      # value of the LS --app_data_dir flag
    index_kind: str        # "statedb" | "pbfile"
    process_name: str      # main executable, used to detect a running IDE

    @property
    def data_dir(self):
        return os.path.join(home(), ".gemini", self.app_data_dir)

    @property
    def user_dir(self):
        return os.path.join(appdata(), self.name)

    @property
    def conversations_dir(self):
        return os.path.join(self.data_dir, "conversations")

    @property
    def brain_dir(self):
        return os.path.join(self.data_dir, "brain")

    @property
    def recordings_dir(self):
        return os.path.join(self.data_dir, "browser_recordings")

    @property
    def annotations_dir(self):
        return os.path.join(self.data_dir, "annotations")

    @property
    def state_db(self):
        return os.path.join(self.user_dir, "User", "globalStorage", "state.vscdb")

    @property
    def workspace_storage(self):
        return os.path.join(self.user_dir, "User", "workspaceStorage")

    @property
    def pb_index(self):
        return os.path.join(self.data_dir, "agyhub_summaries_proto.pb")

    @property
    def logs_dir(self):
        return os.path.join(self.user_dir, "logs")

    @property
    def exists(self):
        return os.path.isdir(self.data_dir)

    def per_conversation_paths(self, cid):
        """Every on-disk location that belongs exclusively to one conversation."""
        c = self.conversations_dir
        return {
            "db": [os.path.join(c, cid + ext) for ext in (".db", ".db-wal", ".db-shm", ".db-journal")],
            "pb": [os.path.join(c, cid + ".pb")],
            "brain": [os.path.join(self.brain_dir, cid)],
            "recordings": [os.path.join(self.recordings_dir, cid)],
            "annotations": [os.path.join(self.annotations_dir, cid + ".pbtxt")],
        }


IDE = Profile("ide", "Antigravity IDE", "antigravity-ide", "statedb", "Antigravity IDE.exe")
LEGACY = Profile("legacy", "Antigravity", "antigravity", "pbfile", "Antigravity.exe")

ALL = [IDE, LEGACY]


def get(key):
    for p in ALL:
        if p.key == key:
            return p
    raise KeyError(f"unknown profile '{key}' (choose from: {', '.join(p.key for p in ALL)})")


def available():
    return [p for p in ALL if p.exists]
