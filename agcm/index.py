"""
The sidebar index: the list of conversations the IDE shows.

IDE profile   -> state.vscdb, ItemTable key 'antigravityUnifiedStateSync.trajectorySummaries'
                 = base64(Topic{ id -> Row{ value = base64(CascadeTrajectorySummary) } })
                 The IDE main process loads this at startup, keeps it in memory and
                 re-persists it on change, so it may only be written while the IDE is
                 closed. While it runs, go through the language server instead (live.py).
Legacy profile -> agyhub_summaries_proto.pb
                 = SummariesState{ map<string, CascadeTrajectorySummary> summaries = 1; ... }

Besides the index itself, the IDE keeps a few per-conversation crumbs in
state.vscdb that we clean on delete and carry in backups:
  antigravityUnifiedStateSync.artifactReview   Topic keyed by artifact file URI (.../brain/<id>/...)
  antigravity.notification.*<id>*              "already notified" flags
  google.antigravity -> workspaceCascadeMap    workspace URI -> last cascade id
"""

import json
import os
import shutil
import sqlite3
from datetime import datetime

from . import models, wire

KEY_SUMMARIES = "antigravityUnifiedStateSync.trajectorySummaries"
KEY_ARTIFACT_REVIEW = "antigravityUnifiedStateSync.artifactReview"
KEY_GOOGLE = "google.antigravity"
NOTIFICATION_PREFIX = "antigravity.notification."


def _stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def backup_file(path, backup_root, label):
    """Copy *path* (plus SQLite companions) into backup_root/label_<stamp>/."""
    if not os.path.exists(path):
        return None
    dest_dir = os.path.join(backup_root, f"{label}_{_stamp()}")
    os.makedirs(dest_dir, exist_ok=True)
    for suffix in ("", "-wal", "-shm", ".backup"):
        p = path + suffix
        if os.path.exists(p):
            shutil.copy2(p, dest_dir)
    return dest_dir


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
        Returns the backup directory of the previous state.
        """
        if not os.path.isfile(self.path):
            raise FileNotFoundError(self.path)
        bdir = backup_file(self.path, backup_root, "state.vscdb")
        con = sqlite3.connect(self.path, timeout=10)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
                (KEY_SUMMARIES, wire.b64e(models.encode_topic(self.rows))),
            )
            if self._removed or restore_crumbs:
                self._save_artifact_review(con, restore_crumbs or {}, rewrite)
            for cid in self._removed:
                con.execute(
                    "DELETE FROM ItemTable WHERE key LIKE ? ESCAPE '\\'",
                    (NOTIFICATION_PREFIX.replace("_", "\\_") + "%" + cid + "%",),
                )
                self._drop_workspace_map(con, cid)
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        self._dirty.clear()
        self._removed.clear()
        return bdir

    def _save_artifact_review(self, con, restore_crumbs, rewrite):
        v = self._get(con, KEY_ARTIFACT_REVIEW)
        rows = models.parse_topic(wire.b64d(v)) if v else {}
        for cid in self._removed:
            marker = _brain_marker(cid)
            for key in [k for k in rows if marker in k]:
                del rows[key]
        for cid, crumbs in restore_crumbs.items():
            for key, value in (crumbs.get("artifact_review") or {}).items():
                if rewrite and key.startswith(rewrite[0]):
                    key = rewrite[1] + key[len(rewrite[0]):]
                rows[key] = models.TopicRow(key, value, None)
        con.execute(
            "INSERT OR REPLACE INTO ItemTable(key, value) VALUES(?, ?)",
            (KEY_ARTIFACT_REVIEW, wire.b64e(models.encode_topic(rows))),
        )

    def _drop_workspace_map(self, con, cid):
        v = self._get(con, KEY_GOOGLE)
        if not v:
            return
        try:
            obj = json.loads(v)
        except ValueError:
            return
        wmap = obj.get("antigravity.workspaceCascadeMap")
        if isinstance(wmap, dict) and cid in wmap.values():
            obj["antigravity.workspaceCascadeMap"] = {k: x for k, x in wmap.items() if x != cid}
            con.execute("UPDATE ItemTable SET value = ? WHERE key = ?", (json.dumps(obj), KEY_GOOGLE))


class PbFileIndex:
    """Legacy agyhub_summaries_proto.pb (jetbox_summaries_pb.SummariesState)."""
    kind = "pbfile"

    def __init__(self, profile):
        self.profile = profile
        self.path = profile.pb_index
        self.entries = {}       # cid -> raw summary bytes
        self.summaries = {}
        self.other = []         # raw bytes of non-summary top-level fields
        self.loaded = False
        self._removed = set()

    def load(self):
        self.entries, self.summaries, self.other = {}, {}, []
        if os.path.isfile(self.path):
            data = open(self.path, "rb").read()
            for f, wt, v in wire.iter_fields(data):
                if f == 1 and wt == wire.WT_LEN:
                    cid = wire.as_str(wire.first(v, 1, b""))
                    raw = wire.first(v, 2, b"")
                    self.entries[cid] = raw
                    try:
                        self.summaries[cid] = models.Summary.parse(raw)
                    except Exception:
                        self.summaries[cid] = models.Summary(raw=b"", title="<unreadable entry>")
                else:
                    self.other.append((f, wt, v))
        self.loaded = True
        return self

    def ids(self):
        return list(self.entries)

    def summary_row(self, cid):
        raw = self.entries.get(cid)
        return wire.b64e(raw) if raw is not None else None

    def crumbs(self, cid):
        return {}

    def put(self, cid, summary_b64):
        raw = wire.b64d(summary_b64)
        self.entries[cid] = raw
        self.summaries[cid] = models.Summary.parse(raw)
        self._removed.discard(cid)

    def remove(self, cid):
        existed = self.entries.pop(cid, None) is not None
        self.summaries.pop(cid, None)
        self._removed.add(cid)
        return existed

    def save(self, backup_root, restore_crumbs=None, rewrite=None):
        bdir = backup_file(self.path, backup_root, "agyhub_summaries_proto.pb")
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
        tmp = self.path + ".agcm.tmp"
        with open(tmp, "wb") as fh:
            fh.write(out)
        os.replace(tmp, self.path)
        self._removed.clear()
        return bdir


def open_index(profile):
    cls = StateDbIndex if profile.index_kind == "statedb" else PbFileIndex
    return cls(profile).load()
