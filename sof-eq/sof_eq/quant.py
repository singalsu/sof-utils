# SPDX-License-Identifier: BSD-3-Clause
"""Quantization of EQ IIR and FIR filters to the SOF blob formats.

Port of the SOF Octave tools sof_eq_iir_blob_quant.m,
sof_eq_fir_blob_quant.m and sof_eq_coef_quant.m.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence

import numpy as np
from scipy import signal

from .program_noise import program_noise

IIR_COEF_BITS = 32  # Q2.30
IIR_COEF_QF = 30
IIR_GAIN_BITS = 16  # Q2.14
IIR_GAIN_QF = 14
IIR_SCALE_MAX_DB = -6.0  # 'sine' scaling, biquad peak gain


def oround(x):
    """Round half away from zero like Octave round()."""
    x = np.asarray(x, dtype=float)
    return np.sign(x) * np.floor(np.abs(x) + 0.5)


def coef_quant(c, bits: int, qf: int, warn: bool = True) -> np.ndarray:
    """Quantize to a ``bits`` wide two's complement Q format with ``qf``
    fractional bits, saturating like sof_eq_coef_quant.m."""
    q = oround(np.asarray(c, dtype=float) * 2.0**qf).astype(np.int64)
    cmax = 2 ** (bits - 1) - 1
    cmin = -(2 ** (bits - 1))
    if warn and np.any(q > cmax):
        print(f"Warning: Max. value of Q format is exceeded: {int(q[q > cmax][0])} ({cmax})")
    if warn and np.any(q < cmin):
        print(f"Warning: Min. value of Q format is exceeded: {int(q[q < cmin][0])} ({cmin})")
    return np.clip(q, cmin, cmax)


def pair_roots(r, n: int) -> np.ndarray:
    """Order roots for biquads, padded with roots at the origin to ``n``.

    Complex roots are taken as conjugate pairs and the real roots in pairs
    in ascending order of angle. The pairs are sorted by ascending angular
    frequency.
    """
    r = np.concatenate([np.asarray(r, dtype=complex).ravel(),
                        np.zeros(n - np.size(r), dtype=complex)])
    is_real = np.abs(r.imag) <= 1e-9 * np.maximum(1.0, np.abs(r))
    rr = r[is_real].real
    rc = r[~is_real]
    cp = list(rc[rc.imag > 0])
    cn = list(rc[rc.imag < 0])
    if len(cp) != len(cn):
        raise ValueError("Complex roots are not in conjugate pairs")
    pairs = []
    keys = []
    for c in cp:
        d = [abs(x - np.conj(c)) for x in cn]
        j = int(np.argmin(d))
        if d[j] > 1e-6 * max(1.0, abs(c)):
            raise ValueError(f"No complex conjugate found for root {c}")
        cn.pop(j)
        pairs.append((c, np.conj(c)))
        keys.append(abs(np.angle(c)))
    rr = rr[np.argsort(np.abs(np.angle(rr)), kind="stable")]
    for i in range(0, len(rr), 2):
        pairs.append((complex(rr[i]), complex(rr[i + 1])))
        keys.append(np.mean(np.abs(np.angle(rr[i:i + 2]))))
    order = np.argsort(keys, kind="stable")
    return np.array([x for i in order for x in pairs[i]], dtype=complex)


def iir_to_sos(z, p, k) -> np.ndarray:
    """Return biquads [b0 b1 b2 1 a1 a2] with the roots paired by
    :func:`pair_roots` and the gain in the first biquad."""
    nb = int(math.ceil(max(np.size(z), np.size(p)) / 2))
    zz = pair_roots(z, 2 * nb)
    pp = pair_roots(p, 2 * nb)
    sos = np.zeros((nb, 6))
    for i in range(nb):
        g = k if i == 0 else 1.0
        sos[i, :3] = np.real(g * np.poly(zz[2 * i:2 * i + 2]))
        sos[i, 3:] = np.real(np.poly(pp[2 * i:2 * i + 2]))
    return sos


def iir_blob_quant(z, p, k, scaling: str = "sine", margin_db: float = 1.0,
                   fs: float = 48000.0, crest: float = 2.0, t: float = 60.0,
                   x_psn: Optional[np.ndarray] = None) -> List[int]:
    """Convert an IIR to biquads and quantize like sof_eq_iir_blob_quant.m.

    ``scaling`` 'sine' scales each biquad alone to -6 dB peak gain.
    'program_noise' scales each biquad so that the IEC 60268-1 simulated
    programme signal at 0 dBFS peak has its peak ``margin_db`` below full
    scale at the biquad output, with the preceding biquads included. The
    signal can be passed in ``x_psn``, otherwise it is generated.

    Returns the response vector: num_sections, num_sections_in_series,
    reserved[4] and per section -a2, -a1, b2, b1, b0, shift, gain.
    """
    if scaling == "program_noise":
        y_psn = program_noise(fs, t, crest, 1) if x_psn is None else np.asarray(x_psn)
        target_psn = 10 ** (-margin_db / 20)
    elif scaling != "sine":
        raise ValueError(f"Unknown biquads scaling {scaling}")
    b_max = 2 - 2 ** (1 - IIR_COEF_QF)
    sos = iir_to_sos(z, p, k)
    nsec = sos.shape[0]
    resp = [nsec, nsec, 0, 0, 0, 0]
    scale_max_lin = 10 ** (IIR_SCALE_MAX_DB / 20)
    gain = 1.0
    for n in range(nsec):
        b = sos[n, :3]
        a = sos[n, 3:]
        if scaling == "program_noise":
            scale = target_psn / np.max(np.abs(signal.lfilter(b, a, y_psn)))
            scale = min(scale, b_max / np.max(np.abs(b)))
            y_psn = signal.lfilter(b * scale, a, y_psn)
        else:
            _, h = signal.freqz(b, a, worN=1024)
            scale = scale_max_lin / np.max(np.abs(h))
        gain *= 1 / scale
        b = b * scale
        if n == nsec - 1:
            shift = -int(np.trunc(math.log(gain) / math.log(2)))
            section_gain = gain / 2.0 ** (-shift)
        else:
            shift = 0
            section_gain = 1.0
        resp += [int(v) for v in coef_quant(-a[2:0:-1], IIR_COEF_BITS, IIR_COEF_QF)]
        resp += [int(v) for v in coef_quant(b[::-1], IIR_COEF_BITS, IIR_COEF_QF)]
        resp.append(shift)
        resp.append(int(coef_quant([section_gain], IIR_GAIN_BITS, IIR_GAIN_QF)[0]))
    return resp


def iir_pass_response() -> List[int]:
    """One biquad pass-through response, b0 = 1, gain 1."""
    return [1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 2**30, 0, 2**14]


def fir_quantize(b: Sequence[float], bits: int = 16):
    """Return (taps, shift) in Q1.(bits-1) with the output shift."""
    b = np.asarray(b, dtype=float)
    scale = 2.0 ** (bits - 1)
    m = np.max(np.abs(b))
    shift = -int(math.ceil(math.log(m + 1 / scale) / math.log(2)))
    return coef_quant(b * 2.0**shift, bits, bits - 1), shift


def fir_blob_quant(b: Sequence[float], bits: int = 16, strip_trailing_zeros: bool = True,
                   verbose: bool = True) -> List[int]:
    """Quantize a FIR like sof_eq_fir_blob_quant.m.

    Returns the response vector: length, out_shift, reserved[4] as int16
    words and the taps padded to a multiple of four.
    """
    bq, shift = fir_quantize(b, bits)
    bq = list(int(v) for v in bq)
    nf = len(bq)
    nz = nf
    while nz > 0 and bq[nz - 1] == 0:
        nz -= 1
    if nz == 0:
        raise ValueError("FIR quantizes to all zeros")
    if nz < nf and strip_trailing_zeros:
        nb = nz + 1
        if verbose:
            print(f"Note: Filter length was reduced to {nf} -> {nb} due to trailing zeros.")
        bq = bq[:nb]
    nb = len(bq)
    if nb % 4:
        bq += [0] * (4 - nb % 4)
        if verbose:
            print(f"Note: Filter length was {nb}, padded length into {len(bq)}.")
    elif verbose:
        print(f"Note: Filter length is {nb}")
    return [len(bq), shift] + [0] * 8 + bq
