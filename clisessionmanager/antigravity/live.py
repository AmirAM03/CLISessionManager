"""
Talking to a running IDE.

While the IDE runs, its main process owns the sidebar index in memory, so the
only reliable way to change what the GUI shows is to ask the language server —
exactly what the IDE's own UI does:

  LanguageServerService/LoadTrajectory          {cascadeId}  -> loads <id>.db|.pb from disk and
                                                                pushes its summary to the sidebar
  LanguageServerService/DeleteCascadeTrajectory {cascadeId}  -> the IDE's own "delete conversation"
  LanguageServerService/GetAllCascadeTrajectories            -> summaries of loaded conversations
  ExtensionServerService/SubscribeToUnifiedStateSyncTopic {topic:'trajectorySummaries'}
                                                             -> the sidebar exactly as displayed

Both servers speak Connect over plain HTTP on 127.0.0.1 and require the CSRF
token that the IDE passes on the language server's command line.
"""

import json
import os
import re
import struct
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import models, profiles, wire

LS_SERVICE = "exa.language_server_pb.LanguageServerService"
EXT_SERVICE = "exa.extension_server_pb.ExtensionServerService"
CREATE_NO_WINDOW = 0x08000000

_PS_SCRIPT = r"""
$ErrorActionPreference='SilentlyContinue'
$ls = @(Get-CimInstance Win32_Process -Filter "Name like 'language_server%'" | ForEach-Object { @{ pid = $_.ProcessId; cmd = $_.CommandLine } })
$ide = @(Get-Process | Where-Object { $_.Path -and (($_.ProcessName -like 'Antigravity*') -or ($_.ProcessName -eq 'agy')) } | ForEach-Object { @{ pid = $_.Id; name = $_.ProcessName + '.exe' } })
@{ ls = $ls; ide = $ide } | ConvertTo-Json -Depth 4 -Compress
"""


class LiveError(RuntimeError):
    pass


def _run(args, timeout=20):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW)


def _flag(cmd, name):
    m = re.search(r"--" + name + r"[ =]\"?([^\s\"]+)", cmd or "")
    return m.group(1) if m else None


def _listening_ports():
    ports = {}
    try:
        out = _run(["netstat", "-ano", "-p", "TCP"]).stdout
    except Exception:
        return ports
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].startswith("127.0.0.1:"):
            ports.setdefault(int(parts[4]), []).append(int(parts[1].rsplit(":", 1)[1]))
    return ports


@dataclass
class ProcessSnapshot:
    language_servers: list = field(default_factory=list)   # dicts: pid, cmd
    ide_processes: list = field(default_factory=list)      # dicts: pid, name


def snapshot_processes():
    if os.name != "nt":
        # an error here must surface: "cannot tell" is not "not running"
        snap = ProcessSnapshot()
        for pid, name, args in profiles.processes():
            if name.startswith("language_server"):
                snap.language_servers.append({"pid": pid, "cmd": args})
            elif name == "agy" or name.lower().startswith("antigravity"):
                snap.ide_processes.append({"pid": pid, "name": name + ".exe"})
        return snap
    try:
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_SCRIPT]).stdout.strip()
        data = json.loads(out) if out else {}
    except Exception:
        data = {}

    def as_list(x):
        if x is None:
            return []
        return x if isinstance(x, list) else [x]

    return ProcessSnapshot(as_list(data.get("ls")), as_list(data.get("ide")))


def open_workspace_ids(profile, snap):
    """--workspace_id of every window's language server (one per open workspace)."""
    out = set()
    for p in snap.language_servers:
        cmd = p.get("cmd") or ""
        if _flag(cmd, "app_data_dir") == profile.app_data_dir:
            wid = _flag(cmd, "workspace_id")
            if wid:
                out.add(wid.strip("_"))
    return out


def running_pids(profile, snap=None):
    snap = snap or snapshot_processes()
    names = {n.lower() for n in profile.process_names}
    return [p.get("pid") for p in snap.ide_processes if p.get("name", "").lower() in names]


