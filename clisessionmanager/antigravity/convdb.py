"""
Read-only access to a conversation's trajectory store
(``conversations/<id>.db``, SQLite written by the language server via gorm).

Tables of interest:
  trajectory_meta(trajectory_id, cascade_id, trajectory_type, source)
  trajectory_metadata_blob(id='main', data = exa.cortex_pb.CortexTrajectoryMetadata)
  steps(idx, step_type, metadata = CortexStepMetadata, step_payload = gemini_coder.Step)

Legacy ``<id>.pb`` stores are encrypted by the language server and cannot be
inspected offline; they are handled as opaque files.
"""

import os
import re
import sqlite3
import urllib.parse
from dataclasses import dataclass, field

from . import wire

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

STEP_USER_INPUT = 14
STEP_PARENT_MESSAGE = 101           # first step of a sub-agent conversation
PARENT_MESSAGE_FIELD = 114          # gemini_coder.Step: message from the parent agent
STEP_CHECKPOINT = 23
STEP_FIELD_CHECKPOINT = 30          # gemini_coder.Step.checkpoint
CHECKPOINT_TITLE = 10               # CortexStepCheckpoint.conversation_title
CHECKPOINT_USER_INTENT = 4          # CortexStepCheckpoint.user_intent


@dataclass
class ConvMeta:
    cascade_id: str = ""
    trajectory_id: str = ""
    trajectory_type: int = 0
    title: str = ""
    step_count: int = 0
    created: object = None
    last_modified: object = None
    last_user_input: object = None
    last_user_input_step: int = None
    parent_id: str = ""
    workspaces: list = field(default_factory=list)       # folder URIs
    workspaces_raw: list = field(default_factory=list)   # raw CortexWorkspaceMetadata
    metadata_raw: bytes = b""


def _connect_ro(path):
    """Read-only connection that leaves no trace.

    A plain mode=ro open of a WAL database creates empty -wal/-shm files it cannot
    remove again. When no -wal exists there is no pending content to honour (WAL
    writers never touch the main file without one), so the file is opened immutable
    and nothing is created. A live -wal is honoured through a normal read-only open."""
    uri = "file:" + urllib.parse.quote(os.path.abspath(path).replace("\\", "/"), safe="/:")
    if os.path.exists(path + "-wal"):
        return sqlite3.connect(uri + "?mode=ro", uri=True, timeout=5)
    return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, timeout=5)


def _step_time(meta_blob):
    if not meta_blob:
        return None
    ts = wire.first(meta_blob, 8) or wire.first(meta_blob, 1)
    return wire.decode_timestamp(ts) if ts else None


def title_from_checkpoint(payload):
    cp = wire.first(payload, STEP_FIELD_CHECKPOINT)
    if not cp:
        return ""
    title = wire.as_str(wire.first(cp, CHECKPOINT_TITLE, b"")).strip()
    if not title:
        intent = wire.as_str(wire.first(cp, CHECKPOINT_USER_INTENT, b"")).strip()
        title = intent.splitlines()[0].strip() if intent else ""
    return title


def parent_from_message(payload):
    """Parent conversation id from a sub-agent's first step (field 114 -> 4 -> 3)."""
    try:
        msg = wire.first(payload, PARENT_MESSAGE_FIELD)
        ref = wire.first(msg, 4) if msg else None
        return wire.as_str(wire.first(ref, 3, b"")) if ref else ""
    except ValueError:
        return ""


def read_meta(path):
    """Extract everything needed to list a conversation or rebuild its sidebar
    summary. Raises sqlite3.Error for unreadable files."""
    m = ConvMeta()
    con = _connect_ro(path)
    try:
        row = con.execute(
            "SELECT trajectory_id, cascade_id, trajectory_type FROM trajectory_meta LIMIT 1"
        ).fetchone()
        if row:
            m.trajectory_id, m.cascade_id, m.trajectory_type = row[0] or "", row[1] or "", row[2] or 0

        blob = con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        if blob and blob[0]:
            m.metadata_raw = bytes(blob[0])
            for f, _, v in wire.iter_fields(m.metadata_raw):
                if f == 1:
                    m.workspaces_raw.append(v)
                    m.workspaces.append(wire.as_str(wire.first(v, 1, b"")))
                elif f == 2:
                    m.created = wire.decode_timestamp(v)
                elif f == 5:
                    m.parent_id = wire.as_str(v)

        cnt, last_idx = con.execute("SELECT COUNT(*), MAX(idx) FROM steps").fetchone()
        m.step_count = cnt or 0
        if last_idx is not None:
            r = con.execute("SELECT metadata FROM steps WHERE idx = ?", (last_idx,)).fetchone()
            m.last_modified = _step_time(r[0] if r else None)

        r = con.execute(
            "SELECT idx, metadata FROM steps WHERE step_type = ? ORDER BY idx DESC LIMIT 1",
            (STEP_USER_INPUT,),
        ).fetchone()
        if r:
            m.last_user_input_step = r[0]
            m.last_user_input = _step_time(r[1])

        if not m.parent_id:
            r = con.execute("SELECT step_payload FROM steps WHERE step_type = ? ORDER BY idx LIMIT 1",
                            (STEP_PARENT_MESSAGE,)).fetchone()
            if r and r[0]:
                m.parent_id = parent_from_message(bytes(r[0]))

        for (payload,) in con.execute(
            "SELECT step_payload FROM steps WHERE step_type = ? ORDER BY idx DESC",
            (STEP_CHECKPOINT,),
        ):
            if payload:
                m.title = title_from_checkpoint(bytes(payload))
                if m.title:
                    break
    finally:
        con.close()
    if not UUID_RE.match(m.parent_id or "") or m.parent_id == m.cascade_id:
        m.parent_id = ""        # field 5 can also hold a task reference ("<id>/task-10")
    if not m.last_modified:
        from datetime import datetime, timezone
        m.last_modified = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
    return m


def snapshot(src_path, dst_path):
    """Write a transactionally consistent single-file copy of a (possibly live,
    WAL-mode) conversation database. The result has no -wal/-shm companions."""
    if os.path.exists(dst_path):
        os.remove(dst_path)
    src = _connect_ro(src_path)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def integrity_ok(path):
    con = _connect_ro(path)
    try:
        return con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        con.close()


def _snippet(data, pos, length, width=70):
    lo, hi = max(0, pos - width), min(len(data), pos + length + width)
    text = data[lo:hi].decode("utf-8", "ignore")
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())


def search_steps(path, query, limit=3):
    """Find *query* (case-insensitive for ASCII) inside a conversation's steps.
    Returns [(step_index, snippet)]."""
    needle = query.lower().encode("utf-8")
    hits = []
    con = _connect_ro(path)
    try:
        for idx, payload in con.execute("SELECT idx, step_payload FROM steps ORDER BY idx"):
            if not payload:
                continue
            data = bytes(payload)
            pos = data.lower().find(needle)
            if pos >= 0:
                hits.append((idx, _snippet(data, pos, len(needle))))
                if len(hits) >= limit:
                    break
    finally:
        con.close()
    return hits
