# SPDX-License-Identifier: BSD-3-Clause
"""Decode SOF TDFB (time domain fixed beamformer) blobs and compute beam patterns.

The blob is ``struct sof_tdfb_config`` from the SOF ``tdfb.h``, written by
the Octave tune ``sof_bf_blob_pack.m``: a header, the FIR filters for every
steer angle (and the optional beam-off set), the per-filter input channel,
output channel mix and output stream mix arrays, the steer angles and the
microphone locations.

The firmware computes output channel ``k`` as the sum of the outputs of all
filters of the selected angle whose ``output_channel_mix`` has bit ``k``
set; filter ``i`` reads input channel ``input_channel_select[i]``. The beam
pattern is computed like ``sof_bf_design.m``: a point source at
``steer_r`` (5 m by default) at the steer elevation, rotated in azimuth.

With the beam switch off the firmware (``tdfb_setup()``) does not run the
filters but passes the audio through. When the stream has as many input
as output channels it copies the frames as such, output channel ``k`` is
input channel ``k``. Otherwise output channel ``k`` is a copy of the
input channel of the last filter whose output channel mix, the beam-off
mix if the blob defines it, has bit ``k`` set. The beam-off filter set of
the blob is not applied. The beam off pattern is therefore one unfiltered
microphone per channel. The blob does not store the stream input channel
count, it is taken to be the highest ``input_channel_select`` + 1 unless
``TdfbBlob.input_channels`` gives it. ``output_stream_mix`` is stored by the firmware but
not used, the output is a single stream.
"""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

from .eq_blob import EqBlobError

TDFB_HDR_HALFWORDS = 14
FIR_HDR_HALFWORDS = 10
SPEED_OF_SOUND = 343.0       # bf.c in sof_bf_defaults.m
STEER_R = 5.0                # bf.steer_r in sof_bf_defaults.m
POLAR_FREQS = (1000.0, 2000.0, 3000.0, 4000.0)   # as in the sof_bf_design.m polar plot


@dataclass
class TdfbAngle:
    """One steer angle entry: azimuth / elevation in degrees, first filter index."""
    azimuth: int
    elevation: int
    filter_index: int


@dataclass
class TdfbBlob:
    """Decoded TDFB configuration."""
    size: int
    num_filters: int
    num_output_channels: int
    num_output_streams: int
    num_mic_locations: int
    num_angles: int
    beam_off_defined: bool
    track_doa: bool
    angle_enum_mult: int
    angle_enum_offs: int
    filters: List[List[float]] = field(default_factory=list)
    input_channel_select: List[int] = field(default_factory=list)
    output_channel_mix: List[int] = field(default_factory=list)
    output_stream_mix: List[int] = field(default_factory=list)
    output_channel_mix_beam_off: List[int] = field(default_factory=list)
    angles: List[TdfbAngle] = field(default_factory=list)
    mics: List[Tuple[float, float, float]] = field(default_factory=list)
    # Stream input channel count for the beam off routing, not in the blob;
    # None: the input channels used by the filters
    input_channels: Optional[int] = None

    kind: str = "tdfb"

    def used_input_channels(self) -> int:
        """Input channels the filters read, the minimum stream channel count
        the firmware accepts for the blob."""
        return max([c for c in self.input_channel_select[:self.num_filters] if c >= 0] + [0]) + 1

    def stream_input_channels(self) -> int:
        """Stream input channel count, ``input_channels`` or the used ones."""
        return self.input_channels or self.used_input_channels()

    def pass_through_mic(self, ch: int) -> Optional[int]:
        """Input channel the firmware copies to output channel ``ch`` with the
        beam off, None if the channel gets none, see the module doc."""
        if self.stream_input_channels() == self.num_output_channels:
            return ch
        idxs = self.channel_filters(None, ch)
        return self.input_channel_select[idxs[0]] if idxs else None

    def filter_set_start(self, angle_index: Optional[int]) -> int:
        """First filter of a steer angle set, or of the beam-off set for None.
        The firmware does not apply the beam-off set, see the module doc."""
        if angle_index is None:
            return self.num_filters * self.num_angles
        return self.angles[angle_index].filter_index

    def channel_mix(self, angle_index: Optional[int]) -> List[int]:
        if angle_index is None and self.beam_off_defined:
            return self.output_channel_mix_beam_off
        return self.output_channel_mix

    def channel_filters(self, angle_index: Optional[int], ch: int) -> List[int]:
        """Indices within the filter set (0..num_filters-1) that feed channel ``ch``.

        For beam off (None) this is the last filter in the mix, whose input
        channel the firmware pass-through copies to ``ch`` when the input and
        output channel counts differ, see :meth:`pass_through_mic`.
        """
        mix = self.channel_mix(angle_index)
        idxs = [i for i in range(self.num_filters) if (mix[i] >> ch) & 1]
        return idxs[-1:] if angle_index is None else idxs

    def angle_for_enum(self, enum_value: int) -> int:
        """Angle index the firmware selects for an angle enum control value."""
        target = _wrap_180(enum_value * self.angle_enum_mult + self.angle_enum_offs)
        best, best_d = 0, 361
        for i, a in enumerate(self.angles):
            d = abs(target - _wrap_180(a.azimuth))
            if d < best_d:
                best, best_d = i, d
        return best


