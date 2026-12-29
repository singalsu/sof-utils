# SPDX-License-Identifier: BSD-3-Clause
"""Speaker and microphone PCM detection for the measurement.

Port of the device selection of the SOF tool sof_mls_freq_resp_local.sh:
a speaker PCM is picked from ``aplay -l`` and a microphone from
``arecord -l`` with a calibrated USB measurement microphone preferred.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .target import Target, TargetError

_LIST_RE = re.compile(r"^card (\d+): (\S+) \[([^\]]+)\], device (\d+): (.*)$")
MEASUREMENT_MICS = ("umm-6", "umm6", "umik", "minidsp", "emm-6", "emm6", "ecm8000")
WEBCAMS = ("webcam", "c920", "c930", "brio", "camera")


@dataclass
class Pcm:
    """One ALSA PCM device from aplay -l or arecord -l."""

    card: int
    device: int
    card_id: str
    card_name: str
    desc: str
    reason: str = ""

    @property
    def hw(self) -> str:
        """The hw:C,D device string."""
        return f"hw:{self.card},{self.device}"


def parse_pcm_list(text: str) -> List[Pcm]:
    """Parse the output of aplay -l or arecord -l."""
    out = []
    for line in text.splitlines():
        m = _LIST_RE.match(line.strip())
        if not m:
            continue
        desc = re.sub(r"\s*\[[^\]]*\]\s*$", "", m.group(5))
        desc = re.sub(r"\s*\([^)]*\)\s*$", "", desc)
        out.append(Pcm(int(m.group(1)), int(m.group(4)), m.group(2), m.group(3), desc))
    return out


def is_measurement_mic(s: str) -> bool:
    """True for a known calibrated measurement microphone name."""
    s = s.lower()
    return any(k in s for k in MEASUREMENT_MICS)


def is_webcam(s: str) -> bool:
    """True for a name that looks like a webcam microphone."""
    s = s.lower()
    return any(k in s for k in WEBCAMS) or ("logitech" in s and "camera" in s)


def _not_hdmi(desc: str) -> bool:
    # Whole words, "dp" is also in "headphone"
    return re.search(r"\b(hdmi|dp|displayport)\b", desc, re.IGNORECASE) is None


def pick_speaker(pcms: List[Pcm]) -> Optional[Pcm]:
    """Pick the speaker PCM: a 'speaker' PCM, then the SOF analog PCM,
    then any analog PCM, then the first non-HDMI PCM."""
    rules = [
        ("speaker", lambda p: "speaker" in p.desc.lower() and _not_hdmi(p.desc)),
        ("sof-analog", lambda p: p.card_name.lower().startswith("sof")
         and "analog" in p.desc.lower() and "deepbuffer" not in p.desc.lower()
         and _not_hdmi(p.desc)),
        ("analog", lambda p: "analog" in p.desc.lower() and "deepbuffer" not in p.desc.lower()
         and _not_hdmi(p.desc)),
        ("first-non-hdmi", lambda p: _not_hdmi(p.desc) and "deepbuffer" not in p.desc.lower()),
    ]
    return _pick(pcms, rules)


def pick_mic(pcms: List[Pcm]) -> Optional[Pcm]:
    """Pick the microphone PCM: a measurement microphone, then a non-webcam
    USB microphone, then the SOF DMIC, then an analog capture."""
    rules = [
        ("measurement-usb", lambda p: is_measurement_mic(p.card_name)
         or is_measurement_mic(p.card_id)),
        ("usb-generic", lambda p: (p.card_id.lower().startswith("usb")
                                   or "usb" in p.desc.lower()) and not is_webcam(p.card_name)),
        ("sof-dmic", lambda p: p.card_name.lower().startswith("sof")
         and "dmic" in p.desc.lower()),
        ("analog-capture", lambda p: "analog" in p.desc.lower()),
        ("first-listed", lambda p: True),
    ]
    return _pick(pcms, rules)


def _pick(pcms, rules) -> Optional[Pcm]:
    for reason, ok in rules:
        for p in pcms:
            if ok(p):
                p.reason = reason
                return p
    return None


def find_pcm(pcms: List[Pcm], hw: str) -> Optional[Pcm]:
    """Return the listed PCM of a hw:C,D string."""
    m = re.match(r"^(?:plug)?hw:(\d+),(\d+)", hw)
    if m:
        for p in pcms:
            if p.card == int(m.group(1)) and p.device == int(m.group(2)):
                return p
    return None


def card_of(hw: str) -> Optional[int]:
    """Return the card number of a hw:C,D string."""
    m = re.match(r"^(?:plug)?hw:(\d+)", hw)
    return int(m.group(1)) if m else None


# Capture formats the WAV decoder handles, in the order of preference
CAPTURE_FORMATS = ("S32_LE", "S24_3LE", "S24_LE", "S16_LE")


def probe_capture(target: Target, dev: str) -> Tuple[Optional[str], int]:
    """Return (format, max channels) of a capture device from
    arecord --dump-hw-params, S32_LE, S24_3LE and S24_LE preferred over
    S16_LE. The format is None if the device offers none of
    CAPTURE_FORMATS, S16_LE if the parameters could not be read."""
    text = target.text(["env", "LC_ALL=C", "arecord", "-D", dev, "--dump-hw-params",
                        "-d", "1", "/dev/null"], check=False)
    fmt: Optional[str] = "S16_LE"
    nch = 1
    m = re.search(r"^FORMAT:\s*(.*)$", text, re.M)
    if m:
        formats = m.group(1).split()
        fmt = next((f for f in CAPTURE_FORMATS if f in formats), None)
    m = re.search(r"^CHANNELS:\s*(.*)$", text, re.M)
    if m:
        nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
        if nums:
            nch = max(nums)
    return fmt, nch


def format_bits(fmt: str) -> int:
    """Sample width in bits of an ALSA format name."""
    if fmt in ("S32_LE", "S32_BE", "FLOAT_LE", "FLOAT_BE"):
        return 32
    if fmt.startswith("S24"):
        return 24
    return 16


def dmi(target: Target) -> Tuple[str, str]:
    """Return (sys_vendor, product_name), board names as a fallback."""
    base = "/sys/devices/virtual/dmi/id/"
    vendor = target.read_file(base + "sys_vendor").strip() or \
        target.read_file(base + "board_vendor").strip()
    product = target.read_file(base + "product_name").strip() or \
        target.read_file(base + "board_name").strip()
    return vendor, product


def sanitize_id(s: str) -> str:
    """Lower case id with non-alphanumeric runs replaced by underscores."""
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def mic_tag(pcm: Optional[Pcm], hw: str) -> str:
    """Short microphone name for the measurement id."""
    if pcm is not None:
        ln = pcm.card_name.lower()
        if pcm.card_name and not ln.startswith("sof") and not ln.startswith("hda"):
            return sanitize_id(pcm.card_name)
        if pcm.desc:
            return sanitize_id(pcm.desc)
    return sanitize_id(hw)


@dataclass
class Detection:
    """Detected PCMs, picked devices and DMI names of a target."""

    playback: List[Pcm]
    capture: List[Pcm]
    speaker: Optional[Pcm]
    mic: Optional[Pcm]
    speaker_hw: Optional[str]
    mic_hw: Optional[str]
    vendor: str
    product: str
    rec_format: Optional[str] = None
    mic_channels: Optional[int] = None


def list_pcms(target: Target, prog: str) -> List[Pcm]:
    """PCMs listed by ``prog -l`` (aplay or arecord). A failed command,
    e.g. an unreachable SSH target, raises TargetError, only "no
    soundcards found" is an empty list."""
    # The C locale, the device lists are translated, e.g. "Karte" in German
    cmd = ["env", "LC_ALL=C", prog, "-l"]
    p = target.run(cmd, check=False)
    out = (p.stdout + p.stderr).decode(errors="replace")
    if p.returncode != 0 and "no soundcards found" not in out:
        raise TargetError(f"Cannot list the PCMs ({p.returncode}): {' '.join(cmd)}\n"
                          f"{out.strip()}")
    return parse_pcm_list(out)


