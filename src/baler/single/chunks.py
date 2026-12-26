"""
Compressed history chunks for single-node Baler: one blob holds one point's
samples for one time chunk (a week by default), as arrays that decode
straight into numpy. The idea is Haxall's (history in compressed blocks per
record, not a row per sample); the encoding here is Baler's own.

    blob = pack(ts_ms, values)        # ts_ms: int64 epoch ms, ascending, unique
    ts_ms, values = unpack(blob)      # values: float64 array, bool array or list

Layout: zlib( header | timestamps | values ). Header: magic b"BC", version 1,
ts mode, value mode, sample count (u32), first ts (i64).

Timestamps:  0 = regular (one i64 step), 1 = i32 deltas, 2 = i64 deltas.
Values:      0 = numbers as exact decimals: the smallest scale 10^d (d 0..6)
                 that round-trips every finite value bit-for-bit, as i64
                 deltas of value*10^d, byte-shuffled; NaN marks a null sample
                 (mask bitmap appended)
             1 = numbers as float64, byte-shuffled (when no scale is exact)
             2 = bools, bit-packed
             3 = anything else (strings, mixed kinds): JSON list
A sensor rounded to 3 places over a week of 15-minute samples packs to
about 1-2 bytes a sample; a regular timestamp column to nothing.
"""

from __future__ import annotations

import json
import struct
import zlib

import numpy as np

MAGIC = b"BC"
VERSION = 1
_HEAD = struct.Struct("<2sBBBIq")  # magic, version, ts mode, value mode, n, t0


def _shuffle(a: np.ndarray) -> bytes:
    """The k-th byte of every element together: similar high bytes compress."""
    a = np.ascontiguousarray(a)
    return a.view(np.uint8).reshape(-1, a.itemsize).T.tobytes()


def _unshuffle(buf: bytes, dtype, n: int) -> np.ndarray:
    size = np.dtype(dtype).itemsize
    return np.frombuffer(buf, dtype=np.uint8, count=n * size).reshape(size, n).T.copy().view(dtype).ravel()


def _exact_scale(v: np.ndarray) -> int | None:
    finite = v[np.isfinite(v)]
    if not len(finite):
        return 0
    if np.max(np.abs(finite)) >= 9e12:
        return None
    for d in range(7):
        k = 10.0 ** d
        if np.array_equal(np.round(finite * k) / k, finite):
            return d
    return None


def pack(ts_ms: np.ndarray, values, level: int = 1) -> bytes:
    ts_ms = np.asarray(ts_ms, dtype=np.int64)
    n = len(ts_ms)
    if n == 0:
        raise ValueError("empty chunk")
    # timestamps
    d = np.diff(ts_ms)
    if n == 1 or (len(d) and np.all(d == d[0])):
        ts_mode, ts_body = 0, struct.pack("<q", int(d[0]) if len(d) else 0)
    elif len(d) and d.min() >= -(2 ** 31) and d.max() < 2 ** 31:
        ts_mode, ts_body = 1, d.astype(np.int32).tobytes()
    else:
        ts_mode, ts_body = 2, d.astype(np.int64).tobytes()
    # values
    if isinstance(values, np.ndarray) and values.dtype == np.bool_:
        val_mode, val_body = 2, np.packbits(values).tobytes()
    elif isinstance(values, np.ndarray) and values.dtype.kind in "fiu":
        v = values.astype(np.float64)
        scale = _exact_scale(v)
        if scale is not None:
            nulls = np.isnan(v)
            iv = np.round(np.where(nulls, 0.0, v) * 10.0 ** scale).astype(np.int64)
            deltas = np.diff(iv, prepend=np.int64(0))
            val_mode = 0
            val_body = bytes([scale, 1 if nulls.any() else 0]) + _shuffle(deltas)
            if nulls.any():
                val_body += np.packbits(nulls).tobytes()
        else:
            val_mode, val_body = 1, _shuffle(v)
    else:
        val_mode, val_body = 3, json.dumps(list(values), separators=(",", ":"), default=str).encode()
    head = _HEAD.pack(MAGIC, VERSION, ts_mode, val_mode, n, int(ts_ms[0]))
    return zlib.compress(head + ts_body + val_body, level)


def unpack(blob: bytes):
    raw = zlib.decompress(blob)
    magic, version, ts_mode, val_mode, n, t0 = _HEAD.unpack_from(raw)
    if magic != MAGIC or version != VERSION:
        raise ValueError("not a history chunk")
    pos = _HEAD.size
    if ts_mode == 0:
        (step,) = struct.unpack_from("<q", raw, pos)
        pos += 8
        ts = t0 + step * np.arange(n, dtype=np.int64)
    else:
        dt = np.int32 if ts_mode == 1 else np.int64
        size = np.dtype(dt).itemsize * (n - 1)
        d = np.frombuffer(raw, dtype=dt, count=n - 1, offset=pos).astype(np.int64)
        pos += size
        ts = np.empty(n, dtype=np.int64)
        ts[0] = t0
        np.cumsum(d, out=ts[1:])
        ts[1:] += t0
    body = raw[pos:]
    if val_mode == 0:
        scale, has_nulls = body[0], body[1]
        iv = np.cumsum(_unshuffle(body[2:], np.int64, n))
        v = iv / 10.0 ** scale if scale else iv.astype(np.float64)
        if has_nulls:
            nulls = np.unpackbits(np.frombuffer(body[2 + 8 * n:], dtype=np.uint8), count=n).astype(bool)
            v[nulls] = np.nan
        return ts, v
    if val_mode == 1:
        return ts, _unshuffle(body, np.float64, n)
    if val_mode == 2:
        return ts, np.unpackbits(np.frombuffer(body, dtype=np.uint8), count=n).astype(bool)
    return ts, json.loads(body)
