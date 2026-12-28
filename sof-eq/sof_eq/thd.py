# SPDX-License-Identifier: BSD-3-Clause
"""Speaker distortion limits with a stepped sine level and frequency sweep.

The speaker plays short sine bursts at 1/3 octave (or octave) frequencies
while a microphone captures them. The level is raised in steps, all the
frequencies of one level are played in one aplay run. A frequency is no
longer played once its THD+N (or THD) exceeds the threshold, or the
microphone clips, so the speaker is not driven further into distortion
at that frequency. The short bursts and the gaps between them keep the
thermal stress of the speaker and the noise exposure of the people near
the device low.

The result is the distortion of each measured frequency and level and the
highest level of each frequency that stays under the threshold, the
distortion limit. The limits are in dBFS at the speaker PCM, measured with
the SOF EQ and DRC set to pass-through and the user volume at maximum,
the same scale as the output of a DRC or multiband DRC.

THD+N is computed as in AES17, the RMS of the capture without the
fundamental relative to the RMS of the whole capture, in the band from
half the tone frequency to 20 kHz. The band starts there and not at 20 Hz
so that the low frequency rumble of a room does not hide the distortion,
the harmonics and a subharmonic at half the frequency are in it.
THD is the RMS sum of the 2nd to 10th harmonics relative to the
fundamental. A Blackman-Harris window keeps the leakage of the
fundamental under the residual also when the capture clock drifts.
"""

from __future__ import annotations

import csv
import math
import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import signal

from . import mls
from .target import Target
from .wavio import encode_wav

FS = 48000
TONE_T_S = 0.3            # tone burst length
FADE_T_S = 0.02           # raised cosine fade in and out of a burst
GAP_T_S = 0.2             # silence after each burst
ANALYSIS_T_S = 0.2        # analysed middle part of a burst, 5 Hz bins
MARK_A_DB = -20.0         # level of the start marker chirp
LEAD_T_S = 0.6            # silence after the marker, the noise is measured here
TAIL_T_S = 0.3            # silence after the last burst
F_BAND = (20.0, 20000.0)  # THD+N measurement band
N_HARMONICS = 10          # highest harmonic in THD
NOTCH_BINS = 6            # fundamental and harmonics: peak bin +/- this
CAPTURE_CLIP_DB = -1.0    # capture peak over this is clipping
MIN_SNR_DB = 10.0         # a tone this much over the noise is detected

DEFAULT_F_MIN = 100.0
DEFAULT_F_MAX = 10000.0
DEFAULT_LEVELS = "-30:0:3"
DEFAULT_THRESHOLD_PCT = 3.0

# Point status
PASS = "pass"
FAIL = "fail"             # over the threshold, the frequency is stopped
CLIP = "clip"             # microphone clipping, the frequency is stopped
NO_TONE = "no-tone"       # the tone is not over the noise
NOISY = "noise"           # THD+N over the threshold because of the noise


class ThdError(RuntimeError):
    """Raised when the test signal cannot be found in a capture."""


def band_freqs(f_min: float = DEFAULT_F_MIN, f_max: float = DEFAULT_F_MAX,
               fraction: int = 3) -> List[float]:
    """Return the 1/``fraction`` octave nominal frequencies in f_min..f_max,
    the ISO 266 R10 series (100, 125, 160, ...) for 1/3 octave and every
    third of them (125, 250, 500, ...) for octave bands."""
    if fraction not in (1, 3):
        raise ValueError("fraction must be 1 or 3")
    r10 = (1.0, 1.25, 1.6, 2.0, 2.5, 3.15, 4.0, 5.0, 6.3, 8.0)
    out = []
    for e in range(0, 6):
        for i, m in enumerate(r10):
            f = round(m * 10 ** e, 6)
            if fraction == 1 and (e * 10 + i) % 3 != 0:
                continue
            if f_min * 0.999 <= f <= f_max * 1.001:
                out.append(f)
    return out