def detect(target: Target, speaker: Optional[str] = None, mic: Optional[str] = None,
           probe: bool = True) -> Detection:
    """List the PCMs, pick the speaker and the microphone unless given as
    hw:C,D strings, read the DMI names and probe the capture format."""
    play = list_pcms(target, "aplay")
    rec = list_pcms(target, "arecord")
    spk = find_pcm(play, speaker) if speaker else pick_speaker(play)
    mpcm = find_pcm(rec, mic) if mic else pick_mic(rec)
    vendor, product = dmi(target)
    d = Detection(play, rec, spk, mpcm, speaker or (spk.hw if spk else None),
                  mic or (mpcm.hw if mpcm else None), vendor, product)
    if probe and d.mic_hw:
        d.rec_format, d.mic_channels = probe_capture(target, d.mic_hw)
    return d


# The volume control of the speaker in the UCM2 configuration: PipeWire
# uses the mixer elements of the device as its hardware volume, else it
# scales the samples in software before SOF.
UCM_VOLUME_KEYS = ("PlaybackMixerElem", "PlaybackMasterElem", "PlaybackVolume")
# SOF gain controls of the playback pipeline, before the EQ and the DRC
SOF_GAIN_RE = re.compile(r"\b(Pre|Post) Mixer\b")
UCM_SYSTEM_DIR = "/usr/share/alsa/ucm2"


def parse_ucm_volume(text: str, endpoint: str = "speaker") -> str:
    """The speaker volume control of an ``alsaucm dump text`` output:
    "hw" if the volume is a codec or amplifier gain after the DSP, "sw"
    if it is before the DRC, the PipeWire software volume without mixer
    elements or a SOF gain, "" if the device is not found."""
    name = endpoint.lower()
    depth = 0
    in_dev = False
    elems: List[str] = []
    found = False
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"Device\.(\S+)\s*\{", s)
        if m and not in_dev:
            in_dev = m.group(1).lower() == name
            found = found or in_dev
            depth = 1 if in_dev else 0
            continue
        if not in_dev:
            continue
        depth += s.count("{") - s.count("}")
        if depth <= 0:
            in_dev = False
            continue
        m = re.match(r"(\w+)\s+(.*)$", s)
        if m and m.group(1) in UCM_VOLUME_KEYS:
            elems.append(m.group(2).strip().strip('"'))
    if not found:
        return ""
    if elems and not all(SOF_GAIN_RE.search(e) for e in elems):
        return "hw"
    return "sw"


def volume_kind(target: Target, card: int, endpoint: str = "speaker") -> str:
    """The speaker volume control of ``card`` from its UCM2 configuration,
    see :func:`parse_ucm_volume`, "" if it cannot be read. A custom
    alsa-lib may look for the configuration elsewhere, the system one is
    tried after it."""
    for env in ([], ["env", f"ALSA_CONFIG_UCM2={UCM_SYSTEM_DIR}"]):
        try:
            p = target.run(env + ["alsaucm", "-c", f"hw:{card}", "dump", "text"],
                           check=False)
        except TargetError:
            return ""
        if p.returncode == 0:
            kind = parse_ucm_volume(p.stdout.decode(errors="replace"), endpoint)
            if kind:
                return kind
    return ""
