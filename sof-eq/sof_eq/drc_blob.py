# SPDX-License-Identifier: BSD-3-Clause
"""IPC4 configuration blobs of the SOF DRC and multiband DRC.

Port of the SOF Octave tools sof_drc_gen_coefs.m, sof_drc_generate_config.m
and sof_drc_build_blob.m for the DRC, and sof_multiband_drc_build_blob.m
with sof_iir_gen_quant_coefs.m, sof_crossover_gen_quant_coefs.m and
sof_crossover_coef_quant.m for the multiband DRC. The blobs are the same
as from the Octave tools for the same parameters.
"""

from __future__ import annotations

import math
import os
import struct
from typing import Callable, List, Optional, Sequence, Tuple

from .blob import abi_header
from .drc_design import Band, Design, DrcCoefs, _biquad_2nd

FS = 48000
DRC_CONFIG_WORDS = 22
DRC_HEADER_WORDS = 5            # size and 4 reserved words
MBDRC_HEADER_WORDS = 11         # size, num_bands, enable_emp_deemp, 8 reserved
BIQUAD_WORDS = 7                # a2, a1, b2, b1, b0, shift, gain
NUM_XOVER_BIQUADS = 6
NUM_EMP_BIQUADS = 2
# The Octave tool emphasis parameters, the filters are in the blob also
# when the emphasis is disabled
EMP_STAGE_GAIN = 0.01
EMP_STAGE_RATIO = 2.0
EMP_ANCHOR_HZ = 15000.0
SAT_RELEASE_TIME = 0.0025


def quant(x: float, bits: int, qf: int) -> int:
    """sof_eq_coef_quant(): round half away from zero to Q(bits-qf).qf and
    saturate."""
    v = x * 2.0 ** qf
    q = int(math.floor(abs(v) + 0.5)) * (1 if v >= 0 else -1)
    return max(-(1 << (bits - 1)), min(q, (1 << (bits - 1)) - 1))


def drc_config_words(band: Band, fs: int = FS) -> List[int]:
    """The 22 words of struct sof_drc_params for a band."""
    c = DrcCoefs.compute(band.threshold, band.knee, band.ratio, band.post_gain)
    one_over_attack_frames = 1 / (max(0.001, band.attack) * fs)
    release_frames = band.release * fs
    sat_release_frames_inv_neg = -1 / (SAT_RELEASE_TIME * fs)
    sat_release_rate_at_neg_two_db = 10 ** (-2 * sat_release_frames_inv_neg / 20) - 1
    y = [z * release_frames for z in band.release_zone]
    k_a = (0.9999999999999998 * y[0] + 1.8432219684323923e-16 * y[1]
           - 1.9373394351676423e-16 * y[2] + 8.824516011816245e-18 * y[3])
    k_b = (-1.5788320352845888 * y[0] + 2.3305837032074286 * y[1]
           - 0.9141194204840429 * y[2] + 0.1623677525612032 * y[3])
    k_c = (0.5334142869106424 * y[0] - 1.272736789213631 * y[1]
           + 0.9258856042207512 * y[2] - 0.18656310191776226 * y[3])
    k_d = (0.08783463138207234 * y[0] - 0.1694162967925622 * y[1]
           + 0.08588057951595272 * y[2] - 0.00429891410546283 * y[3])
    k_e = (-0.042416883008123074 * y[0] + 0.1115693827987602 * y[1]
           - 0.09764676325265872 * y[2] + 0.028494263462021576 * y[3])
    return [
        int(band.enabled),
        quant(c.threshold, 32, 24),
        quant(c.knee, 32, 24),
        quant(c.ratio, 32, 24),
        quant(band.pre_delay, 32, 30),
        quant(c.linear_threshold, 32, 30),
        quant(c.slope, 32, 30),
        quant(c.K, 32, 20),
        quant(c.knee_alpha, 32, 24),
        quant(c.knee_beta, 32, 24),
        quant(c.knee_threshold, 32, 24),
        quant(c.ratio_base, 32, 30),
        quant(c.master_linear_gain, 32, 24),
        quant(one_over_attack_frames, 32, 30),
        quant(sat_release_frames_inv_neg, 32, 30),
        quant(sat_release_rate_at_neg_two_db, 32, 30),
        int(band.release_spacing),
        quant(k_a, 32, 12),
        quant(k_b, 32, 12),
        quant(k_c, 32, 12),
        quant(k_d, 32, 12),
        quant(k_e, 32, 12),
    ]