def parse_levels(spec: str) -> List[float]:
    """Parse 'START:STOP:STEP' (dBFS) or a comma separated list of levels.
    Returns the levels in ascending order."""
    if ":" in spec:
        parts = [float(v) for v in spec.split(":")]
        if len(parts) != 3 or parts[2] <= 0 or parts[0] > parts[1]:
            raise ValueError(f"Bad level range {spec!r}, use START:STOP:STEP")
        n = int(math.floor((parts[1] - parts[0]) / parts[2] + 1e-9))
        levels = [parts[0] + i * parts[2] for i in range(n + 1)]
    else:
        levels = [float(v) for v in spec.split(",") if v.strip()]
    if not levels:
        raise ValueError("No levels")
    if max(levels) > 0:
        raise ValueError("Levels must be at most 0 dBFS")
    return sorted(levels)


def metric_name(metric: str) -> str:
    """Display name of a metric."""
    return "THD+N" if metric == "thdn" else "THD"


def db(x: float) -> float:
    """Ratio in dB, -inf for zero."""
    return 20 * math.log10(x) if x > 0 else -math.inf


def pct_to_db(pct: float) -> float:
    """Distortion ratio in percent to dB."""
    return db(pct / 100.0)


@dataclass
class Layout:
    """Sample positions of the marker, noise window and bursts in a level
    signal, relative to the start of the marker."""

    fs: int
    freqs: List[float]

    @property
    def n_mark(self) -> int:
        return int(round(mls.MARK_T_S * self.fs))

    @property
    def n_tone(self) -> int:
        return int(round(TONE_T_S * self.fs))

    @property
    def n_gap(self) -> int:
        return int(round(GAP_T_S * self.fs))

    @property
    def n_win(self) -> int:
        return int(round(ANALYSIS_T_S * self.fs))

    def tone_start(self, i: int) -> int:
        """Start of burst ``i``."""
        return self.n_mark + int(round(LEAD_T_S * self.fs)) + i * (self.n_tone + self.n_gap)

    def tone_window(self, i: int) -> int:
        """Start of the analysis window of burst ``i``, the middle part."""
        return self.tone_start(i) + (self.n_tone - self.n_win) // 2

    def noise_window(self) -> int:
        """Start of the noise analysis window, the end of the lead silence."""
        return self.tone_start(0) - self.n_win - self.n_gap // 2

    @property
    def length(self) -> int:
        return self.tone_start(len(self.freqs)) + int(round(TAIL_T_S * self.fs))


def marker(fs: int = FS) -> np.ndarray:
    """The start marker, the sof-eq MLS up chirp at MARK_A_DB."""
    return mls.sync_chirp(fs, "up") * 10 ** ((MARK_A_DB - mls.MARK_A_DB) / 20)


def level_signal(freqs: Sequence[float], level_db: float, fs: int = FS) -> np.ndarray:
    """Return the test signal of one level: the marker, a silence and a
    burst of each frequency with a gap after it. The sine peak is
    ``level_db`` dBFS."""
    lay = Layout(fs, list(freqs))
    x = np.zeros(lay.length)
    x[:lay.n_mark] = marker(fs)
    n_fade = int(round(FADE_T_S * fs))
    ramp = 0.5 * (1 - np.cos(np.pi * np.arange(n_fade) / n_fade))
    env = np.ones(lay.n_tone)
    env[:n_fade] = ramp
    env[-n_fade:] = ramp[::-1]
    a = 10 ** (level_db / 20)
    t = np.arange(lay.n_tone) / fs
    for i, f in enumerate(freqs):
        s = lay.tone_start(i)
        x[s:s + lay.n_tone] = a * env * np.sin(2 * np.pi * f * t)
    return x


def find_marker(x: np.ndarray, fs: int = FS, seek_s: float = 5.0) -> Tuple[int, int]:
    """Return (start sample of the marker, channel) in the capture ``x``
    (samples x channels). The channel with the strongest marker is used.
    Raises ThdError if no channel has the marker."""
    x = np.atleast_2d(np.asarray(x, dtype=float).T).T
    ref = marker(fs)
    n = min(int(round(seek_s * fs)), x.shape[0])
    best = None
    for ch in range(x.shape[1]):
        seg = x[:n, ch]
        if not np.any(seg):
            continue
        r = signal.correlate(seg, ref, mode="valid", method="fft")
        if r.size == 0:
            continue
        r2 = r ** 2
        k = int(np.argmax(r2))
        # The marker must stand out of the correlation of the noise
        score = r2[k] / (np.median(r2) + 1e-30)
        if score > 100 and (best is None or score > best[2]):
            # The direct sound, the first lag close to the maximum
            k = int(np.nonzero(r2 > 0.5 * r2[k])[0][0])
            best = (k, ch, score)
    if best is None:
        raise ThdError("The start marker was not found in the capture, check the devices "
                       "and the levels")
    return best[0], best[1]


