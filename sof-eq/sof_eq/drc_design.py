# SPDX-License-Identifier: BSD-3-Clause
"""DRC and multiband DRC setup from measured speaker distortion limits.

The distortion limits of :mod:`thd` are the highest sine levels of each
frequency at the speaker PCM that stay under the distortion threshold.
This module proposes a single band SOF DRC and multiband DRCs with 2, 3
and 4 bands whose output at full scale input stays under the limits, and
recommends the number of bands.

The SOF DRC static curve and gains are computed as in the SOF Octave tool
sof_drc_gen_coefs.m: linear under the threshold, an exponential knee and
a fixed ratio above it, and a master gain of the post gain times the
automatic make-up gain (1 / ratio_base)^0.6. The post gain is chosen so
that the master gain is the requested boost, the same in all bands, so
quiet signals keep their tonal balance. The crossover bands are the
Linkwitz-Riley 4th order filters of sof_crossover_gen_coefs.m combined as
in the firmware crossover_generic_split_*way() functions.

The output of a band for a sine of amplitude a is |H_b| a g_b(|H_b| a),
where g_b is the gain of the band DRC. The outputs of the bands are
summed in magnitude, an upper bound of their sum, so the output limit is
met also near the crossover frequencies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import thd

FS = 48000
DEFAULT_MARGIN_DB = 1.0
DEFAULT_KNEE_DB = 10.0
DEFAULT_RATIO = 10.0
DEFAULT_BOOST_DB = 10.0
DEFAULT_BAND_TOL_DB = 1.0
MIN_XOVER_RATIO = 2.0       # crossovers at least an octave apart
XOVER_STEP = 2 ** (1 / 6)   # crossover search step
GRID_STEP = 2 ** (1 / 12)   # frequency grid of the output check
MAX_BANDS = 4               # the firmware supports 2 - 4 bands
DEFAULT_IGNORE_DB = 40.0    # ignore the edge frequencies this far under 1 kHz
NOTCH_MIN_DB = 6.0          # a limit this much under both neighbors gets a notch
NOTCH_MAX_DB = 12.0
NOTCH_Q = 4.0
MAX_NOTCHES = 2             # the multiband DRC de-emphasis filter has two biquads
RELEASE_ZONE = (0.09, 0.16, 0.42, 0.98)


# --- SOF DRC static curve, as sof_drc_gen_coefs.m ---------------------------

def _knee_curve(lin_thr: float, x: float, k: float) -> float:
    if x < lin_thr:
        return x
    return lin_thr + (1 - math.exp(-k * (x - lin_thr))) / k


def _slope_at(lin_thr: float, x: float, k: float) -> float:
    if x < lin_thr:
        return 1.0
    x2 = x * 1.001
    y = _knee_curve(lin_thr, x, k)
    y2 = _knee_curve(lin_thr, x2, k)
    return (20 * math.log10(y2) - 20 * math.log10(y)) / (20 * math.log10(x2 / x))


def _k_at_slope(db_threshold: float, db_knee: float, lin_thr: float, slope: float) -> float:
    x = 10 ** ((db_threshold + db_knee) / 20)
    min_k, max_k, k = 0.1, 10000.0, 5.0
    for _ in range(15):
        if _slope_at(lin_thr, x, k) < slope:
            max_k = k
        else:
            min_k = k
        k = math.sqrt(min_k * max_k)
    return k


@dataclass
class DrcCoefs:
    """The static curve and gain coefficients of a SOF DRC."""

    threshold: float
    knee: float
    ratio: float
    post_gain: float
    linear_threshold: float = 0.0
    slope: float = 0.0
    K: float = 0.0
    knee_alpha: float = 0.0
    knee_beta: float = 0.0
    knee_threshold: float = 0.0
    ratio_base: float = 0.0
    master_linear_gain: float = 0.0

    @classmethod
    def compute(cls, threshold: float, knee: float, ratio: float,
                post_gain: float) -> "DrcCoefs":
        c = cls(threshold, knee, ratio, post_gain)
        c.linear_threshold = 10 ** (threshold / 20)
        c.slope = 1 / ratio
        k = _k_at_slope(threshold, knee, c.linear_threshold, c.slope)
        c.K = k
        c.knee_alpha = c.linear_threshold + 1 / k
        c.knee_beta = -math.exp(k * c.linear_threshold) / k
        c.knee_threshold = 10 ** ((threshold + knee) / 20)
        y0 = _knee_curve(c.linear_threshold, c.knee_threshold, k)
        c.ratio_base = y0 * c.knee_threshold ** (-c.slope)
        c.master_linear_gain = 10 ** (post_gain / 20) * (1 / c.ratio_base) ** 0.6
        return c

    def curve(self, x: float) -> float:
        """Static curve without the master gain, linear amplitude."""
        if x < self.linear_threshold:
            return x
        if x < self.knee_threshold:
            return self.knee_alpha + self.knee_beta * math.exp(-self.K * x)
        return self.ratio_base * x ** self.slope

    def curve_array(self, x: np.ndarray) -> np.ndarray:
        """:meth:`curve` of an array of amplitudes."""
        x = np.asarray(x, dtype=float)
        knee = self.knee_alpha + self.knee_beta * np.exp(-self.K * x)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = self.ratio_base * np.power(x, self.slope)
        return np.where(x < self.linear_threshold, x,
                        np.where(x < self.knee_threshold, knee, ratio))

    def gain_array(self, x: np.ndarray) -> np.ndarray:
        """:meth:`gain` of an array of amplitudes."""
        x = np.asarray(x, dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            g = np.where(x > 0, self.curve_array(x) / x, 1.0)
        return g * self.master_linear_gain

    def gain(self, x: float) -> float:
        """Total linear gain for the input amplitude ``x``."""
        return self.curve(x) / x * self.master_linear_gain if x > 0 else \
            self.master_linear_gain

    def output_db(self, x_db: float) -> float:
        """Output level in dB for the input level ``x_db``."""
        x = 10 ** (x_db / 20)
        return 20 * math.log10(self.curve(x) * self.master_linear_gain)


def make_up_db(ratio_base: float) -> float:
    """The automatic make-up gain in dB of the master gain."""
    return -0.6 * 20 * math.log10(ratio_base)


def band_coefs(threshold: float, knee: float, ratio: float, boost_db: float) -> DrcCoefs:
    """DRC coefficients with the master gain ``boost_db``: the post gain
    cancels the automatic make-up gain."""
    c0 = DrcCoefs.compute(threshold, knee, ratio, 0.0)
    return DrcCoefs.compute(threshold, knee, ratio, boost_db - make_up_db(c0.ratio_base))


def solve_threshold(target_db: float, knee: float, ratio: float, boost_db: float,
                    x_db: float = 0.0) -> Optional[float]:
    """Return the threshold that gives ``target_db`` output at the input
    level ``x_db`` with the master gain ``boost_db``, None if no
    compression is needed."""
    def out(t: float) -> float:
        c = DrcCoefs.compute(t, knee, ratio, 0.0)
        return 20 * math.log10(c.curve(10 ** (x_db / 20))) + boost_db

    if out(x_db) <= target_db + 1e-6:
        return None
    lo, hi = -100.0, x_db
    if out(lo) > target_db:
        return lo
    for _ in range(50):
        mid = (lo + hi) / 2
        if out(mid) > target_db:
            hi = mid
        else:
            lo = mid
    return lo


# --- Crossover bands, as sof_crossover_gen_coefs.m --------------------------

def _biquad_2nd(fc: float, fs: int, high: bool) -> Tuple[List[float], List[float]]:
    cutoff = max(0.0, min(fc / (fs / 2), 1.0))
    d = math.sqrt(2.0)          # resonance 0 dB, Butterworth
    theta = math.pi * cutoff
    sn = 0.5 * d * math.sin(theta)
    beta = 0.5 * (1 - sn) / (1 + sn)
    gamma = (0.5 + beta) * math.cos(theta)
    if high:
        alpha = 0.25 * (0.5 + beta + gamma)
        b = [2 * alpha, -4 * alpha, 2 * alpha]
    else:
        alpha = 0.25 * (0.5 + beta - gamma)
        b = [2 * alpha, 4 * alpha, 2 * alpha]
    return b, [1.0, -2 * gamma, 2 * beta]


def _lr4_mag(f: np.ndarray, fc: float, fs: int, high: bool) -> np.ndarray:
    b, a = _biquad_2nd(fc, fs, high)
    z = np.exp(-2j * np.pi * np.asarray(f, dtype=float) / fs)
    h = (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
    return np.abs(h) ** 2


def band_mags(f: Sequence[float], crossovers: Sequence[float], fs: int = FS) -> np.ndarray:
    """Magnitude responses (bands x freqs) of the crossover bands for 1 - 4
    bands, the firmware crossover structure."""
    f = np.asarray(f, dtype=float)
    n = len(crossovers) + 1
    if n == 1:
        return np.ones((1, f.size))
    lp = [_lr4_mag(f, fc, fs, False) for fc in crossovers]
    hp = [_lr4_mag(f, fc, fs, True) for fc in crossovers]
    if n == 2:
        return np.stack([lp[0], hp[0]])
    if n == 3:
        # LP0 (LP1 + HP1), the LP1 + HP1 all-pass has unit magnitude
        return np.stack([lp[0], hp[0] * lp[1], hp[0] * hp[1]])
    if n == 4:
        return np.stack([lp[1] * lp[0], lp[1] * hp[0], hp[1] * lp[2], hp[1] * hp[2]])
    raise ValueError("1 - 4 bands are supported")


# --- Notches ----------------------------------------------------------------

@dataclass
class Notch:
    """A peaking cut for a narrow dip of the distortion limit, applied in
    the multiband DRC de-emphasis filter after the band sum. It must be
    after the DRC: a cut before a compressor is undone by its gain."""

    freq: float
    gain_db: float              # negative
    q: float = NOTCH_Q

    def ba(self, fs: int = FS) -> Tuple[List[float], List[float]]:
        """The biquad (b, a), a0 = 1, of the RBJ cookbook peaking EQ."""
        amp = 10 ** (self.gain_db / 40)
        w0 = 2 * math.pi * self.freq / fs
        alpha = math.sin(w0) / (2 * self.q)
        cw = math.cos(w0)
        a0 = 1 + alpha / amp
        b = [(1 + alpha * amp) / a0, -2 * cw / a0, (1 - alpha * amp) / a0]
        a = [1.0, -2 * cw / a0, (1 - alpha / amp) / a0]
        return b, a

    def response_db(self, f: Sequence[float], fs: int = FS) -> np.ndarray:
        """Magnitude response in dB."""
        b, a = self.ba(fs)
        z = np.exp(-2j * np.pi * np.asarray(f, dtype=float) / fs)
        h = (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
        return 20 * np.log10(np.abs(h))


def find_notches(freqs: Sequence[float], levels: Sequence[float],
                 max_notches: int = MAX_NOTCHES) -> List[Notch]:
    """Narrow dips of the allowed levels: a frequency whose level is at
    least NOTCH_MIN_DB under both neighbors gets a peaking cut of that
    depth, at most NOTCH_MAX_DB, so the output at the dip is that much
    lower and the DRC can treat it like its neighbors. The deepest dips
    first, not next to each other."""
    cands = []
    for i in range(1, len(freqs) - 1):
        depth = min(levels[i - 1], levels[i + 1]) - levels[i]
        if depth >= NOTCH_MIN_DB:
            cands.append((depth, i))
    out: List[Notch] = []
    used: List[int] = []
    for depth, i in sorted(cands, reverse=True):
        if len(out) >= max_notches or any(abs(i - j) < 2 for j in used):
            continue
        out.append(Notch(float(freqs[i]), -min(depth, NOTCH_MAX_DB)))
        used.append(i)
    return sorted(out, key=lambda n: n.freq)


# --- Design -----------------------------------------------------------------

@dataclass
class Band:
    """One DRC band, the Octave tool parameters."""

    enabled: bool
    lower_freq: float           # Hz, 0 for the first band
    threshold: float = 0.0
    knee: float = DEFAULT_KNEE_DB
    ratio: float = DEFAULT_RATIO
    post_gain: float = 0.0
    target_db: float = 0.0      # highest output at its frequencies, full scale input
    attack: float = 0.003
    release: float = 0.2
    pre_delay: float = 0.006
    release_spacing: float = 5.0
    release_zone: Tuple[float, float, float, float] = RELEASE_ZONE

    def coefs(self) -> Optional[DrcCoefs]:
        """The DRC coefficients, None for a disabled band."""
        if not self.enabled:
            return None
        return DrcCoefs.compute(self.threshold, self.knee, self.ratio, self.post_gain)


@dataclass
class Design:
    """A DRC (one band) or multiband DRC design and its predicted output."""

    bands: List[Band]
    crossovers: List[float]
    boost_db: float
    f: np.ndarray = field(default_factory=lambda: np.zeros(0))
    allowed_db: np.ndarray = field(default_factory=lambda: np.zeros(0))
    output_db: np.ndarray = field(default_factory=lambda: np.zeros(0))
    eq_loss_db: float = 0.0     # the part of boost_db that restores the EQ loss
    eq: bool = False            # the output is through the EQ
    input_db: np.ndarray = field(default_factory=lambda: np.zeros(0))  # highest DRC input
    notches: List["Notch"] = field(default_factory=list)  # in the de-emphasis filter

    @property
    def num_bands(self) -> int:
        return len(self.bands)

    @property
    def kind(self) -> str:
        return "drc" if self.num_bands == 1 else "mbdrc"

    @property
    def name(self) -> str:
        return "DRC" if self.num_bands == 1 else f"multiband DRC, {self.num_bands} bands"

    @property
    def unused_db(self) -> float:
        """Mean of the unused output range at full scale, allowed - output."""
        return float(np.mean(self.allowed_db - self.output_db)) if self.f.size else math.nan

    @property
    def excess_db(self) -> float:
        """Largest output over the allowed level, <= 0 when the limits are met."""
        return float(np.max(self.output_db - self.allowed_db)) if self.f.size else math.nan


@dataclass
class DesignOptions:
    """Design parameters."""

    margin_db: float = DEFAULT_MARGIN_DB
    knee: float = DEFAULT_KNEE_DB
    ratio: float = DEFAULT_RATIO
    boost_db: float = DEFAULT_BOOST_DB   # over the level without the EQ
    band_tol_db: float = DEFAULT_BAND_TOL_DB
    fs: int = FS
    eq_loss_db: float = 0.0              # level or loudness loss of the EQ before the DRC
    eq_f: Optional[Sequence[float]] = None   # EQ magnitude response
    eq_db: Optional[Sequence[float]] = None
    notch: bool = True                   # notches for narrow dips in multiband designs
    ignore_db: float = DEFAULT_IGNORE_DB     # 0 keeps all frequencies

    @property
    def total_boost_db(self) -> float:
        """The DRC gain under the thresholds: the boost and the EQ loss."""
        return max(self.boost_db + self.eq_loss_db, 0.0)

    def input_db(self, f: Sequence[float]) -> np.ndarray:
        """The highest DRC input of each frequency, a full scale sine
        through the EQ, at most 0 dBFS."""
        f = np.asarray(f, dtype=float)
        h = np.zeros(f.size)
        if self.eq_f is not None and self.eq_db is not None:
            h = np.interp(np.log10(f), np.log10(np.asarray(self.eq_f, dtype=float)),
                          np.asarray(self.eq_db, dtype=float))
        return np.minimum(h, 0.0)


def ignored_freqs(res: "thd.ThdResult", ignore_db: float) -> Tuple[List[float], List[str]]:
    """The lowest and highest frequencies whose response is ``ignore_db``
    or more under 1 kHz, e.g. the bass a small speaker does not play. Only
    the ends of the range are ignored. Returns the frequencies and notes."""
    if ignore_db <= 0:
        return [], []
    resp = thd.response_db(res)
    fr = [f for f in res.freqs if f in resp]
    out: List[float] = []
    for seq in (fr, fr[::-1]):
        for f in seq:
            if resp[f] > -ignore_db:
                break
            out.append(f)
    notes = []
    if out:
        notes.append("ignored, the response is under 1 kHz by " + ", ".join(
            f"{resp[f]:.0f} dB at {f:g} Hz" for f in sorted(out)))
    return sorted(set(out)), notes


def allowed_levels(res: "thd.ThdResult", margin_db: float, ignore_db: float = 0.0
                   ) -> Tuple[List[float], List[float], List[str]]:
    """The allowed output of each measured frequency at full scale input:
    the distortion limit less the margin, or the highest measured level
    where the threshold was not reached, at most 0 dBFS. Returns the
    frequencies, levels and the notes for frequencies without a limit."""
    freqs, levels = [], []
    ignored, notes = ignored_freqs(res, ignore_db)
    lowest = min(res.levels_db) if res.levels_db else 0.0
    for lim in res.limits():
        if lim.freq in ignored:
            continue
        if lim.reason == "no clean tone":
            notes.append(f"{lim.freq:g} Hz has no clean measurement, it is not used")
            continue
        if lim.reason == "below range":
            # Over the threshold already at the lowest level
            notes.append(f"{lim.freq:g} Hz exceeds the threshold at the lowest level "
                         f"{lowest:+g} dBFS, its limit is assumed 3 dB under it")
            level = lowest - 3.0 - margin_db
        elif lim.reason == "not reached":
            level = lim.level_db
        else:
            level = lim.level_db - margin_db
        freqs.append(lim.freq)
        levels.append(min(level, 0.0))
    return freqs, levels, notes


def check_grid(freqs: Sequence[float], levels: Sequence[float]
               ) -> Tuple[np.ndarray, np.ndarray]:
    """The allowed levels interpolated to a 1/12 octave grid on a log
    frequency axis."""
    f0, f1 = min(freqs), max(freqs)
    n = max(int(round(math.log(f1 / f0) / math.log(GRID_STEP))), 0)
    g = f0 * GRID_STEP ** np.arange(n + 1)
    g = np.unique(np.concatenate([g, np.asarray(freqs, dtype=float)]))
    a = np.interp(np.log10(g), np.log10(np.asarray(freqs, dtype=float)),
                  np.asarray(levels, dtype=float))
    return g, a


def predict_output(bands: List[Band], mags: np.ndarray, x_db=0.0) -> np.ndarray:
    """Output level in dBFS of a sine at ``x_db`` dBFS, a value or one for
    each frequency, the magnitude sum of the band outputs."""
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.sum(band_outputs(bands, mags, x_db), axis=0))


def band_outputs(bands: List[Band], mags: np.ndarray, x_db=0.0) -> np.ndarray:
    """Output amplitude (bands x freqs) of each band for a sine at ``x_db``
    dBFS, a value or one for each frequency."""
    x = 10 ** (np.asarray(x_db, dtype=float) / 20)
    out = np.zeros(mags.shape)
    for i, (b, m) in enumerate(zip(bands, mags)):
        c = b.coefs()
        out[i] = m * x if c is None else m * x * c.gain_array(m * x)
    return out


def solve_band(xs: np.ndarray, allowed_db: np.ndarray, knee: float, ratio: float,
               boost_db: float) -> Optional[float]:
    """Return the highest threshold, the least compression, whose output for
    the band input amplitudes ``xs`` stays under ``allowed_db``, with the
    master gain ``boost_db``. None if no compression is needed."""
    xs = np.asarray(xs, dtype=float)
    allowed = np.asarray(allowed_db, dtype=float)

    def ok(t: float) -> bool:
        c = band_coefs(t, knee, ratio, boost_db)
        with np.errstate(divide="ignore"):
            y = 20 * np.log10(xs * c.gain_array(xs))
        return bool(np.all(y <= allowed + 1e-6))

    if ok(0.0):
        return None
    lo, hi = -100.0, 0.0
    if not ok(lo):
        return lo
    for _ in range(30):
        mid = (lo + hi) / 2
        if ok(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _make_band(lower: float, xs: np.ndarray, allowed_db: np.ndarray,
               opt: DesignOptions) -> Band:
    boost = opt.total_boost_db
    t = solve_band(xs, allowed_db, opt.knee, opt.ratio, boost)
    if t is None and boost == 0:
        return Band(False, lower, target_db=0.0, knee=opt.knee, ratio=opt.ratio)
    thr = 0.0 if t is None else t
    c = band_coefs(thr, opt.knee, opt.ratio, boost)
    with np.errstate(divide="ignore"):
        top = float(np.max(20 * np.log10(xs * c.gain_array(xs)))) if xs.size else 0.0
    return Band(True, lower, thr, opt.knee, opt.ratio, c.post_gain, target_db=top)


def design_bands(crossovers: Sequence[float], g: np.ndarray, a: np.ndarray,
                 opt: DesignOptions, max_iter: int = 40,
                 notches: Sequence[Notch] = ()) -> Design:
    """Design the band DRCs for the given crossover frequencies so that the
    output for a full scale sine through the EQ, the bands and the
    ``notches`` after them stays under the allowed levels ``a`` at the grid
    frequencies ``g``.

    The threshold of each band is solved for its own frequencies, those
    where it is the strongest band, and lowered where the outputs of the
    bands add up over the allowed level. A notch lowers the output after
    the bands, the bands may give that much more at its frequency."""
    xo = sorted(float(v) for v in crossovers)
    mags = band_mags(g, xo, opt.fs)
    nb = mags.shape[0]
    x_db = opt.input_db(g)
    x_in = 10 ** (x_db / 20)
    notch_db = np.zeros(g.size)
    for n in notches:
        notch_db = notch_db + n.response_db(g, opt.fs)
    a_out = a
    a = a - notch_db          # the allowed band sum before the notches
    dom = np.argmax(mags, axis=0)
    own = []
    for b in range(nb):
        k = dom == b
        if not np.any(k):
            k = mags[b] >= 0.5
        if not np.any(k):
            k = np.ones(g.size, dtype=bool)
        own.append(k)
    lowers = [0.0] + xo
    delta = np.zeros(nb)
    bands: List[Band] = []
    y = np.zeros(g.size)
    for _ in range(max_iter):
        bands = [_make_band(lowers[b], x_in[own[b]] * mags[b][own[b]], a[own[b]] - delta[b],
                            opt) for b in range(nb)]
        out = band_outputs(bands, mags, x_db)
        with np.errstate(divide="ignore"):
            y = 20 * np.log10(np.sum(out, axis=0))
        excess = y - a
        if np.max(excess) <= 0.05:
            break
        dec = np.zeros(nb)
        for i in np.nonzero(excess > 0.05)[0]:
            b = int(np.argmax(out[:, i]))
            dec[b] = max(dec[b], excess[i])
        delta = delta + dec + 0.05
    return Design(bands, xo, opt.total_boost_db, g, a_out, y + notch_db,
                  eq_loss_db=opt.eq_loss_db,
                  eq=opt.eq_db is not None, input_db=x_db, notches=list(notches))


def _segments(levels: Sequence[float], freqs: Sequence[float], nb: int) -> Optional[List[float]]:
    """Initial crossovers: split the measured frequencies into ``nb``
    contiguous groups minimizing the sum of the level over the group
    minimum, the output range a band DRC would waste, with the
    crossovers between the groups at least an octave apart."""
    n = len(levels)
    if nb == 1:
        return []
    if n < nb:
        return None
    lv = np.asarray(levels, dtype=float)
    fr = np.asarray(freqs, dtype=float)

    def xo(i: int) -> float:       # crossover between point i - 1 and i
        return math.sqrt(fr[i - 1] * fr[i])

    def cost(i: int, j: int) -> float:  # points i .. j - 1
        seg = lv[i:j]
        return float(np.sum(seg - np.min(seg)))

    inf = math.inf
    # best[k][j]: k groups covering points 0 .. j - 1, ending with a crossover at j
    best: List[Dict[int, Tuple[float, List[int]]]] = [dict() for _ in range(nb + 1)]
    best[0][0] = (0.0, [])
    for k in range(1, nb + 1):
        for j in range(1, n + 1):
            if (k == nb) != (j == n):
                continue
            cand = (inf, [])
            for i, (c0, cuts) in best[k - 1].items():
                if i >= j:
                    continue
                if cuts and j < n and xo(j) / xo(cuts[-1]) < MIN_XOVER_RATIO:
                    continue
                c = c0 + cost(i, j)
                if c < cand[0]:
                    cand = (c, cuts + ([j] if j < n else []))
            if cand[0] < inf:
                best[k][j] = cand
    if n not in best[nb]:
        return None
    return [xo(j) for j in best[nb][n][1]]


def _valid(xo: Sequence[float], f_lo: float, f_hi: float) -> bool:
    if any(v <= f_lo or v >= f_hi for v in xo):
        return False
    return all(b / a >= MIN_XOVER_RATIO * 0.999 for a, b in zip(xo, xo[1:]))


def design_multiband(nb: int, freqs: Sequence[float], levels: Sequence[float],
                     opt: DesignOptions, prev: Optional[Design] = None,
                     notches: Sequence[Notch] = ()) -> Optional[Design]:
    """Design a DRC with ``nb`` bands (1 = single band DRC). The crossovers
    start from the segmentation of the limits, or from the crossovers of
    ``prev``, a design with one band less, with one crossover added, and
    are refined in 1/6 octave steps. Returns None if the measured range is
    too narrow for the bands."""
    g, a = check_grid(freqs, levels)
    if nb == 1:
        return design_bands([], g, a, opt)
    f_lo, f_hi = min(freqs), max(freqs)
    seeds = []
    # The segmentation sees a notched dip at the level of its neighbors
    seg = list(levels)
    for n in notches:
        if n.freq in freqs:
            seg[list(freqs).index(n.freq)] -= n.gain_db
    xo = _segments(seg, freqs, nb)
    if xo is not None and _valid(xo, f_lo, f_hi):
        seeds.append(xo)
    if prev is not None and prev.num_bands == nb - 1:
        n = int(math.floor(math.log(f_hi / f_lo) / math.log(XOVER_STEP)))
        for i in range(1, n):
            cand = sorted(list(prev.crossovers) + [f_lo * XOVER_STEP ** i])
            if _valid(cand, f_lo, f_hi):
                seeds.append(cand)
    starts = [design_bands(x, g, a, opt, notches=notches) for x in seeds]
    starts = [d for d in starts if d.excess_db <= 0.05]
    if not starts:
        return None
    best = min(starts, key=lambda d: d.unused_db)
    improved = True
    passes = 0
    while improved and passes < 20:
        improved = False
        passes += 1
        for j in range(len(best.crossovers)):
            for step in (-2, -1, 1, 2):
                cand = list(best.crossovers)
                cand[j] = cand[j] * XOVER_STEP ** step
                if not _valid(cand, f_lo, f_hi):
                    continue
                d = design_bands(cand, g, a, opt, notches=notches)
                if d.excess_db <= 0.05 and d.unused_db < best.unused_db - 0.01:
                    best = d
                    improved = True
    return best


@dataclass
class Proposal:
    """Designs for 1 - 4 bands and the recommended one."""

    designs: List[Design]
    recommended: Optional[Design]
    freqs: List[float]
    levels: List[float]
    notes: List[str] = field(default_factory=list)
    limited: bool = True        # some frequency has a distortion limit
    selected: bool = False      # the number of bands was given


def propose(res: "thd.ThdResult", opt: Optional[DesignOptions] = None,
            bands: Optional[int] = None) -> Proposal:
    """Design a DRC and multiband DRCs with 2 - 4 bands for the measured
    limits. The recommendation is the design with the fewest bands whose
    mean unused output range is within ``band_tol_db`` of the best, or the
    design with ``bands`` bands."""
    opt = opt or DesignOptions()
    freqs, levels, notes = allowed_levels(res, opt.margin_db, opt.ignore_db)
    notches = find_notches(freqs, levels) if opt.notch else []
    if len(freqs) < 2:
        raise ValueError("At least two frequencies with a measurement are needed")
    limited = any(lim.reason not in ("not reached", "no clean tone") for lim in res.limits())
    designs: List[Design] = []
    for nb in range(1, MAX_BANDS + 1):
        d = design_multiband(nb, freqs, levels, opt, designs[-1] if designs else None,
                             notches if nb > 1 else ())
        if d is not None:
            designs.append(d)
        elif bands == nb:
            notes.append(f"The measured range is too narrow for {nb} bands an octave apart")
    if bands is not None:
        rec = next((d for d in designs if d.num_bands == bands), None)
    else:
        best = min(d.unused_db for d in designs)
        rec = next(d for d in designs if d.unused_db <= best + opt.band_tol_db)
    return Proposal(designs, rec, freqs, levels, notes, limited, bands is not None)


def describe(design: Design) -> List[str]:
    """Human readable band parameters of a design."""
    boost = f"boost {design.boost_db:+.1f} dB"
    if design.eq_loss_db:
        boost += (f" ({design.boost_db - design.eq_loss_db:+.1f} dB over the level without "
                  f"the EQ, EQ loss {design.eq_loss_db:.1f} dB)")
    lines = [f"{design.name}: mean unused range at full scale {design.unused_db:.1f} dB, "
             f"{boost}"]
    if design.crossovers:
        lines.append("  crossovers " + ", ".join(f"{v:.0f} Hz" for v in design.crossovers))
    for n in design.notches:
        lines.append(f"  notch {n.freq:g} Hz {n.gain_db:+.1f} dB Q {n.q:g} after the bands "
                     "(de-emphasis filter)")
    edges = [0.0] + list(design.crossovers) + [math.inf]
    for i, b in enumerate(design.bands):
        rng = f"{edges[i]:.0f} - {edges[i + 1]:.0f} Hz" if math.isfinite(edges[i + 1]) \
            else f"{edges[i]:.0f} Hz -"
        if design.num_bands == 1:
            rng = "all"
        if not b.enabled:
            lines.append(f"  band {i + 1} ({rng}): off, no limiting needed")
            continue
        lines.append(f"  band {i + 1} ({rng}): threshold {b.threshold:.1f} dB, knee "
                     f"{b.knee:g} dB, ratio {b.ratio:g}, post gain {b.post_gain:+.1f} dB, "
                     f"highest output {b.target_db:+.1f} dBFS")
    return lines


def report(prop: Proposal) -> List[str]:
    """Human readable summary of a proposal."""
    lines = []
    if not prop.limited:
        lines.append("No frequency reached the distortion threshold, the speaker needs no "
                     "limiting in the measured range.")
    lines.append("Bands  mean unused range at full scale")
    for d in prop.designs:
        mark = ("  <- selected" if prop.selected else "  <- recommended") \
            if d is prop.recommended else ""
        lines.append(f"  {d.num_bands}    {d.unused_db:5.1f} dB{mark}")
    for n in prop.notes:
        lines.append(f"Note: {n}")
    if prop.recommended is not None:
        lines.append("")
        lines += describe(prop.recommended)
    return lines
