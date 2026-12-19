"""
Everything the web interface can do, independent of HTTP.

Reads (overview, sessions, details, discovery report, backups) are answered from a
per-tool cache of (manager, scan) that is rebuilt on demand. Anything that can take a
while or changes data runs as a background ``Job`` with progress and per-session
results; jobs that change data run one at a time.
"""

import glob
import hashlib
import os
import string
import threading
import time
import traceback
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone

from .. import __version__, base, discovery, registry
from ..antigravity import archive
from ..antigravity.models import uri_to_path
from ..antigravity.ops import OpError, Result, default_backup_root


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def state_dict(st):
    return {"key": st.key, "label": st.label, "style": st.style, "meaning": st.meaning, "fix": st.fix,
            "listed": st.listed}


def result_dict(r, p=None, title=""):
    return {"tool": p.key if p else None, "id": r.cid, "title": title, "ok": r.ok, "message": r.message,
            "details": [str(d) for d in r.details]}


# --- jobs ---------------------------------------------------------------------------

class Job:
    def __init__(self, kind, title, changes):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.changes = changes
        self.status = "queued"            # queued | running | done | failed
        self.created = time.time()
        self.finished = 0.0
        self.done = 0
        self.total = 0
        self.unit = ""                    # "bytes" | "" (items)
        self.text = ""
        self.results = []
        self.data = None                  # search hits, discovery document...
        self.error = ""
        self.tools = set()
        self._lock = threading.Lock()

    def progress(self, done=None, total=None, text=None, advance=0):
        with self._lock:
            if total is not None:
                self.total = total
            if done is not None:
                self.done = done
            self.done += advance
            if text is not None:
                self.text = text

    def add(self, result):
        with self._lock:
            self.results.append(result)

    def to_dict(self, full=True):
        with self._lock:
            ok = sum(1 for r in self.results if r["ok"])
            d = {"id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
                 "created": self.created, "finished": self.finished, "done": self.done, "total": self.total,
                 "unit": self.unit, "text": self.text, "error": self.error, "ok": ok,
                 "failed": len(self.results) - ok, "tools": sorted(self.tools)}
            if full:
                d["results"] = list(self.results)
                d["data"] = self.data
            return d


# --- the service ----------------------------------------------------------------------

