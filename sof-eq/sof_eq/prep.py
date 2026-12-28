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


def amixer(card: int, *args: str) -> List[str]:
    """Return the amixer command for the controls of ``card``.

    The hw device is used, like sof-ctl does: ``amixer -c N`` opens
    sysdefault:N, which UCM can redirect to a remap control plugin, e.g.
    for SoundWire cards without codec volume controls. Looking up an
    element by name fails there and its numids differ from hw:N.
    """
    return ["amixer", "-D", f"hw:{card}", *args]


def pass_blobs() -> tuple:
    """Return the (IIR, FIR) IPC4 pass-through blobs. Both channels are
    assigned to bypass."""
    iir = eqblob.pack_iir_blob(2, 1, [-1, -1], iir_pass_response())
    fir = eqblob.pack_fir_blob(2, 1, [-1, -1], fir_blob_quant([1.0], verbose=False))
    return iir, fir


def list_controls(target: Target, card: int) -> List[tuple]:
    """Return (numid, name) of the IIR, FIR, DRC, MBDRC and TDFB controls."""
    out = []
    for line in target.text(amixer(card, "controls")).splitlines():
        m = _CTL_RE.match(line.strip())
        if m and re.search(r"IIR|FIR|DRC|MBDRC|TDFB", m.group(2)):
            out.append((int(m.group(1)), m.group(2)))
    return out


_OTHER_ENDPOINTS = ("speaker", "headphone", "headset", "hdmi", "jack")


def eq_bytes_kind(name: str) -> Optional[str]:
    """Return "iir" or "fir" for an EQ bytes control name such as
    'Post Mixer Analog Playback IIR Eq bytes' or 'DMIC0 Capture IIR Eq'."""
    lname = name.lower()
    for kind in ("iir", "fir"):
        if re.search(rf"{kind}.*bytes$|{kind} eq$", lname):
            return kind
    return None


def processor_kind(name: str) -> Optional[str]:
    """Processor of a control: "iir", "fir", "mbdrc" or "drc"."""
    kind = eq_bytes_kind(name)
    if kind:
        return kind
    lname = name.lower()
    if "multiband" in lname or "mbdrc" in lname:
        return "mbdrc"
    return "drc" if "drc" in lname else None


def playback_controls(ctls: List[tuple], endpoint: str = "speaker",
                      match: Callable[[str], bool] = lambda n: eq_bytes_kind(n) is not None
                      ) -> List[tuple]:
    """Return the (numid, name) playback controls of ``endpoint``.

    Controls that name the endpoint, e.g. a SoundWire 'Speaker' pipeline,
    are used if there are any. Otherwise the playback controls that name no
    other endpoint are used, e.g. the HDA 'Post Mixer Analog Playback'
    controls shared by the speaker and the headphone. The choice is made
    for each processor separately, e.g. a speaker IIR with a shared FIR,
    or a shared DRC with a speaker multiband DRC.
    """
    ep = endpoint.lower()
    others = [e for e in _OTHER_ENDPOINTS if e != ep]
    play = [(n, name) for n, name in ctls if "playback" in name.lower() and match(name)]
    out = []
    for kind in dict.fromkeys(processor_kind(name) for _n, name in play):
        group = [c for c in play if processor_kind(c[1]) == kind]
        own = [c for c in group if ep in c[1].lower()]
        out += own or [c for c in group if not any(e in c[1].lower() for e in others)]
    return [c for c in play if c in out]     # in the listed order


def have_sof_ctl(target: Target) -> bool:
    """True if the sof-ctl tool of SOF, which writes the EQ bytes controls,
    is installed on the target."""
    return target.run(["sh", "-c", "command -v sof-ctl"], check=False).returncode == 0


def no_sof_ctl_message(target: Target) -> str:
    """The error of a missing sof-ctl, with how to get it."""
    return (f"sof-ctl is not installed on {target.name}, it is needed to set the SOF EQ "
            "bytes controls: build it from the SOF sources (tools/ctl) and install it, "
            "e.g. into /usr/local/bin")


def bytes_size(target: Target, card: int, name: str) -> Optional[int]:
    """Return the max size of a bytes control from sof-ctl, None on error."""
    text = target.text(["sof-ctl", "-D", f"hw:{card}", "-c", f"name={name}"], check=False)
    m = re.search(r"^Control size is (\d+)\.", text, re.M)
    return int(m.group(1)) if m else None


def prep_passthrough(target: Target, card: int,
                     log: Callable[[str], None] = print,
                     playback_only: bool = False) -> List[str]:
    """Program pass-through EQs and switch off DRC, MBDRC and TDFB on
    ``card``, with ``playback_only`` only the playback controls. Returns
    the log lines. Raises PrepError if a control could not be set."""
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
        if playback_only:
            ctls = [c for c in ctls if "playback" in c[1].lower()]
        if not ctls:
            out(f"  (no IIR/FIR/DRC/MBDRC/TDFB controls found on card {card})")
        if any(eq_bytes_kind(name) for _n, name in ctls) and not have_sof_ctl(target):
            # Each EQ would fail alone without telling why
            raise PrepError(no_sof_ctl_message(target))
        for numid, name in ctls:
            lname = name.lower()
            if lname.endswith("switch") and re.search(r"drc|tdfb", lname):
                out(f"  switch off  numid={numid}  {name}")
                p = target.run(amixer(card, "-q", "cset", f"iface=MIXER,name={name}", "off"),
                               check=False)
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


