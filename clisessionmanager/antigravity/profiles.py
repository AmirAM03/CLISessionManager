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
import subprocess
from dataclasses import dataclass, field, fields


def home():
    return os.environ.get("USERPROFILE") or os.path.expanduser("~")


def appdata():
    return os.environ.get("APPDATA") or os.path.join(home(), "AppData", "Roaming")


def localappdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(home(), "AppData", "Local")


def state_dir():
    """clisessionmanager's own bookkeeping (pending clean-ups, discovery index)."""
    if os.environ.get("CLISESSIONMANAGER_STATE_DIR"):
        return os.environ["CLISESSIONMANAGER_STATE_DIR"]
    if os.name == "nt":
        return os.path.join(localappdata(), "clisessionmanager")
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(home(), ".local", "state"), "clisessionmanager")


def _open_files(pid):
    out = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            out.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
        except OSError:
            continue                    # closed meanwhile; the others still count
    return out


def holders(path):
    """Ids of the other processes that have the file *path* open (Linux and macOS)."""
    me = str(os.getpid())
    if not os.path.isdir("/proc/self/fd"):
        out = subprocess.run(["lsof", "-t", "--", path], capture_output=True, text=True, timeout=20).stdout
        return {int(p) for p in out.split() if p != me}
    real, out = os.path.realpath(path), set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if pid != me and real in _open_files(pid):
                out.add(int(pid))
        except OSError:
            continue                    # it ended, or belongs to another user
    return out


def processes():
    """[(pid, executable name, command line)] of the running processes (Linux and macOS)."""
    out = []
    for line in subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True, errors="replace",
                               timeout=20, check=True).stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        if args.split():
            out.append((int(pid), os.path.basename(args.split()[0]), args))
    return out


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