class Service:
    MAX_JOBS = 50

    def __init__(self, backup_root=None):
        self.backup_root = backup_root or default_backup_root()
        self._cache = {}                   # tool key -> (mgr, convs)
        self._cache_lock = threading.RLock()
        self._tool_locks = {p.key: threading.Lock() for p in registry.PROVIDERS}
        self._change_lock = threading.Lock()
        self._jobs = OrderedDict()
        self._jobs_lock = threading.Lock()
        self._manifests = {}               # archive path -> (mtime, size, summary)

    # -- tools / cache ---------------------------------------------------------------
    @staticmethod
    def provider(key):
        try:
            return registry.get(key)
        except KeyError as e:
            raise ApiError(str(e), 404)

    def _detected(self, key):
        p = self.provider(key)
        if not p.detected():
            raise ApiError(f"{p.name} is not installed on this machine", 404)
        return p

    def state(self, p, refresh=False):
        with self._tool_locks[p.key]:
            if refresh or p.key not in self._cache:
                mgr = p.open(self.backup_root)
                self._cache[p.key] = (mgr, mgr.scan())
            return self._cache[p.key]

    def invalidate(self, keys=None):
        with self._cache_lock:
            for k in list(keys or self._cache):
                self._cache.pop(k, None)

    def set_backup_root(self, path):
        path = os.path.abspath(os.path.expanduser(path.strip()))
        if not path:
            raise ApiError("empty path")
        if os.path.exists(path) and not os.path.isdir(path):
            raise ApiError(f"{path} is a file")
        self.backup_root = path
        self.invalidate()

    # -- overview ------------------------------------------------------------------
    def tool_info(self, p, refresh=False):
        info = {"key": p.key, "name": p.name, "family": p.family, "aliases": list(p.aliases),
                "detected": p.detected(), "capabilities": sorted(p.capabilities),
                "backup_skip": list(p.backup_skip), "backup_note": p.backup_note, "revive_label": p.revive_label,
                "locations": [{"label": k, "path": v, "exists": os.path.exists(v)} for k, v in p.locations()],
                "states": [state_dict(s) for s in p.states],
                "flags": {k: state_dict(v) for k, v in p.flags.items()}}
        if not info["detected"]:
            return info
        mgr, convs = self.state(p, refresh)
        m = p.mode(mgr)
        counts = {}
        for s in convs:
            counts[s.status] = counts.get(s.status, 0) + 1
        info.update({
            "mode": {"key": m.key, "style": m.style, "text": m.text},
            "running": bool(mgr.running),
            "counts": counts,
            "flag_counts": {f: sum(1 for s in convs if f in s.flags) for f in p.flags},
            "total": len(convs),
            "size": sum(s.size for s in convs),
            "findings": [self._finding(f) for f in p.doctor(mgr, convs)],
        })
        return info

    @staticmethod
    def _finding(f):
        d = asdict(f)
        d["actions"] = [asdict(a) for a in f.actions]
        return d

    def overview(self, refresh=False):
        if refresh:
            self.invalidate()
        ps = registry.PROVIDERS
        with ThreadPoolExecutor(max_workers=len(ps)) as ex:
            tools = list(ex.map(lambda p: self.tool_info(p), ps))
        doc = discovery.load()
        return {"version": __version__, "backup_root": self.backup_root, "tools": tools,
                "discovery": self._discovery_summary(doc)}

    # -- sessions ------------------------------------------------------------------
    def conv_dict(self, p, n, s):
        ws = uri_to_path(s.workspace)
        return {"tool": p.key, "n": n, "id": s.id, "short": s.short, "title": s.title,
                "title_source": s.title_source, "status": s.status, "flags": sorted(s.flags),
                "store": s.store, "steps": s.step_count, "created": iso(s.created), "modified": iso(s.modified),
                "workspace": ws, "workspace_name": os.path.basename(ws.rstrip("\\/")) if ws else "",
                "size": s.size, "sizes": s.sizes, "parent_id": s.parent_id or None, "data_dir": s.data_dir,
                "in_live_sidebar": s.in_live_sidebar, "archived": s.archived, "pinned": s.pinned,
                "ops": sorted(p.session_ops(s)),
                "prompt_count": len(s.prompts),
                "prompt_text": " \n".join(e["text"] for e in s.prompts)[:4000]}

    def sessions(self, key, refresh=False):
        p = self._detected(key)
        mgr, convs = self.state(p, refresh)
        return {"tool": p.key, "sessions": [self.conv_dict(p, n, s) for n, s in enumerate(convs, 1)]}

    def find(self, p, cid):
        mgr, convs = self.state(p)
        for n, s in enumerate(convs, 1):
            if s.id == cid:
                return mgr, n, s
        raise ApiError(f"no session {cid} in {p.name} (refresh the list)", 404)

    def session(self, key, cid):
        p = self._detected(key)
        mgr, n, s = self.find(p, cid)
        d = self.conv_dict(p, n, s)
        d.pop("prompt_text")
        st = p.state(s.status)
        d["state"] = state_dict(st)
        d["fix"] = st.fix.replace("<id>", s.id)
        d["flag_info"] = [state_dict(p.flags[f]) for f in sorted(s.flags) if f in p.flags]
        rows, paths, backups = [], [], []
        for label, value in p.details(mgr, s):
            if label.startswith("path:"):
                paths.append({"kind": label[5:], "path": str(value)})
            elif label == "backups":
                backups = [self.archive_summary(x) for x in str(value).split("\n") if x]
            else:
                rows.append({"label": label, "value": str(value)})
        d["rows"] = rows
        d["paths"] = paths
        d["backups"] = backups
        d["prompts"] = [{"time": e.get("time"), "text": e["text"], "slash": bool(e.get("slash")),
                         "workspace": e.get("workspace") or ""} for e in s.prompts]
        d["elsewhere"] = [{"kind": loc["kind"], "path": loc["path"]}
                          for loc in discovery.copies(discovery.load()).get(s.id, [])
                          if os.path.normcase(loc["path"]) != os.path.normcase(s.data_dir or "")]
        return d

    # -- discovery -------------------------------------------------------------------
    def _known_ids(self):
        out = set()
        for p in registry.detected():
            out |= {s.id for s in self.state(p)[1] if s.store}
        return out

    def elsewhere(self, doc):
        """Sessions found by discovery that no installed tool has, grouped by location."""
        known = self._known_ids()
        groups = {}
        for loc in (doc or {}).get("locations", []):
            if loc["kind"] == "data" and loc["tool"]:
                continue                        # an installed tool's own folder
            for cid in loc["stores"]:
                if cid in known:
                    continue
                if loc["kind"] == "archive":
                    key = ("backups", os.path.dirname(loc["path"]))
                    label = os.path.basename(loc["path"])
                else:
                    key = ("stray copy", loc["path"])
                    label = cid
                g = groups.setdefault(key, {"tool": loc.get("tool") or loc.get("guess"), "ids": {}, "paths": {}})
                g["ids"].setdefault(cid, label)
                if loc["kind"] == "archive":
                    g["paths"].setdefault(cid, loc["path"])
        out = []
        for (kind, folder), g in sorted(groups.items(), key=lambda kv: -len(kv[1]["ids"])):
            ids = sorted(g["ids"])
            out.append({"kind": kind, "folder": folder, "tool": g["tool"], "origin_known": bool(g["tool"]),
                        "sessions": [{"id": c, "label": g["ids"][c]} for c in ids],
                        "paths": [g["paths"][c] for c in ids if c in g["paths"]]})
        return out

    def _discovery_summary(self, doc):
        if not doc:
            return None
        groups = self.elsewhere(doc)
        return {"scanned_at": doc.get("scanned_at"), "seconds": doc.get("seconds"),
                "folders": doc.get("folders_walked"), "roots": doc.get("roots", []),
                "missing": len({s["id"] for g in groups for s in g["sessions"]})}

    def discovery_report(self):
        doc = discovery.load()
        if not doc:
            return {"doc": None, "default_roots": discovery.default_roots()}
        data = [loc for loc in doc["locations"] if loc["kind"] == "data"]
        folders = {}
        for loc in doc["locations"]:
            if loc["kind"] == "archive":
                f = folders.setdefault(os.path.dirname(loc["path"]),
                                       {"kind": "backups", "path": os.path.dirname(loc["path"]),
                                        "tool": loc["tool"], "count": 0, "size": 0})
                f["count"] += 1
                f["size"] += loc.get("size", 0)
        locations = [{"kind": "data" if loc["tool"] else "stray copy", "path": loc["path"], "tool": loc["tool"],
                      "guess": loc.get("guess"), "count": len(loc["stores"]), "partial": len(loc["brain_only"])}
                     for loc in data] + list(folders.values())
        return {"summary": self._discovery_summary(doc), "locations": locations,
                "elsewhere": self.elsewhere(doc), "default_roots": discovery.default_roots(),
                "index": discovery.index_path()}

    # -- backups -------------------------------------------------------------------
    def archive_summary(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return {"path": path, "name": os.path.basename(path), "error": "missing"}
        cached = self._manifests.get(path)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
        d = {"path": path, "name": os.path.basename(path), "size": st.st_size,
             "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()}
        try:
            m = archive.open_manifest(path)
            c = m.get("conversation") or {}
            src = m.get("source") or {}
            d.update({"id": c.get("id"), "title": c.get("title") or "", "steps": c.get("step_count"),
                      "modified": c.get("modified"), "created_at": m.get("created_at"),
                      "source": src.get("profile"), "product": src.get("product"),
                      "format": m.get("format"), "files": len(m.get("files", [])),
                      "bytes": m.get("total_bytes"), "recordings": m.get("include_recordings")})
        except Exception as e:
            d["error"] = str(e)
        self._manifests[path] = (st.st_mtime, st.st_size, d)
        return d

    def backups(self):
        root = self.backup_root
        known = {}
        for p in registry.detected():
            for s in self.state(p)[1]:
                if s.store:
                    known.setdefault(s.id, []).append(p.key)
        out = []
        for path in sorted(glob.glob(os.path.join(root, "*", "*.agcm"))
                           + glob.glob(os.path.join(root, "*", "*_global_backup.zip"))):
            folder = os.path.basename(os.path.dirname(path))
            if folder.startswith("_"):
                continue
            d = dict(self.archive_summary(path))
            d["folder"] = folder
            d["present_in"] = known.get(d.get("id"), [])
            out.append(d)
        out.sort(key=lambda d: d.get("created_at") or d.get("mtime") or "", reverse=True)
        return {"root": root, "exists": os.path.isdir(root), "archives": out,
                "total": sum(d.get("size", 0) for d in out)}

    # -- file system helpers ---------------------------------------------------------
    @staticmethod
    def browse(path=None):
        """Folders and archives in *path*; with no path, the drives and home folder."""
        if not path:
            entries = [{"name": os.path.expanduser("~"), "path": os.path.expanduser("~"), "kind": "dir"}]
            if os.name == "nt":
                for letter in string.ascii_uppercase:
                    root = f"{letter}:\\"
                    if os.path.exists(root):
                        entries.append({"name": root, "path": root, "kind": "dir"})
            else:
                entries.append({"name": "/", "path": "/", "kind": "dir"})
            return {"path": "", "parent": None, "entries": entries}
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            raise ApiError(f"not a folder: {path}", 404)
        entries = []
        try:
            with os.scandir(path) as it:
                for e in it:
                    try:
                        if e.is_dir():
                            entries.append({"name": e.name, "path": e.path, "kind": "dir"})
                        elif e.name.endswith((archive.EXT, ".zip")):
                            entries.append({"name": e.name, "path": e.path, "kind": "archive",
                                            "size": e.stat().st_size})
                    except OSError:
                        continue
        except OSError as e:
            raise ApiError(str(e), 403)
        entries.sort(key=lambda e: (e["kind"] != "dir", e["name"].lower()))
        parent = os.path.dirname(path)
        return {"path": path, "parent": parent if parent != path else "", "entries": entries}

    @staticmethod
    def reveal(path):
        """Show *path* in the file manager."""
        if not path or not os.path.exists(path):
            raise ApiError(f"does not exist: {path}", 404)
        import subprocess
        if os.name == "nt":
            if os.path.isdir(path):
                os.startfile(path)
            else:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
        return {"ok": True}

    # -- jobs ------------------------------------------------------------------------
    def jobs(self):
        with self._jobs_lock:
            return [j.to_dict(full=False) for j in reversed(self._jobs.values())]

    def job(self, jid):
        with self._jobs_lock:
            j = self._jobs.get(jid)
        if not j:
            raise ApiError("no such job", 404)
        return j.to_dict()

    def _start(self, kind, title, fn, changes=True):
        j = Job(kind, title, changes)
        with self._jobs_lock:
            self._jobs[j.id] = j
            while len(self._jobs) > self.MAX_JOBS:
                old = next(iter(self._jobs))
                if self._jobs[old].status in ("queued", "running"):
                    break
                self._jobs.pop(old)

        def run():
            lock = self._change_lock if changes else None
            if lock:
                lock.acquire()
            j.status = "running"
            try:
                fn(j)
                j.status = "done"
            except ApiError as e:
                j.error, j.status = str(e), "failed"
            except Exception as e:
                j.error, j.status = f"{type(e).__name__}: {e}", "failed"
                traceback.print_exc()
            finally:
                j.finished = time.time()
                if changes:
                    self.invalidate(j.tools or None)
                if lock:
                    lock.release()

        threading.Thread(target=run, name=f"clisessionmanager-job-{j.id}", daemon=True).start()
        return j.to_dict()

    @staticmethod
    def _guarded(fn, p, s, title=""):
        try:
            r = fn()
        except (OpError, archive.ArchiveError, OSError) as e:
            r = Result(False, getattr(s, "id", str(s)), str(e))
        return result_dict(r, p, title or getattr(s, "title", ""))

    @staticmethod
    def _targets(mgr, ids):
        """Fresh sessions for *ids* (a job always works on a fresh scan)."""
        convs = {s.id: s for s in mgr.scan()}
        out, missing = [], []
        for cid in ids or []:
            (out if cid in convs else missing).append(convs.get(cid, cid))
        return out, missing

    @staticmethod
    def _require(p, capability):
        if capability not in p.capabilities:
            raise ApiError(f"{p.name} does not support {capability}")

    def _session_job(self, kind, verb, body, each, capability):
        p = self._detected(body.get("tool", ""))
        self._require(p, capability)
        ids = list(dict.fromkeys(body.get("ids") or []))
        if not ids:
            raise ApiError("no sessions selected")

        def fn(j):
            j.tools.add(p.key)
            mgr = p.open(self.backup_root)
            targets, missing = self._targets(mgr, ids)
            for cid in missing:
                j.add(result_dict(Result(False, cid, "not found (it may have changed; refresh)"), p))
            j.progress(total=len(targets))
            groups = (mgr.delete_groups(targets) if kind == "delete" and hasattr(mgr, "delete_groups")
                      else ((s, []) for s in targets))
            for s, covered in groups:
                j.progress(text=f"{verb} {s.title}")
                result = self._guarded(lambda: each(mgr, s), p, s)
                j.add(result)
                for child in covered:
                    if result["ok"]:
                        outcome = Result(True, child.id, "deleted with its parent", [f"included with {s.id}"])
                    else:
                        outcome = Result(False, child.id, "parent delete failed", [result["message"]])
                    j.add(result_dict(outcome, p, child.title))
                j.progress(advance=1 + len(covered))
            j.progress(text="")

        return self._start(kind, f"{verb} {len(ids)} {p.key} session(s)", fn)

    # -- operations ------------------------------------------------------------------
    def op_revive(self, body):
        return self._session_job("revive", "Reviving", body, lambda m, s: m.revive(s), base.REVIVE)

    def op_delete(self, body):
        backup_first = bool(body.get("backup_first"))
        return self._session_job("delete", "Deleting", body,
                                 lambda m, s: m.delete(s, backup_first=backup_first), base.DELETE)

    def op_purge_ghosts(self, body):
        return self._session_job("purge-ghosts", "Purging", body, lambda m, s: m.purge_ghost(s),
                                 base.PURGE_GHOSTS)

    def op_move(self, body):
        to = (body.get("to") or "").strip().strip('"')
        if not to:
            raise ApiError("choose the folder to move to")
        if not os.path.isdir(os.path.expanduser(to)):
            raise ApiError(f"not an existing folder: {to}")
        with_memory = bool(body.get("with_memory"))
        return self._session_job("move", "Moving", body, lambda m, s: m.move(s, to, with_memory=with_memory),
                                 base.MOVE)

    def op_retention(self, body):
        p = self._detected(body.get("tool", ""))
        self._require(p, base.RETENTION)
        try:
            days = int(body.get("days"))
        except (TypeError, ValueError):
            raise ApiError("days must be a whole number")
        if days < 1:
            raise ApiError("keep sessions for at least one day")

        def fn(j):
            j.tools.add(p.key)
            j.add(self._guarded(lambda: p.open(self.backup_root).set_retention(days), p, "-", p.name))

        return self._start("retention", f"Keeping {p.key} sessions for {days} days", fn)

    def op_backup(self, body):
        p = self._detected(body.get("tool", ""))
        self._require(p, base.BACKUP)
        ids = list(dict.fromkeys(body.get("ids") or []))
        every = bool(body.get("all"))
        if not ids and not every:
            raise ApiError("no sessions selected")
        no_rec = bool(body.get("no_recordings"))
        opts = dict(include_recordings=not no_rec, incremental=not body.get("full"),
                    level=1 if body.get("fast") else 6, stable_name=not body.get("versioned"))
        out_dir = (body.get("output") or "").strip() or None
        workers = max(1, min(8, int(body.get("jobs") or min(4, os.cpu_count() or 2))))

        def fn(j):
            j.tools.add(p.key)
            mgr = p.open(self.backup_root)
            if every:
                targets = [s for s in mgr.scan() if (s.store or s.size) and "backup" in p.session_ops(s)]
            else:
                targets, missing = self._targets(mgr, ids)
                for cid in missing:
                    j.add(result_dict(Result(False, cid, "not found (refresh)"), p))
            dest = out_dir or os.path.join(mgr.backup_root, p.key)
            j.unit = "bytes"
            j.progress(total=sum(s.size - (s.sizes.get("recordings", 0) if no_rec else 0) for s in targets) or 1,
                       text=f"{len(targets)} session(s) → {dest}")

            def one(s):
                return self._guarded(lambda: mgr.backup(s, out_dir=dest, progress=lambda n: j.progress(advance=n),
                                                        **opts), p, s)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(one, s): s for s in targets}
                for f in as_completed(futs):
                    j.add(f.result())
            j.progress(done=j.total, text=f"→ {dest}")

        title = f"Backing up {'all' if every else len(ids)} {p.key} session(s)"
        return self._start("backup", title, fn)

    def op_clean(self, body):
        keys = body.get("tools") or ([body["tool"]] if body.get("tool") else [p.key for p in registry.detected()])
        ps = [self._detected(k) for k in keys]

        def fn(j):
            j.progress(total=len(ps))
            for p in ps:
                if base.CLEAN not in p.capabilities:
                    continue
                j.tools.add(p.key)
                mgr = p.open(self.backup_root)
                r = self._guarded(mgr.clean_stale, p, "-", p.name)
                j.add(r)
                j.progress(advance=1)

        return self._start("clean", "Cleaning up " + ", ".join(keys), fn)

    @staticmethod
    def _expand(paths):
        out = []
        for path in paths:
            path = path.strip().strip('"')
            if os.path.isdir(path):
                out += sorted(os.path.join(path, f) for f in os.listdir(path) if f.endswith((archive.EXT, ".zip")))
            elif path:
                out.append(path)
        return out

    def op_restore(self, body):
        paths = self._expand(body.get("paths") or [])
        if not paths:
            raise ApiError("no archives found at the given paths")
        target = self._detected(body["tool"]) if body.get("tool") else None
        force, register = bool(body.get("force")), body.get("register", True) is not False
        skip_present = bool(body.get("skip_present", True))

        def fn(j):
            j.progress(total=len(paths))
            mgrs = {}
            present = {}
            for path in paths:
                j.progress(text=os.path.basename(path))
                p = target
                try:
                    m = archive.open_manifest(path)
                    if p is None:
                        p = registry.get((m.get("source") or {}).get("profile") or "ide")
                        if not p.detected():
                            raise ApiError(f"{p.name} (where this backup came from) is not installed; "
                                           "choose a tool to restore into")
                except (archive.ArchiveError, KeyError, OSError, ApiError) as e:
                    j.add(result_dict(Result(False, os.path.basename(path), str(e)), None))
                    j.progress(advance=1)
                    continue
                self._require(p, base.RESTORE)
                j.tools.add(p.key)
                if p.key not in mgrs:
                    mgrs[p.key] = p.open(self.backup_root)
                    present[p.key] = {s.id for s in mgrs[p.key].scan() if s.store}
                mgr = mgrs[p.key]
                cid = m["conversation"]["id"]
                title = m["conversation"].get("title") or ""
                if skip_present and not force and cid in present[p.key] and len(paths) > 1:
                    j.add(result_dict(Result(True, cid, "already present, skipped"), p, title))
                else:
                    j.add(self._guarded(lambda: mgr.restore(path, overwrite=force, register=register), p, cid,
                                        title))
                j.progress(advance=1)
            j.progress(text="")

        return self._start("restore", f"Restoring {len(paths)} archive(s)", fn)

    def op_import(self, body):
        p = self._detected(body.get("tool", ""))
        self._require(p, base.RESTORE)
        src = (body.get("dir") or "").strip().strip('"')
        ids = body.get("ids") or []
        if not os.path.isdir(src):
            raise ApiError(f"not a folder: {src}")
        if not ids:
            raise ApiError("no sessions selected")
        force = bool(body.get("force"))

        def fn(j):
            j.tools.add(p.key)
            mgr = p.open(self.backup_root)
            j.progress(total=len(ids))
            for cid in ids:
                j.progress(text=cid[:8])
                j.add(self._guarded(lambda: mgr.import_from_dir(src, cid, overwrite=force), p, cid))
                j.progress(advance=1)

        return self._start("import", f"Importing {len(ids)} session(s) into {p.key}", fn)

    def op_verify(self, body):
        paths = self._expand(body.get("paths") or [])
        if not paths:
            raise ApiError("no archives found at the given paths")

        def fn(j):
            j.progress(total=len(paths))
            for path in paths:
                name = os.path.basename(path)
                j.progress(text=name)
                try:
                    m = archive.open_manifest(path)
                    checked = 0
                    with zipfile.ZipFile(path) as zf:
                        for f in m["files"]:
                            if not f.get("sha256"):
                                continue
                            h = hashlib.sha256()
                            with zf.open(f.get("member") or "data/" + f["path"]) as src:
                                for buf in iter(lambda: src.read(archive.CHUNK), b""):
                                    h.update(buf)
                            if h.hexdigest() != f["sha256"]:
                                raise archive.ArchiveError(f"checksum mismatch: {f['path']}")
                            checked += 1
                    msg = f"{len(m['files'])} files, {checked} checksums verified"
                    j.add(result_dict(Result(True, m["conversation"]["id"], msg, [path]), None,
                                      m["conversation"].get("title", "")))
                except Exception as e:
                    j.add(result_dict(Result(False, name, str(e), [path]), None))
                j.progress(advance=1)

        return self._start("verify", f"Verifying {len(paths)} archive(s)", fn, changes=False)

    def op_discover(self, body):
        roots = [r.strip().strip('"') for r in body.get("roots") or [] if r.strip()]
        roots = roots or discovery.default_roots()
        if body.get("all_drives") and os.name == "nt":
            sysdrive = (os.environ.get("SystemDrive") or "C:") + "\\"
            roots = [sysdrive] + [r for r in roots if os.path.splitdrive(r)[0].upper() + "\\" != sysdrive.upper()]

        def fn(j):
            j.progress(text="searching " + ", ".join(roots))
            doc = discovery.scan(roots, progress=lambda d, n: j.progress(done=n, text=d))
            j.data = {"folders": doc["folders_walked"], "seconds": doc["seconds"],
                      "locations": len(doc["locations"])}

        return self._start("discover", "Searching the disks for sessions", fn, changes=False)

    def op_search(self, body):
        q = (body.get("query") or "").strip()
        if not q:
            raise ApiError("empty search")
        deep = bool(body.get("deep"))
        keys = body.get("tools") or [p.key for p in registry.detected()]
        ps = [self._detected(k) for k in keys]

        def fn(j):
            hits = []
            work = []
            for p in ps:
                if base.SEARCH in p.capabilities:
                    mgr, convs = self.state(p)
                    work += [(p, mgr, n, s) for n, s in enumerate(convs, 1)]
            j.progress(total=len(work))
            for p, mgr, n, s in work:
                j.progress(text=f"{p.key}: {s.title}")
                found = p.search(mgr, s, q, deep=deep)
                if found:
                    d = self.conv_dict(p, n, s)
                    d.pop("prompt_text")
                    d["hits"] = [{"where": w, "snippet": snip[:300]} for w, snip in found[:8]]
                    hits.append(d)
                j.progress(advance=1)
            j.data = {"query": q, "deep": deep, "hits": hits}
            j.progress(text=f"{len(hits)} session(s) match")

        return self._start("search", f"{'Deep search' if deep else 'Search'}: {q}", fn, changes=False)

    OPS = {"revive": op_revive, "delete": op_delete, "purge-ghosts": op_purge_ghosts, "backup": op_backup,
           "move": op_move, "retention": op_retention,
           "clean": op_clean, "restore": op_restore, "import": op_import, "verify": op_verify,
           "discover": op_discover, "search": op_search}

    def run_op(self, name, body):
        fn = self.OPS.get(name)
        if not fn:
            raise ApiError(f"unknown operation {name}", 404)
        return fn(self, body or {})
