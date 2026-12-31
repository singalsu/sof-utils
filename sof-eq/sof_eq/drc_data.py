# SPDX-License-Identifier: BSD-3-Clause
"""DRC design data file: the distortion measurement, the DRC design
settings and the EQ in front of the DRC as human readable text.

The file is written next to the UCM2 product configuration as
``product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-drc.csv``. It is
a distortion measurement file as ``thd-<id>.csv`` of the thd command, with
the settings and the EQ magnitude response in ``#`` comment lines before
it, so that the DRC design can be repeated or changed later without the
EQ blobs. The drc command and the DRC page of the user interface take the
settings of a loaded DRC design data file, see :func:`read_drc_settings`.
"""

from __future__ import annotations

import dataclasses
import io
import math
import os
from typing import Dict, List, Optional, Tuple

from . import __version__

# The comment line key prefix of the settings, "# sof-eq drc <name>: <value>"
SETTING_PREFIX = "sof-eq drc"
# The number of bands of a recommendation, and the EQ loss without an EQ
AUTO = "auto"
NO_EQ = "none"
# The EQ magnitude response lines, "# sof-eq drc eq_response: <Hz> <dB>"
EQ_RESPONSE = "eq_response"

# The settings in the file order: name, type and description. No "=" in
# the descriptions, thd.read_csv() takes key=value words of the comments.
SETTINGS: List[Tuple[str, type, str]] = [
    ("endpoint", str, "UCM endpoint of the DRC"),
    ("bands", int, "number of bands, auto for the recommended"),
    ("margin_db", float, "output margin under the distortion limits"),
    ("boost_db", float, "gain under the thresholds over the level without the EQ"),
    ("max_reduction_db", float, "most gain reduction of a band at full scale, 0 for no limit"),
    ("knee_db", float, "DRC knee width"),
    ("ratio", float, "DRC compression ratio over the knee"),
    ("ignore_db", float, "the band ends this much under 1 kHz are ignored"),
    ("notch", bool, "notches for narrow dips of the limits"),
    ("input", str, "DRC input of the design"),
    ("band_tol_db", float, "band count tolerance of the recommendation"),
    ("eq_loss_db", float, "EQ loss added to the boost, none for no EQ"),
]


def drc_data_path(out_root: str, sys_vendor: str, product_name: str, endpoint: str) -> str:
    """The DRC design data file of an endpoint in the UCM2 shaped tree
    ``out_root``, next to the product configuration."""
    return os.path.join(out_root, "product_configs", sys_vendor,
                        f"{product_name}-{endpoint}-drc.csv")


