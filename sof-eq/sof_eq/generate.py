# SPDX-License-Identifier: BSD-3-Clause
"""Endpoint EQ generator for ALSA UCM2.

Port of the SOF Octave tool sof_ucm2_eq_generate.m. The IIR is a fixed HP2,
at 80 Hz by default, and n_bq biquads fitted to the desired response with the Levy
equation error method and Steiglitz-McBride iterations on a frequency
warped axis. A short minimum phase FIR corrects the residual in the mid
band, a linear phase FIR is used if the minimum phase design deviates more
from the target. The IIR and FIR levels and the IIR biquads scaling are set
with the IEC 60268-1 simulated programme signal so that a 0 dBFS peak
signal does not clip in the EQ. The output level is lower than with a
loudness normalization, a DRC after the EQ is expected to restore it.
"""

from __future__ import annotations

import dataclasses
import math
import os
import tarfile
import tempfile
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple, Union

import numpy as np

from . import blob as eqblob
from .clip_test import ClipResult, clip_test
from .design import EqDesign, compute, parametric_target_db, preprocess_responses
from .design_data import design_data_path, write_design_data
from .levy_sm import LevySmOptions, adapt_lowpass, levy_sm_fit, smooth_noct
from .loudness import speaker_loudness_change_db
from .parametric import PEQ_HP2, PEQ_LP2
from .program_noise import program_noise
from .quant import fir_blob_quant, iir_blob_quant
from .ucm_conf import (UCM_BLOB_ROOT, blob_base_name, product_conf_text, validate_dmi_field,
                       validate_endpoint, write_product_conf)

CHANNELS = 2
# Crest factor (peak / RMS) of the programme signal that sets the EQ
# level. The SOF Octave tool uses 2, 6 dB, a strict worst case: any
# filtering, already the fixed high-pass, raises the peaks of so limited
# a signal by about 5 dB and the EQ level by that much. 3, 9.5 dB, is
# closer to loud masters.
DEFAULT_CREST = 3.0
ASSIGN_RESPONSE = [0, 0]


@dataclass
class Measurement:
    """Averaged measured magnitude response."""

    f: np.ndarray
    m_db: np.ndarray
    traces: int = 1
    files: Tuple[str, ...] = ()   # file names of the averaged measurements


@dataclass
class FirOptions:
    """FIR options of the design, defaults as in sof_ucm2_eq_generate.m
    except the band end and the Kaiser window beta."""

    length: int = 63            # 0 for a pass-through FIR
    fmin: float = 400.0
    fmax: float = 12000.0       # 7 kHz in the SOF Octave tool, up to the soft upper
                                # edge of the IIR fit band, the EQ gain is held above it
    beta: float = 6.0           # 10 in the SOF Octave tool, a lower beta follows
                                # the target closer, linear phase is the fallback


@dataclass
class DesignResult:
    """EQ design with the packed blobs and the clipping check."""

    eq: EqDesign
    iir_blob: bytes
    fir_blob: bytes
    clip: ClipResult
    # Heard through the measured speaker, see sof_eq.loudness
    loudness_db: float = math.nan     # K-weighted programme loudness change
    gain_1k_db: float = math.nan      # EQ gain at 1 kHz


@dataclass
class GenerateResult:
    """EQ design, blobs and the written files."""

    eq: EqDesign
    iir_blob: bytes
    fir_blob: bytes
    base: str
    files: List[str]
    clip: ClipResult


