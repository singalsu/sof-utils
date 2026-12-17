# SPDX-License-Identifier: BSD-3-Clause
"""Endpoint EQ generator for ALSA UCM2.

Port of the SOF Octave tool sof_ucm2_eq_generate.m. The IIR is a fixed HP2
at 80 Hz and n_bq biquads fitted to the desired response with the Levy
equation error method and Steiglitz-McBride iterations on a frequency
warped axis. A short minimum phase FIR corrects the residual in the mid
band, a linear phase FIR is used if the minimum phase design deviates more
from the target. The IIR and FIR levels and the IIR biquads scaling are set
with the IEC 60268-1 simulated programme signal so that a 0 dBFS peak
signal does not clip in the EQ. The output level is lower than with a
loudness normalization, a DRC after the EQ is expected to restore it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional, Sequence, Union

import numpy as np

from . import blob as eqblob
from .clip_test import ClipResult, clip_test
from .design import EqDesign, compute
from .levy_sm import LevySmOptions, levy_sm_fit
from .parametric import PEQ_HP2, PEQ_LP2
from .program_noise import program_noise
from .quant import fir_blob_quant, iir_blob_quant
from .ucm_conf import (UCM_BLOB_ROOT, blob_base_name, product_conf_text, validate_dmi_field,
                       validate_endpoint, write_product_conf)

CHANNELS = 2
ASSIGN_RESPONSE = [0, 0]


@dataclass
class Measurement:
    """Averaged measured magnitude response."""

    f: np.ndarray
    m_db: np.ndarray
    traces: int = 1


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
    return Measurement(f_ref, np.mean(stack, axis=0), len(stack))


def base_design(meas: Measurement) -> EqDesign:
    """Equalizer setup of sof_ucm2_eq_generate.m for a measurement."""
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
    eq.parametric_target_response = [[PEQ_HP2, 80, 0, 0], [PEQ_LP2, 10000, 0, 0]]
    eq.raw_f = np.asarray(meas.f, dtype=float)
    eq.raw_m_db = np.asarray(meas.m_db, dtype=float)
    # FIR for the mid band residual correction after the IIR
    eq.fir_length = 63
    eq.fir_beta = 10
    eq.fir_minph = 2
    eq.fir_autoband = False
    eq.fmin_fir = 400
    eq.fmax_fir = 7000
    return eq


def design_eq(meas: Measurement, opt: Optional[LevySmOptions] = None,
              verbose: bool = True) -> EqDesign:
    """Fit the IIR and design the FIR for the measurement."""
    if opt is None:
        opt = LevySmOptions()
    x_psn = program_noise(48e3, 60.0, 2.0, 1)
    eq0 = base_design(meas)
    eq0.peq = [list(r) for r in opt.fixed]
    eq0.enable_fir = False
    compute(eq0, verbose=False, x_psn=x_psn)
    z, p, k, info = levy_sm_fit(eq0.f, eq0.err_db, eq0.fs, opt)
    if verbose:
        for i, pp in enumerate(p[p.imag >= 0]):
            print(f"  IIR pole {i + 1}: f={abs(np.angle(pp)) * eq0.fs / (2 * np.pi):7.1f} Hz  "
                  f"r={abs(pp):.4f}")
    eq = base_design(meas)
    eq.peq = [list(r) for r in opt.fixed]
    eq.iir_extra_zpk = (z, p, k)
    eq.err_max_db = info.d_max
    if verbose:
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


def generate(sys_vendor: str, product_name: str, endpoint: str,
             meas_files: Union[str, Sequence[str]], out_root: str = "ucm2_blobs_sof",
             ctl_dir: Optional[str] = None, opt: Optional[LevySmOptions] = None,
             blob_root: str = UCM_BLOB_ROOT, verbose: bool = True) -> GenerateResult:
    """Design the endpoint EQ and write the UCM2 blobs and configuration.

    The binary blobs and the product configuration are written to the
    UCM2 shaped tree ``out_root``::

        ipc4/eq_iir/<endpoint>_<vendor>_<product>_iir.bin
        ipc4/eq_fir/<endpoint>_<vendor>_<product>_fir.bin
        product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf

    and the sof-ctl text blobs to ``ctl_dir`` (default ``out_root``/sof-ctl).
    """
    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    validate_endpoint(endpoint)
    base = blob_base_name(sys_vendor, product_name, endpoint)
    meas = load_measurement(meas_files, verbose)
    eq = design_eq(meas, opt, verbose)
    iir, fir = make_blobs(eq, verbose)
    if ctl_dir is None:
        ctl_dir = os.path.join(out_root, "sof-ctl")
    files = [os.path.join(out_root, "ipc4", "eq_iir", f"{base}_iir.bin"),
             os.path.join(out_root, "ipc4", "eq_fir", f"{base}_fir.bin"),
             os.path.join(ctl_dir, "eq_iir", f"{base}_iir.txt"),
             os.path.join(ctl_dir, "eq_fir", f"{base}_fir.txt"),
             os.path.join(out_root, "product_configs", sys_vendor, f"{product_name}.conf")]
    eqblob.write_bin(files[0], iir)
    eqblob.write_bin(files[1], fir)
    eqblob.write_sofctl_txt(files[2], iir)
    eqblob.write_sofctl_txt(files[3], fir)
    # Keep the EQs of the other endpoints in an existing product configuration
    write_product_conf(files[4], product_conf_text(sys_vendor, product_name, endpoint, base, eq,
                                                   blob_root=blob_root),
                       endpoint=endpoint)
    # Output level check of the quantized blobs with an independent random
    # seed of the programme signal. A positive peak is clipping.
    x2 = program_noise(eq.fs, eq.norm_program_noise_s, eq.norm_program_noise_crest, 2)
    clip = clip_test(eqblob.decode_iir_blob(iir), eqblob.decode_fir_blob(fir), x2,
                     "IEC 60268-1 programme noise, 0 dBFS peak, seed 2")
    if verbose:
        for fn in files:
            print(f"Wrote {fn}")
        print(clip.report())
        if clip.margin_db < 0:
            print(f"The EQ clips the programme noise by {-clip.margin_db:.1f} dB, lower the EQ "
                  "gain by at least that.")
        else:
            print(f"Programme noise margin {clip.margin_db:.1f} dB.")
    return GenerateResult(eq, iir, fir, base, files, clip)
