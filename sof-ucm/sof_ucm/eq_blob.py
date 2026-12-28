# SPDX-License-Identifier: BSD-3-Clause
"""Decode SOF EQ IIR / EQ FIR configuration blobs and compute channel responses.

The decoding mirrors the SOF Octave tools ``sof_eq_iir_blob_decode.m`` and
``sof_eq_fir_blob_decode.m``. The IIR response additionally follows the
firmware ``iir_df1()`` handling of parallel biquad branches: groups of
``num_sections_in_series`` biquads are cascaded and the group outputs summed.

Accepted blob containers:

* binary UCM2 ``cset-tlv`` blobs (``[tag, size]`` + SOF ABI header + payload),
* sof-ctl CSV text (the same words as decimal comma separated values),
* either of the above without the TLV words or without the ABI header.
"""

from __future__ import annotations

import cmath
import math
import re
import shlex
import struct
from dataclasses import dataclass, field
from typing import FrozenSet, List, Optional, Sequence, Tuple

SOF_ABI_MAGIC = 0x34464F53          # "SOF4", IPC4
SOF_IPC3_ABI_MAGIC = 0x00464F53     # "SOF\0", IPC3
SOF_ABI_HDR_WORDS = 8                # magic, type, size, abi, reserved[4]

IIR_BLOB_HDR_WORDS = 7               # size, channels, responses, reserved[4]
IIR_RESP_HDR_WORDS = 6               # num_sections, in_series, reserved[4]
IIR_SECTION_WORDS = 7                # a2, a1, b2, b1, b0, shift, gain

FIR_BLOB_HDR_HALFWORDS = 12          # size (2), channels, responses, reserved[8]
FIR_RESP_HDR_HALFWORDS = 10          # length, out_shift, reserved[8]

EQ_KIND_IIR = "iir"
EQ_KIND_FIR = "fir"


class EqBlobError(ValueError):
    """Raised when a blob cannot be decoded as the requested EQ type."""


@dataclass
class Biquad:
    """One decoded IIR biquad: b = [b0, b1, b2], a = [1, a1, a2] (float)."""
    b: List[float]
    a: List[float]


@dataclass
class EqResponse:
    """One decoded EQ response (filter) from a blob.

    For IIR, ``biquads`` holds the sections and ``in_series`` the number of
    cascaded biquads per parallel branch (equal to ``len(biquads)`` for a
    plain cascade). For FIR, ``b`` holds the taps. An IIR response with no
    sections is a pass-through.
    """
    index: int
    biquads: List[Biquad] = field(default_factory=list)
    in_series: int = 0
    b: List[float] = field(default_factory=list)

    @property
    def is_pass(self) -> bool:
        return not self.biquads and not self.b

    def describe(self, kind: str) -> str:
        if kind == EQ_KIND_FIR:
            return f"{len(self.b)} taps"
        n = len(self.biquads)
        if n == 0:
            return "pass-through"
        if self.in_series and self.in_series < n:
            return f"{n} biquads, {n // self.in_series} parallel x {self.in_series}"
        return f"{n} biquads"


@dataclass
class EqBlob:
    """Decoded EQ blob with per-channel response assignment.

    ``assign_response[ch]`` is the response index for channel ``ch`` or a
    negative value for bypass.
    """
    kind: str
    size: int
    channels_in_config: int
    assign_response: List[int]
    responses: List[EqResponse]

    def response_for_channel(self, ch: int) -> Optional[EqResponse]:
        """Return the response used by a channel, or None for bypass."""
        if not self.assign_response:
            return None
        idx = self.assign_response[min(ch, len(self.assign_response) - 1)]
        if idx < 0 or idx >= len(self.responses):
            return None
        return self.responses[idx]


# ---------------------------------------------------------------------------
# Container handling
# ---------------------------------------------------------------------------

def _s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