@dataclass
class ToneAnalysis:
    """Distortion of one captured burst."""

    freq: float               # measured fundamental frequency
    fund_db: float            # fundamental RMS level in dBFS of the capture
    thdn: float               # THD+N ratio, relative to the total
    thd: float                # THD ratio, relative to the fundamental
    harmonics_db: List[float] = field(default_factory=list)  # 2nd, 3rd, ... re fundamental
    peak_db: float = -math.inf  # capture sample peak in dBFS
    thd_floor: float = 0.0      # THD of the noise in the harmonic windows


def _power_spectrum(x: np.ndarray) -> np.ndarray:
    """One sided power spectrum of a Blackman-Harris windowed block,
    scaled so that the sum over the bins of a tone is its mean power."""
    n = x.size
    w = signal.windows.blackmanharris(n, sym=False)
    p = np.abs(np.fft.rfft(x * w)) ** 2 / (n * np.sum(w ** 2))
    p[1:] *= 2
    if n % 2 == 0:
        p[-1] /= 2
    return p


def _peak_bin(p: np.ndarray, k: int, search: int) -> int:
    lo, hi = max(k - search, 1), min(k + search, p.size - 1)
    return lo + int(np.argmax(p[lo:hi + 1]))


def tone_band(f0: float) -> Tuple[float, float]:
    """The THD+N band of a ``f0`` Hz tone."""
    return max(F_BAND[0], f0 / 2), F_BAND[1]


def analyze_tone(x: np.ndarray, f0: float, fs: int = FS,
                 band: Optional[Tuple[float, float]] = None,
                 noise: Optional[np.ndarray] = None) -> ToneAnalysis:
    """Return the distortion of a capture block ``x`` of a ``f0`` Hz tone.
    With ``noise``, a silent block of the same length, the noise power in
    each harmonic window is removed from the harmonic, so THD is the
    distortion over the noise, and thd_floor is the THD of the noise."""
    band = band or tone_band(f0)
    x = np.asarray(x, dtype=float)
    p = _power_spectrum(x)
    pn = _power_spectrum(np.asarray(noise, dtype=float)) if noise is not None \
        else np.zeros_like(p)
    df = fs / x.size
    k_lo = max(int(math.ceil(band[0] / df)), 1)
    k_hi = min(int(math.floor(min(band[1], fs / 2) / df)), p.size - 1)
    # The capture clock may differ some 0.1 % from the playback clock
    kf = _peak_bin(p, int(round(f0 / df)), max(2, int(round(0.005 * f0 / df))))
    f_meas = kf * df
    a, b = max(kf - NOTCH_BINS, 0), min(kf + NOTCH_BINS, p.size - 1)
    p_fund = float(np.sum(p[a:b + 1]))
    p_total = float(np.sum(p[k_lo:k_hi + 1]))
    p_resid = max(p_total - float(np.sum(p[max(a, k_lo):min(b, k_hi) + 1])), 0.0)
    harm = []
    p_harm = 0.0
    p_floor = 0.0
    for h in range(2, N_HARMONICS + 1):
        kh = int(round(h * f_meas / df))
        if kh + NOTCH_BINS > k_hi:
            break
        kh = _peak_bin(p, kh, 2)
        ph = float(np.sum(p[kh - NOTCH_BINS:kh + NOTCH_BINS + 1]))
        phn = float(np.sum(pn[kh - NOTCH_BINS:kh + NOTCH_BINS + 1]))
        harm.append(10 * math.log10(ph / p_fund) if ph > 0 and p_fund > 0 else -math.inf)
        p_harm += max(ph - phn, 0.0)
        p_floor += phn
    thdn = math.sqrt(p_resid / p_total) if p_total > 0 else math.inf
    thd = math.sqrt(p_harm / p_fund) if p_fund > 0 else math.inf
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    floor = math.sqrt(p_floor / p_fund) if p_fund > 0 else math.inf
    return ToneAnalysis(f_meas, 10 * math.log10(p_fund) if p_fund > 0 else -math.inf,
                        thdn, thd, harm, db(peak), floor)