def ide_running(profile, snap=None):
    return bool(running_pids(profile, snap))


# --- Connect protocol ------------------------------------------------------

def _post(port, service, method, body, token, timeout=60):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/{service}/{method}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-codeium-csrf-token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:400].decode("utf-8", "replace")
        raise LiveError(f"{method}: HTTP {e.code} {detail}") from None
    except (urllib.error.URLError, OSError) as e:
        raise LiveError(f"{method}: {e}") from None
    return json.loads(raw) if raw else {}


def _stream_first(port, service, method, body, token, timeout=15):
    payload = json.dumps(body).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/{service}/{method}",
        data=b"\x00" + struct.pack(">I", len(payload)) + payload,
        headers={"Content-Type": "application/connect+json", "Connect-Protocol-Version": "1",
                 "x-codeium-csrf-token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            head = r.read(5)
            if len(head) < 5:
                raise LiveError(f"{method}: empty stream")
            msg = json.loads(r.read(struct.unpack(">I", head[1:])[0]))
    except (urllib.error.URLError, OSError) as e:
        raise LiveError(f"{method}: {e}") from None
    if head[0] & 0x02 and "error" in msg:
        raise LiveError(f"{method}: {msg['error'].get('message')}")
    return msg


@dataclass
class LiveSession:
    pid: int
    port: int
    token: str
    ext_port: int = None
    ext_token: str = None

    def call(self, method, body=None, timeout=60):
        return _post(self.port, LS_SERVICE, method, body or {}, self.token, timeout)

    def load(self, cid):
        self.call("LoadTrajectory", {"cascadeId": cid}, timeout=120)

    def delete(self, cid):
        self.call("DeleteCascadeTrajectory", {"cascadeId": cid}, timeout=120)

    def loaded(self):
        return self.call("GetAllCascadeTrajectories").get("trajectorySummaries", {})

    def sidebar(self):
        """cid -> models.Summary, as currently held by the IDE (None if unavailable)."""
        if not self.ext_port or not self.ext_token:
            return None
        msg = _stream_first(self.ext_port, EXT_SERVICE, "SubscribeToUnifiedStateSyncTopic",
                            {"topic": "trajectorySummaries"}, self.ext_token)
        data = (msg.get("initialState") or {}).get("data") or {}
        out = {}
        for cid, row in data.items():
            try:
                out[cid] = models.Summary.parse(wire.b64d(row.get("value", "")))
            except Exception:
                out[cid] = models.Summary(raw=b"", title="<unreadable entry>")
        return out


def connect(profile, snap=None):
    """Find the IDE's main language server for *profile*. Returns LiveSession or None.

    agy embeds its language server and keeps the CSRF token in memory, so it has no
    reachable live API; only products with a separate language_server process do."""
    snap = snap or snapshot_processes()
    candidates = []
    for p in snap.language_servers:
        cmd = p.get("cmd") or ""
        if _flag(cmd, "app_data_dir") != profile.app_data_dir:
            continue
        token = _flag(cmd, "csrf_token")
        if not token:
            continue
        # The window-less "main" server (no --workspace_id) is the one bound to the
        # IDE's global state; prefer it.
        rank = 0 if "--workspace_id" not in cmd else 1
        candidates.append((rank, p["pid"], token, cmd))
    if not candidates:
        return None
    ports = _listening_ports()
    for _, pid, token, cmd in sorted(candidates):
        ext_port = _flag(cmd, "extension_server_port")
        ext_token = _flag(cmd, "extension_server_csrf_token")
        for port in sorted(ports.get(pid, [])):
            try:
                _post(port, LS_SERVICE, "GetAllCascadeTrajectories", {}, token, timeout=5)
            except LiveError:
                continue
            return LiveSession(pid, port, token, int(ext_port) if ext_port else None, ext_token)
    return None
