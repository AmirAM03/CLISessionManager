"""
The sidebar index: the list of conversations the IDE shows.

IDE profile   -> state.vscdb, ItemTable key 'antigravityUnifiedStateSync.trajectorySummaries'
                 = base64(Topic{ id -> Row{ value = base64(CascadeTrajectorySummary) } })
                 The IDE main process loads this at startup, keeps it in memory and
                 re-persists it on change, so it may only be written while the IDE is
                 closed. While it runs, go through the language server instead (live.py).
agy / legacy  -> jetbox summaries .pb file + conversation_summaries.db mirror (JetboxIndex)

Other per-conversation traces in the IDE's state are handled by crumbs.py.
"""

import os
import shutil
import sqlite3
from datetime import datetime

from . import convdb, crumbs, models, wire
from .crumbs import KEY_ARTIFACT_REVIEW, KEY_SUMMARIES

KEEP_SNAPSHOTS = 5


def _stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def backup_file(path, backup_root, label, keep=KEEP_SNAPSHOTS):
    """Copy the app's index file aside before modifying it (backup_root/label_<stamp>/).

    This protects the app against a failed write; it is not a chat backup. The caller
    drops the copy once the write succeeded (drop_copy), so only a failed write leaves one.
    """
    if not os.path.exists(path):
        return None
    dest_dir = os.path.join(backup_root, f"{label}_{_stamp()}")
    os.makedirs(dest_dir, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            shutil.copy2(p, dest_dir)
    old = sorted(d for d in os.listdir(backup_root) if d.startswith(label + "_"))
    for d in old[:-keep]:
        shutil.rmtree(os.path.join(backup_root, d), ignore_errors=True)
    return dest_dir


def drop_copy(*dirs):
    """The write succeeded: remove its safety copies (they still hold the removed entries)."""
    for d in dirs:
        if d:
            shutil.rmtree(d, ignore_errors=True)
            try:
                os.rmdir(os.path.dirname(d))        # the per-app folder, once empty
            except OSError:
                pass


def _brain_marker(cid):
    return f"/brain/{cid}/"


class StateDbIndex:
    kind = "statedb"

    def __init__(self, profile):
        self.profile = profile
        self.path = profile.state_db
        self.rows = {}          # cid -> models.TopicRow
        self.summaries = {}     # cid -> models.Summary
        self.loaded = False
        self._dirty = set()
        self._removed = set()

    # -- reading ---------------------------------------------------------
    def _ro(self):
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)

    def _get(self, con, key):
        r = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
        if not r or r[0] is None:
            return None
        v = r[0]
        return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v

    def load(self):
        self.rows, self.summaries = {}, {}
        if os.path.isfile(self.path):
            con = self._ro()
            try:
                v = self._get(con, KEY_SUMMARIES)
            finally:
                con.close()
            if v:
                self.rows = models.parse_topic(wire.b64d(v))
                for cid, row in self.rows.items():
                    try:
                        self.summaries[cid] = models.Summary.parse(wire.b64d(row.value))
                    except Exception:
                        self.summaries[cid] = models.Summary(raw=b"", title="<unreadable entry>")
        self.loaded = True
        return self

    def ids(self):
        return list(self.rows)

    def summary_row(self, cid):
        r = self.rows.get(cid)
        return r.value if r else None

    def crumbs(self, cid):
        """Per-conversation state outside the index, for backups."""
        out = {"artifact_review": {}}
        if not os.path.isfile(self.path):
            return out
        con = self._ro()
        try:
            v = self._get(con, KEY_ARTIFACT_REVIEW)
        finally:
            con.close()
        if v:
            marker = _brain_marker(cid)
            for key, row in models.parse_topic(wire.b64d(v)).items():
                if marker in key:
                    out["artifact_review"][key] = row.value
        return out

    # -- mutation (IDE must be closed) -------------------------------------
    def put(self, cid, summary_b64):
        self.rows[cid] = models.TopicRow(cid, summary_b64, None)
        self.summaries[cid] = models.Summary.parse(wire.b64d(summary_b64))
        self._dirty.add(cid)
        self._removed.discard(cid)

    def remove(self, cid):
        existed = self.rows.pop(cid, None) is not None
        self.summaries.pop(cid, None)
        self._removed.add(cid)
        return existed

    def save(self, backup_root, restore_crumbs=None, rewrite=None):
        """Persist index changes plus crumb cleanup for removed ids.

        restore_crumbs: {cid: crumbs dict} to re-insert (restore path).
        rewrite: (old_prefix, new_prefix) applied to restored artifact-review keys.
        """
        if not os.path.isfile(self.path):
            raise FileNotFoundError(self.path)
        bdir = backup_file(self.path, backup_root, "state.vscdb")
        con = sqlite3.connect(self.path, timeout=10)
        try:
            con.execute("PRAGMA secure_delete=ON")
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
                (KEY_SUMMARIES, wire.b64e(models.encode_topic(self.rows))),
            )
            if restore_crumbs:
                self._restore_artifact_review(con, restore_crumbs, rewrite)
            crumbs.purge_global(con, self._removed, drop_index_rows=False)
            con.commit()
            if self._removed:
                con.execute("VACUUM")       # no deleted values left in free pages
        except Exception:
            if con.in_transaction:
                con.rollback()
            raise
        finally:
            con.close()
        # VS Code restores state.vscdb from its .backup twin after a crash: make sure a
        # removed conversation cannot come back from there.
        if self._removed:
            twin = self.path + ".backup"
            if twin in crumbs.with_backup(self.path):
                crumbs._apply(twin, crumbs.purge_global, self._removed)
        self._dirty.clear()
        self._removed.clear()
        drop_copy(bdir)

    def _restore_artifact_review(self, con, restore_crumbs, rewrite):
        v = self._get(con, KEY_ARTIFACT_REVIEW)
        rows = models.parse_topic(wire.b64d(v)) if v else {}
        for cid, cr in restore_crumbs.items():
            for key, value in ((cr or {}).get("artifact_review") or {}).items():
                if rewrite and key.startswith(rewrite[0]):
                    key = rewrite[1] + key[len(rewrite[0]):]
                rows[key] = models.TopicRow(key, value, None)
        con.execute(
            "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
            (KEY_ARTIFACT_REVIEW, wire.b64e(models.encode_topic(rows))),
        )