def noise_level_db(x: np.ndarray, fs: int = FS, band: Tuple[float, float] = F_BAND) -> float:
    """RMS level in dBFS of a silent capture block in ``band``."""
    p = _power_spectrum(np.asarray(x, dtype=float))
    df = fs / len(x)
    k_lo = max(int(math.ceil(band[0] / df)), 1)
    k_hi = min(int(math.floor(min(band[1], fs / 2) / df)), p.size - 1)
    pn = float(np.sum(p[k_lo:k_hi + 1]))
    return 10 * math.log10(pn) if pn > 0 else -math.inf


@dataclass
class ThdPoint:
    """Measured distortion of one frequency and level."""

    freq: float               # nominal frequency
    level_db: float           # played sine peak level in dBFS
    status: str
    thdn: float = math.nan
    thd: float = math.nan
    fund_db: float = math.nan  # captured fundamental RMS dBFS
    harmonics_db: List[float] = field(default_factory=list)
    peak_db: float = math.nan  # capture peak dBFS

    def metric(self, name: str) -> float:
        """The THD+N or THD ratio."""
        return self.thdn if name == "thdn" else self.thd


@dataclass
class Limit:
    """Distortion limit of one frequency."""

    freq: float
    level_db: Optional[float]  # interpolated threshold crossing, None if under the range
    last_pass_db: Optional[float]
    first_fail_db: Optional[float]
    reason: str                # "threshold", "clip", "not reached", "below range",
    #                            "no clean tone", "threshold, noisy", "clip, noisy"


@dataclass
class ThdConfig:
    """Measurement devices and sweep options."""

    speaker: str
    mic: str
    speaker_channels: int = 2
    play_channel: Optional[int] = None   # 1-based, None plays all channels
    mic_channels: int = 1
    rec_format: str = "S16_LE"
    fs: int = FS
    freqs: List[float] = field(default_factory=band_freqs)
    levels_db: List[float] = field(default_factory=lambda: parse_levels(DEFAULT_LEVELS))
    threshold_pct: float = DEFAULT_THRESHOLD_PCT
    metric: str = "thdn"                 # "thdn" or "thd"
    simulate: bool = False
    confirm: bool = True                 # repeat a failed burst before stopping


@dataclass
class ThdResult:
    """All measured points, the noise level and the limits."""

    freqs: List[float]
    levels_db: List[float]
    threshold_pct: float
    metric: str
    points: List[ThdPoint] = field(default_factory=list)
    noise_db: float = math.nan
    warnings: List[str] = field(default_factory=list)
    vendor: str = ""            # DMI sys_vendor and product_name of the device
    product: str = ""

    def point(self, freq: float, level_db: float) -> Optional[ThdPoint]:
        for pt in self.points:
            if pt.freq == freq and pt.level_db == level_db:
                return pt
        return None

    def limits(self) -> List[Limit]:
        """Return the distortion limit of each frequency."""
        return compute_limits(self.points, self.freqs, self.threshold_pct, self.metric)