def _s16(v: int) -> int:
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def words_from_data(data: bytes) -> List[int]:
    """Convert blob file content to unsigned 32-bit words.

    Text content (sof-ctl CSV, possibly with its saved ``hdr:`` and status
    lines) is parsed as comma separated integers, anything else as
    little-endian binary words. Text is ASCII without control characters
    other than whitespace.
    """
    text: Optional[str] = None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        text = None
    if text is not None and not re.search(r"[\x00-\x08\x0e-\x1f\x7f]", text):
        csv_lines = [ln for ln in text.splitlines() if re.fullmatch(r"\s*-?\d[\d,\s\-]*", ln)]
        if csv_lines:
            words: List[int] = []
            for ln in csv_lines:
                for tok in ln.replace(",", " ").split():
                    words.append(int(tok, 0) & 0xFFFFFFFF)
            return words
    n = len(data) // 4
    return list(struct.unpack(f"<{n}I", data[: n * 4]))


def payload_words(words: Sequence[int]) -> List[int]:
    """Strip the SOF ABI header and the TLV words before it, return the payload.

    The ABI header is located by its IPC3 or IPC4 magic within the first
    few words, the optional TLV tag and size words come before it. If no
    magic is found the words are assumed to be a bare payload: SOF bytes
    control data always has the ABI header after the TLV words.
    """
    for i in range(min(4, len(words))):
        if words[i] in (SOF_ABI_MAGIC, SOF_IPC3_ABI_MAGIC):
            if len(words) < i + SOF_ABI_HDR_WORDS:
                raise EqBlobError("truncated SOF ABI header")
            nbytes = words[i + 2]
            start = i + SOF_ABI_HDR_WORDS
            end = start + (nbytes + 3) // 4
            if end > len(words):
                raise EqBlobError(f"ABI header size {nbytes} exceeds blob length")
            return list(words[start:end])
    return list(words)


# Multiband DRC in control names and blob paths, e.g. "MBDRC bytes" or
# "multiband_drc/default.bin"
_MBDRC_RE = re.compile(r"(?:MB|MULTIBAND[ _-]?)DRC(?![A-Z])")


def name_tags(name: str) -> FrozenSet[str]:
    """Return the ``IIR`` / ``FIR`` / ``DRC`` / ``MBDRC`` / ``TDFB`` type tags in a name.

    A tag counts only when no letter follows it, so ``EQFIR`` and
    ``EQIIR1.0`` match but ``firmware`` or ``first`` of a path do not.
    A multiband DRC name gives the ``MBDRC`` tag and not ``DRC``.
    """
    up = name.upper()
    tags = set()
    if _MBDRC_RE.search(up):
        tags.add("MBDRC")
        up = _MBDRC_RE.sub(" ", up)
    tags.update(t for t in ("IIR", "FIR", "DRC", "TDFB") if re.search(t + r"(?![A-Z])", up))
    return frozenset(tags)


def parse_cset_tlv_arg(arg: str) -> Optional[Tuple[str, str]]:
    """Return ``(control_name, blob_path)`` of a UCM ``cset-tlv`` argument.

    The control is given by a quoted name or an element selector such as
    ``iface=MIXER,name='EQIIR1.0 eqiir_coef_1'``, followed by the blob path.
    """
    try:
        tokens = shlex.split(arg)
    except ValueError:
        return None
    if len(tokens) != 2:
        return None
    sel, path = tokens
    m = re.search(r"(?:^|,)name=(.*?)(?:,\w+=.*)?$", sel)
    ctl = (m.group(1) if m else sel).strip("'\"")
    return ctl, path


def detect_kind(payload: Sequence[int], name_hint: str = "") -> Optional[str]:
    """Guess whether a payload is an EQ IIR or EQ FIR configuration.

    A control or file name containing ``IIR`` / ``FIR`` wins. Otherwise the
    second word is used: the IIR blob has the channel count there, the FIR
    blob packs the 16-bit channel and response counts into it. A FIR blob
    with only bypass channels has zero responses and looks like an IIR
    channel count, so the size in the first word must also fit the IIR
    header and assign_response array.
    """
    up = name_tags(name_hint)
    has_iir = "IIR" in up
    has_fir = "FIR" in up
    if has_iir != has_fir:
        return EQ_KIND_IIR if has_iir else EQ_KIND_FIR
    if len(payload) < 3:
        return None
    w1 = payload[1]
    if w1 >> 16:
        return EQ_KIND_FIR
    if 0 < w1 <= 64:
        if payload[0] < 4 * (IIR_BLOB_HDR_WORDS + w1):
            return EQ_KIND_FIR
        return EQ_KIND_IIR
    return None