def _pack_words(words: Sequence[int]) -> bytes:
    return struct.pack(f"<{len(words)}i", *words)


def pack_drc_blob(band: Band, fs: int = FS, ipc_ver: int = 4) -> bytes:
    """The SOF DRC blob of a band, with the control and ABI headers."""
    cfg = drc_config_words(band, fs)
    size = 4 * (DRC_HEADER_WORDS + len(cfg))
    return abi_header(size, ipc_ver) + _pack_words([size, 0, 0, 0, 0] + cfg)


# --- Multiband DRC -----------------------------------------------------------

def _emp_stage_roots(gain: float, f: float) -> Tuple[float, float]:
    gk = 1 - gain / 20
    return math.exp(-f * gk * math.pi), math.exp(-f / gk * math.pi)


def _emp_deemp_stage(gain: float, f1: float, f2: float) -> Tuple[List[float], List[float]]:
    z1, p1 = _emp_stage_roots(gain, f1)
    z2, p2 = _emp_stage_roots(gain, f2)
    b0, b1, b2 = 1.0, -(z1 + z2), z1 * z2
    a0, a1, a2 = 1.0, -(p1 + p2), p1 * p2
    alpha = (a0 + a1 + a2) / (b0 + b1 + b2)
    emp = [-a2, -a1, b2, b1, b0, 0, alpha]
    beta = (b0 + b1 + b2) / (a0 + a1 + a2)
    deemp = [-b2, -b1, a2 * beta, a1 * beta, a0 * beta, 0, 1.0]
    return emp, deemp


def _iir_quant(bqs: Sequence[Sequence[float]]) -> List[int]:
    out: List[int] = []
    for bq in bqs:
        out += [quant(v, 32, 30) for v in bq[:5]] + [int(bq[5]), quant(bq[6], 16, 14)]
    return out


def emphasis_words(fs: int = FS) -> Tuple[List[int], List[int]]:
    """The emphasis and de-emphasis biquads of sof_iir_gen_quant_coefs.m
    with the Octave tool default parameters."""
    anchor = EMP_ANCHOR_HZ / (fs / 2)
    emp1, deemp1 = _emp_deemp_stage(EMP_STAGE_GAIN, anchor, anchor / EMP_STAGE_RATIO)
    anchor = anchor / (EMP_STAGE_RATIO * EMP_STAGE_RATIO)
    emp2, deemp2 = _emp_deemp_stage(EMP_STAGE_GAIN, anchor, anchor / EMP_STAGE_RATIO)
    # stage_gain_adjust(): the gain of the both stages into the second one
    gain = emp1[6] * emp2[6]
    shift = 0
    while abs(gain) >= 2:
        gain /= 2
        shift -= 1
    emp1 = emp1[:5] + [0, 1.0]
    emp2 = emp2[:5] + [shift, gain]
    return _iir_quant([emp1, emp2]), _iir_quant([deemp1, deemp2])


def _xover_biquad(fc: float, fs: int, high: bool) -> List[int]:
    b, a = _biquad_2nd(fc, fs, high)
    return ([quant(-a[2], 32, 30), quant(-a[1], 32, 30)]
            + [quant(v, 32, 30) for v in (b[2], b[1], b[0])] + [0, 16384])


_FLAT = [0, 0, 0, 0, 1 << 30, 0, 16384]


def crossover_words(crossovers: Sequence[float], fs: int = FS) -> List[int]:
    """The 6 crossover biquads, LP and HP of each of the 3 filter stages."""
    xo = list(crossovers)
    if len(xo) == 0:
        stages = [None, None, None]
    elif len(xo) == 1:
        stages = [xo[0], None, None]
    elif len(xo) == 2:
        # 3-way: LP0 (LP1 + HP1), HP0 LP2, HP0 HP2 with stages 1 and 2 at fc_high
        stages = [xo[0], xo[1], xo[1]]
    elif len(xo) == 3:
        stages = xo
    else:
        raise ValueError("At most 3 crossover frequencies")
    out: List[int] = []
    for fc in stages:
        if fc is None:
            out += _FLAT + _FLAT
        else:
            out += _xover_biquad(fc, fs, False) + _xover_biquad(fc, fs, True)
    return out


