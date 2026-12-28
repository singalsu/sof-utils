# SPDX-License-Identifier: BSD-3-Clause
"""Playback volume of an endpoint for a distortion measurement.

The distortion limits of a speaker are measured with the user volume at
the maximum, so that the measured levels are the levels after the SOF
volume, in the dBFS scale of the DRC that follows it. The SOF gain
controls of the endpoint, e.g. 'Pre Mixer Speaker Playback Volume' and
'Post Mixer Speaker Playback Volume', are set to their maximum and
restored after the measurement. Other playback volumes, e.g. those of a
smart amplifier, are only reported if they are not at their maximum.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from .target import Target

_CTL_RE = re.compile(r"^numid=(\d+),iface=MIXER,.*name='(.*)'\s*$")
_SOF_GAIN_RE = re.compile(r"^(?:Pre|Post) Mixer (.*) Playback Volume$")
_OTHER_ENDPOINTS = ("speaker", "headphone", "headset", "hdmi", "jack", "bluetooth")


@dataclass
class VolumeInfo:
    """Value and range of an integer volume control."""

    name: str
    values: List[int]
    vmin: int
    vmax: int
    db_min: Optional[float] = None
    db_step: Optional[float] = None

    def db(self, v: int) -> Optional[float]:
        """The dB value of ``v`` for a linear dB scale, None if unknown."""
        if self.db_min is None or self.db_step is None:
            return None
        return self.db_min + (v - self.vmin) * self.db_step

    @property
    def at_max(self) -> bool:
        """True if all channels are at the maximum."""
        return all(v == self.vmax for v in self.values)

    def describe(self) -> str:
        """Value of the first channel, e.g. '32/45 (-26.0 dB, max 0.0 dB)'."""
        v = self.values[0] if self.values else self.vmin
        s = f"{v}/{self.vmax}"
        d, dmax = self.db(v), self.db(self.vmax)
        if d is not None and dmax is not None:
            s += f" ({d:.1f} dB, max {dmax:.1f} dB)"
        return s


def list_volume_controls(target: Target, card: int) -> List[str]:
    """Return the names of the mixer controls of ``card`` ending in 'Volume'."""
    out = []
    for line in target.text(["amixer", "-c", str(card), "controls"]).splitlines():
        m = _CTL_RE.match(line.strip())
        if m and m.group(2).endswith("Volume"):
            out.append(m.group(2))
    return out


def sof_gain_controls(names: List[str], endpoint: str = "speaker") -> List[str]:
    """Return the SOF gain controls of ``endpoint``: the 'Pre Mixer' and
    'Post Mixer' playback volumes that name it, e.g. on SoundWire, or if
    there are none, those that name no other endpoint, e.g. the HDA
    'Analog' gains shared by the speaker and the headphone."""
    ep = endpoint.lower()
    others = [e for e in _OTHER_ENDPOINTS if e != ep]
    gains = [(n, m.group(1).lower()) for n in names for m in [_SOF_GAIN_RE.match(n)] if m]
    own = [n for n, pipe in gains if ep in pipe]
    if own:
        return own
    return [n for n, pipe in gains
            if "deepbuffer" not in pipe and not any(e in pipe for e in others)]


def parse_cget(name: str, text: str) -> Optional[VolumeInfo]:
    """Parse the output of 'amixer cget' of an integer control."""
    m_type = re.search(r"type=INTEGER,.*min=(-?\d+),max=(-?\d+)", text)
    m_val = re.search(r"^\s*: values=([-\d,]+)", text, re.M)
    if not m_type or not m_val:
        return None
    info = VolumeInfo(name, [int(v) for v in m_val.group(1).split(",") if v],
                      int(m_type.group(1)), int(m_type.group(2)))
    m_db = re.search(r"dBscale-min=(-?[\d.]+)dB,step=(-?[\d.]+)dB", text)
    if m_db:
        info.db_min, info.db_step = float(m_db.group(1)), float(m_db.group(2))
    else:
        m_db = re.search(r"dBminmax-min=(-?[\d.]+)dB,max=(-?[\d.]+)dB", text)
        if m_db and info.vmax > info.vmin:
            info.db_min = float(m_db.group(1))
            info.db_step = (float(m_db.group(2)) - info.db_min) / (info.vmax - info.vmin)
    return info


def get_volume(target: Target, card: int, name: str) -> Optional[VolumeInfo]:
    """Read a volume control, None if it is not an integer control."""
    return parse_cget(name, target.text(["amixer", "-c", str(card), "cget",
                                         f"iface=MIXER,name={name}"]))


def set_volume(target: Target, card: int, name: str, values: List[int]) -> None:
    """Set the channel values of a volume control."""
    target.run(["amixer", "-q", "-c", str(card), "cset", f"iface=MIXER,name={name}",
                ",".join(str(v) for v in values)])


@dataclass
class MaxVolume:
    """Sets the SOF gains of an endpoint to the maximum and restores them.

    Use as a context manager, the gains are restored also when the
    measurement fails or is interrupted.
    """

    target: Target
    card: int
    endpoint: str = "speaker"
    log: Callable[[str], None] = print
    saved: List[Tuple[str, List[int]]] = field(default_factory=list)

    def __enter__(self) -> "MaxVolume":
        names = list_volume_controls(self.target, self.card)
        gains = sof_gain_controls(names, self.endpoint)
        if not gains:
            self.log(f"Volume: no SOF {self.endpoint} gain controls on card {self.card}")
        try:
            for name in gains:
                info = get_volume(self.target, self.card, name)
                if info is None:
                    continue
                self.log(f"Volume: {name} {info.describe()} -> max")
                if not info.at_max:
                    set_volume(self.target, self.card, name, [info.vmax] * len(info.values))
                    self.saved.append((name, info.values))
            for name in names:
                if name in gains or "capture" in name.lower():
                    continue
                if any(e in name.lower() for e in _OTHER_ENDPOINTS
                       if e != self.endpoint.lower()):
                    continue
                info = get_volume(self.target, self.card, name)
                if info is not None and not info.at_max:
                    self.log(f"Note: {name} is {info.describe()}, not at the maximum")
        except BaseException:
            self.restore()
            raise
        return self

    def restore(self) -> None:
        """Restore the saved gains, errors are logged."""
        while self.saved:
            name, values = self.saved.pop()
            try:
                set_volume(self.target, self.card, name, values)
                self.log(f"Volume: {name} restored to {','.join(str(v) for v in values)}")
            except Exception as e:  # noqa: BLE001 - restore the others
                self.log(f"Volume: cannot restore {name}: {e}")

    def __exit__(self, *exc) -> None:
        self.restore()
