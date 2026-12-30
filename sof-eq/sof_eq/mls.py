# SPDX-License-Identifier: BSD-3-Clause
"""Frequency response measurement with a maximum length sequence (MLS).

Port of the signal processing in the SOF Octave tools sof_mls_freq_resp.m,
mls_calc_resp.m, sync_chirp.m and find_test_signal.m. The test signal is an
up chirp marker, a 1 s MLS and a down chirp marker. The markers locate the
MLS in the capture, the impulse response is the cross-correlation of the
captured and the reference MLS, and the frequency response is computed
from a Hann windowed part of the impulse response around its peak.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import numpy as np
from scipy import signal

FS = 48000
MLS_T_S = 1.0             # MLS test signal length in s
MLS_A_DB = -10.0          # MLS test signal amplitude in dB
MARK_T_S = 0.2            # chirp marker length in s
MARK_A_DB = -10.0         # chirp marker amplitude in dB
WINDOW_T_S = 10e-3        # MLS analysis half window length in s
NUM_FREQS = 1024          # number of frequency points
F_LO = 100.0              # lower frequency limit for the analysis
F_HI = 20e3               # upper frequency limit for the analysis
F_ALIGN = 1000.0          # plots are normalized to 0 dB at this frequency
CAPTURE_LEVEL_MAX_DB = -1.0
CAPTURE_LEVEL_MIN_DB = -30.0

# Simulated speaker response for the self test
SELFTEST_B = [0.341762453, -0.915611126, 0.482465118, 1.017612317, -1.722527013,
              0.711608745, 0.630608859, -0.813609935, 0.267690582]
SELFTEST_A = [1.000000000, -3.931695128, 6.630812276, -6.339248735, 3.800407709,
              -1.559376698, 0.619626250, -0.317702349, 0.097453451]


def mlsp12(seed: int, n: int) -> Tuple[np.ndarray, int]:
    """Return n bits of the 12 bit primitive polynomial (12, 6, 4, 1, 0)
    sequence and the new seed, Numerical Recipes in C 7.4 method II."""
    x = np.zeros(n)
    ib1, ib4, ib6, ib12 = 1, 1 << 3, 1 << 5, 1 << 11
    mask = ib1 + ib4 + ib6 + ib12
    for i in range(n):
        if seed & ib12:
            seed = ((seed ^ mask) << 1) | ib1
            x[i] = 1
        else:
            seed <<= 1
    return x, seed


def mls_signal(fs: int = FS, t: float = MLS_T_S, a_db: float = MLS_A_DB) -> np.ndarray:
    """Return the +/- 10^(a_db/20) MLS test signal of ``t`` seconds."""
    bits, _ = mlsp12(1, int(round(fs * t)))
    return 10 ** (a_db / 20) * (2 * bits - 1)


def octave_hanning(n: int) -> np.ndarray:
    """Octave hanning(n), the Hann window without the zero end points."""
    return 0.5 * (1 - np.cos(2 * np.pi * np.arange(1, n + 1) / (n + 1)))


def sync_chirp(fs: int, direction: str) -> np.ndarray:
    """Return the Hann windowed 200 - 3500 Hz linear chirp marker."""
    if direction == "up":
        f0, f1 = 200.0, 3500.0
    elif direction == "down":
        f0, f1 = 3500.0, 200.0
    else:
        raise ValueError("direction must be 'up' or 'down'")
    n = int(round(MARK_T_S * fs))
    t = np.arange(n) / fs
    x = signal.chirp(t, f0, MARK_T_S, f1, method="linear")
    return x * octave_hanning(n) * 10 ** (MARK_A_DB / 20)


def test_signal(fs: int = FS) -> Tuple[np.ndarray, np.ndarray]:
    """Return (markers + MLS signal, reference MLS)."""
    mls = mls_signal(fs)
    return np.concatenate([sync_chirp(fs, "up"), mls, sync_chirp(fs, "down")]), mls


def _xcorr(x: np.ndarray, y: np.ndarray):
    # Octave xcorr(x, y): the shorter vector is zero padded, lags
    # -(N-1)..(N-1) with r(k) = sum x(n + k) y(n)
    n = max(x.size, y.size)
    xp = np.concatenate([x, np.zeros(n - x.size)])
    yp = np.concatenate([y, np.zeros(n - y.size)])
    r = signal.correlate(xp, yp, mode="full", method="fft")
    return r, np.arange(-(n - 1), n)


def find_test_signal(x: np.ndarray, fs: int = FS, t_signal: float = MLS_T_S,
                     seek_s: float = 5.0, idle_s: float = 2.0,
                     tolerance_s: float = 0.1) -> Optional[int]:
    """Return the 0-based start index of the MLS in the capture ``x``
    (samples x channels or a vector), None if the markers were not found.
    The channels are tried from the loudest, e.g. a louder noise or DC
    offset channel must not hide the microphone channel."""
    x = np.asarray(x, dtype=float)
    if x.ndim == 1:
        x = x[:, None]
    order = np.argsort(-np.sqrt(np.mean(x**2, axis=0)), kind="stable")
    first_msg = None
    for ch in order:
        d, msg = _find_in_channel(x[:, ch], fs, t_signal, seek_s, idle_s, tolerance_s)
        if d is not None:
            return d
        first_msg = first_msg or msg
    print(first_msg)
    return None


def _find_in_channel(x: np.ndarray, fs: int, t_signal: float, seek_s: float, idle_s: float,
                     tolerance_s: float) -> Tuple[Optional[int], str]:
    """find_test_signal() of one channel, returns (index or None, message)."""
    nx = x.size
    n_seek = int(round(fs * (idle_s + MARK_T_S)))
    n = min(max(int(round(fs * seek_s)), n_seek), nx)
    r, lags = _xcorr(x[:n], sync_chirp(fs, "up"))
    r2 = r**2
    r2_max = np.max(r2) if r2.size else 0.0
    if not np.isfinite(r2_max) or r2_max <= 0:
        return None, "The capture is silent, the markers were not found."
    d_start = int(lags[np.nonzero(r2 > 0.1 * r2_max)[0][0]])
    r, lags = _xcorr(x[nx - n:], sync_chirp(fs, "down"))
    r2 = r**2
    r2_max = np.max(r2) if r2.size else 0.0
    if not np.isfinite(r2_max) or r2_max <= 0:
        return None, "The end of the capture is silent, the end marker was not found."
    d_end = nx - n + int(lags[np.nonzero(r2 > 0.1 * r2_max)[0][-1]])
    if abs((d_end - d_start) / fs - (MARK_T_S + t_signal)) > tolerance_s:
        return None, "Start and end markers were not found. Signal quality may be poor."
    d = d_start + int(round(MARK_T_S * fs))
    if d < 0:
        return None, "Invalid delay value. Signal quality may be poor."
    # find_test_signal.m returns a 1-based index d of the MLS start that is
    # used as r(d:d+nt-1), keep the same samples
    return d - 1, ""


@dataclass
class MlsResponse:
    """Measured magnitude responses, one column per trace."""

    f: np.ndarray
    m_db: np.ndarray
    labels: List[str] = field(default_factory=list)
    impulse: Optional[np.ndarray] = None

    def aligned(self, f_align: float = F_ALIGN) -> np.ndarray:
        """Return the responses offset to 0 dB at ``f_align``."""
        below = np.nonzero(self.f <= f_align)[0]
        if below.size == 0:
            raise ValueError(f"No frequency bin at or below {f_align:.0f} Hz for alignment")
        idx = int(below[-1])
        return self.m_db - self.m_db[idx, :]


def mls_peak(trace: np.ndarray, ref: np.ndarray) -> float:
    """Peak of the normalized cross-correlation of a captured trace with the
    reference MLS, as in :func:`calc_response`. A trace with the test signal
    gives a clear peak, ADC noise only about 1 / sqrt(len(ref)). Returns 0
    for a silent trace."""
    trace = np.asarray(trace, dtype=float)
    ref = np.asarray(ref, dtype=float)
    energy = np.sum(trace**2) * np.sum(ref**2)
    if energy <= 0:
        return 0.0
    r, _ = _xcorr(trace, ref)
    return float(np.max(np.abs(r)) / np.sqrt(energy))


def calc_response(ref: np.ndarray, meas: np.ndarray, fs: int = FS, t_win: float = WINDOW_T_S,
                  num: int = NUM_FREQS, f_lo: float = F_LO, f_hi: float = F_HI) -> MlsResponse:
    """Compute the frequency responses of the captured MLS traces
    ``meas`` (samples x traces) against the reference MLS, see
    mls_calc_resp.m."""
    ref = np.asarray(ref, dtype=float)
    meas = np.atleast_2d(np.asarray(meas, dtype=float).T).T
    nch = meas.shape[1]
    for ch in range(nch):
        if not np.any(meas[:, ch]):
            raise ValueError(f"Trace {ch + 1} is silent")
    acor = []
    ind_imp = []
    for ch in range(nch):
        r, _ = _xcorr(meas[:, ch], ref)
        r = r / np.sqrt(np.sum(meas[:, ch] ** 2) * np.sum(ref**2))
        acor.append(r)
        ind_imp.append(int(np.argmax(np.abs(r))))
    # Keep the channels time aligned with the average peak position. The
    # Octave tool averages 1-based indices, keep its rounding.
    ind_avg = int(np.floor(np.mean(np.array(ind_imp) + 1) + 0.5)) - 1
    nwin_half = int(round(t_win * fs))
    win = octave_hanning(2 * nwin_half)
    p1 = ind_avg - nwin_half
    b = np.stack([a[p1:p1 + 2 * nwin_half] * win for a in acor], axis=1)
    f = np.logspace(np.log10(f_lo), np.log10(f_hi), num)
    m_db = np.zeros((num, nch))
    for ch in range(nch):
        _, h = signal.freqz(b[:, ch], 1, worN=f, fs=fs)
        m_db[:, ch] = 20 * np.log10(np.abs(h))
    return MlsResponse(f, m_db, impulse=b)


def write_response_txt(path: str, resp: MlsResponse, header: Sequence[str] = ()) -> None:
    """Write the [freq, resp...] text file of sof_mls_freq_resp.m, with the
    ``header`` lines as # comments before the data, e.g. the DMI names."""
    with open(path, "w", encoding="utf-8") as fh:
        for line in header:
            fh.write(f"# {line}\n")
        for i, fi in enumerate(resp.f):
            fh.write(f"{fi:10.3f}" + "".join(f", {v:8.3f}" for v in resp.m_db[i, :]) + "\n")