def compute_limits(points: List[ThdPoint], freqs: Sequence[float], threshold_pct: float,
                   metric: str) -> List[Limit]:
    """The distortion limit of each frequency: the level where the metric
    crosses the threshold, interpolated in dB between the last passed and
    the first failed level. Without a failed level the limit is the highest
    measured level, at least that much is clean."""
    thr = pct_to_db(threshold_pct)
    out = []
    for f in freqs:
        pts = sorted((p for p in points if p.freq == f), key=lambda p: p.level_db)
        passed = [p for p in pts if p.status == PASS]
        stop = next((p for p in pts if p.status in (FAIL, CLIP)), None)
        last = passed[-1] if passed else None
        if stop is None:
            if last is None:
                out.append(Limit(f, None, None, None, "no clean tone"))
            else:
                out.append(Limit(f, last.level_db, last.level_db, None, "not reached"))
            continue
        reason = "threshold" if stop.status == FAIL else "clip"
        if last is None:
            below = [p for p in pts if p.level_db < stop.level_db]
            if below:
                # Only noisy points under the failure, no interpolation
                lv = below[-1].level_db
                out.append(Limit(f, lv, None, stop.level_db, reason + ", noisy"))
            else:
                out.append(Limit(f, None, None, stop.level_db, "below range"))
            continue
        level = last.level_db
        if stop.status == FAIL:
            m0, m1 = db(last.metric(metric)), db(stop.metric(metric))
            if math.isfinite(m0) and math.isfinite(m1) and m1 > m0:
                t = min(max((thr - m0) / (m1 - m0), 0.0), 1.0)
                level = last.level_db + t * (stop.level_db - last.level_db)
        out.append(Limit(f, level, last.level_db, stop.level_db, reason))
    return out


def classify(ana: ToneAnalysis, noise_db: float, threshold_pct: float, metric: str) -> str:
    """Status of an analysed burst.

    At the low levels the THD+N of a quiet speaker is the noise of the room
    and the microphone. The noise ratio is removed from the THD+N, and a
    burst whose noise ratio alone is over the threshold is NOISY: it is not
    a pass and the frequency is measured again at the next level. The
    harmonics over the noise in their own windows, the noise corrected
    THD, still fail a NOISY burst, e.g. a weak bass tone whose harmonics
    rise far over the noise.
    """
    if ana.peak_db > CAPTURE_CLIP_DB:
        return CLIP
    thr = threshold_pct / 100.0
    # Harmonics clearly over their noise, measured also for a weak tone:
    # the noise corrected THD over the threshold and 6 dB over its noise
    detectable = ana.thd_floor < thr / 2 or ana.thd > 2 * ana.thd_floor
    harmonic_fail = ana.thd > thr and detectable
    if not math.isfinite(ana.fund_db) or ana.fund_db < noise_db + MIN_SNR_DB:
        return FAIL if harmonic_fail and math.isfinite(ana.fund_db) else NO_TONE
    if metric != "thdn":
        if ana.thd > thr:
            return FAIL if detectable else NOISY
        return PASS if ana.thd_floor < thr else NOISY
    n = 10 ** ((noise_db - ana.fund_db) / 20)
    d = math.sqrt(max(ana.thdn ** 2 - n ** 2, 0.0))
    if d > thr and n < thr:
        return FAIL
    if n < thr:
        return PASS
    return FAIL if harmonic_fail else NOISY


def analyze_level(x: np.ndarray, freqs: Sequence[float], level_db: float, cfg: ThdConfig
                  ) -> Tuple[List[ThdPoint], float]:
    """Analyse the capture of one level. Returns the points and the noise
    level in dBFS. Raises ThdError if the marker is not found."""
    d, ch = find_marker(x, cfg.fs)
    y = np.atleast_2d(np.asarray(x, dtype=float).T).T[:, ch]
    lay = Layout(cfg.fs, list(freqs))
    if d + lay.length - int(round(TAIL_T_S * cfg.fs)) > y.size:
        raise ThdError("The capture ended before the test signal, the capture is too short")
    s = d + lay.noise_window()
    silence = y[s:s + lay.n_win]
    noise = noise_level_db(silence, cfg.fs)
    pts = []
    for i, f in enumerate(freqs):
        s = d + lay.tone_window(i)
        ana = analyze_tone(y[s:s + lay.n_win], f, cfg.fs, noise=silence)
        # The capture peak of the whole burst, also the fades
        s0 = d + lay.tone_start(i)
        ana.peak_db = db(float(np.max(np.abs(y[s0:s0 + lay.n_tone]))))
        noise_f = noise_level_db(silence, cfg.fs, tone_band(f))
        pts.append(ThdPoint(f, level_db, classify(ana, noise_f, cfg.threshold_pct, cfg.metric),
                            ana.thdn, ana.thd, ana.fund_db, ana.harmonics_db, ana.peak_db))
    return pts, noise