def load_measurement(files: Union[str, Sequence[str]], verbose: bool = True) -> Measurement:
    """Load one or more [freq, resp...] text files and average them.

    Each file may have several response columns that are averaged, then
    the per-file traces are averaged. All files must share the same
    frequency grid. Comma or whitespace separated numbers are accepted.
    """
    if isinstance(files, str):
        files = [files]
    if not files:
        raise ValueError("No measurement files")
    f_ref = None
    stack = []
    for fn in files:
        with open(fn, encoding="utf-8") as fh:
            rows = [r.replace(",", " ").split() for r in fh if r.strip()
                    and not r.lstrip().startswith(("#", "%"))]
        meas = np.array(rows, dtype=float)
        if meas.ndim != 2 or meas.shape[1] < 2:
            raise ValueError(f"{fn} must have at least a frequency column and one response column")
        f_k = meas[:, 0]
        # The design interpolates on the grid, it must be sorted
        if not np.all(np.isfinite(f_k)) or f_k[0] <= 0 or np.any(np.diff(f_k) <= 0):
            raise ValueError(f"The frequencies of {fn} must be positive, finite and increasing")
        m_k = meas[:, 1] if meas.shape[1] == 2 else meas[:, 1:].mean(axis=1)
        if meas.shape[1] > 2 and verbose:
            print(f"Averaged {meas.shape[1] - 1} response columns from {fn}")
        if f_ref is None:
            f_ref = f_k
        elif f_k.shape != f_ref.shape or np.any(f_k != f_ref):
            raise ValueError(f"Frequency grid of {fn} does not match {files[0]}. All measurement "
                             "files must share the same [freq, resp...] grid.")
        stack.append(m_k)
    if len(stack) > 1 and verbose:
        print(f"Averaged {len(stack)} measurement files")
    return Measurement(f_ref, np.mean(stack, axis=0), len(stack),
                       tuple(os.path.basename(fn) for fn in files))


