"""
Typed views over the protobuf messages AntiGravity uses for its conversation
index. Field numbers come from the descriptors embedded in the IDE language
server (exa.jetski_cortex_pb.CascadeTrajectorySummary et al.).
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

from . import wire

# exa.cortex_pb.CascadeRunStatus / CortexTrajectoryType
RUN_STATUS_IDLE = 1
TRAJECTORY_TYPE_CASCADE = 4


def uri_to_path(uri):
    if not uri:
        return ""
    if not uri.startswith("file:"):
        return uri
    p = unquote(urlparse(uri).path)
    if len(p) > 2 and p[0] == "/" and p[2] == ":":
        p = p[1:]
    return p.replace("/", "\\") if len(p) > 1 and p[1] == ":" else p


@dataclass
class Annotations:
    title: str = ""
    archived: bool = False
    starred: bool = False
    pinned: bool = False

    @classmethod
    def parse(cls, data):
        a = cls()
        if not data:
            return a
        for f, _, v in wire.iter_fields(data):
            if f == 1:
                a.title = wire.as_str(v)
            elif f == 4:
                a.archived = bool(v)
            elif f == 6:
                a.starred = bool(v)
            elif f == 12:
                a.pinned = bool(v)
        return a


@dataclass
class Summary:
    """exa.jetski_cortex_pb.CascadeTrajectorySummary (raw bytes kept verbatim)."""
    raw: bytes
    title: str = ""
    step_count: int = 0
    last_modified: datetime = None
    created: datetime = None
    last_user_input: datetime = None
    trajectory_id: str = ""
    workspaces: list = field(default_factory=list)
    annotations: Annotations = field(default_factory=Annotations)
    parent_id: str = ""

    @classmethod
    def parse(cls, raw):
        s = cls(raw=raw)
        for f, _, v in wire.iter_fields(raw):
            if f == 1:
                s.title = wire.as_str(v)
            elif f == 2:
                s.step_count = v
            elif f == 3:
                s.last_modified = wire.decode_timestamp(v)
            elif f == 4:
                s.trajectory_id = wire.as_str(v)
            elif f == 7:
                s.created = wire.decode_timestamp(v)
            elif f == 9:
                s.workspaces.append(wire.as_str(wire.first(v, 1, b"")))
            elif f == 10:
                s.last_user_input = wire.decode_timestamp(v)
            elif f == 15:
                s.annotations = Annotations.parse(v)
            elif f == 17:
                s.parent_id = wire.as_str(wire.first(v, 5, b""))
        return s

    @property
    def display_title(self):
        return self.annotations.title or self.title


def build_summary(meta):
    """Build a CascadeTrajectorySummary from a conversation database's own
    metadata (see convdb.read_meta). Used to register a conversation in the
    sidebar while the IDE is closed; the language server overwrites it with a
    fresh summary the first time the conversation is opened."""
    out = b""
    out += wire.field_len(1, meta.title or "Restored conversation")
    out += wire.field_varint(2, meta.step_count)
    if meta.last_modified:
        out += wire.field_len(3, wire.encode_timestamp(meta.last_modified))
    if meta.trajectory_id:
        out += wire.field_len(4, meta.trajectory_id)
    out += wire.field_varint(5, RUN_STATUS_IDLE)
    if meta.created:
        out += wire.field_len(7, wire.encode_timestamp(meta.created))
    for ws in meta.workspaces_raw:
        out += wire.field_len(9, ws)
    if meta.last_user_input:
        out += wire.field_len(10, wire.encode_timestamp(meta.last_user_input))
    if meta.last_user_input_step is not None:
        out += wire.field_varint(16, meta.last_user_input_step)
    if meta.metadata_raw:
        out += wire.field_len(17, meta.metadata_raw)
    out += wire.field_varint(22, meta.trajectory_type or TRAJECTORY_TYPE_CASCADE)
    return out


# --- exa.unified_state_sync_pb.Topic -----------------------------------

@dataclass
class TopicRow:
    key: str
    value: str          # base64 of the row's message
    etag: int = None


def parse_topic(data):
    """Topic { repeated DataEntry data = 1 } with DataEntry {key=1, Row value=2},
    Row {string value=1, int64 e_tag=2}. Returns an ordered dict key -> TopicRow."""
    rows = {}
    for f, _, entry in wire.iter_fields(data):
        if f != 1:
            continue
        key, row = "", b""
        for ef, _, ev in wire.iter_fields(entry):
            if ef == 1:
                key = wire.as_str(ev)
            elif ef == 2:
                row = ev
        value, etag = "", None
        for rf, _, rv in wire.iter_fields(row):
            if rf == 1:
                value = wire.as_str(rv)
            elif rf == 2:
                etag = rv
        rows[key] = TopicRow(key, value, etag)
    return rows


def encode_topic(rows):
    out = bytearray()
    for r in rows.values():
        row = wire.field_len(1, r.value)
        if r.etag is not None:
            row += wire.field_varint(2, r.etag)
        entry = wire.field_len(1, r.key) + wire.field_len(2, row)
        out += wire.field_len(1, entry)
    return bytes(out)


def now_utc():
    return datetime.now(timezone.utc)