def simulate_capture(x: np.ndarray, fs: int = FS, nch: int = 1, seed: int = 1) -> np.ndarray:
    """Capture of ``x`` through a simulated speaker and microphone, for the
    self test and the tests. The speaker distorts with a 2nd and 3rd order
    nonlinearity of its cone excursion, which grows under the 400 Hz
    resonance, and has a buzzing resonance at 3.5 kHz. The amplifier clips
    at full scale. The microphone adds noise at -80 dBFS and a delay."""
    x = np.asarray(x, dtype=float)
    if x.ndim > 1:
        x = x.mean(axis=1)
    b, a = signal.iirpeak(400.0, 1.0, fs=fs)
    lp_b, lp_a = signal.butter(2, 400.0, fs=fs)
    exc = 3.0 * signal.lfilter(lp_b, lp_a, x) + 0.5 * signal.lfilter(b, a, x)
    rb, ra = signal.iirpeak(3500.0, 8.0, fs=fs)
    buzz = 4.0 * signal.lfilter(rb, ra, x)
    y = x + 0.08 * exc ** 2 + 0.12 * exc ** 3 + 0.05 * buzz ** 3
    y = np.clip(y, -1.0, 1.0)
    rng = np.random.default_rng(seed)
    pad = int(0.5 * fs)
    out = np.zeros(y.size + 2 * pad)
    out[pad:pad + y.size] = 0.3 * y
    out += 10 ** (-80 / 20) * rng.standard_normal(out.size) * math.sqrt(2)
    return np.tile(out[:, None], (1, nch))


def measure_thd(target: Target, cfg: ThdConfig, log: Callable[[str], None] = print,
                capture: Optional[Callable[[np.ndarray], np.ndarray]] = None) -> ThdResult:
    """Run the level and frequency sweep. ``capture`` plays a level signal
    (samples, mono) and returns the capture, by default with aplay and
    arecord on ``target``."""
    from . import measure

    if capture is None:
        if cfg.simulate:
            def capture(x: np.ndarray) -> np.ndarray:
                return simulate_capture(x, cfg.fs, cfg.mic_channels)
        else:
            mcfg = measure.MeasureConfig(speaker=cfg.speaker, mic=cfg.mic,
                                         speaker_channels=cfg.speaker_channels,
                                         mic_channels=cfg.mic_channels,
                                         rec_format=cfg.rec_format, fs=cfg.fs)

            def capture(x: np.ndarray) -> np.ndarray:
                play = np.zeros((x.size, cfg.speaker_channels))
                if cfg.play_channel:
                    play[:, cfg.play_channel - 1] = x
                else:
                    play[:, :] = x[:, None]
                t_cap = int(math.ceil(x.size / cfg.fs + 3.0))
                return measure._capture_while_playing(target, mcfg,
                                                      encode_wav(play, cfg.fs, 16), t_cap)
    res = ThdResult(list(cfg.freqs), list(cfg.levels_db), cfg.threshold_pct, cfg.metric)
    active = list(cfg.freqs)
    noise = []
    for level in cfg.levels_db:
        if not active:
            break
        log(f"Level {level:+.1f} dBFS: {len(active)} frequencies, "
            f"{len(active) * (TONE_T_S + GAP_T_S):.1f} s")
        x = level_signal(active, level, cfg.fs)
        pts, nd = analyze_level(capture(x), active, level, cfg)
        noise.append(nd)
        failed = [p.freq for p in pts if p.status == FAIL]
        if cfg.confirm and failed:
            # A noise transient in the room fails many frequencies at once,
            # play the failed ones again at the same level
            log(f"  repeat {', '.join(_fmt_freq(f) for f in failed)} Hz")
            again, _nd = analyze_level(capture(level_signal(failed, level, cfg.fs)), failed,
                                       level, cfg)
            by_freq = {p.freq: p for p in again}
            for i, p in enumerate(pts):
                q = by_freq.get(p.freq)
                if q is None:
                    continue
                if q.status != FAIL:
                    res.warnings.append(
                        f"{_fmt_freq(p.freq)} Hz at {level:+.1f} dBFS: "
                        f"{metric_name(cfg.metric)} {p.metric(cfg.metric) * 100:.1f} % was not "
                        f"repeated ({q.metric(cfg.metric) * 100:.1f} %), a noise transient?")
                pts[i] = q
        res.points.extend(pts)
        stopped = [p for p in pts if p.status in (FAIL, CLIP)]
        for p in stopped:
            what = "microphone clips" if p.status == CLIP else \
                f"{metric_name(cfg.metric)} {p.metric(cfg.metric) * 100:.1f} %"
            log(f"  {_fmt_freq(p.freq)} Hz stopped: {what}")
            if p.status == CLIP:
                res.warnings.append(f"{_fmt_freq(p.freq)} Hz: the microphone clips at "
                                    f"{level:+.1f} dBFS, reduce the microphone gain")
        if all(p.status in (NO_TONE, NOISY) for p in pts) and level >= -12:
            raise ThdError(f"No tone is detected at {level:+.1f} dBFS, check the devices "
                           "and the levels")
        active = [f for f in active if f not in {p.freq for p in stopped}]
    res.noise_db = float(np.median(noise)) if noise else math.nan
    lowest = cfg.levels_db[0]
    quiet = [p for p in res.points if p.level_db == lowest and p.status in (NO_TONE, NOISY)]
    if quiet:
        res.warnings.append(f"{len(quiet)} frequencies are not over the noise at "
                            f"{lowest:+.1f} dBFS, check the microphone gain")
    return res


