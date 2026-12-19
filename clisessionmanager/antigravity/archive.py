"""
Portable conversation archives (*.agcm, a zip file).

Layout
  manifest.json                     metadata, sidebar summary row, crumbs, file list + sha256
  data/conversations/<id>.db        transactionally consistent snapshot (WAL merged)
  data/conversations/<id>.pb        legacy encrypted store (copied verbatim)
  data/brain/<id>/**                artifacts, logs, scratch, uploads, media
  data/browser_recordings/<id>/**   browser session recordings (optional)
  data/annotations/<id>.pbtxt       title/pin/archive annotations (legacy profile)

Paths under data/ are relative to the profile's data directory, so an archive
restores into any profile/machine. Every file is hashed while it is written and
verified before anything is moved into place on restore.
"""

import hashlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone

from .. import __version__
from . import convdb

FORMAT = "agcm-backup"
FORMAT_VERSION = 1
EXT = ".agcm"
CHUNK = 1 << 20

# already-compressed payloads are stored, everything else deflated
STORED_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".webm", ".mp4", ".mov", ".mkv",
              ".zip", ".gz", ".7z", ".rar", ".xz", ".bz2", ".zst", ".pdf", ".docx", ".xlsx",
              ".pptx", ".mp3", ".ogg", ".m4a", ".woff", ".woff2", ".avif", ".heic"}


class ArchiveError(RuntimeError):
    pass


def slug(text, n=48):
    s = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-")
    return (s[:n].rstrip("-") or "conversation")


def archive_name(conv):
    return f"{slug(conv.title)}__{conv.id}{EXT}"


def _iter_tree(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for f in sorted(filenames):
            yield os.path.join(dirpath, f)


def collect_sources(profile, cid, include_recordings=True):
    """(abs_path, rel_path) for every file that belongs to the conversation.
    The .db is listed without its -wal/-shm; it is snapshotted separately."""
    out = []
    paths = profile.per_conversation_paths(cid)
    for p in paths["db"][:1] + paths["pb"] + paths["annotations"]:
        if os.path.isfile(p):
            out.append((p, os.path.relpath(p, profile.data_dir)))
    trees = paths["brain"] + (paths["recordings"] if include_recordings else [])
    for tree in trees:
        if os.path.isdir(tree):
            for f in _iter_tree(tree):
                out.append((f, os.path.relpath(f, profile.data_dir)))
    return out


def fingerprint(profile, cid, include_recordings=True):
    h = hashlib.sha256()
    for abs_path, rel in collect_sources(profile, cid, include_recordings):
        try:
            st = os.stat(abs_path)
        except OSError:
            continue
        h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}\n".encode())
    # Pending WAL content is part of the conversation. Only its size is used: merely
    # opening the database (even read-only) touches the -wal/-shm mtimes, while a
    # checkpoint that rewrites the WAL in place also bumps the main .db mtime.
    wal = profile.per_conversation_paths(cid)["db"][1]
    if os.path.isfile(wal):
        h.update(f"wal|{os.path.getsize(wal)}\n".encode())
    h.update(b"rec=1" if include_recordings else b"rec=0")
    return h.hexdigest()


def read_manifest(path):
    try:
        with zipfile.ZipFile(path) as zf:
            if "manifest.json" not in zf.namelist():
                return None
            return json.loads(zf.read("manifest.json"))
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


def find_existing(out_dir, cid):
    """Existing archive for this conversation in out_dir (stable-name mode)."""
    suffix = f"__{cid}{EXT}"
    try:
        for name in os.listdir(out_dir):
            if name.endswith(suffix):
                return os.path.join(out_dir, name)
    except OSError:
        pass
    return None


def _iso(dt):
    return dt.isoformat() if dt else None


def write_member(zf, abs_path, arcname, level):
    ext = os.path.splitext(arcname)[1].lower()
    compress = zipfile.ZIP_STORED if ext in STORED_EXT else zipfile.ZIP_DEFLATED
    st = os.stat(abs_path)
    info = zipfile.ZipInfo(arcname, date_time=datetime.fromtimestamp(max(st.st_mtime, 315532800)).timetuple()[:6])
    info.compress_type = compress
    if compress == zipfile.ZIP_DEFLATED:
        info.compress_level = level        # 3.13+
        info._compresslevel = level        # <= 3.12
    h = hashlib.sha256()
    size = 0
    with open(abs_path, "rb") as src, zf.open(info, "w", force_zip64=True) as dst:
        while True:
            buf = src.read(CHUNK)
            if not buf:
                break
            h.update(buf)
            dst.write(buf)
            size += len(buf)
    return {"path": arcname[len("data/"):], "size": size, "sha256": h.hexdigest(), "mtime": st.st_mtime}