def notch_words(notches, fs: int = FS) -> List[int]:
    """The two de-emphasis biquads: the notches, pass-through for the rest."""
    if len(notches) > NUM_EMP_BIQUADS:
        raise ValueError(f"At most {NUM_EMP_BIQUADS} notches")
    out: List[int] = []
    for n in notches:
        b, a = n.ba(fs)
        out += ([quant(-a[2], 32, 30), quant(-a[1], 32, 30)]
                + [quant(v, 32, 30) for v in (b[2], b[1], b[0])] + [0, 16384])
    return out + _FLAT * (NUM_EMP_BIQUADS - len(notches))


def pack_mbdrc_blob(bands: Sequence[Band], crossovers: Sequence[float], fs: int = FS,
                    enable_emp_deemp: bool = False, ipc_ver: int = 4,
                    notches: Sequence = ()) -> bytes:
    """The SOF multiband DRC blob, with the control and ABI headers. With
    ``notches`` the emphasis filter passes through, the de-emphasis filter
    after the band sum has the notches and both are enabled."""
    if not 1 <= len(bands) <= 4 or len(crossovers) != len(bands) - 1:
        raise ValueError("1 - 4 bands with one crossover frequency less are needed")
    emp, deemp = emphasis_words(fs)
    if notches:
        emp, deemp = _FLAT * NUM_EMP_BIQUADS, notch_words(notches, fs)
        enable_emp_deemp = True
    xo = crossover_words(crossovers, fs)
    drc: List[int] = []
    for b in bands:
        drc += drc_config_words(b, fs)
    data = [len(bands), int(enable_emp_deemp)] + [0] * 8 + emp + deemp + xo + drc
    size = 4 * (1 + len(data))
    return abi_header(size, ipc_ver) + _pack_words([size] + data)


def design_blob(design: Design, fs: int = FS) -> bytes:
    """The DRC blob of a single band design, the multiband DRC blob of a
    design with 2 - 4 bands."""
    if design.num_bands == 1:
        return pack_drc_blob(design.bands[0], fs)
    return pack_mbdrc_blob(design.bands, design.crossovers, fs, notches=design.notches)


# --- Outputs -----------------------------------------------------------------

def output_designs(prop) -> Tuple[Design, Optional[Design]]:
    """The designs written as blobs: the single band design for the DRC
    and the recommended design for the multiband DRC, or the best design
    with 2 - 4 bands if a single band is recommended."""
    single = next(d for d in prop.designs if d.num_bands == 1)
    multi = [d for d in prop.designs if d.num_bands > 1]
    rec = prop.recommended
    if rec is not None and rec.num_bands > 1:
        return single, rec
    return single, min(multi, key=lambda d: d.unused_db) if multi else None


def write_outputs(prop, vendor: str, product: str, endpoint: str, out_root: str,
                  blob_root: str, generator: str = "sof-eq",
                  ctl_dir: Optional[str] = None) -> List[str]:
    """Write the DRC and multiband DRC blobs, the sof-ctl text blobs (into
    ``ctl_dir``, default ``out_root``/sof-ctl), the DRC section of the
    UCM2 product configuration and the DRC design data next to it into
    ``out_root``. Returns the written paths."""
    from . import blob as eqblob
    from . import ucm_conf
    from .drc_design import describe

    ucm_conf.validate_dmi_field("sys_vendor", vendor)
    ucm_conf.validate_dmi_field("product_name", product)
    ucm_conf.validate_endpoint(endpoint)
    base = ucm_conf.blob_base_name(vendor, product, endpoint)
    single, multi = output_designs(prop)
    written: List[str] = []
    paths = {}
    for kind, design, sub in (("drc", single, "drc"), ("mbdrc", multi, "multiband_drc")):
        if design is None:
            continue
        data = design_blob(design)
        bin_path = os.path.join(out_root, "ipc4", sub, f"{base}_{kind}.bin")
        txt_path = os.path.join(ctl_dir or os.path.join(out_root, "sof-ctl"), sub,
                                f"{base}_{kind}.txt")
        eqblob.write_bin(bin_path, data)
        eqblob.write_sofctl_txt(txt_path, data)
        written += [bin_path, txt_path]
        paths[kind] = f"{blob_root}/ipc4/{sub}/{base}_{kind}.bin"
    desc = describe(single) + ([""] + describe(multi) if multi else [])
    text = ucm_conf.drc_product_conf_text(vendor, product, endpoint, paths.get("drc"),
                                          paths.get("mbdrc"), desc, generator)
    conf = os.path.join(out_root, "product_configs", vendor, f"{product}.conf")
    ucm_conf.write_product_conf(conf, text, endpoint, section="DRC")
    written.append(conf)
    if prop.res is not None and prop.opt is not None:
        # The measurement, the settings and the EQ, to repeat or change the design
        from .drc_data import drc_data_path, write_drc_data
        data = drc_data_path(out_root, vendor, product, endpoint)
        write_drc_data(data, prop, vendor, product, endpoint)
        written.append(data)
    return written