def _wrap_180(a: int) -> int:
    """Firmware tdfb.c wrap_180(), the same result also at the half-turn
    boundaries, e.g. 540 -> -180. The operands of % are not negative, so
    Python and C agree."""
    if a > 180:
        return ((a + 180) % 360) - 180
    if a < -180:
        return 180 - ((180 - a) % 360)
    return a


def _s16(v: int) -> int:
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def _halfwords(payload: Sequence[int]) -> List[int]:
    h: List[int] = []
    for w in payload:
        h.append(_s16(w & 0xFFFF))
        h.append(_s16(w >> 16))
    return h


def is_tdfb_payload(payload: Sequence[int]) -> bool:
    """Structural check that a payload is a TDFB configuration."""
    if len(payload) < TDFB_HDR_HALFWORDS // 2:
        return False
    h = _halfwords(payload[:TDFB_HDR_HALFWORDS // 2])
    if not (1 <= h[2] <= 16 and 1 <= h[3] <= 8 and 1 <= h[4] <= 8 and h[6] >= 1 and h[9] != 0):
        return False
    try:
        decode_tdfb(payload)
    except EqBlobError:
        return False
    return True


def decode_tdfb(payload: Sequence[int]) -> TdfbBlob:
    """Decode a ``struct sof_tdfb_config`` payload (32-bit words)."""
    h = _halfwords(payload)
    if len(h) < TDFB_HDR_HALFWORDS:
        raise EqBlobError("TDFB blob too short")
    b = TdfbBlob(
        size=(h[0] & 0xFFFF) + 65536 * (h[1] & 0xFFFF),
        num_filters=h[2], num_output_channels=h[3], num_output_streams=h[4],
        num_mic_locations=h[5], num_angles=h[6], beam_off_defined=bool(h[7]),
        track_doa=bool(h[8]), angle_enum_mult=h[9], angle_enum_offs=h[10],
    )
    if not 1 <= b.num_filters <= 16 or not 1 <= b.num_angles <= 360 or b.num_mic_locations < 0:
        raise EqBlobError(f"implausible TDFB header: filters={b.num_filters} angles={b.num_angles}")
    if not b.angle_enum_mult:
        # The firmware rejects it, the angle enum would select no angle
        raise EqBlobError("invalid TDFB angle_enum_mult 0")
    j = TDFB_HDR_HALFWORDS
    total = b.num_filters * (b.num_angles + (1 if b.beam_off_defined else 0))
    for n in range(total):
        if len(h) < j + FIR_HDR_HALFWORDS:
            raise EqBlobError(f"TDFB filter {n} header truncated")
        length, shift = h[j], h[j + 1]
        k = j + FIR_HDR_HALFWORDS
        if length < 0 or len(h) < k + length:
            raise EqBlobError(f"TDFB filter {n} coefficients truncated")
        try:
            scale = 2.0 ** (-shift) / 32768.0
        except OverflowError:
            raise EqBlobError(f"TDFB filter {n} has an invalid shift {shift}") from None
        b.filters.append([c * scale for c in h[k:k + length]])
        j = k + length
    nf = b.num_filters
    narr = 4 if b.beam_off_defined else 3
    need = narr * nf + 4 * b.num_angles + 4 * b.num_mic_locations
    if len(h) < j + need:
        raise EqBlobError("TDFB blob truncated in channel, angle or microphone data")
    b.input_channel_select = h[j:j + nf]
    b.output_channel_mix = [v & 0xFFFF for v in h[j + nf:j + 2 * nf]]
    b.output_stream_mix = h[j + 2 * nf:j + 3 * nf]
    j += 3 * nf
    if b.beam_off_defined:
        b.output_channel_mix_beam_off = [v & 0xFFFF for v in h[j:j + nf]]
        j += nf
    for _ in range(b.num_angles):
        az, el, idx = h[j], h[j + 1], h[j + 2]
        if idx < 0 or idx + nf > total:
            raise EqBlobError(f"TDFB angle {az} has invalid filter index {idx}")
        b.angles.append(TdfbAngle(az, el, idx))
        j += 4
    for _ in range(b.num_mic_locations):
        b.mics.append((h[j] / 4096.0, h[j + 1] / 4096.0, h[j + 2] / 4096.0))
        j += 4
    return b


def mic_spacing(blob: TdfbBlob) -> Optional[float]:
    """Smallest distance between two microphones of the blob in meters."""
    best: Optional[float] = None
    for i in range(len(blob.mics)):
        for j in range(i + 1, len(blob.mics)):
            d = math.dist(blob.mics[i], blob.mics[j])
            if d > 0 and (best is None or d < best):
                best = d
    return best


def with_mic_spacing(blob: TdfbBlob, spacing: float) -> TdfbBlob:
    """Copy of the blob with the microphone geometry scaled to ``spacing``.

    The geometry is scaled uniformly around its centroid so that the
    closest microphone pair is ``spacing`` meters apart; the array shape
    is kept. Without microphone locations in the blob a line array along
    the y axis (as in ``sof_bf_array_line.m``) is created for the input
    channels used by the filters.
    """
    d0 = mic_spacing(blob)
    if d0 is None:
        n = blob.used_input_channels()
        mics = [(0.0, (n - 1) / 2.0 * spacing - i * spacing, 0.0) for i in range(n)]
        return replace(blob, mics=mics)
    k = spacing / d0
    n = len(blob.mics)
    c = [sum(m[i] for m in blob.mics) / n for i in range(3)]
    mics = [tuple(c[i] + k * (m[i] - c[i]) for i in range(3)) for m in blob.mics]
    return replace(blob, mics=mics)


def _fir_at(coefs: Sequence[float], zinv: complex) -> complex:
    acc = 0j
    for v in reversed(coefs):
        acc = acc * zinv + v
    return acc


def beam_pattern_db(
    blob: TdfbBlob,
    angle_index: Optional[int],
    ch: int,
    freq: float,
    fs: float,
    azimuths_deg: Sequence[float],
    floor_db: float = -60.0,
) -> List[float]:
    """Beam pattern magnitude (dB) of output channel ``ch`` versus source azimuth.

    ``angle_index`` None is beam off: the firmware passes one microphone
    through to the channel without filtering, see the module doc. The source is at
    ``STEER_R`` with the elevation of the selected steer angle. Without
    microphone locations all microphones are taken to be at the origin.
    """
    el = 0.0 if angle_index is None else math.radians(blob.angles[angle_index].elevation)
    zinv = cmath.exp(-2j * math.pi * freq / fs)
    if angle_index is None:
        mic = blob.pass_through_mic(ch)
        inputs = [] if mic is None else [mic]
        w = [1.0 + 0j for _m in inputs]
    else:
        start = blob.filter_set_start(angle_index)
        idxs = blob.channel_filters(angle_index, ch)
        inputs = [blob.input_channel_select[i] for i in idxs]
        w = [_fir_at(blob.filters[start + i], zinv) for i in idxs]
    mics = [blob.mics[m] if 0 <= m < len(blob.mics) else (0.0, 0.0, 0.0) for m in inputs]
    out: List[float] = []
    floor = 10.0 ** (floor_db / 20.0)
    for az in azimuths_deg:
        a = math.radians(az)
        sx = STEER_R * math.cos(a) * math.cos(el)
        sy = STEER_R * math.sin(a) * math.cos(el)
        sz = STEER_R * math.sin(el)
        acc = 0j
        for wi, (mx, my, mz) in zip(w, mics):
            tau = math.sqrt((sx - mx) ** 2 + (sy - my) ** 2 + (sz - mz) ** 2) / SPEED_OF_SOUND
            acc += wi * cmath.exp(-2j * math.pi * freq * tau)
        out.append(20.0 * math.log10(max(abs(acc), floor)))
    return out


def silent_channels(blob: TdfbBlob, angle_index: Optional[int]) -> List[int]:
    """Output channels that get no filter, or no microphone with the beam
    off; the firmware outputs silence on them."""
    if angle_index is None:
        return [ch for ch in range(blob.num_output_channels) if blob.pass_through_mic(ch) is None]
    return [ch for ch in range(blob.num_output_channels)
            if not blob.channel_filters(angle_index, ch)]


def channel_groups(blob: TdfbBlob, angle_index: Optional[int]) -> List[Tuple[List[int], List[int]]]:
    """Group output channels that use the same filters: ``[(channels, filters)]``.

    For beam off (None) the list holds instead the one input channel that
    is passed through. Channels without any filter (silent outputs) are
    left out.
    """
    groups: Dict[Tuple[int, ...], List[int]] = {}
    for ch in range(blob.num_output_channels):
        if angle_index is None:
            mic = blob.pass_through_mic(ch)
            key: Tuple[int, ...] = () if mic is None else (mic,)
        else:
            key = tuple(blob.channel_filters(angle_index, ch))
        if key:
            groups.setdefault(key, []).append(ch)
    return [(chs, list(key)) for key, chs in groups.items()]
