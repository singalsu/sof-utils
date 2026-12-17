# SPDX-License-Identifier: BSD-3-Clause
"""Set the SOF DSP processing of a card to pass-through for a measurement.

Port of the --prep step of the SOF tool sof_mls_freq_resp_local.sh. The
IIR and FIR EQ bytes controls get a pass-through blob with sof-ctl and
the DRC, MBDRC and TDFB switches are turned off with amixer, so that the
measured response is the response of the speaker without the DSP
processing. The previous settings are not restored; UCM sets them again
when the device is enabled the next time.
"""

from __future__ import annotations

import re
from typing import Callable, List, Optional

from . import blob as eqblob
from .quant import fir_blob_quant, iir_pass_response
from .target import Target, TargetError

class PrepError(RuntimeError):
    """Raised when the DSP processing could not be set to pass-through, the
    measurement would include the processing."""


_CTL_RE = re.compile(r"^numid=(\d+),.*name='(.*)'\s*$")
MIN_BLOB_BYTES = 64


def pass_blobs() -> tuple:
    """Return the (IIR, FIR) IPC4 pass-through blobs. Both channels are
    assigned to bypass."""
    iir = eqblob.pack_iir_blob(2, 1, [-1, -1], iir_pass_response())
    fir = eqblob.pack_fir_blob(2, 1, [-1, -1], fir_blob_quant([1.0], verbose=False))
    return iir, fir


def list_controls(target: Target, card: int) -> List[tuple]:
    """Return (numid, name) of the IIR, FIR, DRC, MBDRC and TDFB controls."""
    out = []
    for line in target.text(["amixer", "-c", str(card), "controls"]).splitlines():
        m = _CTL_RE.match(line.strip())
        if m and re.search(r"IIR|FIR|DRC|MBDRC|TDFB", m.group(2)):
            out.append((int(m.group(1)), m.group(2)))
    return out


def eq_bytes_kind(name: str) -> Optional[str]:
    """Return "iir" or "fir" for an EQ bytes control name such as
    'Post Mixer Analog Playback IIR Eq bytes' or 'DMIC0 Capture IIR Eq'."""
    lname = name.lower()
    for kind in ("iir", "fir"):
        if re.search(rf"{kind}.*bytes$|{kind} eq$", lname):
            return kind
    return None


def bytes_size(target: Target, card: int, name: str) -> Optional[int]:
    """Return the max size of a bytes control from sof-ctl, None on error."""
    text = target.text(["sof-ctl", "-D", f"hw:{card}", "-c", f"name={name}"], check=False)
    m = re.search(r"^Control size is (\d+)\.", text, re.M)
    return int(m.group(1)) if m else None


def prep_passthrough(target: Target, card: int,
                     log: Callable[[str], None] = print) -> List[str]:
    """Program pass-through EQs and switch off DRC, MBDRC and TDFB on
    ``card``. Returns the log lines. Raises PrepError if a control could not
    be set."""
    lines: List[str] = []
    errors: List[str] = []

    def out(s: str) -> None:
        lines.append(s)
        log(s)

    iir, fir = pass_blobs()
    tmp_iir = target.write_temp_file(eqblob.sofctl_text(iir).encode())
    tmp_fir = None
    out(f"Prep: card=hw:{card}")
    try:
        tmp_fir = target.write_temp_file(eqblob.sofctl_text(fir).encode())
        ctls = list_controls(target, card)
        if not ctls:
            out(f"  (no IIR/FIR/DRC/MBDRC/TDFB controls found on card {card})")
        for numid, name in ctls:
            lname = name.lower()
            if lname.endswith("switch") and re.search(r"drc|tdfb", lname):
                out(f"  switch off  numid={numid}  {name}")
                p = target.run(["amixer", "-q", "-c", str(card), "cset",
                                f"iface=MIXER,name={name}", "off"], check=False)
                if p.returncode:
                    out(f"    ...amixer failed (exit={p.returncode})")
                    errors.append(name)
            elif eq_bytes_kind(name):
                kind = eq_bytes_kind(name)
                size = bytes_size(target, card, name)
                if size is None:
                    # The EQ would stay active in the measurement
                    out(f"  {kind} failed  numid={numid}  {name}  (cannot read the bytes size)")
                    errors.append(name)
                    continue
                if size < MIN_BLOB_BYTES:
                    out(f"  {kind} skip    numid={numid}  {name}  (bytes size={size})")
                    continue
                out(f"  {kind} pass    numid={numid}  {name}  ({size} bytes)")
                p = target.run(["sof-ctl", "-i", "4", "-D", f"hw:{card}", "-c", f"name={name}",
                                "-s", tmp_iir if kind == "iir" else tmp_fir], check=False)
                if p.returncode:
                    out(f"    ...sof-ctl failed (exit={p.returncode})")
                    errors.append(name)
            elif lname.endswith("bytes") or lname.endswith("enum"):
                out(f"  skipped     numid={numid}  {name}")
    except TargetError as e:
        out(f"  prep failed: {e}")
        errors.append(str(e))
    finally:
        target.remove(tmp_iir)
        if tmp_fir:
            target.remove(tmp_fir)
    if errors:
        raise PrepError(f"Prep of card {card} failed for: " + ", ".join(errors))
    return lines