def write_ucm_tarball(prop, vendor: str, product: str, endpoint: str, out_dir: str,
                      blob_root: str, installed_conf: str = "",
                      log: Callable[[str], None] = print) -> Tuple[str, List[str]]:
    """Write the DRC and multiband DRC blobs and the product configuration
    as a tar.gz file into ``out_dir``, to be extracted into the UCM2 blob
    root, as the EQ tarball of sof_eq.generate.write_ucm_tarball. The
    installed product configuration and the EQ tarball of the same product
    in ``out_dir`` are merged into it. Returns the tarball path and the
    other written paths."""
    from . import ucm_conf

    ucm_conf.validate_dmi_field("sys_vendor", vendor)
    ucm_conf.validate_dmi_field("product_name", product)
    ucm_conf.validate_endpoint(endpoint)

    def write_tree(tree: str, ctl_dir: str) -> List[str]:
        return write_outputs(prop, vendor, product, endpoint, tree, blob_root, ctl_dir=ctl_dir)
    return ucm_conf.write_tarball(out_dir, ucm_conf.tarball_name(vendor, product, endpoint, "drc"),
                                  vendor, product, installed_conf, write_tree, log)


def export_ucm_tarball(prop, vendor: str, product: str, endpoint: str, out_dir: str,
                       target=None, blob_root: str = "/usr/share/alsa/ucm2/blobs/sof",
                       log: Callable[[str], None] = print) -> List[str]:
    """Export the DRC tarball of :func:`write_ucm_tarball`, merged with the
    product configuration installed on ``target`` (None for no merge).
    Returns the written paths, the tarball first."""
    from . import ucm_conf

    ucm_conf.validate_dmi_field("sys_vendor", vendor)
    ucm_conf.validate_dmi_field("product_name", product)
    ucm_conf.validate_endpoint(endpoint)
    installed = "" if target is None else \
        ucm_conf.read_installed_conf(target, blob_root, vendor, product, log)
    tar_path, files = write_ucm_tarball(prop, vendor, product, endpoint, out_dir, blob_root,
                                        installed, log)
    return [tar_path] + files


def apply_blobs(target, card: int, prop, endpoint: str = "speaker",
                log=print) -> int:
    """Write the DRC or multiband DRC blob into the playback DRC bytes
    controls of ``endpoint`` on ``card`` with sof-ctl, e.g. to listen to
    the design, and switch the DRC on. Returns the number of controls
    written. Raises TargetError if a control could not be written."""
    from . import blob as eqblob
    from . import prep
    from .target import TargetError

    single, multi = output_designs(prop)
    blobs = {"drc": design_blob(single), "mbdrc": design_blob(multi) if multi else None}

    def is_bytes(name: str) -> bool:
        return name.lower().endswith("bytes") and prep.processor_kind(name) in blobs

    ctls = prep.playback_controls(prep.list_controls(target, card), endpoint, is_bytes)
    if not ctls:
        raise TargetError(f"No {endpoint} playback DRC or MBDRC bytes control on card {card}")
    n = 0
    for _numid, name in ctls:
        kind = prep.processor_kind(name)
        data = blobs[kind]
        if data is None:
            log(f"  {name}: no multiband design")
            continue
        tmp = target.write_temp_file(eqblob.sofctl_text(data).encode())
        try:
            p = target.run(["sof-ctl", "-i", "4", "-D", f"hw:{card}", "-c", f"name={name}",
                            "-s", tmp], check=False)
        finally:
            target.remove(tmp)
        if p.returncode:
            raise TargetError(f"Cannot write {name} (exit={p.returncode})")
        log(f"  {kind} set  {name}")
        n += 1
    prep.set_playback_drc(target, card, True, log=log, endpoint=endpoint)
    return n