# ---------------------------------------------------------------------------
# Decoders
# ---------------------------------------------------------------------------

def biquad_from_words(words: Sequence[int], what: str = "biquad") -> Biquad:
    """Decode a ``struct sof_eq_iir_biquad`` (a2, a1, b2, b1, b0, shift, gain).

    The coefficients are Q2.30 with the output shift and the Q2.14 gain
    folded into the numerator, as the firmware applies them.
    """
    if len(words) < IIR_SECTION_WORDS:
        raise EqBlobError(f"{what} truncated")
    a2, a1, b2, b1, b0, shift, gain = (_s32(v) for v in words[:IIR_SECTION_WORDS])
    try:
        scale = 2.0 ** (-shift) * (gain / 2.0 ** 14) / 2.0 ** 30
    except OverflowError:
        raise EqBlobError(f"{what} has an invalid shift {shift}") from None
    return Biquad(
        b=[b0 * scale, b1 * scale, b2 * scale],
        a=[1.0, -a1 / 2.0 ** 30, -a2 / 2.0 ** 30],
    )


def decode_iir(payload: Sequence[int]) -> EqBlob:
    """Decode a ``struct sof_eq_iir_config`` payload (32-bit words)."""
    p = list(payload)
    if len(p) < IIR_BLOB_HDR_WORDS:
        raise EqBlobError("IIR blob too short")
    size, channels, nresp = p[0], p[1], p[2]
    if channels > 64 or nresp > 64:
        raise EqBlobError(f"implausible IIR header: channels={channels} responses={nresp}")
    j = IIR_BLOB_HDR_WORDS
    if len(p) < j + channels:
        raise EqBlobError("IIR blob truncated in assign_response")
    assign = [_s32(v) for v in p[j:j + channels]]
    j += channels
    responses: List[EqResponse] = []
    for r in range(nresp):
        if len(p) < j + IIR_RESP_HDR_WORDS:
            raise EqBlobError(f"IIR response {r} header truncated")
        nsec, nseries = p[j], p[j + 1]
        k = j + IIR_RESP_HDR_WORDS
        if len(p) < k + nsec * IIR_SECTION_WORDS:
            raise EqBlobError(f"IIR response {r} sections truncated")
        biquads: List[Biquad] = []
        for _ in range(nsec):
            biquads.append(biquad_from_words(p[k:k + IIR_SECTION_WORDS], f"IIR response {r}"))
            k += IIR_SECTION_WORDS
        # The firmware iir_delay_size_df1() rejects a series count that
        # does not split the sections evenly into parallel branches
        if nsec and (not nseries or nseries > nsec or nsec % nseries):
            raise EqBlobError(f"IIR response {r}: {nsec} sections do not split into branches "
                              f"of {nseries} in series")
        responses.append(EqResponse(index=r, biquads=biquads, in_series=nseries))
        j = k
    _check_assign(assign, len(responses), "IIR")
    return EqBlob(EQ_KIND_IIR, size, channels, assign, responses)


def _check_assign(assign: Sequence[int], nresp: int, kind: str) -> None:
    """Reject a channel assigned to a response the blob does not have, as
    the firmware does; a negative value is a bypass."""
    for ch, idx in enumerate(assign):
        if idx >= nresp:
            raise EqBlobError(f"{kind} channel {ch} uses response {idx}, the blob has {nresp}")


