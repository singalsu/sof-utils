# SPDX-License-Identifier: BSD-3-Clause
"""The SOF EQ in front of the DRC, for the DRC design.

The SOF speaker pipeline runs the EQ IIR and EQ FIR before the DRC. The
EQ level is set so that the IEC 60268-1 programme signal does not clip,
so the EQ mostly attenuates. The DRC design uses the EQ blobs for two
things: the programme signal level loss of the EQ is added to the DRC
boost, so that quiet content is the boost louder than without the EQ,
and the EQ magnitude response limits the highest DRC input of each
frequency, a sine at full scale through the EQ.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np
from scipy import signal

from . import blob as eqblob
from .clip_test import clip_test
from .program_noise import program_noise

FS = 48000
PROGRAM_T_S = 10.0
PROGRAM_CREST = 2.0


@dataclass
class EqInfo:
    """The EQ in front of the DRC."""

    iir: Optional[eqblob.EqBlob]
    fir: Optional[eqblob.EqBlob]
    paths: Sequence[str]
    loss_db: float = 0.0        # level loss, added to the DRC boost
    # The programme signal RMS loss, the electrical level, or the heard
    # loudness loss through the speaker, see with_speaker()
    loss_kind: str = "programme level"
    # A magnitude response given as such, e.g. of the DRC design data,
    # instead of the blobs: frequencies in Hz and dB
    resp_f: Optional[Sequence[float]] = None
    resp_db: Optional[Sequence[float]] = None

    def response_db(self, f: Sequence[float], fs: int = FS) -> np.ndarray:
        """Magnitude response in dB of the first channel."""
        if self.resp_f is not None:
            # Exact at the given frequencies, the grid of use_eq()
            return np.interp(np.log(np.asarray(f, dtype=float)), np.log(self.resp_f),
                             self.resp_db)
        return eq_response_db(self.iir, self.fir, f, fs)


def eq_blob_paths(out_root: str, base: str) -> Sequence[str]:
    """The IIR and FIR blobs that sof-eq design writes for ``base``, e.g.
    speaker_acme_laptop_1, those that exist. The binary blobs of the UCM2
    tree, else the sof-ctl text blobs, e.g. of a --tarball export."""
    out = []
    for kind in ("iir", "fir"):
        cands = [os.path.join(out_root, "ipc4", f"eq_{kind}", f"{base}_{kind}.bin"),
                 os.path.join(out_root, "sof-ctl", f"eq_{kind}", f"{base}_{kind}.txt")]
        out += [p for p in cands if os.path.isfile(p)][:1]
    return out


def eq_response_db(iir: Optional[eqblob.EqBlob], fir: Optional[eqblob.EqBlob],
                   f: Sequence[float], fs: int = FS) -> np.ndarray:
    """Magnitude response in dB of the responses assigned to the first
    channel of the ``iir`` and ``fir`` blobs, either may be None."""
    f = np.asarray(f, dtype=float)
    h = np.ones(f.size, dtype=complex)
    resp = iir.response_for_channel(0) if iir is not None else None
    if resp is not None and resp.sections:
        nser = resp.num_sections_in_series
        total = np.zeros(f.size, dtype=complex)
        for j in range(len(resp.sections) // nser):
            t = np.ones(f.size, dtype=complex)
            for sec in resp.sections[j * nser:(j + 1) * nser]:
                b, a = sec.float_ba()
                _w, hs = signal.freqz(b, a, worN=f, fs=fs)
                t *= hs * sec.gain / 2 ** 14 * 2.0 ** (-sec.shift)
            total += t
        h *= total
    fresp = fir.response_for_channel(0) if fir is not None else None
    if fresp is not None:
        _w, hf = signal.freqz(fresp.float_taps(), 1, worN=f, fs=fs)
        h *= hf
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.abs(h))


def load_eq_files(iir_path: Optional[str] = None,
                  fir_path: Optional[str] = None) -> Optional[EqInfo]:
    """Load the EQ from an IIR and an FIR blob file, either may be None,
    e.g. of --eq-iir and --eq-fir. The kind of each is given, not taken
    from its name. None without files."""
    if not iir_path and not fir_path:
        return None
    iir = eqblob.decode_iir_blob(eqblob.read_blob_file(iir_path)) if iir_path else None
    fir = eqblob.decode_fir_blob(eqblob.read_blob_file(fir_path)) if fir_path else None
    return _eq_info(iir, fir, [p for p in (iir_path, fir_path) if p])


def load_eq(paths: Sequence[str]) -> Optional[EqInfo]:
    """Load the EQ blobs, the kind of each from its contents: an IIR
    blob in eq_iir/ or *_iir.bin, else an FIR blob. None if no paths."""
    iir = fir = None
    used = []
    for p in paths:
        data = eqblob.read_blob_file(p)
        name = p.replace("\\", "/")
        if "eq_iir/" in name or name.endswith("_iir.bin") or name.endswith("_iir.txt"):
            iir = eqblob.decode_iir_blob(data)
        else:
            fir = eqblob.decode_fir_blob(data)
        used.append(p)
    if not used:
        return None
    return _eq_info(iir, fir, used)


def with_speaker(eq: EqInfo, f_spk: Sequence[float], spk_db: Sequence[float]) -> EqInfo:
    """Use the loudness loss of the EQ heard through the speaker response
    ``spk_db`` at ``f_spk`` instead of the programme level loss. A small
    speaker does not play the bass an EQ boosts, the programme level loss
    is nearly the same for every EQ, see sof_eq.loudness."""
    from .loudness import speaker_loudness_change_db

    f = np.geomspace(20.0, 20000.0, 400)
    eq.loss_db = -speaker_loudness_change_db(f_spk, spk_db, f, eq.response_db(f))
    eq.loss_kind = "loudness through the speaker"
    return eq


def eq_from_blobs(iir_blob: Optional[bytes], fir_blob: Optional[bytes],
                  name: str = "EQ design") -> Optional[EqInfo]:
    """The EQ of IIR and FIR blobs in memory, e.g. of the EQ designed in the
    user interface. None without blobs."""
    if not iir_blob and not fir_blob:
        return None
    return _eq_info(eqblob.decode_iir_blob(iir_blob) if iir_blob else None,
                    eqblob.decode_fir_blob(fir_blob) if fir_blob else None, [name])


def eq_from_response(f: Sequence[float], db: Sequence[float], loss_db: float,
                     name: str) -> EqInfo:
    """The EQ of a magnitude response ``db`` at ``f`` and its level loss,
    e.g. of the DRC design data."""
    return EqInfo(None, None, [name], loss_db, resp_f=np.asarray(f, dtype=float),
                  resp_db=np.asarray(db, dtype=float))


def _eq_info(iir, fir, used: Sequence[str]) -> EqInfo:
    x = program_noise(float(FS), PROGRAM_T_S, PROGRAM_CREST, 2)
    clip = clip_test(iir, fir, x)
    return EqInfo(iir, fir, list(used), clip.in_rms_db - clip.out_rms_db)


def use_eq(opt, eq: EqInfo) -> None:
    """Design the DRC (drc_design.DesignOptions ``opt``) with the EQ: its
    loss in the boost and its response limiting the DRC input."""
    f = np.geomspace(20.0, 20000.0, 400)
    opt.eq_loss_db = eq.loss_db
    opt.eq_source = f"{', '.join(os.path.basename(p) for p in eq.paths)}, {eq.loss_kind} loss"
    opt.eq_f = f
    opt.eq_db = eq.response_db(f, opt.fs)
