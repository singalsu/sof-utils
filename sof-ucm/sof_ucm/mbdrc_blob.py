# SPDX-License-Identifier: BSD-3-Clause
"""Decode SOF multiband DRC configuration blobs and compute the band responses.

The blob is ``struct sof_multiband_drc_config`` from the SOF
``multiband_drc/user/multiband_drc.h``: size, band count, emphasis enable,
eight reserved words, two emphasis and two de-emphasis biquads, six
crossover LR4 biquads and ``struct sof_drc_params`` per band.

The firmware runs the emphasis EQ, splits the signal into 2 - 4 bands with
an LR4 crossover, compresses each band with a DRC, sums the bands and runs
the de-emphasis EQ. An LR4 filter is its biquad applied twice. With the
crossover coefficients ``c`` the low pass ``i`` is ``c[2i]`` and the high
pass ``i`` is ``c[2i + 1]``, and the bands are formed as in the firmware
``crossover_generic_split_*way()``:

* 2 bands: LP0, HP0
* 3 bands: LP0 * (LP1 + HP1), HP0 * LP2, HP0 * HP2, where LP1 + HP1 is the
  all-pass that aligns the phase of the low band
* 4 bands: LP1 * LP0, LP1 * HP0, HP1 * LP2, HP1 * HP2
"""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass, field
from typing import List, Sequence

from .drc_blob import DRC_PARAM_WORDS, DrcBlob, drc_params_from_words
from .eq_blob import (
    IIR_SECTION_WORDS,
    Biquad,
    EqBlobError,
    biquad_at,
    biquad_from_words,
    payload_words,
    words_from_data,
)

MBDRC_HDR_WORDS = 11                 # size, num_bands, enable_emp_deemp, reserved[8]
MBDRC_EMP_BIQUADS = 2                # SOF_EMP_DEEMP_BIQUADS
MBDRC_CROSSOVER_BIQUADS = 6          # SOF_CROSSOVER_MAX_LR4
MBDRC_MIN_BANDS = 2                  # the firmware has no 1-way crossover
MBDRC_MAX_BANDS = 4                  # SOF_MULTIBAND_DRC_MAX_BANDS
MBDRC_FIXED_WORDS = (MBDRC_HDR_WORDS
                     + IIR_SECTION_WORDS * (2 * MBDRC_EMP_BIQUADS + MBDRC_CROSSOVER_BIQUADS))

BAND_NAMES = {
    2: ("low", "high"),
    3: ("low", "mid", "high"),
    4: ("low", "low mid", "high mid", "high"),
}


@dataclass
class MbdrcBlob:
    """Decoded multiband DRC configuration."""
    size: int
    num_bands: int
    enable_emp_deemp: bool
    emphasis: List[Biquad]
    deemphasis: List[Biquad]
    crossover: List[Biquad]
    drc: List[DrcBlob] = field(default_factory=list)

    kind: str = "mbdrc"

    def band_name(self, band: int) -> str:
        names = BAND_NAMES.get(self.num_bands)
        return f"band {band} ({names[band]})" if names else f"band {band}"


def _lr4(bq: Biquad, zinv: complex) -> complex:
    h = biquad_at(bq, zinv)
    return h * h


def is_mbdrc_payload(payload: Sequence[int]) -> bool:
    """True if the payload size and header match ``struct sof_multiband_drc_config``."""
    if len(payload) < MBDRC_FIXED_WORDS:
        return False
    nb = payload[1]
    return (MBDRC_MIN_BANDS <= nb <= MBDRC_MAX_BANDS
            and payload[2] in (0, 1)
            and not any(payload[3:MBDRC_HDR_WORDS])
            and len(payload) == MBDRC_FIXED_WORDS + DRC_PARAM_WORDS * nb
            and payload[0] == 4 * len(payload))


