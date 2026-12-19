"""
Minimal protobuf wire-format helpers.

AntiGravity persists everything as protobuf (often base64-wrapped). We never
need the full schemas at runtime: we read the handful of fields we care about
and otherwise carry raw bytes through untouched, so unknown/new fields written
by future IDE versions survive a round-trip.
"""

import base64
from datetime import datetime, timezone

WT_VARINT, WT_I64, WT_LEN, WT_I32 = 0, 1, 2, 5


def read_varint(data, pos):
    result = shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated varint")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def encode_varint(value):
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def iter_fields(data):
    """Yield (field_number, wire_type, value) for every top-level field.

    LEN values are returned as bytes, varints as int, fixed as raw bytes.
    """
    pos = 0
    n = len(data)
    while pos < n:
        tag, pos = read_varint(data, pos)
        field, wt = tag >> 3, tag & 7
        if field == 0:
            raise ValueError("field number 0")
        if wt == WT_VARINT:
            value, pos = read_varint(data, pos)
        elif wt == WT_LEN:
            length, pos = read_varint(data, pos)
            if pos + length > n:
                raise ValueError("truncated length-delimited field")
            value = data[pos:pos + length]
            pos += length
        elif wt == WT_I64:
            value = data[pos:pos + 8]
            pos += 8
        elif wt == WT_I32:
            value = data[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield field, wt, value


def first(data, field, default=None):
    for f, _, v in iter_fields(data):
        if f == field:
            return v
    return default


def all_of(data, field):
    return [v for f, _, v in iter_fields(data) if f == field]


def as_str(value, default=""):
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return default


# --- encoding -----------------------------------------------------------

def field_len(field, payload):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return encode_varint((field << 3) | WT_LEN) + encode_varint(len(payload)) + payload


def field_varint(field, value):
    return encode_varint((field << 3) | WT_VARINT) + encode_varint(int(value))


# --- google.protobuf.Timestamp -----------------------------------------

def decode_timestamp(data):
    if not data:
        return None
    seconds = nanos = 0
    for f, _, v in iter_fields(data):
        if f == 1:
            seconds = v
        elif f == 2:
            nanos = v
    return datetime.fromtimestamp(seconds + nanos / 1e9, tz=timezone.utc)


def encode_timestamp(dt):
    ts = dt.timestamp()
    seconds = int(ts)
    nanos = int(round((ts - seconds) * 1e9))
    out = field_varint(1, seconds)
    if nanos:
        out += field_varint(2, nanos)
    return out


# --- base64 -------------------------------------------------------------

def b64d(text):
    if isinstance(text, str):
        text = text.encode("ascii")
    return base64.b64decode(text)


def b64e(data):
    return base64.b64encode(data).decode("ascii")
