"""
The contract every supported agentic tool implements.

Each tool has its own idea of what a session is and what can go wrong with it
(Antigravity hides sessions from its list, other tools may have nothing of the
sort). A provider therefore declares its own vocabulary of ``State``s, the
``flags`` that can decorate a session, and the operations it supports. The web
interface renders whatever a provider declares and never assumes a state exists.

A provider's ``open()`` returns a manager object exposing:

    mode, running                     current execution mode / is the tool running
    scan() -> [session]               sessions newest first
    and, per declared capability:
    backup(s, ...), restore(path, ...), revive(s), delete(s, backup_first=False),
    clean_stale(), stale_ids(), purge_ghost(s), traces(id), move(s, target, with_memory),
    set_retention(days), import_from_dir(dir, id)

Sessions carry at least: id, short, title, status, flags, step_count, created,
modified, workspace, size, sizes.
"""

from dataclasses import dataclass, field

# capability names (operations on sessions)
BACKUP = "backup"
RESTORE = "restore"
REVIVE = "revive"
DELETE = "delete"
CLEAN = "clean"
PURGE_GHOSTS = "purge-ghosts"
SEARCH = "search"
MOVE = "move"              # re-home a session under another project folder
MOVE_MEMORY = "move-memory"    # moving can take the project's memory along
RETENTION = "retention"    # change how long the tool itself keeps sessions


@dataclass(frozen=True)
class State:
    key: str
    label: str
    style: str            # colour name: green, yellow, red, magenta, cyan, blue, grey
    meaning: str
    fix: str = ""         # what to do about it, in words
    listed: bool = True   # shown by default in the session list


@dataclass
class Action:
    """A one-click fix offered next to a finding.

    op: revive | delete | purge-ghosts | clean | restore | import | backup | move | retention | filter
    """
    op: str
    label: str
    ids: list = field(default_factory=list)       # sessions it applies to
    paths: list = field(default_factory=list)     # archives / folders (restore, import)
    params: dict = field(default_factory=dict)    # e.g. {"state": "unsaved"}, {"dir": ...}, {"to": ...}
    danger: bool = False


@dataclass
class Finding:
    level: str            # "ok" | "info" | "warn" | "error"
    message: str
    fix: str = ""
    ids: list = field(default_factory=list)
    actions: list = field(default_factory=list)   # [Action]


@dataclass
class Mode:
    key: str              # e.g. "live", "offline", "running", "blocked"
    style: str            # colour name
    text: str


class Provider:
    key = ""
    name = ""
    family = ""
    aliases = ()
    states = []           # [State] in display order
    flags = {}            # flag key -> State (label/style/meaning)
    capabilities = frozenset()
    backup_skip = ("", "")    # (label, hint) of the backup dialog's "skip the bulky part" option
    backup_note = ""          # what one backup archive contains
    revive_label = "Revive"   # what bringing a session back into the tool's list is called there

    def detected(self):
        raise NotImplementedError

    def locations(self):
        """[(label, path)] shown on the tool's page."""
        return []

    def open(self, backup_root=None):
        raise NotImplementedError

    def mode(self, mgr):
        raise NotImplementedError

    def state(self, key):
        return next((s for s in self.states if s.key == key), State(key, key, "white", ""))

    def session_ops(self, session):
        """Operations that make sense for this session right now (drives its buttons)."""
        return set()

    def details(self, mgr, session):
        """Extra [(label, value)] rows for the session details. Labels "path:<kind>" list
        files, "backups" lists archives, "open with" is a command the page offers to copy."""
        return []

    def search(self, mgr, session, query, deep=False):
        """[(where, snippet)] for matches of *query* in *session*."""
        return []

    def doctor(self, mgr, sessions):
        """[Finding] describing problems and how to fix them."""
        return []