def read_response_txt(path: str) -> MlsResponse:
    """Read a [freq, resp...] text file into a response with the traces
    labeled by the file name."""
    with open(path, encoding="utf-8") as fh:
        rows = [r.replace(",", " ").split() for r in fh
                if r.strip() and not r.lstrip().startswith(("#", "%"))]
    d = np.array(rows, dtype=float)
    if d.ndim != 2 or d.shape[1] < 2:
        raise ValueError(f"{path} must have a frequency column and response columns")
    name = os.path.splitext(os.path.basename(path))[0]
    labels = [f"{name} {i + 1}" for i in range(d.shape[1] - 1)]
    return MlsResponse(d[:, 0], d[:, 1:], labels)


@dataclass
class MicCalibration:
    """Microphone calibration data, the response to remove in dB."""

    f: np.ndarray
    m_db: np.ndarray
    description: str = ""
    sensitivity_db: Optional[float] = None


def read_calibration(path: str) -> MicCalibration:
    """Read a microphone calibration text file.

    Leading lines in double quotes or a line with 'Sens' are description,
    the rest are <frequency Hz> <magnitude dB> [ignored columns].
    """
    desc = []
    sens = None
    f = []
    m = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    i = 0
    while i < len(lines) and '"' in lines[i]:
        parts = lines[i].split('"')
        if len(parts) >= 3:
            desc.append(parts[1])
        i += 1
    if i < len(lines) and "Sens" in lines[i]:
        desc = [lines[i].strip()]
        i += 1
    for line in lines[i:]:
        v = line.replace(",", " ").split()
        if len(v) >= 2:
            f.append(float(v[0]))
            m.append(float(v[1]))
    if not f:
        # An empty file would leave the measurement silently uncalibrated
        raise ValueError(f"No calibration data points in {path}")
    text = " ".join(desc).strip()
    if "Sens Factor =" in text and text.count("dB") == 1:
        try:
            sens = float(text.split("Sens Factor =")[1].split("dB")[0])
        except ValueError:
            sens = None
    return MicCalibration(np.array(f), np.array(m), text, sens)


