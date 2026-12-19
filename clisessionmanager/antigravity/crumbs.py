"""
IDE-side traces of a conversation outside its own files ("crumbs").

Global state   %APPDATA%/Antigravity IDE/User/globalStorage/state.vscdb
  antigravityUnifiedStateSync.trajectorySummaries   sidebar row          (Topic, key = id)
  antigravityUnifiedStateSync.artifactReview         artifact review rows (Topic, key = .../brain/<id>/...)
  antigravity.notification.*<id>*                    "already notified" flags
  google.antigravity -> antigravity.workspaceCascadeMap   workspace -> last conversation

Workspace state  .../User/workspaceStorage/<hash>/state.vscdb   (one per workspace folder)
  history.entries                                    recently opened files (artifacts under brain/<id>/)
  memento/antigravity.jetskiArtifactsEditor          artifact editor scroll/view state
  memento/workbench.parts.editor                     open editor tabs

Every database also has a ``.backup`` sibling that VS Code restores from if the main
file is damaged; the same cleanup is applied to it so a deleted conversation cannot
resurface from there.

The IDE caches all of this in memory while it runs, so global state (and the state
of any workspace open in a window) is only edited while the IDE is closed. Traces
that could not be removed yet are found again later by ``stale_ids`` because their
conversation no longer exists anywhere.
"""

import glob
import json
import os
import re
import sqlite3

from . import models, wire

KEY_SUMMARIES = "antigravityUnifiedStateSync.trajectorySummaries"
KEY_ARTIFACT_REVIEW = "antigravityUnifiedStateSync.artifactReview"
KEY_GOOGLE = "google.antigravity"
KEY_WS_MAP = "antigravity.workspaceCascadeMap"
NOTIFICATION_PREFIX = "antigravity.notification."
KEY_HISTORY = "history.entries"
KEY_ARTIFACT_EDITOR = "memento/antigravity.jetskiArtifactsEditor"
KEY_EDITOR_PART = "memento/workbench.parts.editor"

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
BRAIN_REF = re.compile(r"/brain/(" + UUID + r")/")
ANY_UUID = re.compile(UUID)


def _value(con, key):
    r = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
    if not r or r[0] is None:
        return None
    v = r[0]
    return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v


def _set(con, key, value):
    con.execute("UPDATE ItemTable SET value = ? WHERE key = ?", (value, key))


def _is_state_db(path):
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            con.execute("SELECT 1 FROM ItemTable LIMIT 1")
            return True
        finally:
            con.close()
    except sqlite3.Error:
        return False


def with_backup(path):
    """The database plus its VS Code .backup twin, when both are real state DBs."""
    out = [path] if os.path.isfile(path) else []
    b = path + ".backup"
    if os.path.isfile(b) and _is_state_db(b):
        out.append(b)
    return out


# --- global state -------------------------------------------------------------

def purge_global(con, ids, drop_index_rows=True):
    """Remove every global-state trace of *ids*. Returns number of items removed."""
    ids = set(ids)
    if not ids:
        return 0
    n = 0
    if drop_index_rows:
        v = _value(con, KEY_SUMMARIES)
        if v:
            rows = models.parse_topic(wire.b64d(v))
            kept = {k: r for k, r in rows.items() if k not in ids}
            if len(kept) != len(rows):
                n += len(rows) - len(kept)
                _set(con, KEY_SUMMARIES, wire.b64e(models.encode_topic(kept)))
    v = _value(con, KEY_ARTIFACT_REVIEW)
    if v:
        rows = models.parse_topic(wire.b64d(v))
        kept = {k: r for k, r in rows.items() if not any(f"/brain/{cid}/" in k for cid in ids)}
        if len(kept) != len(rows):
            n += len(rows) - len(kept)
            _set(con, KEY_ARTIFACT_REVIEW, wire.b64e(models.encode_topic(kept)))
    for cid in ids:
        cur = con.execute("DELETE FROM ItemTable WHERE key LIKE ? AND key LIKE ?",
                          (NOTIFICATION_PREFIX + "%", f"%{cid}%"))
        n += cur.rowcount
    v = _value(con, KEY_GOOGLE)
    if v:
        try:
            obj = json.loads(v)
        except ValueError:
            obj = None
        wmap = obj.get(KEY_WS_MAP) if isinstance(obj, dict) else None
        if isinstance(wmap, dict) and ids & set(wmap.values()):
            n += sum(1 for x in wmap.values() if x in ids)
            obj[KEY_WS_MAP] = {k: x for k, x in wmap.items() if x not in ids}
            _set(con, KEY_GOOGLE, json.dumps(obj))
    return n