class JetboxIndex:
    """jetbox_summaries_pb.SummariesState file (agy: jetbox_summaries_proto.pb, legacy app:
    agyhub_summaries_proto.pb) plus its SQLite mirror ``conversation_summaries.db``.

    SummariesState { map<string, CascadeTrajectorySummary> summaries = 1;
                     map<string, Timestamp> file_mod_times = 2; }
    conversation_summaries(conversation_id PK, title, ..., app_data_dir, raw_summary)

    Both copies are kept in step: a removal deletes the entry from each. A mirror row can
    name another app_data_dir (agy lists conversations stored by other Antigravity apps);
    those ids are reported through ``foreign``.
    """
    kind = "jetbox"

    def __init__(self, profile):
        self.profile = profile
        self.path = profile.pb_index
        self.db_path = profile.summaries_db
        self.entries = {}       # cid -> raw summary bytes (pb file)
        self.summaries = {}     # cid -> models.Summary (pb file, then mirror-only rows)
        self.mirror = set()     # ids present in conversation_summaries.db
        self.foreign = {}       # cid -> app_data_dir of rows that point into another app
        self.other = []         # raw bytes of non-summary top-level fields
        self.loaded = False
        self._removed = set()

    def load(self):
        self.entries, self.summaries, self.other = {}, {}, []
        self.mirror, self.foreign = set(), {}
        if os.path.isfile(self.path):
            with open(self.path, "rb") as fh:
                data = fh.read()
            for f, wt, v in wire.iter_fields(data):
                if f == 1 and wt == wire.WT_LEN:
                    cid = wire.as_str(wire.first(v, 1, b""))
                    raw = wire.first(v, 2, b"")
                    self.entries[cid] = raw
                    self.summaries[cid] = _parse_summary(raw)
                else:
                    self.other.append((f, wt, v))
        for cid, title, steps, app_dir, raw in self._mirror_rows():
            self.mirror.add(cid)
            if app_dir and app_dir != self.profile.app_data_dir:
                self.foreign[cid] = app_dir
            if cid not in self.summaries:
                s = _parse_summary(bytes(raw)) if raw else models.Summary(raw=b"")
                s.title = s.title or title or ""
                s.step_count = s.step_count or steps or 0
                self.summaries[cid] = s
        self.loaded = True
        return self

    def _mirror_rows(self):
        if not os.path.isfile(self.db_path):
            return []
        try:
            con = convdb._connect_ro(self.db_path)
            try:
                return con.execute("SELECT conversation_id, title, step_count, app_data_dir, raw_summary "
                                   "FROM conversation_summaries").fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []

    def ids(self):
        return list(self.summaries)

    def summary_row(self, cid):
        raw = self.entries.get(cid)
        if raw is None and cid in self.summaries and self.summaries[cid].raw:
            raw = self.summaries[cid].raw
        return wire.b64e(raw) if raw is not None else None

    def crumbs(self, cid):
        return {}

    def put(self, cid, summary_b64):
        raw = wire.b64d(summary_b64)
        self.entries[cid] = raw
        self.summaries[cid] = models.Summary.parse(raw)
        self._removed.discard(cid)

    def remove(self, cid):
        existed = cid in self.summaries
        self.entries.pop(cid, None)
        self.summaries.pop(cid, None)
        self._removed.add(cid)
        return existed

    def save(self, backup_root, restore_crumbs=None, rewrite=None):
        bdir = backup_file(self.path, backup_root, os.path.basename(self.path))
        out = bytearray()
        for cid, raw in self.entries.items():
            out += wire.field_len(1, wire.field_len(1, cid) + wire.field_len(2, raw))
        for f, wt, v in self.other:
            if f == 2 and wt == wire.WT_LEN and any(c in wire.as_str(wire.first(v, 1, b"")) for c in self._removed):
                continue    # file_mod_times entry of a removed conversation
            if wt == wire.WT_LEN:
                out += wire.field_len(f, v)
            elif wt == wire.WT_VARINT:
                out += wire.field_varint(f, v)
            else:
                out += wire.encode_varint((f << 3) | wt) + v
        tmp = self.path + ".clisessionmanager.tmp"
        with open(tmp, "wb") as fh:
            fh.write(out)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        gone = self._removed & self.mirror
        db_copy = None
        if gone and os.path.isfile(self.db_path):
            db_copy = backup_file(self.db_path, backup_root, os.path.basename(self.db_path))
            con = sqlite3.connect(self.db_path, timeout=10)
            try:
                con.execute("BEGIN IMMEDIATE")
                con.executemany("DELETE FROM conversation_summaries WHERE conversation_id = ?",
                                [(c,) for c in gone])
                con.commit()
                con.execute("VACUUM")                               # no deleted rows left in free pages
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # nor in the write-ahead log
            except Exception:
                if con.in_transaction:
                    con.rollback()
                raise
            finally:
                con.close()
            self.mirror -= gone
        self._removed.clear()
        drop_copy(bdir, db_copy)


def _parse_summary(raw):
    try:
        return models.Summary.parse(raw)
    except Exception:
        return models.Summary(raw=b"", title="<unreadable entry>")


def open_index(profile):
    cls = StateDbIndex if profile.index_kind == "statedb" else JetboxIndex
    return cls(profile).load()
