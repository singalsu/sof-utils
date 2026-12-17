# SPDX-License-Identifier: BSD-3-Clause
"""Minimal RIFF WAVE encoding and decoding for the measurement signals."""

from __future__ import annotations

import struct

import numpy as np

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE


def encode_wav(x: np.ndarray, fs: int, bits: int = 16) -> bytes:
    """Encode ``x`` (samples x channels, full scale +/- 1.0) as an integer
    PCM WAV file. Samples are rounded and saturated."""
    x = np.atleast_2d(np.asarray(x, dtype=float).T).T
    nch = x.shape[1]
    scale = 2.0 ** (bits - 1)
    q = np.clip(np.floor(x * scale + 0.5), -scale, scale - 1).astype(np.int64)
    if bits == 16:
        data = q.astype("<i2").tobytes()
    elif bits == 32:
        data = q.astype("<i4").tobytes()
    elif bits == 24:
        b = q.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3]
        data = b.tobytes()
    else:
        raise ValueError(f"Unsupported bits {bits}")
    block = nch * bits // 8
    fmt = struct.pack("<HHIIHH", WAVE_FORMAT_PCM, nch, fs, fs * block, block, bits)
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


def decode_wav(buf: bytes):
    """Decode a PCM or float WAV file. Returns (samples x channels float
    array in +/- 1.0, sample rate)."""
    if len(buf) < 12 or buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        raise ValueError("Not a RIFF WAVE file")
    pos = 12
    fmt = None
    while pos + 8 <= len(buf):
        cid = buf[pos:pos + 4]
        size = struct.unpack_from("<I", buf, pos + 4)[0]
        body = pos + 8
        if cid == b"fmt ":
            fmt = struct.unpack_from("<HHIIHH", buf, body)
            if fmt[0] == WAVE_FORMAT_EXTENSIBLE and size >= 40:
                sub = struct.unpack_from("<H", buf, body + 24)[0]
                fmt = (sub,) + fmt[1:]
        elif cid == b"data":
            if fmt is None:
                raise ValueError("WAV data before fmt chunk")
            end = min(body + size, len(buf))
            return _samples(buf[body:end], fmt), fmt[2]
        pos = body + size + (size & 1)
    raise ValueError("No data chunk in WAV file")


def _samples(data: bytes, fmt) -> np.ndarray:
    tag, nch, _fs, _rate, block, bits = fmt
    width = bits // 8
    if tag == WAVE_FORMAT_PCM and (bits, block) in ((24, 4 * nch), (32, 3 * nch)):
        # 24 bits in a 32-bit container, the low three bytes. arecord
        # writes S24_LE with 32 bits per sample and a 3-byte block align.
        n = len(data) // (4 * nch)
        v = np.frombuffer(data[:n * 4 * nch], dtype="<u4") & 0xFFFFFF
        x = np.where(v >= 1 << 23, v.astype(np.int64) - (1 << 24), v) / 2.0**23
        return x.reshape(n, nch)
    n = len(data) // (width * nch)
    data = data[:n * width * nch]
    if tag == WAVE_FORMAT_IEEE_FLOAT and bits == 32:
        x = np.frombuffer(data, dtype="<f4").astype(float)
    elif tag == WAVE_FORMAT_PCM and bits == 16:
        x = np.frombuffer(data, dtype="<i2") / 2.0**15
    elif tag == WAVE_FORMAT_PCM and bits == 32:
        x = np.frombuffer(data, dtype="<i4") / 2.0**31
    elif tag == WAVE_FORMAT_PCM and bits == 24:
        b = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        x = np.where(v >= 1 << 23, v - (1 << 24), v) / 2.0**23
    else:
        raise ValueError(f"Unsupported WAV format {tag} with {bits} bits")
    return x.reshape(n, nch)