def global_refs(con):
    """Conversation ids referenced by global crumbs (not the sidebar index itself)."""
    found = set()
    v = _value(con, KEY_ARTIFACT_REVIEW)
    if v:
        for k in models.parse_topic(wire.b64d(v)):
            m = BRAIN_REF.search(k)
            if m:
                found.add(m.group(1))
    for (k,) in con.execute("SELECT key FROM ItemTable WHERE key LIKE ?", (NOTIFICATION_PREFIX + "%",)):
        m = ANY_UUID.search(k[len(NOTIFICATION_PREFIX):])
        if m:
            found.add(m.group(0))
    v = _value(con, KEY_GOOGLE)
    if v:
        try:
            found.update(x for x in (json.loads(v).get(KEY_WS_MAP) or {}).values() if isinstance(x, str))
        except (ValueError, AttributeError):
            pass
    return found


# --- workspace state ------------------------------------------------------------

def _refs(text, ids):
    return any(f"/brain/{cid}/" in text for cid in ids)


def _clean_editor_group(group, ids):
    """Drop editors pointing into deleted conversations; remap mru/preview/sticky/selection."""
    editors = group.get("editors") or []
    keep = [i for i, e in enumerate(editors) if not _refs(json.dumps(e), ids)]
    if len(keep) == len(editors):
        return 0
    remap = {old: new for new, old in enumerate(keep)}
    group["editors"] = [editors[i] for i in keep]
    if isinstance(group.get("mru"), list):
        group["mru"] = [remap[i] for i in group["mru"] if i in remap]
    if "preview" in group:
        if group["preview"] in remap:
            group["preview"] = remap[group["preview"]]
        else:
            del group["preview"]
    if isinstance(group.get("sticky"), int):
        group["sticky"] = sum(1 for i in keep if i < group["sticky"])
    if isinstance(group.get("selection"), list):
        group["selection"] = [remap[i] for i in group["selection"] if i in remap]
    return len(editors) - len(keep)


def _walk_leaves(node):
    if not isinstance(node, dict):
        return
    if node.get("type") == "leaf":
        yield node.get("data") or {}
    else:
        for ch in node.get("data") or []:
            yield from _walk_leaves(ch)


def purge_workspace(con, ids):
    ids = set(ids)
    n = 0
    v = _value(con, KEY_HISTORY)
    if v and _refs(v, ids):
        entries = json.loads(v)
        kept = [e for e in entries if not _refs(json.dumps(e), ids)]
        n += len(entries) - len(kept)
        _set(con, KEY_HISTORY, json.dumps(kept))
    v = _value(con, KEY_ARTIFACT_EDITOR)
    if v and _refs(v, ids):
        obj = json.loads(v)
        for key, states in list(obj.items()):
            if isinstance(states, list):
                kept = [s for s in states if not _refs(json.dumps(s), ids)]
                n += len(states) - len(kept)
                obj[key] = kept
        _set(con, KEY_ARTIFACT_EDITOR, json.dumps(obj))
    v = _value(con, KEY_EDITOR_PART)
    if v and _refs(v, ids):
        obj = json.loads(v)
        grid = ((obj.get("editorpart.state") or {}).get("serializedGrid") or {}).get("root")
        for leaf in _walk_leaves(grid):
            n += _clean_editor_group(leaf, ids)
        _set(con, KEY_EDITOR_PART, json.dumps(obj))
    return n