def decode_mbdrc(payload: Sequence[int]) -> MbdrcBlob:
    """Decode a ``struct sof_multiband_drc_config`` payload (32-bit words)."""
    p = list(payload)
    if len(p) < MBDRC_FIXED_WORDS:
        raise EqBlobError(f"multiband DRC blob too short, {4 * len(p)} bytes")
    nb = p[1]
    if not MBDRC_MIN_BANDS <= nb <= MBDRC_MAX_BANDS:
        raise EqBlobError(f"multiband DRC band count {nb} is not {MBDRC_MIN_BANDS} - {MBDRC_MAX_BANDS}")
    need = MBDRC_FIXED_WORDS + DRC_PARAM_WORDS * nb
    if len(p) < need:
        raise EqBlobError(f"multiband DRC blob is {4 * len(p)} bytes, {nb} bands need {4 * need}")

    def biquads(start: int, n: int, what: str) -> List[Biquad]:
        return [biquad_from_words(p[start + IIR_SECTION_WORDS * i:], f"{what} biquad {i}")
                for i in range(n)]

    j = MBDRC_HDR_WORDS
    emp = biquads(j, MBDRC_EMP_BIQUADS, "emphasis")
    j += IIR_SECTION_WORDS * MBDRC_EMP_BIQUADS
    deemp = biquads(j, MBDRC_EMP_BIQUADS, "de-emphasis")
    j += IIR_SECTION_WORDS * MBDRC_EMP_BIQUADS
    xover = biquads(j, MBDRC_CROSSOVER_BIQUADS, "crossover")
    j += IIR_SECTION_WORDS * MBDRC_CROSSOVER_BIQUADS
    drc = [drc_params_from_words(p[j + DRC_PARAM_WORDS * b:]) for b in range(nb)]
    return MbdrcBlob(size=p[0], num_bands=nb, enable_emp_deemp=bool(p[2]),
                     emphasis=emp, deemphasis=deemp, crossover=xover, drc=drc)


def decode_mbdrc_blob(data: bytes) -> MbdrcBlob:
    """Decode multiband DRC blob file content (binary or sof-ctl CSV)."""
    return decode_mbdrc(payload_words(words_from_data(data)))


def band_responses(blob: MbdrcBlob, freqs: Sequence[float], fs: float) -> List[List[complex]]:
    """Complex crossover response of each band, without the emphasis EQ."""
    out: List[List[complex]] = [[] for _ in range(blob.num_bands)]
    c = blob.crossover
    for f in freqs:
        zinv = cmath.exp(-2j * math.pi * f / fs)
        lp = [_lr4(c[2 * i], zinv) for i in range(3)]
        hp = [_lr4(c[2 * i + 1], zinv) for i in range(3)]
        if blob.num_bands == 2:
            bands = [lp[0], hp[0]]
        elif blob.num_bands == 3:
            bands = [lp[0] * (lp[1] + hp[1]), hp[0] * lp[2], hp[0] * hp[2]]
        else:
            bands = [lp[1] * lp[0], lp[1] * hp[0], hp[1] * lp[2], hp[1] * hp[2]]
        for b in range(blob.num_bands):
            out[b].append(bands[b])
    return out


def cascade_response(biquads: Sequence[Biquad], freqs: Sequence[float], fs: float) -> List[complex]:
    """Complex response of cascaded biquads, e.g. the emphasis EQ."""
    out: List[complex] = []
    for f in freqs:
        zinv = cmath.exp(-2j * math.pi * f / fs)
        h = 1 + 0j
        for bq in biquads:
            h *= biquad_at(bq, zinv)
        out.append(h)
    return out


def _split_lowpasses(num_bands: int) -> List[int]:
    """Indices of the low pass filters that split the bands, low to high."""
    return {2: [0], 3: [0, 2], 4: [0, 1, 2]}.get(num_bands, [])


def crossover_freqs(blob: MbdrcBlob, fs: float) -> List[float]:
    """Crossover frequencies (Hz) where the splitting LR4 low pass is at -6 dB.

    The coefficients are designed for one sample rate, so the frequencies
    scale with ``fs``. A filter that never crosses -6 dB is left out.
    """
    out: List[float] = []
    for i in _split_lowpasses(blob.num_bands):
        bq = blob.crossover[2 * i]

        def mag(f: float) -> float:
            return abs(_lr4(bq, cmath.exp(-2j * math.pi * f / fs)))

        lo, hi = 1.0, fs / 2.0 * 0.999
        if not mag(lo) > 0.5 > mag(hi):
            continue
        for _ in range(60):
            mid = math.sqrt(lo * hi)
            if mag(mid) > 0.5:
                lo = mid
            else:
                hi = mid
        out.append(math.sqrt(lo * hi))
    return sorted(out)