def _fmt_freq(f: float) -> str:
    return f"{f:g}"


CSV_FIELDS = ["freq_hz", "level_dbfs", "status", "thdn_pct", "thd_pct", "fund_dbfs",
              "peak_dbfs"] + [f"h{h}_db" for h in range(2, N_HARMONICS + 1)]


def _fmt(v: float, nd: int = 3) -> str:
    return "" if v is None or not math.isfinite(v) else f"{v:.{nd}f}"


def write_csv(path: str, res: ThdResult) -> None:
    """Write the measured points. Comment lines before the header carry the
    threshold, metric, noise level and levels."""
    with open(path, "w", newline="") as fh:
        fh.write(f"# sof-eq thd: metric={res.metric} threshold_pct={res.threshold_pct:g} "
                 f"noise_dbfs={_fmt(res.noise_db, 1)}\n")
        fh.write("# freqs_hz=" + ",".join(f"{f:g}" for f in res.freqs) + "\n")
        fh.write("# levels_dbfs=" + ",".join(f"{v:g}" for v in res.levels_db) + "\n")
        if res.vendor or res.product:
            fh.write(f"# vendor: {res.vendor}\n# product: {res.product}\n")
        for w in res.warnings:
            fh.write(f"# warning: {w}\n")
        wr = csv.writer(fh)
        wr.writerow(CSV_FIELDS)
        for p in res.points:
            harm = list(p.harmonics_db) + [math.nan] * (N_HARMONICS - 1 - len(p.harmonics_db))
            wr.writerow([f"{p.freq:g}", f"{p.level_db:g}", p.status, _fmt(p.thdn * 100, 4),
                         _fmt(p.thd * 100, 4), _fmt(p.fund_db, 2),
                         _fmt(p.peak_db, 2)] + [_fmt(h, 2) for h in harm])


def _float(s: str) -> float:
    return float(s) if s.strip() else math.nan