def decode_fir(payload: Sequence[int]) -> EqBlob:
    """Decode a ``struct sof_eq_fir_config`` payload (16-bit halfwords)."""
    h: List[int] = []
    for w in payload:
        h.append(_s16(w & 0xFFFF))
        h.append(_s16(w >> 16))
    if len(h) < FIR_BLOB_HDR_HALFWORDS:
        raise EqBlobError("FIR blob too short")
    size = (h[0] & 0xFFFF) + 65536 * (h[1] & 0xFFFF)
    channels, nresp = h[2], h[3]
    if not 0 <= channels <= 64 or not 0 <= nresp <= 64:
        raise EqBlobError(f"implausible FIR header: channels={channels} responses={nresp}")
    j = FIR_BLOB_HDR_HALFWORDS
    if len(h) < j + channels:
        raise EqBlobError("FIR blob truncated in assign_response")
    assign = h[j:j + channels]
    j += channels
    responses: List[EqResponse] = []
    for r in range(nresp):
        if len(h) < j + FIR_RESP_HDR_HALFWORDS:
            raise EqBlobError(f"FIR response {r} header truncated")
        length, out_shift = h[j], h[j + 1]
        k = j + FIR_RESP_HDR_HALFWORDS
        if length < 0 or len(h) < k + length:
            raise EqBlobError(f"FIR response {r} coefficients truncated")
        try:
            scale = 2.0 ** (-out_shift) / 32768.0
        except OverflowError:
            raise EqBlobError(f"FIR response {r} has an invalid shift {out_shift}") from None
        responses.append(EqResponse(index=r, b=[c * scale for c in h[k:k + length]]))
        j = k + length
    _check_assign(assign, len(responses), "FIR")
    return EqBlob(EQ_KIND_FIR, size, channels, assign, responses)


def decode_eq_blob(data: bytes, name_hint: str = "", kind: Optional[str] = None) -> EqBlob:
    """Decode EQ blob file content (binary or sof-ctl CSV).

    ``kind`` forces ``"iir"`` or ``"fir"``; otherwise it is detected from
    ``name_hint`` and the payload header.
    """
    payload = payload_words(words_from_data(data))
    k = kind or detect_kind(payload, name_hint)
    if k == EQ_KIND_IIR:
        return decode_iir(payload)
    if k == EQ_KIND_FIR:
        return decode_fir(payload)
    raise EqBlobError("cannot tell whether the blob is EQ IIR or EQ FIR")


# ---------------------------------------------------------------------------
# Frequency responses
# ---------------------------------------------------------------------------

def log_freqs(fs: float, n: int = 300, f_min: float = 10.0) -> List[float]:
    """Return ``n`` log spaced frequencies from ``f_min`` to just below fs/2."""
    f_max = fs / 2.0 * 0.999
    if n < 2:
        return [f_max]
    r = math.log(f_max / f_min)
    return [f_min * math.exp(r * i / (n - 1)) for i in range(n)]


def _poly_at(c: Sequence[float], zinv: complex) -> complex:
    acc = 0j
    for v in reversed(c):
        acc = acc * zinv + v
    return acc


def biquad_at(bq: Biquad, zinv: complex) -> complex:
    """Complex response of a biquad at ``zinv`` = exp(-j*2*pi*f/fs)."""
    return _poly_at(bq.b, zinv) / _poly_at(bq.a, zinv)


def response_at(resp: Optional[EqResponse], freqs: Sequence[float], fs: float) -> List[complex]:
    """Complex frequency response of a decoded response (None = bypass)."""
    out: List[complex] = []
    for f in freqs:
        zinv = cmath.exp(-2j * math.pi * f / fs)
        if resp is None or resp.is_pass:
            out.append(1 + 0j)
        elif resp.b:
            out.append(_poly_at(resp.b, zinv))
        else:
            nser = resp.in_series or len(resp.biquads)
            total = 0j
            for g in range(0, len(resp.biquads), nser):
                h = 1 + 0j
                for bq in resp.biquads[g:g + nser]:
                    h *= biquad_at(bq, zinv)
                total += h
            out.append(total)
    return out


def magnitude_db(h: Sequence[complex], floor_db: float = -200.0) -> List[float]:
    """Convert complex responses to dB magnitudes with a floor."""
    floor = 10.0 ** (floor_db / 20.0)
    return [20.0 * math.log10(max(abs(v), floor)) for v in h]


def channel_magnitudes_db(blob: EqBlob, freqs: Sequence[float], fs: float) -> List[List[float]]:
    """Return per-channel magnitude responses in dB for ``channels_in_config``."""
    cache: dict = {}
    out: List[List[float]] = []
    for ch in range(blob.channels_in_config):
        resp = blob.response_for_channel(ch)
        key = -1 if resp is None else resp.index
        if key not in cache:
            cache[key] = magnitude_db(response_at(resp, freqs, fs))
        out.append(cache[key])
    return out


