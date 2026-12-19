"""
Per-conversation traces the Antigravity CLI (agy) keeps outside a conversation's own
files, and its presence locks.

  history.jsonl                     every prompt / slash command typed, with conversationId
                                    (the only trace left of sessions that were never saved)
  cache/last_conversations.json     workspace folder -> last conversation (``agy -c``)
  cache/conversation_metadata.json  {"conversations": {id: {"is_internal": true, ...}}}
                                    is_internal marks sub-agent conversations that agy
                                    deliberately keeps out of /resume
  presence/<id>.lock                created for every session; locked (LockFileEx / flock) while an
                                    agy process has that conversation open

agy reads these while it runs, so they are only rewritten while no agy process exists.
"""

import json
import os

from . import profiles

LAST_CONVERSATIONS = os.path.join("cache", "last_conversations.json")
CONV_METADATA = os.path.join("cache", "conversation_metadata.json")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_atomic(path, text):
    tmp = path + ".clisessionmanager.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# --- reading ------------------------------------------------------------------

def history(profile):
    """cid -> list of {"text", "time", "workspace", "slash"} in typing order."""
    out = {}
    try:
        fh = open(profile.history_file, encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            cid = d.get("conversationId") if isinstance(d, dict) else None
            if not cid:
                continue
            out.setdefault(cid, []).append({
                "text": d.get("display", ""),
                "time": d.get("timestamp"),
                "workspace": d.get("workspace", ""),
                "slash": d.get("type") == "slash_command",
            })
    return out


def first_prompt(entries):
    for e in entries or []:
        if not e["slash"] and e["text"].strip():
            t = " ".join(e["text"].split())
            return (t[:77] + "...") if len(t) > 80 else t
    cmds = []
    for e in entries or []:
        c = e["text"].split()[0] if e["text"].split() else ""
        if c and c not in cmds:
            cmds.append(c)
    return f"(commands only: {' '.join(cmds)})" if cmds else ""


def metadata(profile):
    d = _load_json(os.path.join(profile.data_dir, CONV_METADATA))
    convs = d.get("conversations") if isinstance(d, dict) else None
    return convs if isinstance(convs, dict) else {}


def last_conversations(profile):
    d = _load_json(os.path.join(profile.data_dir, LAST_CONVERSATIONS))
    return d if isinstance(d, dict) else {}


def annotation_title(profile, cid):
    """agy writes text-format annotations: title:"..." """
    path = os.path.join(profile.annotations_dir, cid + ".pbtxt")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("title:"):
                    v = line[len("title:"):].strip()
                    try:
                        return json.loads(v) if v.startswith('"') else v
                    except ValueError:
                        return v.strip('"')
    except OSError:
        pass
    return ""


def presence_ids(profile):
    try:
        return {n[:-5] for n in os.listdir(profile.presence_dir) if n.endswith(".lock")}
    except OSError:
        return set()


def is_held(lock_path):
    """True while a running agy process holds this presence lock."""
    if not os.path.isfile(lock_path):
        return False
    if os.name != "nt":
        return bool(profiles.holders(lock_path))
    import msvcrt
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return True             # sharing violation: open in another process
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def active_ids(profile):
    return {cid for cid in presence_ids(profile)
            if is_held(os.path.join(profile.presence_dir, cid + ".lock"))}


def refs(profile):
    """cid -> places in agy's shared files that mention it (not its own files)."""
    out = {}
    for cid in history(profile):
        out.setdefault(cid, []).append("history.jsonl")
    for cid in last_conversations(profile).values():
        if isinstance(cid, str):
            out.setdefault(cid, []).append(LAST_CONVERSATIONS)
    for cid in metadata(profile):
        out.setdefault(cid, []).append(CONV_METADATA)
    return out


# --- cleaning (agy must not be running) -------------------------------------------

def purge(profile, ids):
    """Remove every mention of *ids* from agy's shared files. Returns items removed."""
    ids = set(ids)
    n = 0
    hist = profile.history_file
    if os.path.isfile(hist):
        with open(hist, encoding="utf-8") as fh:
            lines = fh.readlines()
        kept = []
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                kept.append(line)
                continue
            if isinstance(d, dict) and d.get("conversationId") in ids:
                n += 1
            else:
                kept.append(line)
        if len(kept) != len(lines):
            _write_atomic(hist, "".join(kept))

    path = os.path.join(profile.data_dir, LAST_CONVERSATIONS)
    d = _load_json(path)
    if isinstance(d, dict) and ids & set(v for v in d.values() if isinstance(v, str)):
        kept = {k: v for k, v in d.items() if v not in ids}
        n += len(d) - len(kept)
        _write_atomic(path, json.dumps(kept, indent=2))

    path = os.path.join(profile.data_dir, CONV_METADATA)
    d = _load_json(path)
    convs = d.get("conversations") if isinstance(d, dict) else None
    if isinstance(convs, dict) and ids & set(convs):
        for cid in ids & set(convs):
            del convs[cid]
            n += 1
        _write_atomic(path, json.dumps(d, indent=2))
    return n