def read_csv(path: str) -> ThdResult:
    """Read a file written by :func:`write_csv`."""
    meta: Dict[str, str] = {}
    warnings = []
    rows = []
    with open(path, newline="") as fh:
        lines = fh.read().splitlines()
    body = []
    for line in lines:
        if line.startswith("# warning: "):
            warnings.append(line[len("# warning: "):])
        elif line.startswith("# vendor: ") or line.startswith("# product: "):
            k, v = line[2:].split(": ", 1)
            meta[k] = v
        elif line.startswith("#"):
            for tok in line[1:].split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    meta[k] = v
        elif line.strip():
            body.append(line)
    rd = csv.DictReader(body)
    if rd.fieldnames is None or "freq_hz" not in rd.fieldnames:
        raise ValueError(f"{path}: not a sof-eq thd file")
    for r in rd:
        harm = [_float(r.get(f"h{h}_db", "")) for h in range(2, N_HARMONICS + 1)]
        while harm and not math.isfinite(harm[-1]):
            harm.pop()
        rows.append(ThdPoint(float(r["freq_hz"]), float(r["level_dbfs"]), r["status"],
                             _float(r["thdn_pct"]) / 100, _float(r["thd_pct"]) / 100,
                             _float(r["fund_dbfs"]), harm, _float(r["peak_dbfs"])))
    freqs = [float(v) for v in meta.get("freqs_hz", "").split(",") if v] or \
        sorted({p.freq for p in rows})
    levels = [float(v) for v in meta.get("levels_dbfs", "").split(",") if v] or \
        sorted({p.level_db for p in rows})
    res = ThdResult(freqs, levels, float(meta.get("threshold_pct", DEFAULT_THRESHOLD_PCT)),
                    meta.get("metric", "thdn"), rows, warnings=warnings,
                    vendor=meta.get("vendor", ""), product=meta.get("product", ""))
    nd = meta.get("noise_dbfs", "")
    res.noise_db = float(nd) if nd else math.nan
    return res


def response_db(res: ThdResult, f_ref: float = 1000.0) -> Dict[float, float]:
    """The response of the speaker and the microphone at each frequency
    relative to ``f_ref``: the median of the captured fundamental less the
    played level over the levels where the tone is over the noise. A
    frequency without such points is left out."""
    resp: Dict[float, float] = {}
    for f in res.freqs:
        vals = [p.fund_db - p.level_db for p in res.points
                if p.freq == f and math.isfinite(p.fund_db)
                and p.status in (PASS, FAIL, NOISY)]
        if vals:
            resp[f] = float(np.median(vals))
    if not resp:
        return {}
    fr = sorted(resp)
    ref = float(np.interp(math.log10(f_ref), [math.log10(v) for v in fr], [resp[v] for v in fr]))
    return {f: v - ref for f, v in resp.items()}


def write_limits(path: str, res: ThdResult) -> None:
    """Write the distortion limit of each frequency."""
    with open(path, "w", newline="") as fh:
        fh.write(f"# sof-eq thd limits: metric={res.metric} "
                 f"threshold_pct={res.threshold_pct:g}\n")
        wr = csv.writer(fh)
        wr.writerow(["freq_hz", "limit_dbfs", "last_pass_dbfs", "first_fail_dbfs", "reason"])
        for lim in res.limits():
            wr.writerow([f"{lim.freq:g}", _fmt(lim.level_db, 2), _fmt(lim.last_pass_db, 1),
                         _fmt(lim.first_fail_db, 1), lim.reason])


def report(res: ThdResult) -> List[str]:
    """Human readable limit table."""
    lines = [f"Distortion limits, {metric_name(res.metric)} threshold {res.threshold_pct:g} % "
             f"({pct_to_db(res.threshold_pct):.1f} dB), noise {res.noise_db:.1f} dBFS:"]
    for lim in res.limits():
        lv = "      -" if lim.level_db is None else f"{lim.level_db:+7.1f}"
        lines.append(f"  {lim.freq:7g} Hz  {lv} dBFS  {lim.reason}")
    return lines


def save_result(res: ThdResult, data_dir: str, meas_id: str) -> List[str]:
    """Write thd-<id>.csv and thd-<id>-limits.csv. Returns the paths."""
    os.makedirs(data_dir, exist_ok=True)
    pts = os.path.join(data_dir, f"thd-{meas_id}.csv")
    lim = os.path.join(data_dir, f"thd-{meas_id}-limits.csv")
    write_csv(pts, res)
    write_limits(lim, res)
    return [pts, lim]


def unique_id(data_dir: str, base: str) -> str:
    """Append -2, -3, ... to ``base`` if a measurement already exists."""
    cand = base
    n = 2
    while os.path.exists(os.path.join(data_dir, f"thd-{cand}.csv")):
        cand = f"{base}-{n}"
        n += 1
    return cand


def sweep_time_s(n_freqs: int, n_levels: int) -> float:
    """Upper bound of the played signal length of a sweep in seconds."""
    lay = Layout(FS, [0.0] * n_freqs)
    return n_levels * lay.length / FS
