# SPDX-License-Identifier: BSD-3-Clause
"""SOF EQ IIR / FIR configuration blob packing, decoding and file I/O.

The blob layout follows the SOF Octave tools sof_eq_iir_blob_pack.m and
sof_eq_fir_blob_pack.m: an 8 byte control header (SOF_CTRL_CMD_BINARY tag
and size), the 32 byte ``struct sof_abi_hdr`` and the component data. The
same bytes are written as a UCM2 ``cset-tlv`` binary file and as a sof-ctl
text file of comma separated 32 bit words.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

SOF_CTRL_CMD_BINARY = 3
SOF_ABI_MAGIC = 0x00464F53
SOF_IPC4_ABI_MAGIC = 0x34464F53
SOF_ABI_MAJOR = 3
SOF_ABI_MINOR = 29
SOF_ABI_PATCH = 1

CTL_HEADER_BYTES = 8
ABI_HEADER_BYTES = 32

# IIR: size, channels_in_config, number_of_responses, reserved[4]
IIR_HEADER_WORDS = 7
# IIR response: num_sections, num_sections_in_series, reserved[4]
IIR_RESPONSE_HEADER_WORDS = 6
# IIR biquad: a2, a1, b2, b1, b0, shift, gain
IIR_SECTION_WORDS = 7
# FIR response: length, out_shift, reserved[4] as int16 words
FIR_RESPONSE_HEADER_WORDS = 10


class BlobError(ValueError):
    """Raised for a malformed or unsupported EQ blob."""


def sof_abi_version(major: int = SOF_ABI_MAJOR, minor: int = SOF_ABI_MINOR,
                    patch: int = SOF_ABI_PATCH) -> int:
    """Return the SOF ABI version word like the SOF_ABI_VER() macro."""
    return ((major & 0xFF) << 24) | ((minor & 0xFFF) << 12) | (patch & 0xFFF)


def abi_header(data_size: int, ipc_ver: int = 4, param_id: int = 0) -> bytes:
    """Return the control and ABI headers for ``data_size`` bytes of data.

    This matches the output of ``sof-ctl -g <size> -b`` (IPC3) and
    ``sof-ctl -i 4 -g <size> -p <param_id> -b`` (IPC4).
    """
    if ipc_ver == 3:
        magic = SOF_ABI_MAGIC
    elif ipc_ver == 4:
        magic = SOF_IPC4_ABI_MAGIC
    else:
        raise BlobError(f"Unsupported IPC version {ipc_ver}")
    if not 0 <= param_id <= 255:
        raise BlobError(f"param_id {param_id} is out of range")
    ctl = struct.pack("<II", SOF_CTRL_CMD_BINARY, ABI_HEADER_BYTES + data_size)
    abi = struct.pack("<IIII16x", magic, param_id, data_size, sof_abi_version())
    return ctl + abi


def pack_iir_blob(channels: int, num_responses: int, assign_response: Sequence[int],
                  coefficients: Sequence[int], ipc_ver: int = 4) -> bytes:
    """Pack an EQ IIR configuration like sof_eq_iir_blob_pack.m.

    ``coefficients`` is the concatenation of the per response vectors from
    :func:`sof_eq.quant.iir_blob_quant`.
    """
    if len(assign_response) != channels:
        raise BlobError("Channels # and response assign length must match")
    words = [0, channels, num_responses, 0, 0, 0, 0]
    words += [int(a) for a in assign_response]
    words += [int(c) for c in coefficients]
    words[0] = 4 * len(words)
    data = struct.pack(f"<{len(words)}i", *words)
    return abi_header(len(data), ipc_ver) + data


def pack_fir_blob(channels: int, num_responses: int, assign_response: Sequence[int],
                  coefficients: Sequence[int], ipc_ver: int = 4) -> bytes:
    """Pack an EQ FIR configuration like sof_eq_fir_blob_pack.m.

    ``coefficients`` is the concatenation of the per response vectors from
    :func:`sof_eq.quant.fir_blob_quant`.
    """
    if channels % 2:
        raise BlobError("Channels # must be even")
    if len(assign_response) != channels:
        raise BlobError("Channels # and response assign length must match")
    if (len(coefficients) - FIR_RESPONSE_HEADER_WORDS * num_responses) % 4:
        raise BlobError("Coefficient data vector length must be multiple of 4")
    # uint32_t size; uint16_t channels; uint16_t responses; uint32_t reserved[4]
    n16 = 12 + channels + len(coefficients)
    n16 += n16 % 2
    size = 2 * n16
    h16 = [size & 0xFFFF, size >> 16, channels, num_responses] + [0] * 8
    values = h16 + [int(a) for a in assign_response] + [int(c) for c in coefficients]
    values += [0] * (n16 - len(values))
    data = b"".join(struct.pack("<H" if i < 4 else "<h", v) for i, v in enumerate(values))
    return abi_header(len(data), ipc_ver) + data


def write_bin(path: str, blob: bytes) -> None:
    """Write ``blob`` as a UCM2 cset-tlv binary file."""
    _ensure_parent(path)
    with open(path, "wb") as fh:
        fh.write(blob)


def sofctl_text(blob: bytes) -> str:
    """Return ``blob`` as sof-ctl comma separated 32 bit unsigned words."""
    padded = blob + bytes((-len(blob)) % 4)
    words = struct.unpack(f"<{len(padded) // 4}I", padded)
    return ",".join(str(w) for w in words) + "\n"


def write_sofctl_txt(path: str, blob: bytes) -> None:
    """Write ``blob`` as a sof-ctl text file."""
    _ensure_parent(path)
    with open(path, "w", encoding="ascii") as fh:
        fh.write(sofctl_text(blob))


def read_blob_file(path: str) -> bytes:
    """Read a .bin blob or a sof-ctl .txt word list into bytes."""
    with open(path, "rb") as fh:
        raw = fh.read()
    text = raw.strip()
    if text and all(c in b"0123456789, \t\r\n" for c in text):
        words = [int(w) for w in text.replace(b"\n", b",").split(b",") if w.strip()]
        return struct.pack(f"<{len(words)}I", *[w & 0xFFFFFFFF for w in words])
    return raw


def _ensure_parent(path: str) -> None:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)


@dataclass
class IirSection:
    """One quantized biquad, coefficients in Q2.30, gain in Q2.14."""

    b: List[int]  # b0, b1, b2
    a: List[int]  # a1, a2 as in the transfer function (sign restored)
    shift: int
    gain: int

    def float_ba(self):
        """Return (b, a) float coefficient lists with a0 = 1."""
        b = [x / 2**30 for x in self.b]
        a = [1.0] + [x / 2**30 for x in self.a]
        return b, a


@dataclass
class IirResponse:
    """IIR response, ``num_sections_in_series`` per parallel branch."""

    sections: List[IirSection]
    num_sections_in_series: int


@dataclass
class FirResponse:
    """FIR response with Q1.15 taps and the output shift."""

    taps: List[int]
    out_shift: int

    def float_taps(self) -> List[float]:
        """Return the effective float taps including the output shift."""
        return [t / 2**15 * 2.0 ** (-self.out_shift) for t in self.taps]


@dataclass
class EqBlob:
    """Decoded EQ IIR or FIR configuration."""

    kind: str
    channels: int
    assign_response: List[int]
    responses: list = field(default_factory=list)
    abi_magic: Optional[int] = None
    abi_version: Optional[int] = None

    def response_for_channel(self, ch: int):
        """Return the response of channel ``ch``, None for bypass."""
        r = self.assign_response[ch]
        if r < 0:
            return None
        if r >= len(self.responses):
            raise BlobError(f"assign_response {r} exceeds {len(self.responses)} responses")
        return self.responses[r]


def _strip_headers(blob: bytes):
    magic = version = None
    off = 0
    if len(blob) >= CTL_HEADER_BYTES + ABI_HEADER_BYTES:
        tag, _size = struct.unpack_from("<II", blob, 0)
        m = struct.unpack_from("<I", blob, CTL_HEADER_BYTES)[0]
        if tag == SOF_CTRL_CMD_BINARY and m in (SOF_ABI_MAGIC, SOF_IPC4_ABI_MAGIC):
            off = CTL_HEADER_BYTES
    if len(blob) >= off + ABI_HEADER_BYTES:
        m = struct.unpack_from("<I", blob, off)[0]
        if m in (SOF_ABI_MAGIC, SOF_IPC4_ABI_MAGIC):
            magic, _t, size, version = struct.unpack_from("<IIII", blob, off)
            off += ABI_HEADER_BYTES
            return blob[off:off + size], magic, version
    return blob[off:], magic, version


def decode_iir_blob(blob: bytes) -> EqBlob:
    """Decode an EQ IIR blob, the inverse of :func:`pack_iir_blob`."""
    data, magic, version = _strip_headers(blob)
    n = len(data) // 4
    w = list(struct.unpack(f"<{n}i", data[:4 * n]))
    if n < IIR_HEADER_WORDS:
        raise BlobError("IIR blob is too short")
    channels, nresp = w[1], w[2]
    p = IIR_HEADER_WORDS
    assign = w[p:p + channels]
    p += channels
    responses = []
    for _ in range(nresp):
        nsec, nser = w[p], w[p + 1]
        if nsec > 0 and (nser < 1 or nser > nsec or nsec % nser):
            raise BlobError(f"Invalid num_sections {nsec}, in series {nser}")
        p += IIR_RESPONSE_HEADER_WORDS
        secs = []
        for _s in range(nsec):
            a2, a1, b2, b1, b0, shift, gain = w[p:p + IIR_SECTION_WORDS]
            secs.append(IirSection(b=[b0, b1, b2], a=[-a1, -a2], shift=shift, gain=gain))
            p += IIR_SECTION_WORDS
        responses.append(IirResponse(secs, nser))
    return EqBlob("iir", channels, assign, responses, magic, version)


def decode_fir_blob(blob: bytes) -> EqBlob:
    """Decode an EQ FIR blob, the inverse of :func:`pack_fir_blob`."""
    data, magic, version = _strip_headers(blob)
    n = len(data) // 2
    h = list(struct.unpack(f"<{n}h", data[:2 * n]))
    if n < 12:
        raise BlobError("FIR blob is too short")
    channels, nresp = h[2] & 0xFFFF, h[3] & 0xFFFF
    p = 12
    assign = h[p:p + channels]
    p += channels
    responses = []
    for _ in range(nresp):
        length, shift = h[p], h[p + 1]
        p += FIR_RESPONSE_HEADER_WORDS
        responses.append(FirResponse(h[p:p + length], shift))
        p += length
    return EqBlob("fir", channels, assign, responses, magic, version)
