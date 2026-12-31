# SPDX-License-Identifier: BSD-3-Clause
"""EQ design data file: the averaged measurement and the design settings
of an endpoint EQ as human readable text.

The file is written next to the UCM2 product configuration as
``product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-eq.txt``. It is a
measurement file as ``mls-<id>.txt``, [frequency, dB] rows after ``#``
comment lines, with the DMI names and the settings in the comments, so
that it can be loaded to repeat the design or to change it later.
"""

from __future__ import annotations

import math
import os
from typing import Dict, List, Sequence, Tuple

from . import __version__
from .measure import DMI_PRODUCT_KEY, DMI_VENDOR_KEY

# The comment line key prefix of the settings, "# sof-eq <name>: <value>"
SETTING_PREFIX = "sof-eq"
# The value of a correction range end without a limit
NO_LIMIT = "none"

# The settings that may be without a limit
OPTIONAL = ("correct_from_hz", "correct_up_to_hz")

# The settings in the file order: name, type and description. The names
# are the design inputs as given, before the design limits the bands to
# the correction range.
SETTINGS: List[Tuple[str, type, str]] = [
    ("endpoint", str, "UCM endpoint of the EQ"),
    ("fitted_biquads", int, "IIR biquads fitted after the fixed high-pass"),
    ("highpass_hz", float, "fixed IIR and target high-pass"),
    ("lowpass_hz", float, "target low-pass"),
    ("fit_from_hz", float, "IIR fit band start"),
    ("fit_to_hz", float, "IIR fit band end"),
    ("max_boost_db", float, "most EQ boost over the mid band level"),
    ("correct_from_hz", float, "no correction below, none for no limit"),
    ("correct_up_to_hz", float, "no correction above, none for no limit"),
    ("headroom_db", float, "EQ output peak of the programme signal under full scale"),
    ("crest_factor", float, "crest factor of the programme signal"),
    ("fir_length", int, "FIR taps, 0 for a pass-through FIR"),
    ("fir_from_hz", float, "FIR band start"),
    ("fir_to_hz", float, "FIR band end"),
    ("fir_kaiser_beta", float, "Kaiser window beta of the FIR design"),
]


def design_data_path(out_root: str, sys_vendor: str, product_name: str, endpoint: str) -> str:
    """The design data file of an endpoint EQ in the UCM2 shaped tree
    ``out_root``, next to the product configuration."""
    return os.path.join(out_root, "product_configs", sys_vendor,
                        f"{product_name}-{endpoint}-eq.txt")


def _fmt(value) -> str:
    if value is None:
        return NO_LIMIT
    if isinstance(value, float):
        # The shortest text that reads back as the same number
        text = repr(value)
        return text[:-2] if text.endswith(".0") else text
    return str(value)


def design_settings(eq, endpoint: str) -> List[Tuple[str, object]]:
    """The settings of a design as (name, value) pairs in the file order,
    None for a correction range end without a limit. ``eq`` is an
    :class:`sof_eq.design.EqDesign` of :func:`sof_eq.generate.design_eq`."""
    _meas, opt, fir = eq.inputs
    values = {
        "endpoint": endpoint,
        "fitted_biquads": int(opt.n_bq),
        "highpass_hz": float(opt.highpass),
        "lowpass_hz": float(opt.lowpass),
        "fit_from_hz": float(opt.fmin),
        "fit_to_hz": float(opt.fmax),
        "max_boost_db": float(opt.max_boost),
        "correct_from_hz": None if opt.f_correct_lo is None else float(opt.f_correct_lo),
        "correct_up_to_hz": None if opt.f_correct_hi is None else float(opt.f_correct_hi),
        "headroom_db": float(eq.norm_program_noise_margin_db),
        "crest_factor": float(eq.norm_program_noise_crest),
        "fir_length": int(fir.length),
        "fir_from_hz": float(fir.fmin),
        "fir_to_hz": float(fir.fmax),
        "fir_kaiser_beta": float(fir.beta),
    }
    return [(name, values[name]) for name, _t, _d in SETTINGS]


def design_data_text(eq, sys_vendor: str, product_name: str, endpoint: str) -> str:
    """The design data file text of a design, see the module description."""
    meas = eq.inputs[0]
    out = [f"# sof-eq {endpoint} EQ design data, sof-eq {__version__}",
           "#",
           "# The averaged measured response that the EQ was designed from, as",
           "# [frequency in Hz, magnitude in dB] rows, and the design settings.",
           "# Load this file alone as a measurement into the sof-eq user interface",
           "# or design command to repeat the design with these settings, or change",
           "# some of them in the design fields or with the command options.",
           "#",
           f"# {DMI_VENDOR_KEY}: {sys_vendor}",
           f"# {DMI_PRODUCT_KEY}: {product_name}",
           "#"]
    width = max(len(name) for name, _t, _d in SETTINGS)
    desc = {name: d for name, _t, d in SETTINGS}
    for name, value in design_settings(eq, endpoint):
        out.append(f"# {SETTING_PREFIX} {name}: {_fmt(value):<10s}"
                   f"{' ' * (width - len(name))} ({desc[name]})")
    if meas.files:
        out += ["#", "# Averaged measurements:"]
        out += [f"#     {fn}" for fn in meas.files]
    out.append("#")
    for fi, mi in zip(meas.f, meas.m_db):
        if math.isfinite(mi):
            out.append(f"{fi:10.3f}, {mi:16.12f}")
    return "\n".join(out) + "\n"


def write_design_data(path: str, eq, sys_vendor: str, product_name: str,
                      endpoint: str) -> None:
    """Write the design data file of a design to ``path``."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(design_data_text(eq, sys_vendor, product_name, endpoint))


def read_design_settings(path: str) -> Dict[str, object]:
    """The design settings in the comment lines of a design data file as a
    dict of the names of :data:`SETTINGS` to values, None for a correction
    range end without a limit. Empty for a file without them, e.g. a
    measurement file. Raises ValueError for a bad value and OSError if the
    file cannot be read."""
    types = {name: t for name, t, _d in SETTINGS}
    prefix = f"# {SETTING_PREFIX} "
    found: Dict[str, object] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.lstrip().startswith(("#", "%")):
                if line.strip():
                    break           # the data rows, the settings are before them
                continue
            if not line.startswith(prefix):
                continue
            name, sep, rest = line[len(prefix):].partition(":")
            name = name.strip()
            if not sep or name not in types:
                continue            # e.g. the first line, "# sof-eq speaker EQ design data"
            words = rest.split()
            text = words[0] if words else ""
            try:
                if text == NO_LIMIT and name in OPTIONAL:
                    value = None
                elif types[name] is str:
                    if not text:
                        raise ValueError
                    value = text
                else:
                    value = types[name](text)
                    if not math.isfinite(value):
                        raise ValueError
            except ValueError:
                raise ValueError(f"{path}: bad design setting {name}: {text!r}") from None
            found[name] = value
    return found


def measurement_settings(files: Sequence[str]) -> Tuple[Dict[str, object], str]:
    """The design settings to use for the measurement files ``files``:
    the settings of a single design data file and its path. Several files
    are a new average, their settings are not used, an empty dict and the
    path of a file with settings is returned then, or an empty path."""
    with_settings = [fn for fn in files if read_design_settings(fn)]
    if len(files) == 1 and with_settings:
        return read_design_settings(files[0]), files[0]
    return {}, with_settings[0] if with_settings else ""