def workspace_refs(con):
    found = set()
    for key in (KEY_HISTORY, KEY_ARTIFACT_EDITOR, KEY_EDITOR_PART):
        v = _value(con, key)
        if v:
            found.update(BRAIN_REF.findall(v))
    return found


def workspace_dbs(profile):
    return sorted(glob.glob(os.path.join(profile.workspace_storage, "*", "state.vscdb")))


def workspace_folder(db_path):
    try:
        with open(os.path.join(os.path.dirname(db_path), "workspace.json"), encoding="utf-8") as fh:
            d = json.load(fh)
        return d.get("folder") or d.get("workspace") or ""
    except (OSError, ValueError):
        return ""


def workspace_id(folder_uri):
    """The language server's --workspace_id spelling of a folder URI."""
    return re.sub(r"[^A-Za-z0-9]+", "_", folder_uri).strip("_")


# --- orchestration ----------------------------------------------------------------

def _apply(path, fn, ids):
    """Run *fn* in one transaction; when it removed something, compact the file so the
    deleted values do not linger in SQLite's free pages."""
    con = sqlite3.connect(path, timeout=10)
    try:
        con.execute("PRAGMA secure_delete=ON")
        con.execute("BEGIN IMMEDIATE")
        n = fn(con, ids)
        con.commit()
        if n:
            con.execute("VACUUM")
        return n
    except Exception:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        con.close()


def compact(path):
    con = sqlite3.connect(path, timeout=10)
    try:
        con.execute("VACUUM")
    finally:
        con.close()


def purge(profile, ids, global_ok, open_workspace_ids=frozenset()):
    """Remove traces of *ids*. global_ok=False skips global state (IDE running).
    Workspaces open in an IDE window are skipped. Returns (removed, deferred_labels)."""
    removed, deferred = 0, []
    ids = set(ids)
    if not ids:
        return 0, []
    if global_ok:
        for db in with_backup(profile.state_db):
            removed += _apply(db, purge_global, ids)
            if raw_contains(db, ids):
                compact(db)
    else:
        con = sqlite3.connect(f"file:{profile.state_db}?mode=ro", uri=True, timeout=5)
        try:
            pending = ids & (global_refs(con) | set(models.parse_topic(wire.b64d(_value(con, KEY_SUMMARIES) or ""))))
        finally:
            con.close()
        if pending:
            deferred.append("IDE global state")
    for db in workspace_dbs(profile):
        folder = workspace_folder(db)
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            hit = ids & workspace_refs(con)
        finally:
            con.close()
        paths = with_backup(db)
        leftover = [pth for pth in paths if raw_contains(pth, ids)]
        if not hit and not leftover:
            continue
        if workspace_id(folder) in open_workspace_ids:
            deferred.append(f"workspace {models.uri_to_path(folder) or os.path.basename(os.path.dirname(db))} (open in a window)")
            continue
        for path in paths:
            if hit:
                removed += _apply(path, purge_workspace, hit)
            if raw_contains(path, ids):
                compact(path)       # old values still sitting in SQLite free pages
    return removed, deferred


def raw_contains(path, ids):
    """True if the database file still holds any id's bytes (live rows or free pages)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    return any(cid.encode() in data for cid in ids)


def all_refs(profile):
    """id -> list of places that still reference it (global + workspace crumbs)."""
    out = {}
    if os.path.isfile(profile.state_db):
        for db in with_backup(profile.state_db):
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                refs = global_refs(con)
                v = _value(con, KEY_SUMMARIES)
                refs |= set(models.parse_topic(wire.b64d(v))) if v else set()
            finally:
                con.close()
            for cid in refs:
                out.setdefault(cid, []).append(os.path.basename(db))
    for db in workspace_dbs(profile):
        for path in with_backup(db):
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                refs = workspace_refs(con)
            finally:
                con.close()
            for cid in refs:
                out.setdefault(cid, []).append(f"workspace {models.uri_to_path(workspace_folder(db))}")
    return out