def write_files(out_path, sources, manifest, level=6, progress=None):
    """Zip *sources* [(abs path, archive path)] under data/ with *manifest* (its files
    and total_bytes filled in) into *out_path* atomically. Returns the manifest."""
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    part = out_path + ".part"
    files = []
    try:
        with zipfile.ZipFile(part, "w", allowZip64=True) as zf:
            for abs_path, rel in sources:
                files.append(write_member(zf, abs_path, "data/" + rel, level))
                if progress:
                    progress(files[-1]["size"])
            manifest = dict(manifest, total_bytes=sum(f["size"] for f in files), files=files)
            zf.writestr("manifest.json", json.dumps(manifest, indent=1, ensure_ascii=False),
                        compress_type=zipfile.ZIP_DEFLATED)
        os.replace(part, out_path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    return manifest


def create(profile, conv, out_path, index_row=None, crumbs=None, include_recordings=True,
           level=6, progress=None):
    """Write an archive for *conv* to *out_path* atomically. Returns the manifest."""
    cid = conv.id
    sources = collect_sources(profile, cid, include_recordings)
    if not sources:
        raise ArchiveError(f"{cid}: nothing on disk to back up")
    fp = fingerprint(profile, cid, include_recordings)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    part = out_path + ".part"
    files = []
    snap_dir = tempfile.mkdtemp(prefix="clisessionmanager_snap_")
    try:
        with zipfile.ZipFile(part, "w", allowZip64=True) as zf:
            for abs_path, rel in sources:
                src = abs_path
                if rel.endswith(".db") and rel.startswith("conversations"):
                    src = os.path.join(snap_dir, os.path.basename(abs_path))
                    convdb.snapshot(abs_path, src)
                entry = write_member(zf, src, "data/" + rel.replace(os.sep, "/"), level)
                if src != abs_path:
                    entry["mtime"] = os.stat(abs_path).st_mtime
                files.append(entry)
                if progress:
                    progress(entry["size"])
            manifest = {
                "format": FORMAT,
                "version": FORMAT_VERSION,
                "tool": f"CLISessionManager {__version__}",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "source": {
                    "profile": profile.key,
                    "product": profile.name,
                    "app_data_dir": profile.app_data_dir,
                    "data_dir": profile.data_dir,
                    "machine": socket.gethostname(),
                },
                "conversation": {
                    "id": cid,
                    "title": conv.title,
                    "store": conv.store,
                    "status_at_backup": conv.status,
                    "step_count": conv.step_count,
                    "created": _iso(conv.created),
                    "modified": _iso(conv.modified),
                    "workspace": conv.workspace,
                    "parent_id": conv.parent_id,
                },
                "index_row": index_row,
                "crumbs": crumbs or {},
                "include_recordings": include_recordings,
                "fingerprint": fp,
                "total_bytes": sum(f["size"] for f in files),
                "files": files,
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=1, ensure_ascii=False),
                        compress_type=zipfile.ZIP_DEFLATED)
        os.replace(part, out_path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(snap_dir, ignore_errors=True)
    return manifest


# --- restore ------------------------------------------------------------------

def _legacy_manifest(zf):
    """Archives made by the pre-1.0 tool (<id>_global_backup.zip): paths relative
    to ~/.gemini/antigravity with no manifest."""
    names = [n for n in zf.namelist() if not n.endswith("/")]
    ids = set()
    for n in names:
        for part in re.split(r"[\\/]", n):
            stem = part.split(".", 1)[0]
            if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", stem):
                ids.add(stem)
                break
    if len(ids) != 1:
        raise ArchiveError("not a CLISessionManager archive and no single conversation id could be inferred")
    cid = ids.pop()
    keep = [n for n in names if re.match(r"^(conversations|brain|browser_recordings|annotations)[\\/]", n)]
    return {
        "format": "legacy-zip",
        "conversation": {"id": cid, "title": ""},
        "source": {"profile": "legacy"},
        "index_row": None,
        "crumbs": {},
        "files": [{"path": n.replace("\\", "/"), "member": n, "sha256": None} for n in keep],
    }


def open_manifest(path):
    if not zipfile.is_zipfile(path):
        raise ArchiveError(f"{path}: not a zip archive")
    with zipfile.ZipFile(path) as zf:
        if "manifest.json" in zf.namelist():
            m = json.loads(zf.read("manifest.json"))
            if m.get("format") != FORMAT:
                raise ArchiveError(f"{path}: unknown archive format {m.get('format')!r}")
            if m.get("version", 0) > FORMAT_VERSION:
                raise ArchiveError(f"{path}: archive version {m['version']} is newer than this tool")
            return m
        return _legacy_manifest(zf)


def _safe_rel(rel):
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or ":" in rel.split("/")[0] or ".." in rel.split("/"):
        raise ArchiveError(f"unsafe path in archive: {rel}")
    return rel


def extract(path, profile, manifest, overwrite=False, trash_dir=None, item_depth=lambda rel: 2):
    """Verify and move the archive's files into *profile*. Returns list of written paths.

    Staging happens inside the target data dir so the final moves are same-volume
    renames. Items (the first *item_depth(rel)* path components: conversations/<id>.db,
    brain/<id>, ...) are moved as a whole. Existing items are only replaced when
    *overwrite*; they are moved to *trash_dir* first so nothing is lost.
    """
    cid = manifest["conversation"]["id"]
    os.makedirs(profile.data_dir, exist_ok=True)
    stage = os.path.join(profile.data_dir, f".clisessionmanager_staging_{uuid.uuid4().hex[:8]}")
    os.makedirs(stage)
    written = []
    try:
        with zipfile.ZipFile(path) as zf:
            for f in manifest["files"]:
                rel = _safe_rel(f["path"])
                member = f.get("member") or ("data/" + rel)
                dest = os.path.join(stage, *rel.split("/"))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                h = hashlib.sha256()
                with zf.open(member) as src, open(dest, "wb") as out:
                    while True:
                        buf = src.read(CHUNK)
                        if not buf:
                            break
                        h.update(buf)
                        out.write(buf)
                if f.get("sha256") and h.hexdigest() != f["sha256"]:
                    raise ArchiveError(f"checksum mismatch for {rel} — archive is corrupted")
                if f.get("mtime"):
                    os.utime(dest, (f["mtime"], f["mtime"]))

        db = os.path.join(stage, "conversations", cid + ".db")
        if os.path.isfile(db) and not convdb.integrity_ok(db):
            raise ArchiveError("restored conversation database failed integrity check")

        # move the items (conversations/<id>.*, brain/<id>, ...) into place
        items = sorted({tuple(_safe_rel(f["path"]).split("/")[:item_depth(f["path"])]) for f in manifest["files"]})
        for item in items:
            src = os.path.join(stage, *item)
            dst = os.path.join(profile.data_dir, *item)
            if not os.path.lexists(src):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                if not overwrite:
                    raise ArchiveError(f"{os.path.relpath(dst, profile.data_dir)} already exists")
                if trash_dir:
                    tdst = os.path.join(trash_dir, *item)
                    os.makedirs(os.path.dirname(tdst), exist_ok=True)
                    shutil.move(dst, tdst)
                else:
                    remove_path(dst)
            if item[0] == "conversations" and item[-1].endswith(".db"):
                for suffix in ("-wal", "-shm", "-journal"):
                    if os.path.exists(dst + suffix):
                        remove_path(dst + suffix)     # stale companions would corrupt the snapshot
            os.replace(src, dst)
            written.append(dst)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return written


def _retry_writable(func, p, _exc):
    try:
        os.chmod(p, 0o666)
        func(p)
    except OSError:
        pass


def remove_path(p):
    if os.path.isdir(p) and not os.path.islink(p):
        if sys.version_info >= (3, 12):
            shutil.rmtree(p, onexc=_retry_writable)
        else:
            shutil.rmtree(p, onerror=_retry_writable)
    elif os.path.lexists(p):
        try:
            os.remove(p)
        except PermissionError:
            os.chmod(p, 0o666)
            os.remove(p)
    return not os.path.lexists(p)
