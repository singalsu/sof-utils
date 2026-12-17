# SPDX-License-Identifier: BSD-3-Clause
"""Peak levels of a test signal through the quantized SOF IIR + FIR EQ.

Port of the SOF Octave tool sof_eq_clip_test.m. The firmware IIR
(src/math/iir_df2t_generic.c) saturates to Q1.31 at each biquad output
before the gain, and again after the section shift and Q2.14 gain. The 64
bit delay lines do not saturate. The FIR saturates its output. This model
runs the quantized coefficients in double precision without saturation and
reports the peak level at each saturation point in dBFS. A positive value
is the amount of clipping, a negative value is the margin.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
from scipy import signal

from .blob import EqBlob


@dataclass
class ClipResult:
    """Peak levels at the saturation points of the EQ."""

    name: str
    points: List[str] = field(default_factory=list)
    peak_db: List[float] = field(default_factory=list)
    margin_db: float = 0.0
    in_peak_db: float = 0.0
    in_rms_db: float = 0.0
    out_rms_db: float = 0.0

    def report(self) -> str:
        """Return a human readable report like the Octave tool prints."""
        lines = [f"{self.name}: input peak {self.in_peak_db:.1f} dBFS, RMS "
                 f"{self.in_rms_db:.1f} dBFS, output RMS {self.out_rms_db:.1f} dBFS"]
        for pt, pk in zip(self.points, self.peak_db):
            s = f"CLIPS by {pk:.1f} dB" if pk > 0 else f"margin {-pk:.1f} dB"
            lines.append(f"  {pt:<40s} peak {pk:+6.1f} dBFS  {s}")
        return "\n".join(lines)


def _peak_db(x) -> float:
    return float(20 * np.log10(np.max(np.abs(x)) + 1e-20))


def clip_test(iir: Optional[EqBlob], fir: Optional[EqBlob], x, name: str = "signal") -> ClipResult:
    """Run ``x`` (full scale +/- 1.0) through the responses assigned to the
    first channel of the ``iir`` and ``fir`` blobs, either may be None."""
    x = np.asarray(x, dtype=float).ravel()
    r = ClipResult(name)
    y = x
    resp = iir.response_for_channel(0) if iir is not None else None
    if resp is not None and resp.sections:
        nser = resp.num_sections_in_series
        nbr = len(resp.sections) // nser
        y = np.zeros(x.shape)
        for j in range(nbr):
            t = x
            for k in range(nser):
                i = j * nser + k
                sec = resp.sections[i]
                b, a = sec.float_ba()
                t = signal.lfilter(b, a, t)
                r.points.append(f"IIR section {i + 1} output")
                r.peak_db.append(_peak_db(t))
                gain = sec.gain / 2**14
                t = t * gain * 2.0 ** (-sec.shift)
                if gain != 1 or sec.shift != 0:
                    r.points.append(f"IIR section {i + 1} after gain {gain:.3f} shift {sec.shift}")
                    r.peak_db.append(_peak_db(t))
            y = y + t
            if j > 0:
                r.points.append(f"IIR sum of parallel branches 1 - {j + 1}")
                r.peak_db.append(_peak_db(y))
    fresp = fir.response_for_channel(0) if fir is not None else None
    if fresp is not None:
        y = signal.lfilter(fresp.float_taps(), 1, y)
        r.points.append("FIR output")
        r.peak_db.append(_peak_db(y))
    r.margin_db = -max(r.peak_db + [_peak_db(y)])
    r.in_peak_db = _peak_db(x)
    r.in_rms_db = float(20 * np.log10(np.sqrt(np.mean(x**2))))
    r.out_rms_db = float(20 * np.log10(np.sqrt(np.mean(y**2))))
    return r