def set_playback_eq(target: Target, card: int, iir_blob: bytes, fir_blob: bytes,
                    log: Callable[[str], None] = print, endpoint: str = "speaker") -> int:
    """Write the IIR and FIR blobs to the playback EQ bytes controls of
    ``endpoint`` on ``card``, e.g. to listen to a design, see
    :func:`playback_controls`. Returns the number of controls written.
    Raises TargetError if a control could not be written, the message tells
    the controls that were already written."""
    tmp = {}
    n = 0
    written = []
    failed = []
    try:
        tmp["iir"] = target.write_temp_file(eqblob.sofctl_text(iir_blob).encode())
        tmp["fir"] = target.write_temp_file(eqblob.sofctl_text(fir_blob).encode())
        ctls = playback_controls(list_controls(target, card), endpoint)
        # Both parts of the design or nothing, a partly applied EQ would
        # sound different from the plotted one
        missing = [k.upper() for k in ("iir", "fir")
                   if not any(eq_bytes_kind(name) == k for _n, name in ctls)]
        if missing:
            raise TargetError(f"No {endpoint} playback {' and '.join(missing)} EQ control on "
                              f"card {card}, the design is not applied")
        if not any(endpoint.lower() in name.lower() for _n, name in ctls):
            log(f"  no {endpoint} specific EQ controls, using the shared playback EQ")
        if not have_sof_ctl(target):
            raise TargetError(no_sof_ctl_message(target))
        for numid, name in ctls:
            kind = eq_bytes_kind(name)
            p = target.run(["sof-ctl", "-i", "4", "-D", f"hw:{card}", "-c", f"name={name}",
                            "-s", tmp[kind]], check=False)
            if p.returncode:
                log(f"  {kind} failed  numid={numid}  {name} (exit={p.returncode})")
                failed.append(name)
            else:
                log(f"  {kind} set     numid={numid}  {name}")
                written.append(name)
                n += 1
    finally:
        for path in tmp.values():
            target.remove(path)
    if failed:
        raise TargetError("Cannot write " + ", ".join(failed) + "; already written: "
                          + (", ".join(written) or "none"))
    return n


def _is_drc_switch(name: str) -> bool:
    lname = name.lower()
    return "drc" in lname and lname.endswith("switch")


def set_playback_drc(target: Target, card: int, on: bool,
                     log: Callable[[str], None] = print, endpoint: str = "speaker") -> int:
    """Switch the playback DRC controls of ``endpoint`` on ``card`` on or
    off, see :func:`playback_controls`. Returns the number of switches.
    Raises TargetError if a switch could not be set."""
    failed = []
    ctls = playback_controls(list_controls(target, card), endpoint, _is_drc_switch)
    for numid, name in ctls:
        p = target.run(amixer(card, "-q", "cset", f"iface=MIXER,name={name}",
                               "on" if on else "off"), check=False)
        if p.returncode:
            log(f"  switch failed numid={numid}  {name} (exit={p.returncode})")
            failed.append(name)
        else:
            log(f"  switch {'on ' if on else 'off'} numid={numid}  {name}")
    if failed:
        raise TargetError("Cannot switch " + ", ".join(failed))
    return len(ctls)


def get_playback_drc(target: Target, card: int, endpoint: str = "speaker") -> Optional[bool]:
    """Return True if a playback DRC switch of ``endpoint`` on ``card`` is
    on, None if there is no such switch."""
    state = None
    for _numid, name in playback_controls(list_controls(target, card), endpoint,
                                          _is_drc_switch):
        # A failed read raises TargetError, the state is then unknown
        text = target.text(amixer(card, "cget", f"iface=MIXER,name={name}"))
        m = re.search(r"^\s*: values=(\w+)", text, re.M)
        if m:
            state = bool(state) or m.group(1) == "on"
    return state


def prep_devices(target: Target, pcms: List[str],
                 log: Callable[[str], None] = print,
                 playback_only: bool = False) -> List[int]:
    """Prep the cards of the speaker and microphone PCMs, e.g. hw:0,0 and
    hw:0,6, each card once. With a laptop DMIC as the microphone this sets
    the capture IIR to pass-through and switches off the capture DRC and
    the TDFB beamformer, then the firmware passes the microphones through.
    Returns the prepped card numbers. Raises PrepError if a card could not
    be prepped or a PCM, e.g. "default", has no card number: its card
    would keep the DSP processing in the measurement. A None PCM is
    skipped."""
    cards: List[int] = []
    for hw in pcms:
        if hw is None:
            continue
        m = re.match(r"^(?:plug)?hw:(\d+)", hw)
        if not m:
            raise PrepError(f"Cannot prep {hw}, give the PCM as hw:C,D")
        if int(m.group(1)) not in cards:
            cards.append(int(m.group(1)))
    for card in cards:
        prep_passthrough(target, card, log=log, playback_only=playback_only)
    return cards