def _fmt(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        # The shortest text that reads back as the same number
        text = repr(value)
        return text[:-2] if text.endswith(".0") else text
    return str(value)


def drc_settings(prop, endpoint: str) -> List[Tuple[str, object]]:
    """The settings of a DRC proposal (drc_design.Proposal) as (name, value)
    pairs in the file order, None for the recommended number of bands and
    for no EQ."""
    opt = prop.opt
    bands = prop.recommended.num_bands if prop.selected and prop.recommended else None
    values = {
        "endpoint": endpoint,
        "bands": bands,
        "margin_db": float(opt.margin_db),
        "boost_db": float(opt.boost_db),
        "max_reduction_db": float(opt.max_reduction_db),
        "knee_db": float(opt.knee),
        "ratio": float(opt.ratio),
        "ignore_db": float(opt.ignore_db),
        "notch": bool(opt.notch),
        "input": opt.input_model,
        "band_tol_db": float(opt.band_tol_db),
        "eq_loss_db": float(opt.eq_loss_db) if opt.eq_db is not None else None,
    }
    return [(name, values[name]) for name, _t, _d in SETTINGS]


def drc_data_text(prop, sys_vendor: str, product_name: str, endpoint: str) -> str:
    """The DRC design data file text of a proposal, see the module
    description. The measurement has the DMI names and the volume control
    of the design."""
    from . import thd

    opt = prop.opt
    out = [f"# sof-eq {endpoint} DRC design data, sof-eq {__version__}",
           "#",
           "# The distortion measurement that the DRC was designed from, as written",
           "# by the sof-eq thd command, the DRC design settings and the magnitude",
           "# response of the EQ in front of the DRC. Load this file into the sof-eq",
           "# drc command or the DRC page of the user interface to repeat the design",
           "# with these settings and this EQ, or change some of them in the fields",
           "# or with the command options.",
           "#"]
    width = max(len(name) for name, _t, _d in SETTINGS)
    desc = {name: d for name, _t, d in SETTINGS}
    for name, value in drc_settings(prop, endpoint):
        text = AUTO if name == "bands" and value is None else \
            NO_EQ if name == "eq_loss_db" and value is None else _fmt(value)
        out.append(f"# {SETTING_PREFIX} {name}: {text:<10s}"
                   f"{' ' * (width - len(name))} ({desc[name]})")
    if opt.eq_db is not None:
        source = (opt.eq_source or "EQ").replace("=", " ")
        out += ["#", f"# EQ in front of the DRC: {source}",
                "# Its magnitude response, [frequency in Hz, dB]:"]
        out += [f"# {SETTING_PREFIX} {EQ_RESPONSE}: {_fmt(float(fi))} {_fmt(float(di))}"
                for fi, di in zip(opt.eq_f, opt.eq_db)]
    out.append("#")
    res = dataclasses.replace(prop.res, vendor=sys_vendor, product=product_name,
                              volume=opt.volume or prop.res.volume)
    buf = io.StringIO()
    thd.write_csv_to(buf, res)
    return "\n".join(out) + "\n" + buf.getvalue()


def write_drc_data(path: str, prop, sys_vendor: str, product_name: str,
                   endpoint: str) -> None:
    """Write the DRC design data file of a proposal to ``path``."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(drc_data_text(prop, sys_vendor, product_name, endpoint))


def read_drc_settings(path: str) -> Tuple[Dict[str, object], Optional[Tuple[List[float],
                                                                           List[float]]]]:
    """The DRC design settings in the comment lines of a DRC design data
    file as a dict of the names of :data:`SETTINGS` to values, None for the
    recommended number of bands and for no EQ, and the EQ magnitude
    response as ([Hz], [dB]), None without it. Empty for a file without
    them, e.g. a thd-<id>.csv measurement. Raises ValueError for a bad
    value and OSError if the file cannot be read."""
    types = {name: t for name, t, _d in SETTINGS}
    prefix = f"# {SETTING_PREFIX} "
    found: Dict[str, object] = {}
    eq_f: List[float] = []
    eq_db: List[float] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.startswith("#"):
                if line.strip():
                    break           # the measurement, the settings are before it
                continue
            if not line.startswith(prefix):
                continue
            name, sep, rest = line[len(prefix):].partition(":")
            name = name.strip()
            words = rest.split()
            try:
                if name == EQ_RESPONSE:
                    fi, di = float(words[0]), float(words[1])
                    if not (math.isfinite(fi) and fi > 0) or math.isnan(di):
                        raise ValueError
                    eq_f.append(fi)
                    eq_db.append(di)
                    continue
                if not sep or name not in types:
                    continue
                text = words[0] if words else ""
                if (name, text) in (("bands", AUTO), ("eq_loss_db", NO_EQ)):
                    value = None
                elif types[name] is bool:
                    if text not in ("yes", "no"):
                        raise ValueError
                    value = text == "yes"
                elif types[name] is str:
                    if not text:
                        raise ValueError
                    value = text
                else:
                    value = types[name](text)
                    if not math.isfinite(value):
                        raise ValueError
            except (ValueError, IndexError):
                raise ValueError(f"{path}: bad DRC design setting: {line.strip()}") from None
            found[name] = value
    if eq_f and found.get("eq_loss_db") is None:
        raise ValueError(f"{path}: an EQ response without eq_loss_db")
    if found.get("eq_loss_db") is not None and len(eq_f) < 2:
        raise ValueError(f"{path}: eq_loss_db without the EQ response")
    if any(b <= a for a, b in zip(eq_f, eq_f[1:])):
        raise ValueError(f"{path}: the EQ response frequencies are not increasing")
    return found, ((eq_f, eq_db) if eq_f else None)
