# SPDX-License-Identifier: BSD-3-Clause
"""Run an MLS frequency response measurement with aplay and arecord.

The test signal is played from each playback channel in turn while all
microphone channels are captured. Audio is streamed through the stdin of
aplay and the stdout of arecord, so the same code works for the local
machine and for a device over SSH without temporary files.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import numpy as np

from . import mls
from .target import Target, TargetError
from .wavio import decode_wav, encode_wav

# A capture channel is used only if its MLS correlation peak is at least
# this fraction of the best channel's, see mls.mls_peak()
MIN_REL_MLS_PEAK = 0.1
# A microphone calibration must cover at least this band, the soft edges
# of the default IIR fit band
CAL_F_MIN = 100.0
CAL_F_MAX = 12000.0
# and at least this absolute peak. A noise-only trace of the 1 s MLS peaks
# at about 0.02, the captures of a laptop speaker at about 0.5.
MIN_MLS_PEAK = 0.05

@dataclass
class MeasureConfig:
    """Measurement devices and options."""

    speaker: str
    mic: str
    speaker_channels: int = 2
    mic_channels: int = 1
    rec_format: str = "S16_LE"
    calibration: Optional[str] = None
    fs: int = mls.FS
    selftest: bool = False


@dataclass
class MeasureResult:
    """Measured responses, captures and the level warnings."""

    response: mls.MlsResponse
    captures: np.ndarray            # MLS part, samples x traces
    levels_db: List[List[float]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    capture_bits: int = 16          # WAV sample size to keep the capture precision


class MeasureError(RuntimeError):
    """Raised when the test signal cannot be found in a capture."""


def playback_device(speaker: str) -> str:
    """The test signal is S16_LE, play a hw: PCM through plughw: so that a
    PCM without S16_LE gets it converted, without loss to a wider format."""
    return "plug" + speaker if speaker.startswith("hw:") else speaker


def _capture_while_playing(target: Target, cfg: MeasureConfig, wav: bytes,
                           t_cap: int) -> np.ndarray:
    rec = target.popen(["arecord", "-q", "-D", cfg.mic, "-t", "wav", "-c", str(cfg.mic_channels),
                        "-f", cfg.rec_format, "-r", str(cfg.fs), "-d", str(t_cap), "-"])
    # The capture pipe must be drained while playing, otherwise arecord
    # blocks on the full pipe and loses the audio during the playback.
    done: dict = {}

    def drain() -> None:
        try:
            done["out"], done["err"] = rec.communicate(timeout=t_cap + 30)
        except subprocess.TimeoutExpired:
            rec.kill()
            done["out"], done["err"] = rec.communicate()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        time.sleep(1.0)
        target.run(["aplay", "-q", "-D", playback_device(cfg.speaker), "-"], input_bytes=wav,
                   timeout=t_cap + 30)
    except BaseException:
        rec.kill()
        reader.join()
        raise
    reader.join()
    out, err = done.get("out", b""), done.get("err", b"")
    if rec.returncode != 0:
        raise TargetError(f"arecord failed ({rec.returncode}): "
                          f"{err.decode(errors='replace').strip()}")
    x, fs = decode_wav(out)
    if fs != cfg.fs:
        raise MeasureError(f"Capture rate {fs} Hz, expected {cfg.fs} Hz")
    return x


def measure(target: Target, cfg: MeasureConfig,
            log: Callable[[str], None] = print) -> MeasureResult:
    """Measure the response from every speaker channel to every
    microphone channel. Traces are labeled p<play>-r<rec>."""
    # Parse the calibration before the captures, a bad file would
    # otherwise discard a completed measurement
    cal = mls.read_calibration(cfg.calibration) if cfg.calibration else None
    if cal is not None:
        # Also reject a calibration that does not cover the IIR fit band,
        # the response outside it would be dropped and the design would
        # correct there without calibrated data. The band includes the
        # 1 kHz plot alignment.
        if cal.f.min() > CAL_F_MIN or cal.f.max() < CAL_F_MAX:
            raise ValueError(f"The calibration data {cal.f.min():g} - {cal.f.max():g} Hz does "
                             f"not cover {CAL_F_MIN:g} - {CAL_F_MAX:g} Hz")
    z, ref = mls.test_signal(cfg.fs)
    nt = ref.size
    traces = []
    labels = []
    levels = []
    warnings: List[str] = []
    t_cap = int(np.floor(6 + mls.MLS_T_S))
    nplay = 1 if cfg.selftest else cfg.speaker_channels
    for i in range(nplay):
        log(f"Measure playback channel {i + 1}")
        if cfg.selftest:
            r = mls.selftest_capture(z, cfg.fs, cfg.mic_channels)
        else:
            x = np.zeros((z.size, cfg.speaker_channels))
            x[:, i] = z
            r = _capture_while_playing(target, cfg, encode_wav(x, cfg.fs, 16), t_cap)
        lev = [float(v) for v in mls.capture_levels_db(r)]
        levels.append(lev)
        log("Peak levels for capture channels (dB): " + " ".join(f"{v:5.1f}" for v in lev))
        for w in mls.level_warnings(lev):
            log(w)
            warnings.append(f"p{i + 1}: {w}")
        # All channels, the loudest one is used, e.g. a mic on input 2
        d = mls.find_test_signal(r, cfg.fs)
        if d is None or d + nt > r.shape[0]:
            raise MeasureError(f"Test signal not found in the capture of playback channel {i + 1}, "
                               "check the levels and the devices")
        found = []
        for j in range(r.shape[1]):
            trace = r[d:d + nt, j]
            if not np.any(trace):
                w = f"capture channel {j + 1} is silent, it is not used"
                log(w)
                warnings.append(f"p{i + 1}: {w}")
                continue
            found.append((j, trace, mls.mls_peak(trace, ref)))
        # A channel with only noise, e.g. an unconnected input, has no
        # correlation peak and would move the response window of the others
        best = max((pk for _j, _t, pk in found), default=0.0)
        for j, trace, pk in found:
            if pk < max(MIN_REL_MLS_PEAK * best, MIN_MLS_PEAK):
                w = f"capture channel {j + 1} has no test signal, it is not used"
                log(w)
                warnings.append(f"p{i + 1}: {w}")
                continue
            traces.append(trace)
            labels.append(f"p{i + 1}-r{j + 1}")
    if not traces:
        raise MeasureError("No capture channel has the test signal, check the microphone "
                           "and the levels")
    captures = np.stack(traces, axis=1)
    resp = mls.calc_response(ref, captures, cfg.fs)
    resp.labels = labels
    if cal is not None:
        resp = mls.apply_calibration(resp, cal)
    bits = 16 if cfg.selftest or cfg.rec_format == "S16_LE" else 32
    return MeasureResult(resp, captures, levels, warnings, capture_bits=bits)


def save_result(result: MeasureResult, data_dir: str, meas_id: str, fs: int = mls.FS) -> List[str]:
    """Write mls-<id>.txt, mls-<id>.wav and mls-ref.wav into ``data_dir``.
    Returns the written paths."""
    os.makedirs(data_dir, exist_ok=True)
    txt = os.path.join(data_dir, f"mls-{meas_id}.txt")
    wav = os.path.join(data_dir, f"mls-{meas_id}.wav")
    ref = os.path.join(data_dir, "mls-ref.wav")
    mls.write_response_txt(txt, result.response)
    with open(wav, "wb") as fh:
        fh.write(encode_wav(result.captures, fs, result.capture_bits))
    with open(ref, "wb") as fh:
        fh.write(encode_wav(mls.mls_signal(fs), fs, 16))
    return [txt, wav, ref]


def unique_id(data_dir: str, base: str) -> str:
    """Append -2, -3, ... to ``base`` if a measurement already exists."""
    cand = base
    n = 2
    while any(os.path.exists(os.path.join(data_dir, f"mls-{cand}.{e}"))
              for e in ("wav", "txt", "png")):
        cand = f"{base}-{n}"
        n += 1
    return cand
