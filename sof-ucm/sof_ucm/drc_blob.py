# SPDX-License-Identifier: BSD-3-Clause
"""Decode SOF DRC configuration blobs and compute the static compression curve.

The blob is ``struct sof_drc_config`` from the SOF ``drc_user.h``: a size
word, four reserved words and ``struct sof_drc_params`` with the
pre-computed fixed-point parameters written by the SOF Octave tune
``sof_drc_gen_coefs.m`` / ``sof_drc_generate_config.m``.

The static curve uses the pre-computed parameters exactly as the firmware
``volume_gain()`` does, so it includes the empirical makeup gain that the
tune folds into ``master_linear_gain``: the curve does not sit on the 1:1
line below the threshold unless the makeup gain is 0 dB.

The firmware detector uses the per-sample absolute value (maximum across
channels) with instant attack, so the curve is the steady-state output peak
level versus the input peak level.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence

from .eq_blob import EqBlobError, payload_words, words_from_data

DRC_HDR_WORDS = 5                     # size, reserved[4]

# (name, fractional bits) in struct sof_drc_params order; None = integer
DRC_PARAM_FIELDS = (
    ("enabled", None),
    ("db_threshold", 24),
    ("db_knee", 24),
    ("ratio", 24),
    ("pre_delay_time", 30),
    ("linear_threshold", 30),
    ("slope", 30),
    ("K", 20),
    ("knee_alpha", 24),
    ("knee_beta", 24),
    ("knee_threshold", 24),
    ("ratio_base", 30),
    ("master_linear_gain", 24),
    ("one_over_attack_frames", 30),
    ("sat_release_frames_inv_neg", 30),
    ("sat_release_rate_at_neg_two_db", 30),
    ("kSpacingDb", None),
    ("kA", 12),
    ("kB", 12),
    ("kC", 12),
    ("kD", 12),
    ("kE", 12),
)
DRC_PARAM_WORDS = len(DRC_PARAM_FIELDS)
DRC_PAYLOAD_BYTES = 4 * (DRC_HDR_WORDS + DRC_PARAM_WORDS)

# Rows kA..kD of the release zone to polynomial mapping in sof_drc_gen_coefs.m
_RELEASE_MATRIX = (
    (0.9999999999999998, 1.8432219684323923e-16, -1.9373394351676423e-16, 8.824516011816245e-18),
    (-1.5788320352845888, 2.3305837032074286, -0.9141194204840429, 0.1623677525612032),
    (0.5334142869106424, -1.272736789213631, 0.9258856042207512, -0.18656310191776226),
    (0.08783463138207234, -0.1694162967925622, 0.08588057951595272, -0.00429891410546283),
)

# Sample rate the SOF tune uses for the time constants of the blobs
DRC_TUNE_RATE = 48000


@dataclass
class DrcBlob:
    """Decoded DRC parameters as floats (names follow ``sof_drc_params``)."""
    size: int
    enabled: bool
    db_threshold: float
    db_knee: float
    ratio: float
    pre_delay_time: float
    linear_threshold: float
    slope: float
    K: float
    knee_alpha: float
    knee_beta: float
    knee_threshold: float
    ratio_base: float
    master_linear_gain: float
    one_over_attack_frames: float
    sat_release_frames_inv_neg: float
    sat_release_rate_at_neg_two_db: float
    kSpacingDb: int
    kA: float
    kB: float
    kC: float
    kD: float
    kE: float

    kind: str = "drc"

    @property
    def master_gain_db(self) -> float:
        return 20.0 * math.log10(max(self.master_linear_gain, 1e-12))

    @property
    def makeup_gain_db(self) -> float:
        """Makeup gain added by the tune: (1 / ratio_base)^0.6 in dB."""
        if self.ratio_base <= 0.0:
            return 0.0
        return 0.6 * -20.0 * math.log10(self.ratio_base)

    @property
    def post_gain_db(self) -> float:
        """Tune ``post_gain`` parameter: master gain without the makeup gain."""
        return self.master_gain_db - self.makeup_gain_db

    def attack_ms(self, fs: int = DRC_TUNE_RATE) -> float:
        if self.one_over_attack_frames <= 0.0:
            return 0.0
        return 1000.0 / (self.one_over_attack_frames * fs)

    def release_zone_ms(self, fs: int = DRC_TUNE_RATE) -> List[float]:
        """Release zone times (ms) recovered from kA..kD.

        The tune computes kA..kE as a fixed linear mix of
        ``release_zone * release`` (in frames); the 4x4 part is inverted.
        """
        y = _solve4(_RELEASE_MATRIX, [self.kA, self.kB, self.kC, self.kD])
        if y is None:
            return []
        return [1000.0 * v / fs for v in y]


def _s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


def _solve4(m: Sequence[Sequence[float]], b: Sequence[float]) -> Optional[List[float]]:
    """Solve a small linear system with Gaussian elimination."""
    n = len(b)
    a = [list(m[i]) + [b[i]] for i in range(n)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(a[r][c]))
        if abs(a[p][c]) < 1e-15:
            return None
        a[c], a[p] = a[p], a[c]
        for r in range(n):
            if r != c:
                f = a[r][c] / a[c][c]
                a[r] = [x - f * y for x, y in zip(a[r], a[c])]
    return [a[i][n] / a[i][i] for i in range(n)]


def is_drc_payload(payload: Sequence[int]) -> bool:
    """True if the payload size and header match ``struct sof_drc_config``."""
    return (len(payload) == DRC_HDR_WORDS + DRC_PARAM_WORDS
            and payload[0] == DRC_PAYLOAD_BYTES
            and not any(payload[1:DRC_HDR_WORDS]))


def decode_drc(payload: Sequence[int]) -> DrcBlob:
    """Decode a ``struct sof_drc_config`` payload (32-bit words)."""
    p = list(payload)
    if len(p) != DRC_HDR_WORDS + DRC_PARAM_WORDS:
        raise EqBlobError(f"DRC blob payload is {4 * len(p)} bytes, expected {DRC_PAYLOAD_BYTES}")
    if p[0] != DRC_PAYLOAD_BYTES or any(p[1:DRC_HDR_WORDS]):
        raise EqBlobError(f"not a DRC blob, size {p[0]} and reserved words "
                          f"{list(p[1:DRC_HDR_WORDS])}")
    return drc_params_from_words(p[DRC_HDR_WORDS:], size=p[0])


def drc_params_from_words(words: Sequence[int], size: int = 0) -> DrcBlob:
    """Decode the ``struct sof_drc_params`` words, also used per band in
    the multiband DRC blob."""
    if len(words) < DRC_PARAM_WORDS:
        raise EqBlobError(f"DRC parameters truncated, {len(words)} of {DRC_PARAM_WORDS} words")
    vals = {}
    for i, (name, frac) in enumerate(DRC_PARAM_FIELDS):
        v = _s32(words[i])
        vals[name] = v if frac is None else v / float(1 << frac)
    vals["enabled"] = bool(vals["enabled"])
    return DrcBlob(size=size, **vals)


def decode_drc_blob(data: bytes) -> DrcBlob:
    """Decode DRC blob file content (binary or sof-ctl CSV)."""
    return decode_drc(payload_words(words_from_data(data)))


def volume_gain(d: DrcBlob, x: float) -> float:
    """Static compressor gain for linear input peak ``x`` (firmware formula)."""
    if x < d.knee_threshold:
        if x < d.linear_threshold:
            return 1.0
        return (d.knee_alpha + d.knee_beta * math.exp(-d.K * x)) / x
    return d.ratio_base * x ** (d.slope - 1.0)


def static_curve_db(d: DrcBlob, in_db: Sequence[float]) -> List[float]:
    """Steady-state output peak level (dBFS) for input peak levels (dBFS).

    A disabled DRC passes the signal through unchanged. Inputs are limited
    to 0 dBFS like the firmware detector.
    """
    out: List[float] = []
    for xdb in in_db:
        if not d.enabled:
            out.append(xdb)
            continue
        x = 10.0 ** (min(xdb, 0.0) / 20.0)
        y = x * volume_gain(d, x) * d.master_linear_gain
        out.append(20.0 * math.log10(max(y, 1e-12)))
    return out
