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
from typing import Callable, Iterable, List, Optional, Tuple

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


def save_result(result: MeasureResult, data_dir: str, meas_id: str, fs: int = mls.FS,
                vendor: str = "", product: str = "") -> List[str]:
    """Write mls-<id>.txt, mls-<id>.wav and mls-ref.wav into ``data_dir``.
    The text file gets the DMI ``vendor`` and ``product`` names of the
    device as comment lines, see :func:`read_dmi`. Returns the written
    paths."""
    os.makedirs(data_dir, exist_ok=True)
    txt = os.path.join(data_dir, f"mls-{meas_id}.txt")
    wav = os.path.join(data_dir, f"mls-{meas_id}.wav")
    ref = os.path.join(data_dir, "mls-ref.wav")
    header = []
    if vendor and product:
        header = [f"{DMI_VENDOR_KEY}: {vendor}", f"{DMI_PRODUCT_KEY}: {product}"]
    mls.write_response_txt(txt, result.response, header)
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


# The DMI names of the measured device in the comment lines of mls-<id>.txt.
# The thd-<id>.csv files of the distortion sweep use "vendor" and "product".
DMI_VENDOR_KEY = "sys_vendor"
DMI_PRODUCT_KEY = "product_name"
_DMI_KEYS = {DMI_VENDOR_KEY: 0, "vendor": 0, DMI_PRODUCT_KEY: 1, "product": 1}


def read_dmi(path: str) -> Tuple[str, str]:
    """The DMI (sys_vendor, product_name) of the comment lines at the start
    of a measurement file, empty strings if it has none or it cannot be
    read."""
    names = ["", ""]
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.startswith("#"):
                    break
                key, sep, value = line[1:].strip().partition(": ")
                if sep and key in _DMI_KEYS:
                    names[_DMI_KEYS[key]] = value.strip()
    except OSError:
        pass
    return names[0], names[1]


def _sanitize_id(s: str) -> str:
    from .devices import sanitize_id
    return sanitize_id(s)


def meas_file_id(path: str) -> str:
    """The id of a measurement file name, e.g. dell_inc_precision_5490_umm_6-2
    of mls-dell_inc_precision_5490_umm_6-2.txt."""
    stem = os.path.splitext(os.path.basename(path))[0]
    for prefix in ("mls-", "thd-"):
        if stem.startswith(prefix):
            return stem[len(prefix):]
    return stem


# The default output tree of the design, its product configs have the names
DEFAULT_OUT_ROOT = "ucm2_blobs_sof"


def _conf_dmi(rel: str) -> Optional[Tuple[str, str]]:
    """The DMI names of a product config path, product_configs/<sys_vendor>/
    <product_name>.conf, or None."""
    parts = rel.replace("\\", "/").split("/")
    if len(parts) >= 3 and parts[-3] == "product_configs" and parts[-1].endswith(".conf"):
        product = parts[-1][:-len(".conf")]
        if parts[-2] and product:
            return parts[-2], product
    return None


def known_dmi(*dirs: str) -> List[Tuple[str, str]]:
    """The exact DMI names known in ``dirs``: the comment lines of the
    mls-*.txt and thd-*.csv measurement files, the product configs of a
    UCM2 output tree, product_configs/<sys_vendor>/<product_name>.conf, and
    the product configs in the *_ucm2.tar.gz exports."""
    found: List[Tuple[str, str]] = []

    def add(dmi) -> None:
        if dmi and all(dmi) and dmi not in found:
            found.append(dmi)

    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            path = os.path.join(d, fn)
            if (fn.startswith("mls-") and fn.endswith(".txt")) or \
                    (fn.startswith("thd-") and fn.endswith(".csv")):
                add(read_dmi(path))
            elif fn.endswith("_ucm2.tar.gz"):
                import tarfile
                try:
                    with tarfile.open(path, "r:gz") as tf:
                        for name in tf.getnames():
                            add(_conf_dmi(name))
                except (OSError, tarfile.TarError, EOFError):
                    pass
        confs = os.path.join(d, "product_configs")
        try:
            vendors = sorted(os.listdir(confs))
        except OSError:
            continue
        for vendor in vendors:
            try:
                files = sorted(os.listdir(os.path.join(confs, vendor)))
            except OSError:
                continue
            for fn in files:
                add(_conf_dmi(f"product_configs/{vendor}/{fn}"))
    return found


def dmi_from_name(path: str, candidates: Iterable[Tuple[str, str]]) -> Tuple[str, str]:
    """The candidate DMI names whose sanitized form starts the id of the file
    name, as the measure command and the user interface name the files,
    e.g. ("Dell Inc.", "Precision 5490") for mls-dell_inc_precision_5490_umm_6-2.txt.
    The file name alone does not have the exact names, the case and the
    punctuation are lost. The longest match wins, empty strings if none."""
    mid = meas_file_id(path)
    best = ("", "")
    best_len = 0
    for vendor, product in candidates:
        if not vendor or not product:
            continue
        pre = f"{_sanitize_id(vendor)}_{_sanitize_id(product)}"
        if (mid == pre or mid.startswith(pre + "_") or mid.startswith(pre + "-")) and \
                len(pre) > best_len:
            best, best_len = (vendor, product), len(pre)
    return best


def measurement_dmi(path: str, candidates: Iterable[Tuple[str, str]] = (),
                    dirs: Iterable[str] = (DEFAULT_OUT_ROOT,)) -> Tuple[str, str, str]:
    """The DMI (sys_vendor, product_name) of a measurement file and where
    they come from: its comment lines ("file"), else its file name matched
    against ``candidates`` and the names known in its directory and
    ``dirs``, see :func:`known_dmi` ("name"). Empty strings if not known."""
    vendor, product = read_dmi(path)
    if vendor and product:
        return vendor, product, "file"
    cands = list(candidates) + known_dmi(os.path.dirname(path) or ".", *dirs)
    vendor, product = dmi_from_name(path, cands)
    return (vendor, product, "name") if vendor else ("", "", "")
