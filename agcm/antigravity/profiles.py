"""
Antigravity installations ("profiles") on this machine.

Each product keeps agent data under ``~/.gemini/<app_data_dir>`` (passed to the
language server as ``--app_data_dir``):

  * Antigravity IDE:      ~/.gemini/antigravity-ide  +  %APPDATA%/Antigravity IDE
        list index -> User/globalStorage/state.vscdb
                      key antigravityUnifiedStateSync.trajectorySummaries
  * Antigravity CLI (agy): ~/.gemini/antigravity-cli
        list index -> jetbox_summaries_proto.pb  mirrored in  conversation_summaries.db
        (the language server runs inside agy.exe and re-indexes conversation files
        it finds on disk every time it starts)
  * Antigravity (legacy app): ~/.gemini/antigravity  +  %APPDATA%/Antigravity
        list index -> agyhub_summaries_proto.pb  (+ conversation_summaries.db in newer builds)
"""

import os
from dataclasses import dataclass, field, fields


def home():
    return os.environ.get("USERPROFILE") or os.path.expanduser("~")


def appdata():
    return os.environ.get("APPDATA") or os.path.join(home(), "AppData", "Roaming")


def localappdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local")


def state_dir():
    """agcm's own bookkeeping (pending clean-ups, discovery index)."""
    return os.environ.get("AGCM_STATE_DIR") or os.path.join(localappdata(), "agcm")


@dataclass
class Profile:
    key: str                 # short id used on the command line
    name: str                # product name
    app_data_dir: str        # value of the LS --app_data_dir flag
    index_kind: str          # "statedb" | "jetbox"
    process_names: tuple     # executables that mean "this product is running"
    user_dir_name: str = ""  # %APPDATA%/<name> for VS Code-style products ("" = none)
    pb_name: str = ""        # jetbox summaries file name
    aliases: tuple = field(default_factory=tuple)
    reindexes_on_start: bool = False   # re-lists conversation files it finds on startup

    @property
    def data_dir(self):
        return os.path.join(home(), ".gemini", self.app_data_dir)

    @property
    def user_dir(self):
        return os.path.join(appdata(), self.user_dir_name) if self.user_dir_name else ""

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
    def presence_dir(self):
        return os.path.join(self.data_dir, "presence")

    @property
    def state_db(self):
        return os.path.join(self.user_dir, "User", "globalStorage", "state.vscdb")

    @property
    def workspace_storage(self):
        return os.path.join(self.user_dir, "User", "workspaceStorage")

    @property
    def pb_index(self):
        return os.path.join(self.data_dir, self.pb_name)

    @property
    def summaries_db(self):
        return os.path.join(self.data_dir, "conversation_summaries.db")

    @property
    def history_file(self):
        return os.path.join(self.data_dir, "history.jsonl")

    @property
    def index_paths(self):
        """Files that make up the list index (for display)."""
        if self.index_kind == "statedb":
            return [self.state_db]
        return [self.pb_index, self.summaries_db]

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
            "presence": [os.path.join(self.presence_dir, cid + ".lock")],
        }


@dataclass
class RelocatedProfile(Profile):
    """A profile whose data lives somewhere else (a stray copy found on disk)."""
    root: str = ""

    @property
    def data_dir(self):
        return self.root


def relocated(profile, data_dir):
    return RelocatedProfile(**{f.name: getattr(profile, f.name) for f in fields(Profile)}, root=data_dir)


IDE = Profile("ide", "Antigravity IDE", "antigravity-ide", "statedb", ("Antigravity IDE.exe",),
              user_dir_name="Antigravity IDE", aliases=("antigravity-ide", "ag-ide"))
CLI = Profile("agy", "Antigravity CLI (agy)", "antigravity-cli", "jetbox", ("agy.exe",),
              pb_name="jetbox_summaries_proto.pb", aliases=("cli", "antigravity-cli", "ag-cli"),
              reindexes_on_start=True)
LEGACY = Profile("legacy", "Antigravity (legacy app)", "antigravity", "jetbox", ("Antigravity.exe",),
                 user_dir_name="Antigravity", pb_name="agyhub_summaries_proto.pb",
                 aliases=("antigravity", "ag-legacy"))

ALL = [CLI, IDE, LEGACY]


def get(key):
    key = key.lower()
    for p in ALL:
        if key == p.key or key in p.aliases:
            return p
    raise KeyError(f"unknown profile '{key}' (choose from: {', '.join(p.key for p in ALL)})")


def by_app_data_dir(name):
    return next((p for p in ALL if p.app_data_dir == name), None)


def available():
    return [p for p in ALL if p.exists]
