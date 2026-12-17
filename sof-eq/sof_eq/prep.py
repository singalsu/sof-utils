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


def bytes_size(target: Target, card: int, name: str) -> Optional[int]:
    """Return the max size of a bytes control from sof-ctl, None on error."""
    text = target.text(["sof-ctl", "-D", f"hw:{card}", "-c", f"name={name}"], check=False)
    m = re.search(r"^Control size is (\d+)\.", text, re.M)
    return int(m.group(1)) if m else None


def prep_passthrough(target: Target, card: int,
                     log: Callable[[str], None] = print) -> List[str]:
    """Program pass-through EQs and switch off DRC, MBDRC and TDFB on
    ``card``. Returns the log lines."""
    lines: List[str] = []

    def out(s: str) -> None:
        lines.append(s)
        log(s)

    iir, fir = pass_blobs()
    tmp_iir = "/tmp/sof-eq-pass-iir.txt"
    tmp_fir = "/tmp/sof-eq-pass-fir.txt"
    target.write_file(tmp_iir, eqblob.sofctl_text(iir).encode())
    target.write_file(tmp_fir, eqblob.sofctl_text(fir).encode())
    out(f"Prep: card=hw:{card}")
    try:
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
            elif re.search(r"iir.*bytes$|iir eq$", lname) or re.search(r"fir.*bytes$|fir eq$",
                                                                        lname):
                kind = "iir" if "iir" in lname else "fir"
                size = bytes_size(target, card, name)
                if size is None or size < MIN_BLOB_BYTES:
                    out(f"  {kind} skip    numid={numid}  {name}  (bytes size={size})")
                    continue
                out(f"  {kind} pass    numid={numid}  {name}  ({size} bytes)")
                p = target.run(["sof-ctl", "-i", "4", "-D", f"hw:{card}", "-c", f"name={name}",
                                "-s", tmp_iir if kind == "iir" else tmp_fir], check=False)
                if p.returncode:
                    out(f"    ...sof-ctl failed (exit={p.returncode})")
            elif lname.endswith("bytes") or lname.endswith("enum"):
                out(f"  skipped     numid={numid}  {name}")
    except TargetError as e:
        out(f"  prep failed: {e}")
    finally:
        target.remove(tmp_iir)
        target.remove(tmp_fir)
    return lines


def set_playback_eq(target: Target, card: int, iir_blob: bytes, fir_blob: bytes,
                    log: Callable[[str], None] = print) -> int:
    """Write the IIR and FIR blobs to the playback EQ bytes controls of
    ``card``, e.g. to listen to a design. Returns the number of controls
    written."""
    tmp = {"iir": "/tmp/sof-eq-apply-iir.txt", "fir": "/tmp/sof-eq-apply-fir.txt"}
    target.write_file(tmp["iir"], eqblob.sofctl_text(iir_blob).encode())
    target.write_file(tmp["fir"], eqblob.sofctl_text(fir_blob).encode())
    n = 0
    try:
        for numid, name in list_controls(target, card):
            lname = name.lower()
            if "playback" not in lname or not lname.endswith("bytes"):
                continue
            kind = "iir" if "iir" in lname else "fir" if "fir" in lname else None
            if kind is None:
                continue
            p = target.run(["sof-ctl", "-i", "4", "-D", f"hw:{card}", "-c", f"name={name}",
                            "-s", tmp[kind]], check=False)
            if p.returncode:
                log(f"  {kind} failed  numid={numid}  {name} (exit={p.returncode})")
            else:
                log(f"  {kind} set     numid={numid}  {name}")
                n += 1
    finally:
        target.remove(tmp["iir"])
        target.remove(tmp["fir"])
    return n


def set_playback_drc(target: Target, card: int, on: bool,
                     log: Callable[[str], None] = print) -> None:
    """Switch the playback DRC controls of ``card`` on or off."""
    for numid, name in list_controls(target, card):
        lname = name.lower()
        if "playback" in lname and "drc" in lname and lname.endswith("switch"):
            target.run(["amixer", "-q", "-c", str(card), "cset", f"iface=MIXER,name={name}",
                        "on" if on else "off"], check=False)
            log(f"  switch {'on ' if on else 'off'} numid={numid}  {name}")


def get_playback_drc(target: Target, card: int) -> Optional[bool]:
    """Return True if a playback DRC switch of ``card`` is on, None if the
    card has no playback DRC switch."""
    state = None
    for _numid, name in list_controls(target, card):
        lname = name.lower()
        if "playback" in lname and "drc" in lname and lname.endswith("switch"):
            text = target.text(["amixer", "-c", str(card), "cget", f"iface=MIXER,name={name}"],
                               check=False)
            m = re.search(r"^\s*: values=(\w+)", text, re.M)
            if m:
                state = bool(state) or m.group(1) == "on"
    return state


def prep_devices(target: Target, pcms: List[str],
                 log: Callable[[str], None] = print) -> List[int]:
    """Prep the cards of the speaker and microphone PCMs, e.g. hw:0,0 and
    hw:0,6, each card once. With a laptop DMIC as the microphone this sets
    the capture IIR to pass-through and switches off the capture DRC and
    the TDFB beamformer, the beam-off filters of the TDFB blob are used.
    Returns the prepped card numbers."""
    cards: List[int] = []
    for hw in pcms:
        m = re.match(r"^(?:plug)?hw:(\d+)", hw or "")
        if m and int(m.group(1)) not in cards:
            cards.append(int(m.group(1)))
    for card in cards:
        prep_passthrough(target, card, log=log)
    return cards
