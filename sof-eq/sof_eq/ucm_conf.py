# SPDX-License-Identifier: BSD-3-Clause
"""Names, paths and the ALSA UCM2 product configuration of an EQ design."""

from __future__ import annotations

import os
import re
from typing import Optional

import numpy as np

from .parametric import peq_name

UCM_BLOB_ROOT = "/usr/share/alsa/ucm2/blobs/sof"


def validate_dmi_field(field_name: str, s: str) -> None:
    """Reject DMI values that would escape the output tree when used
    verbatim as a directory or file name."""
    if not isinstance(s, str) or not s:
        raise ValueError(f"{field_name} must be a non-empty string")
    if "/" in s or "\\" in s:
        raise ValueError(f'{field_name} must not contain path separators: "{s}"')
    if s in (".", ".."):
        raise ValueError(f'{field_name} must not be "." or "..": "{s}"')
    if any(ord(c) < 32 for c in s):
        raise ValueError(f"{field_name} must not contain control characters")


def validate_endpoint(s: str) -> None:
    """The endpoint becomes part of UCM keys and blob names, so it must be
    letters only, e.g. speaker or headphone."""
    if not isinstance(s, str) or not s:
        raise ValueError("endpoint must be a non-empty string")
    if not re.fullmatch(r"[A-Za-z]+", s):
        raise ValueError(f'endpoint must be letters only (e.g. speaker, headphone): "{s}"')


def sanitize_name(field_name: str, s: str) -> str:
    """Lower case with non-alphanumeric runs replaced by one underscore,
    e.g. 'Acme Ltd.' -> 'acme_ltd'."""
    out = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")
    if not out:
        raise ValueError(f'{field_name} "{s}" has no ASCII letters or digits and would '
                         "produce an empty blob name component")
    return out


def blob_base_name(sys_vendor: str, product_name: str, endpoint: str) -> str:
    """Return the blob base name, e.g. speaker_lenovo_21ajs29m0q."""
    return "_".join([endpoint.lower(), sanitize_name("sys_vendor", sys_vendor),
                     sanitize_name("product_name", product_name)])


def capitalize(s: str) -> str:
    """First letter upper case, the rest lower case."""
    return s[:1].upper() + s[1:].lower()


def product_conf_text(sys_vendor: str, product_name: str, endpoint: str, base: str,
                      eq, generator: str = "sof-eq",
                      blob_root: str = UCM_BLOB_ROOT) -> str:
    """Return the UCM2 product configuration that selects the EQ blobs.

    The SOF UCM dsp.conf uses different variable names for the HDA analog
    and the SoundWire endpoints, e.g. PostMixerAnalogPlaybackSpeakerIirBlob
    vs. PostMixerSpeakerPlaybackIirBlob. Both are defined so the file works
    with either codec type, the unused pair is ignored by UCM.
    """
    ep = capitalize(endpoint)
    iir_path = f"{blob_root}/ipc4/eq_iir/{base}_iir.bin"
    fir_path = f"{blob_root}/ipc4/eq_fir/{base}_fir.bin"
    out = [f"# Add bespoke {endpoint} equalizer for {sys_vendor} {product_name}",
           "#",
           f"# This file was generated with {generator}",
           "#",
           "# IIR is a high-pass filter and a Levy + Steiglitz-McBride fitted IIR, FIR",
           "# carries the mid-band residual correction, see:",
           "# https://github.com/thesofproject/sof-utils/tree/main/sof-eq",
           "#",
           "# IIR parametric stages:",
           "#     type    fc [Hz]    gain [dB]      Q"]
    for row in eq.peq:
        out.append(f"#     {peq_name(row[0]):<4s}  {row[1]:8.1f}     {row[2]:+6.2f}     {row[3]:5.2f}")
    if eq.iir_extra_zpk:
        out.append("# Fitted IIR poles:")
        p = np.asarray(eq.iir_extra_zpk[1])
        for pi_ in p[p.imag >= 0]:
            out.append(f"#     f = {abs(np.angle(pi_)) * eq.fs / (2 * np.pi):7.1f} Hz  "
                       f"r = {abs(pi_):.4f}")
    out += ["#",
            "# FIR parameters:",
            f"#     length      = {eq.fir_length} taps",
            f"#     kaiser beta = {eq.fir_beta:g}",
            f"#     minph       = {eq.fir_minph_used}",
            f"#     band        = [{eq.fmin_fir:g}, {eq.fmax_fir:g}] Hz",
            "",
            "# HDA analog endpoint",
            f'Define.PostMixerAnalogPlayback{ep}IirBlob "{iir_path}"',
            f'Define.PostMixerAnalogPlayback{ep}FirBlob "{fir_path}"',
            "",
            "# SoundWire endpoint",
            f'Define.PostMixer{ep}PlaybackIirBlob "{iir_path}"',
            f'Define.PostMixer{ep}PlaybackFirBlob "{fir_path}"',
            ""]
    return "\n".join(out)


def write_product_conf(path: str, text: str) -> None:
    """Write the product configuration, creating the directory."""
    d: Optional[str] = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