def apply_calibration(resp: MlsResponse, cal: Optional[MicCalibration]) -> MlsResponse:
    """Subtract the microphone response, frequencies outside the
    calibration data range are dropped. Raises ValueError if the
    calibration covers none of the response frequencies."""
    if cal is None or cal.f.size == 0:
        return resp
    mic = np.interp(resp.f, cal.f, cal.m_db, left=np.nan, right=np.nan)
    ok = ~np.isnan(mic)
    if not np.any(ok):
        raise ValueError(f"The calibration data {cal.f.min():g} - {cal.f.max():g} Hz does not "
                         f"cover the measured {resp.f.min():g} - {resp.f.max():g} Hz")
    return MlsResponse(resp.f[ok], resp.m_db[ok, :] - mic[ok, None], resp.labels, resp.impulse)


def capture_levels_db(x: np.ndarray) -> np.ndarray:
    """Peak level in dBFS of each capture channel."""
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.max(np.abs(np.atleast_2d(np.asarray(x).T).T), axis=0))


def level_warnings(levels_db: Sequence[float]) -> List[str]:
    """Warnings for a too loud or too silent capture."""
    out = []
    if max(levels_db) > CAPTURE_LEVEL_MAX_DB:
        out.append("Warning: The recording level is too loud.")
    if min(levels_db) < CAPTURE_LEVEL_MIN_DB:
        out.append("Warning: The recording level is too silent.")
    return out


def selftest_capture(z: np.ndarray, fs: int = FS, nch: int = 1) -> np.ndarray:
    """Simulated capture of the test signal through the self test response,
    2 s padding around the signal."""
    tz = np.zeros(2 * fs + z.size)
    tz[fs - 1:fs - 1 + z.size] = z
    t = signal.lfilter(SELFTEST_B, SELFTEST_A, tz)
    return np.tile(t[:, None], (1, nch))


def selftest_error_db(resp: MlsResponse, fs: int = FS) -> float:
    """RMS error in dB of the self test response vs. the known response in
    F_LO..F_HI, below -30 dB is a pass."""
    m = resp.aligned()[:, 0]
    idx = int(np.nonzero(resp.f > F_ALIGN)[0][0]) - 1
    _, h = signal.freqz(SELFTEST_B, SELFTEST_A, worN=resp.f, fs=fs)
    ref = 20 * np.log10(np.abs(h))
    ref = ref - ref[idx]
    band = (resp.f < F_HI) & (resp.f > F_LO)
    err = 10 ** (m[band] / 20) - 10 ** (ref[band] / 20)
    return float(20 * np.log10(np.sqrt(np.mean(err**2))))
