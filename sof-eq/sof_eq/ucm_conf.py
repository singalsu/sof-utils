# SPDX-License-Identifier: BSD-3-Clause
"""Names, paths, the ALSA UCM2 product configuration of an EQ or DRC
design and its export as a tarball."""

from __future__ import annotations

import os
import re
import shlex
import tarfile
import tempfile
from typing import Callable, List, Optional, Tuple

import numpy as np

from . import __version__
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
    """Return the blob base name, e.g. speaker_acme_laptop_1."""
    return "_".join([endpoint.lower(), sanitize_name("sys_vendor", sys_vendor),
                     sanitize_name("product_name", product_name)])


def ucm_quote(s: str) -> str:
    """Return ``s`` as a double-quoted UCM string literal, backslashes and
    quotes escaped, so that e.g. a configurable blob root cannot break or
    change the meaning of a Define line."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def capitalize(s: str) -> str:
    """First letter upper case, the rest lower case."""
    return s[:1].upper() + s[1:].lower()


def design_settings_comment(eq) -> List[str]:
    """Return the comment lines of the design settings that are not seen
    in the IIR and FIR parameters, so that the design can be repeated:
    the measurements, the IIR fit options, the headroom and the crest
    factor. Empty without the fit options."""
    opt = eq.fit_opt
    if opt is None:
        return []
    out = [f"# Design settings, sof-eq {__version__}:"]
    if eq.meas_files:
        out.append("#     measurements   =")
        out += [f"#         {fn}" for fn in eq.meas_files]
    out += [f"#     fitted biquads = {opt.n_bq}",
            f"#     IIR fit band   = [{opt.fmin:g}, {opt.fmax:g}] Hz",
            f"#     max boost      = {opt.max_boost:g} dB",
            f"#     target         = high-pass {opt.highpass:g} Hz, low-pass {opt.lowpass:g} Hz"]
    if opt.f_correct_lo is not None or opt.f_correct_hi is not None:
        lo = "-" if opt.f_correct_lo is None else f"{opt.f_correct_lo:g}"
        hi = "-" if opt.f_correct_hi is None else f"{opt.f_correct_hi:g}"
        out.append(f"#     correction     = [{lo}, {hi}] Hz")
    out += [f"#     headroom       = {eq.norm_program_noise_margin_db:g} dB",
            f"#     crest factor   = {eq.norm_program_noise_crest:g}",
            "#"]
    return out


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
    iir_q = ucm_quote(iir_path)
    fir_q = ucm_quote(fir_path)
    out = [f"# Add bespoke {endpoint} equalizer for {sys_vendor} {product_name}",
           "#",
           f"# This file was generated with {generator}",
           "#",
           "# IIR is a high-pass filter and a Levy + Steiglitz-McBride fitted IIR, FIR",
           "# carries the mid-band residual correction, see:",
           "# https://github.com/thesofproject/sof-utils/tree/main/sof-eq",
           "#"]
    out += design_settings_comment(eq)
    out += ["# IIR parametric stages:",
           "#     type    fc [Hz]    gain [dB]      Q"]
    for row in eq.peq:
        out.append(f"#     {peq_name(row[0]):<4s}  {row[1]:8.1f}     {row[2]:+6.2f}     {row[3]:5.2f}")
    if eq.iir_extra_zpk:
        out.append("# Fitted IIR poles:")
        p = np.asarray(eq.iir_extra_zpk[1])
        for pi_ in p[p.imag >= 0]:
            out.append(f"#     f = {abs(np.angle(pi_)) * eq.fs / (2 * np.pi):7.1f} Hz  "
                       f"r = {abs(pi_):.4f}")
    if eq.enable_fir:
        out += ["#",
                "# FIR parameters:",
                f"#     length      = {eq.fir_length} taps",
                f"#     kaiser beta = {eq.fir_beta:g}",
                f"#     minph       = {eq.fir_minph_used}",
                f"#     band        = [{eq.fmin_fir:g}, {eq.fmax_fir:g}] Hz"]
    else:
        out += ["#",
                "# FIR: pass-through, the correction range is outside the FIR band"]
    out += ["",
            "# HDA analog endpoint",
            f'Define.PostMixerAnalogPlayback{ep}IirBlob {iir_q}',
            f'Define.PostMixerAnalogPlayback{ep}FirBlob {fir_q}',
            "",
            "# SoundWire endpoint",
            f'Define.PostMixer{ep}PlaybackIirBlob {iir_q}',
            f'Define.PostMixer{ep}PlaybackFirBlob {fir_q}',
            ""]
    return "\n".join(out)


# The blob variables of each product configuration section
_SECTION_BLOBS = {"EQ": "Iir|Fir", "DRC": "Drc|Mbdrc"}


def _section_markers(endpoint: str, section: str = "EQ") -> tuple:
    return f"# sof-eq {endpoint} {section} begin", f"# sof-eq {endpoint} {section} end"


def merge_product_conf(old: str, endpoint: str, text: str, section: str = "EQ") -> str:
    """Return the product configuration ``old`` with the EQ (or DRC)
    section of ``endpoint`` replaced by ``text``.

    Each endpoint EQ is written between ``# sof-eq <endpoint> EQ begin`` and
    ``end`` lines, so that e.g. a headphone EQ is kept when the speaker EQ
    is exported. In a file without the markers, e.g. from the Octave tool,
    the blob Define lines of ``endpoint`` are removed and the rest is kept,
    unless the file has only comments and those Define lines, then it is
    replaced.
    """
    begin, end = _section_markers(endpoint, section)
    ep = capitalize(endpoint)
    own_key = re.compile(rf"^\s*Define\.(PostMixerAnalogPlayback{ep}|PostMixer{ep}Playback)"
                         rf"({_SECTION_BLOBS[section]})Blob\b")
    section = f"{begin}\n{text.rstrip()}\n{end}\n"
    lines = old.splitlines()
    has_markers = any(re.match(r"^# sof-eq \S+ (EQ|DRC) (begin|end)$", ln) for ln in lines)
    other = [ln for ln in lines
             if ln.strip() and not ln.lstrip().startswith("#") and not own_key.match(ln)]
    if not has_markers and not other:
        return section
    kept = []
    skip = False
    for ln in lines:
        if ln == begin:
            skip = True
        elif ln == end and skip:
            skip = False
        elif not skip and not own_key.match(ln):
            kept.append(ln)
    head = "\n".join(kept).rstrip()
    return (head + "\n\n" if head else "") + section


def write_product_conf(path: str, text: str, endpoint: Optional[str] = None,
                       section: str = "EQ") -> None:
    """Write the product configuration, creating the directory. With
    ``endpoint`` the EQ (or DRC) section of that endpoint in an existing
    file is replaced and the other content is kept, see
    :func:`merge_product_conf`."""
    d: Optional[str] = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if endpoint is not None:
        old = ""
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                old = fh.read()
        text = merge_product_conf(old, endpoint, text, section)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def conf_sections(text: str) -> List[Tuple[str, str, str]]:
    """The sof-eq sections of a product configuration: (endpoint, EQ or
    DRC, the lines between the begin and end markers)."""
    out = []
    cur = None
    body: List[str] = []
    for ln in text.splitlines():
        m = re.match(r"^# sof-eq (\S+) (EQ|DRC) (begin|end)$", ln)
        if m and m.group(3) == "begin":
            cur, body = (m.group(1), m.group(2)), []
        elif m and cur == (m.group(1), m.group(2)):
            out.append((cur[0], cur[1], "\n".join(body) + "\n"))
            cur = None
        elif cur is not None:
            body.append(ln)
    return out


TARBALL_SUFFIX = "_ucm2.tar.gz"
_TAR_TOPS = ("ipc4", "product_configs")


def tarball_name(sys_vendor: str, product_name: str, endpoint: str, kind: str = "") -> str:
    """File name of the UCM2 tarball of an endpoint, ``kind`` e.g. "drc"
    for other than the EQ."""
    base = blob_base_name(sys_vendor, product_name, endpoint)
    return f"{base}_{kind}{TARBALL_SUFFIX}" if kind else f"{base}{TARBALL_SUFFIX}"


def _root_owned(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Tar member owned by root, 644 files and 755 directories, so that the
    files extracted with sudo into the UCM2 tree get the usual ownership."""
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mode = 0o755 if info.isdir() else 0o644
    return info