def smoothed_measurement(meas: Measurement, highpass: float = 80.0, lowpass: float = 10000.0
                         ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The measurement as the EQ design uses it, before the design: the
    response on the log frequency grid of the design, its smoothed version
    and the target response with the ``highpass`` and the ``lowpass``, (f,
    m_db, m_db_s, t_db), the same as the design plots show."""
    eq = base_design(meas, highpass=highpass, lowpass=lowpass)
    preprocess_responses(eq)
    return eq.f, eq.m_db, eq.m_db_s, parametric_target_db(eq)


# The IIR fit starts an octave and the high-pass is two octaves under the
# bass -3 dB point of the smoothed measurement, within the limits of the
# settings
BASS_CORNER_DB = -3.0
FIT_FROM_MIN_HZ = 50.0
FIT_FROM_MAX_HZ = 1000.0
HIGHPASS_MIN_HZ = 20.0
HIGHPASS_MAX_HZ = 1000.0
DEFAULT_HIGHPASS_HZ = 80.0


def bass_corner_hz(f, m_db_s, f_lo: float = 0.0, f_ref: float = 1000.0,
                   down_db: float = BASS_CORNER_DB) -> Optional[float]:
    """The bass corner of a smoothed response: the lowest frequency from
    ``f_lo`` up where the response reaches ``down_db`` under its level at
    ``f_ref``, interpolated on the log frequency scale. A dip between it
    and ``f_ref`` does not move it. None if the response is already over
    that level at ``f_lo``."""
    f = np.asarray(f, dtype=float)
    m = np.asarray(m_db_s, dtype=float)
    ok = f > 0
    f, m = f[ok], m[ok]
    rel = m - np.interp(np.log(f_ref), np.log(f), m)
    idx = np.nonzero((f <= f_ref) & (f >= f_lo))[0]
    if not len(idx) or rel[idx[0]] >= down_db:
        return None
    for i in idx[1:]:
        if rel[i] >= down_db:
            # Between f[i - 1] under the level and f[i] at or over it
            t = (down_db - rel[i - 1]) / (rel[i] - rel[i - 1])
            return float(np.exp(np.log(f[i - 1]) + t * (np.log(f[i]) - np.log(f[i - 1]))))
    return None


@dataclass
class BassSettings:
    """Design settings from the bass response of a measurement."""

    fit_from: float                 # IIR fit start, Hz
    highpass: float                 # fixed IIR and target high-pass, Hz
    corner: Optional[float]         # bass -3 dB point, Hz, None if not found

    def describe(self) -> str:
        """How the settings were chosen, for a log line."""
        if self.corner is None:
            return (f"IIR fit from {self.fit_from:g} Hz, the lowest measured frequency, and "
                    f"high-pass {self.highpass:g} Hz, the default: no bass -3 dB point")
        return (f"IIR fit from {self.fit_from:g} Hz and high-pass {self.highpass:g} Hz, an "
                f"octave and two octaves under the bass -3 dB point {self.corner:.0f} Hz")


def auto_bass(meas: Measurement) -> BassSettings:
    """The IIR fit start and the high-pass of a measurement from the bass
    -3 dB point of its smoothed response, see :func:`bass_corner_hz`. The
    fit starts an octave under it, not under the lowest measured
    frequency, and the high-pass is two octaves under it, both within the
    limits of the settings and rounded to 1 Hz. Without the -3 dB point in
    the measured band, the response is not 3 dB down at its lowest
    frequency, the fit starts there and the high-pass is the default."""
    f, _m_db, m_db_s, _t = smoothed_measurement(meas)
    f_meas = float(np.min(meas.f[meas.f > 0]))
    corner = bass_corner_hz(f, m_db_s, f_lo=f_meas)
    if corner is None:
        fit, hp = f_meas, DEFAULT_HIGHPASS_HZ
    else:
        fit, hp = max(corner / 2, f_meas), corner / 4
    return BassSettings(float(round(min(max(fit, FIT_FROM_MIN_HZ), FIT_FROM_MAX_HZ))),
                        float(round(min(max(hp, HIGHPASS_MIN_HZ), HIGHPASS_MAX_HZ))), corner)


DEFAULT_LOWPASS_HZ = 10000.0


def auto_lowpass(meas: Measurement, highpass: float = DEFAULT_HIGHPASS_HZ,
                 max_boost: float = LevySmOptions.max_boost,
                 lowpass: float = DEFAULT_LOWPASS_HZ) -> float:
    """The target low-pass of a measurement: ``lowpass``, lowered for a
    speaker that falls faster in the treble until the target asks for at
    most ``max_boost`` there, see :func:`sof_eq.levy_sm.adapt_lowpass`.
    The target high-pass is at ``highpass``."""
    f, m_db, _m_db_s, t_db = smoothed_measurement(meas, highpass, lowpass)
    opt = LevySmOptions(highpass=highpass, lowpass=lowpass, max_boost=max_boost)
    return adapt_lowpass(f, t_db - m_db, 48e3, opt)


def describe_lowpass(lowpass: float, max_boost: float) -> str:
    """How the target low-pass of :func:`auto_lowpass` was chosen, for a
    log line."""
    if lowpass >= DEFAULT_LOWPASS_HZ:
        return f"Target low-pass {lowpass:g} Hz, the default"
    return (f"Target low-pass {lowpass:g} Hz, lowered from {DEFAULT_LOWPASS_HZ:g} Hz for the "
            f"{max_boost:g} dB max boost in the treble")


# A microphone in the laptop lid, near the speakers, gives a measured
# response that rises in the treble: on the measured laptops 7 - 14 dB more
# at 10 - 16 kHz than at 1 kHz, the measurement microphones at most 0.8 dB.
# It matches a measurement microphone roughly up to 1.5 - 4 kHz, the EQ
# then corrects only up to 2 kHz.
BUILT_IN_MIC_TREBLE_DB = 4.0
BUILT_IN_MIC_CORRECT_UP_TO_HZ = 2000.0


def treble_over_1k_db(meas: Measurement) -> Optional[float]:
    """The mean level at 10 - 16 kHz over the level at 1 kHz of the 1
    octave smoothed measurement, None if it does not cover the band."""
    f = np.asarray(meas.f, dtype=float)
    m = np.asarray(meas.m_db, dtype=float)
    valid = np.isfinite(m) & (f > 0)
    band = valid & (f >= 10000) & (f <= 16000)
    if not np.any(band) or not np.any(valid & (f <= 1000)) or not np.any(valid & (f >= 1000)):
        return None
    s = smooth_noct(f, m, 1, valid)
    return float(np.mean(s[band]) - np.interp(np.log(1000), np.log(f[valid]), s[valid]))


def auto_correct_up_to(meas: Measurement) -> Optional[float]:
    """The upper end of the EQ correction for a measurement: 2 kHz if the
    response rises in the treble as measured with a built-in microphone,
    see :func:`treble_over_1k_db`, None for no limit."""
    t = treble_over_1k_db(meas)
    return BUILT_IN_MIC_CORRECT_UP_TO_HZ if t is not None and t > BUILT_IN_MIC_TREBLE_DB else None


def describe_built_in_mic(meas: Measurement) -> str:
    """A warning for a measurement with the treble rise of a built-in
    microphone, empty for others."""
    if auto_correct_up_to(meas) is None:
        return ""
    return (f"Warning: the measurement is {treble_over_1k_db(meas):.0f} dB higher at 10 - 16 kHz "
            f"than at 1 kHz, as measured with a microphone in the laptop lid. It matches a "
            f"measurement microphone roughly only up to 2 kHz, so the EQ corrects up to "
            f"{BUILT_IN_MIC_CORRECT_UP_TO_HZ:g} Hz. Measure with an external measurement "
            f"microphone for a full EQ.")


def base_design(meas: Measurement, fir_opt: Optional[FirOptions] = None,
                highpass: float = 80.0, lowpass: float = 10000.0) -> EqDesign:
    """Equalizer setup of sof_ucm2_eq_generate.m for a measurement. The
    target high-pass is at ``highpass`` Hz, as the fixed HP2 of the IIR,
    and the target low-pass at ``lowpass`` Hz."""
    if fir_opt is None:
        fir_opt = FirOptions()
    eq = EqDesign()
    eq.fs = 48e3
    eq.logsmooth_plot = 1.0
    eq.logsmooth_eq = 1.0
    eq.enable_iir = True
    eq.enable_fir = True
    eq.iir_norm_type = "program_noise"
    eq.fir_norm_type = "program_noise"
    eq.iir_scaling = "program_noise"
    # Keep the corrected response band-limited so the fit does not chase
    # noise below the speaker's useful range or brighten the top octave.
    eq.parametric_target_response = [[PEQ_HP2, highpass, 0, 0], [PEQ_LP2, lowpass, 0, 0]]
    eq.raw_f = np.asarray(meas.f, dtype=float)
    eq.raw_m_db = np.asarray(meas.m_db, dtype=float)
    # FIR for the mid band residual correction after the IIR
    eq.fir_length = fir_opt.length
    eq.fir_beta = fir_opt.beta
    eq.fir_minph = 2
    eq.fir_autoband = False
    eq.fmin_fir = fir_opt.fmin
    eq.fmax_fir = fir_opt.fmax
    return eq


def design_eq(meas: Measurement, opt: Optional[LevySmOptions] = None,
              verbose: bool = True, fir_opt: Optional[FirOptions] = None,
              headroom_db: float = 1.0, crest: float = DEFAULT_CREST) -> EqDesign:
    """Fit the IIR and design the FIR for the measurement. The EQ output
    peak of the programme signal with the crest factor ``crest`` is set
    ``headroom_db`` under full scale."""
    if not 1.0 < crest <= 10.0:
        raise ValueError(f"The programme crest factor must be over 1 and at most 10: {crest:g}")
    if opt is None:
        opt = LevySmOptions()
    inputs = (meas, dataclasses.replace(opt), dataclasses.replace(fir_opt or FirOptions()))
    # Above the correction range the target is held, the full weight IIR
    # fit band ends there too
    if opt.f_correct_hi is not None and opt.f_correct_hi < opt.fmax:
        opt = dataclasses.replace(opt, fmax=max(opt.f_correct_hi, opt.fmin))
    # The FIR does not correct outside the IIR correction range either
    fir_opt = dataclasses.replace(fir_opt or FirOptions())
    if opt.f_correct_lo is not None:
        fir_opt.fmin = max(fir_opt.fmin, opt.f_correct_lo)
    if opt.f_correct_hi is not None:
        fir_opt.fmax = min(fir_opt.fmax, opt.f_correct_hi)
    # A correction range outside the FIR band leaves the FIR nothing to
    # correct, it is then a pass-through, as with the FIR length 0
    fir_off = fir_opt.fmin >= fir_opt.fmax or fir_opt.length == 0
    x_psn = program_noise(48e3, 60.0, crest, 1)
    eq0 = base_design(meas, fir_opt, opt.highpass, opt.lowpass)
    eq0.norm_program_noise_crest = crest
    eq0.peq = opt.fixed_rows()
    eq0.enable_fir = False
    compute(eq0, verbose=False, x_psn=x_psn)
    z, p, k, info = levy_sm_fit(eq0.f, eq0.err_db, eq0.fs, opt)
    if verbose:
        for i, pp in enumerate(p[p.imag >= 0]):
            print(f"  IIR pole {i + 1}: f={abs(np.angle(pp)) * eq0.fs / (2 * np.pi):7.1f} Hz  "
                  f"r={abs(pp):.4f}")
    eq = base_design(meas, fir_opt, opt.highpass, opt.lowpass)
    eq.enable_fir = not fir_off
    eq.norm_program_noise_margin_db = headroom_db
    eq.norm_program_noise_crest = crest
    eq.peq = opt.fixed_rows()
    eq.iir_extra_zpk = (z, p, k)
    eq.fit_opt = opt
    eq.meas_files = list(meas.files)
    eq.inputs = inputs
    eq.err_max_db = info.d_max
    eq.fit_target_db = info.d_s
    if verbose and fir_off:
        print("FIR: pass-through, " + ("the FIR length is 0" if fir_opt.length == 0
                                       else "the correction range is outside the FIR band"))
    elif verbose:
        print(f"FIR: length={eq.fir_length} taps, mid band [{eq.fmin_fir:g}, {eq.fmax_fir:g}] Hz")
    return compute(eq, verbose=verbose, x_psn=x_psn)


def make_blobs(eq: EqDesign, verbose: bool = True):
    """Quantize and pack the IPC4 IIR and FIR blobs. Returns (iir, fir)."""
    x_psn = program_noise(eq.fs, eq.norm_program_noise_s, eq.norm_program_noise_crest, 1)
    iir = iir_blob_quant(eq.p_z, eq.p_p, eq.p_k, scaling=eq.iir_scaling,
                         margin_db=eq.iir_scaling_margin_db, fs=eq.fs,
                         crest=eq.norm_program_noise_crest, t=eq.norm_program_noise_s,
                         x_psn=x_psn)
    fir = fir_blob_quant(eq.b_fir, verbose=verbose)
    return (eqblob.pack_iir_blob(CHANNELS, 1, ASSIGN_RESPONSE, iir),
            eqblob.pack_fir_blob(CHANNELS, 1, ASSIGN_RESPONSE, fir))


def design_blobs(meas: Measurement, opt: Optional[LevySmOptions] = None,
                 fir_opt: Optional[FirOptions] = None, verbose: bool = True,
                 headroom_db: float = 1.0, crest: float = DEFAULT_CREST) -> DesignResult:
    """Design the EQ, pack the blobs and check them for clipping with an
    independent random seed of the programme signal."""
    eq = design_eq(meas, opt, verbose, fir_opt, headroom_db, crest)
    iir, fir = make_blobs(eq, verbose)
    x2 = program_noise(eq.fs, eq.norm_program_noise_s, eq.norm_program_noise_crest, 2)
    clip = clip_test(eqblob.decode_iir_blob(iir), eqblob.decode_fir_blob(fir), x2,
                     f"IEC 60268-1 programme noise, crest factor {eq.norm_program_noise_crest:g}, "
                     "0 dBFS peak, seed 2")
    loud = speaker_loudness_change_db(meas.f, meas.m_db, eq.f, eq.tot_eq_db)
    g1k = float(np.interp(np.log(1000.0), np.log(eq.f), eq.tot_eq_db))
    return DesignResult(eq, iir, fir, clip, loud, g1k)


def output_files(sys_vendor: str, product_name: str, endpoint: str, out_root: str,
                 ctl_dir: Optional[str] = None) -> List[str]:
    """Return the IIR and FIR .bin, the IIR and FIR sof-ctl .txt, the
    product configuration and the design data paths."""
    base = blob_base_name(sys_vendor, product_name, endpoint)
    if ctl_dir is None:
        ctl_dir = os.path.join(out_root, "sof-ctl")
    return [os.path.join(out_root, "ipc4", "eq_iir", f"{base}_iir.bin"),
            os.path.join(out_root, "ipc4", "eq_fir", f"{base}_fir.bin"),
            os.path.join(ctl_dir, "eq_iir", f"{base}_iir.txt"),
            os.path.join(ctl_dir, "eq_fir", f"{base}_fir.txt"),
            os.path.join(out_root, "product_configs", sys_vendor, f"{product_name}.conf"),
            design_data_path(out_root, sys_vendor, product_name, endpoint)]


def write_outputs(res: DesignResult, sys_vendor: str, product_name: str, endpoint: str,
                  out_root: str, ctl_dir: Optional[str] = None,
                  blob_root: str = UCM_BLOB_ROOT) -> List[str]:
    """Write the blobs, the UCM2 product configuration and the EQ design
    data of a design.
    Returns the written paths, see :func:`output_files`."""
    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    validate_endpoint(endpoint)
    base = blob_base_name(sys_vendor, product_name, endpoint)
    files = output_files(sys_vendor, product_name, endpoint, out_root, ctl_dir)
    eqblob.write_bin(files[0], res.iir_blob)
    eqblob.write_bin(files[1], res.fir_blob)
    eqblob.write_sofctl_txt(files[2], res.iir_blob)
    eqblob.write_sofctl_txt(files[3], res.fir_blob)
    # Keep the EQs of the other endpoints in an existing product configuration
    write_product_conf(files[4], product_conf_text(sys_vendor, product_name, endpoint, base,
                                                   res.eq, blob_root=blob_root),
                       endpoint=endpoint)
    # The averaged measurement and the settings, to repeat or change the design
    write_design_data(files[5], res.eq, sys_vendor, product_name, endpoint)
    return files


def _root_owned(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Tar member owned by root, 644 files and 755 directories, so that the
    files extracted with sudo into the UCM2 tree get the usual ownership."""
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mode = 0o755 if info.isdir() else 0o644
    return info


def ucm_tarball_name(sys_vendor: str, product_name: str, endpoint: str) -> str:
    """File name of the UCM2 tarball of an endpoint EQ."""
    return f"{blob_base_name(sys_vendor, product_name, endpoint)}_ucm2.tar.gz"


def write_ucm_tarball(res: DesignResult, sys_vendor: str, product_name: str, endpoint: str,
                      out_dir: str, blob_root: str = UCM_BLOB_ROOT,
                      installed_conf: str = "") -> Tuple[str, List[str]]:
    """Write the blobs and the product configuration of a design as a
    tar.gz file into ``out_dir``, to be extracted into the UCM2 blob root::

        sudo tar -xzf <file> -C /usr/share/alsa/ucm2/blobs/sof

    The UCM2 tree is created in a temporary directory, the members are
    relative to the blob root: ``ipc4/eq_iir/``, ``ipc4/eq_fir/``,
    ``product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf`` and the EQ design
    data ``<PRODUCT_NAME>-<endpoint>-eq.txt`` next to it. Extracting
    replaces an installed product configuration, so ``installed_conf``,
    the installed file read from the target, is merged with the EQ section
    of ``endpoint`` and the EQs of the other endpoints are kept. The
    sof-ctl text blobs are written to ``out_dir``/sof-ctl.

    Returns the tarball path and the other written paths.
    """
    # Before any file is written, the names become paths in the tree
    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    validate_endpoint(endpoint)
    with tempfile.TemporaryDirectory(prefix="sof-eq-ucm2-") as tree:
        conf = os.path.join(tree, "product_configs", sys_vendor, f"{product_name}.conf")
        if installed_conf.strip():
            os.makedirs(os.path.dirname(conf), exist_ok=True)
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write(installed_conf)
        files = write_outputs(res, sys_vendor, product_name, endpoint, tree,
                              ctl_dir=os.path.join(out_dir, "sof-ctl"), blob_root=blob_root)
        os.makedirs(out_dir, exist_ok=True)
        tar_path = os.path.join(out_dir, ucm_tarball_name(sys_vendor, product_name, endpoint))
        with tarfile.open(tar_path, "w:gz") as tar:
            for top in ("ipc4", "product_configs"):
                tar.add(os.path.join(tree, top), arcname=top, filter=_root_owned)
    return tar_path, [f for f in files if not f.startswith(tree)]


def export_ucm_tarball(res: DesignResult, sys_vendor: str, product_name: str, endpoint: str,
                       out_dir: str, target=None, blob_root: str = UCM_BLOB_ROOT,
                       plot_dir: Optional[str] = None,
                       log: Callable[[str], None] = print) -> List[str]:
    """Export a design as the UCM2 tarball of :func:`write_ucm_tarball`,
    merged with the product configuration installed on ``target`` (a
    :class:`sof_eq.target.Target`, None for no merge), and the design plots
    into ``plot_dir`` if given. The export of the command line and of the
    user interface.

    Only a missing installed file is empty, a failed read raises
    TargetError and nothing is written, so that the tarball does not drop
    the EQs of the other endpoints when extracted. Returns the written
    paths, the tarball first.
    """
    from .target import TargetError

    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    validate_endpoint(endpoint)
    installed = ""
    if target is not None:
        conf = os.path.join(blob_root, "product_configs", sys_vendor, f"{product_name}.conf")
        try:
            installed = target.read_file_if_exists(conf)
        except TargetError as e:
            raise TargetError(f"Cannot read {conf} of {target.name}, not exported: {e}") from e
        if installed.strip():
            log(f"Merging with {conf} of {target.name}")
    tar_path, files = write_ucm_tarball(res, sys_vendor, product_name, endpoint, out_dir,
                                        blob_root=blob_root, installed_conf=installed)
    files.insert(0, tar_path)
    if plot_dir:
        from .plot import design_specs, save_png

        os.makedirs(plot_dir, exist_ok=True)
        base = blob_base_name(sys_vendor, product_name, endpoint)
        for stem, spec in design_specs(res.eq):
            fn = os.path.join(plot_dir, f"eq-{base}-{stem}.png")
            save_png(spec, fn)
            files.append(fn)
    return files


def clip_summary(clip: ClipResult) -> str:
    """Return the clipping report with the conclusion line."""
    if clip.margin_db < 0:
        last = (f"The EQ clips the programme noise by {-clip.margin_db:.1f} dB, lower the EQ "
                "gain by at least that.")
    else:
        last = f"Programme noise margin {clip.margin_db:.1f} dB."
    return clip.report() + "\n" + last


def loudness_summary(res: DesignResult) -> List[str]:
    """The heard loudness change of a design. The programme noise RMS
    change of the clipping report is the electrical level change, nearly
    the same for every EQ, see sof_eq.loudness."""
    return ["Heard through the measured speaker (K-weighted programme noise):",
            f"  loudness change {res.loudness_db:+.1f} dB, EQ gain at 1 kHz "
            f"{res.gain_1k_db:+.1f} dB"]


def generate(sys_vendor: str, product_name: str, endpoint: str,
             meas_files: Union[str, Sequence[str]], out_root: str = "ucm2_blobs_sof",
             ctl_dir: Optional[str] = None, opt: Optional[LevySmOptions] = None,
             blob_root: str = UCM_BLOB_ROOT, verbose: bool = True,
             fir_opt: Optional[FirOptions] = None, headroom_db: float = 1.0,
             crest: float = DEFAULT_CREST) -> GenerateResult:
    """Design the endpoint EQ and write the UCM2 blobs and configuration.

    The binary blobs, the product configuration and the EQ design data
    are written to the UCM2 shaped tree ``out_root``::

        ipc4/eq_iir/<endpoint>_<vendor>_<product>_iir.bin
        ipc4/eq_fir/<endpoint>_<vendor>_<product>_fir.bin
        product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf
        product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-eq.txt

    and the sof-ctl text blobs to ``ctl_dir`` (default ``out_root``/sof-ctl).
    """
    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    validate_endpoint(endpoint)
    meas = load_measurement(meas_files, verbose)
    res = design_blobs(meas, opt, fir_opt, verbose, headroom_db, crest)
    files = write_outputs(res, sys_vendor, product_name, endpoint, out_root, ctl_dir, blob_root)
    if verbose:
        for fn in files:
            print(f"Wrote {fn}")
        print(clip_summary(res.clip))
        for line in loudness_summary(res):
            print(line)
    return GenerateResult(res.eq, res.iir_blob, res.fir_blob,
                          blob_base_name(sys_vendor, product_name, endpoint), files, res.clip)