def _other_tarballs(out_dir: str, tar_name: str) -> List[str]:
    if not os.path.isdir(out_dir):
        return []
    return [os.path.join(out_dir, n) for n in sorted(os.listdir(out_dir))
            if n.endswith(TARBALL_SUFFIX) and n != tar_name
            and os.path.isfile(os.path.join(out_dir, n))]


def write_tarball(out_dir: str, tar_name: str, sys_vendor: str, product_name: str,
                  installed_conf: str, write_tree: Callable[[str, str], List[str]],
                  log: Callable[[str], None] = print) -> Tuple[str, List[str]]:
    """Write a tarball to extract into the UCM2 blob root.

    The UCM2 tree is built in a temporary directory with
    ``write_tree(tree, ctl_dir)``, which writes the blobs and merges its
    section into ``product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf`` of
    the tree, seeded with ``installed_conf``. Extracting replaces an
    installed product configuration, so the sections of the other sof-eq
    tarballs of the same product in ``out_dir``, e.g. the EQ when the DRC
    is exported, are merged into it too, and their blobs and EQ and DRC
    design data are added, so that the newest tarball has all of them. The sof-ctl text blobs are
    written into ``out_dir``/sof-ctl.

    Returns the tarball path and the other written paths.
    """
    validate_dmi_field("sys_vendor", sys_vendor)
    validate_dmi_field("product_name", product_name)
    conf_rel = f"product_configs/{sys_vendor}/{product_name}.conf"
    data_prefix = f"product_configs/{sys_vendor}/{product_name}-"
    with tempfile.TemporaryDirectory(prefix="sof-eq-ucm2-") as tree:
        text = installed_conf
        blobs = {}
        for path in _other_tarballs(out_dir, tar_name):
            with tarfile.open(path) as tar:
                names = tar.getnames()
                if conf_rel not in names:
                    continue
                conf = tar.extractfile(conf_rel)
                other = conf.read().decode("utf-8", errors="replace") if conf else ""
                for m in tar.getmembers():
                    # Only plain blob files below ipc4/ and the EQ and DRC
                    # design data of the product, never out of the tree
                    parts = m.name.split("/")
                    data = (m.name.startswith(data_prefix)
                            and m.name.endswith(("-eq.txt", "-drc.csv"))
                            and "/" not in m.name[len(data_prefix):])
                    if m.isfile() and (parts[0] == "ipc4" or data) and ".." not in parts \
                            and not m.name.startswith("/"):
                        f = tar.extractfile(m)
                        if f is not None:
                            blobs[m.name] = f.read()
            for ep, sec, body in conf_sections(other):
                text = merge_product_conf(text, ep, body, sec)
            log(f"Merging with {path}")
        conf = os.path.join(tree, conf_rel)
        if text.strip():
            os.makedirs(os.path.dirname(conf), exist_ok=True)
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write(text)
        for name, data in blobs.items():
            dst = os.path.join(tree, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as fh:
                fh.write(data)
        files = write_tree(tree, os.path.join(out_dir, "sof-ctl"))
        os.makedirs(out_dir, exist_ok=True)
        tar_path = os.path.join(out_dir, tar_name)
        with tarfile.open(tar_path, "w:gz") as tar:
            for top in _TAR_TOPS:
                if os.path.isdir(os.path.join(tree, top)):
                    tar.add(os.path.join(tree, top), arcname=top, filter=_root_owned)
        return tar_path, [f for f in files if not f.startswith(tree)]


def read_installed_conf(target, blob_root: str, sys_vendor: str, product_name: str,
                        log: Callable[[str], None] = print) -> str:
    """The product configuration installed on ``target`` (a
    :class:`sof_eq.target.Target`), empty if there is none. A failed read
    raises TargetError, so that an export does not drop the sections of the
    other endpoints."""
    from .target import TargetError

    conf = os.path.join(blob_root, "product_configs", sys_vendor, f"{product_name}.conf")
    try:
        text = target.read_file_if_exists(conf)
    except TargetError as e:
        raise TargetError(f"Cannot read {conf} of {target.name}, not exported: {e}") from e
    if text.strip():
        log(f"Merging with {conf} of {target.name}")
    return text


def tarball_install_hint(tar_path: str, blob_root: str) -> List[str]:
    """Return the lines that tell how to install a tarball of
    :func:`sof_eq.generate.write_ucm_tarball` into the UCM2 ``blob_root``."""
    q = shlex.quote
    return [
        f"To install, extract {os.path.basename(tar_path)} into {blob_root}/:",
        f"    sudo mkdir -p {q(blob_root)}",
        f"    sudo tar -xzf {q(tar_path)} -C {q(blob_root)}",
        "The product config in it is merged with the one installed on the target",
        "at the export and with the other tarballs of the folder, extract it on",
        "that target, after the older tarballs if those are extracted too.",
    ]


def install_hint(out_root: str, blob_root: str, sys_vendor: str, product_name: str,
                 endpoint: str, section: str = "EQ") -> List[str]:
    """Return the lines that tell how to install an export from ``out_root``
    into the UCM2 ``blob_root``.

    The blobs are copied as such. The product configuration is copied with
    ``cp -n`` so that an installed file, e.g. with the EQ of another
    endpoint, is not replaced, because the merge of the endpoint sections
    is done only within ``out_root``.
    """
    q = shlex.quote
    conf = os.path.join("product_configs", sys_vendor, f"{product_name}.conf")
    begin, end = _section_markers(endpoint, section)
    lines = [
        f"To install, copy the blobs and the product config into {blob_root}/, e.g.",
        # mkdir first: cp -r into a missing blob_root would drop the ipc4/ level
        f"    sudo mkdir -p {q(os.path.dirname(os.path.join(blob_root, conf)))}",
        f"    sudo cp -r {q(os.path.join(out_root, 'ipc4'))} {q(blob_root)}/",
        f"    sudo cp -n {q(os.path.join(out_root, conf))} {q(os.path.join(blob_root, conf))}",
    ]
    # The design data of the section next to the product config
    suffix = {"EQ": "eq.txt", "DRC": "drc.csv"}.get(section)
    if suffix:
        data = os.path.join("product_configs", sys_vendor, f"{product_name}-{endpoint}-{suffix}")
        lines[0] = (f"To install, copy the blobs, the product config and the {section} design "
                    f"data into {blob_root}/, e.g.")
        lines.append(f"    sudo cp {q(os.path.join(out_root, data))} "
                     f"{q(os.path.join(blob_root, data))}")
    return lines + [
        f"cp -n does not replace an existing {conf}. If it exists, copy the",
        f"lines from '{begin}' to '{end}' into it, or export into {blob_root}/",
        "directly so that the export merges the section into it.",
    ]


def drc_product_conf_text(sys_vendor: str, product_name: str, endpoint: str,
                          drc_path: Optional[str], mbdrc_path: Optional[str],
                          descriptions: List[str], generator: str = "sof-eq") -> str:
    """Return the UCM2 product configuration section that selects the DRC
    and multiband DRC blobs of ``endpoint``. The topology has one of the
    two, the blob of the other one is not used. As with the EQ, both the HDA
    analog and the SoundWire variables are defined."""
    ep = capitalize(endpoint)
    out = [f"# Bespoke {endpoint} DRC for {sys_vendor} {product_name}",
           "#",
           f"# This file was generated with {generator} from measured speaker distortion",
           "# limits, see https://github.com/thesofproject/sof-utils/tree/main/sof-eq",
           "#"]
    out += [f"# {line}" if line else "#" for line in descriptions]
    if mbdrc_path:
        out += ["#",
                "# The multiband DRC blob needs a UCM2 dsp.conf with the Mbdrc bytes,",
                "# switch and blob variables, older UCM2 versions ignore it."]
    for title, prefix in (("HDA analog endpoint", f"PostMixerAnalogPlayback{ep}"),
                          ("SoundWire endpoint", f"PostMixer{ep}Playback")):
        out += ["", f"# {title}"]
        if drc_path:
            out.append(f"Define.{prefix}DrcBlob {ucm_quote(drc_path)}")
        if mbdrc_path:
            out.append(f"Define.{prefix}MbdrcBlob {ucm_quote(mbdrc_path)}")
    out.append("")
    return "\n".join(out)
