# SPDX-License-Identifier: BSD-3-Clause
"""Common entry points for the plottable SOF bytes blobs (EQ IIR, EQ FIR, DRC, MBDRC, TDFB)."""

from __future__ import annotations

from typing import Optional, Tuple, Union

from .drc_blob import DrcBlob, decode_drc, is_drc_payload
from .mbdrc_blob import MbdrcBlob, decode_mbdrc, is_mbdrc_payload
from .tdfb_blob import TdfbBlob, decode_tdfb, is_tdfb_payload
from .eq_blob import (
    EQ_KIND_FIR,
    EQ_KIND_IIR,
    EqBlob,
    EqBlobError,
    decode_fir,
    decode_iir,
    detect_kind,
    name_tags,
    parse_cset_tlv_arg,
    payload_words,
    words_from_data,
)

BLOB_KIND_DRC = "drc"
BLOB_KIND_MBDRC = "mbdrc"
BLOB_KIND_TDFB = "tdfb"

SofBlob = Union[EqBlob, DrcBlob, MbdrcBlob, TdfbBlob]


def blob_kind_from_name(name: str) -> Optional[str]:
    """Return ``"iir"``, ``"fir"``, ``"drc"``, ``"mbdrc"`` or ``"tdfb"`` if exactly one appears in a name."""
    up = name_tags(name)
    hits = [k for k, tag in ((EQ_KIND_IIR, "IIR"), (EQ_KIND_FIR, "FIR"), (BLOB_KIND_DRC, "DRC"),
                             (BLOB_KIND_MBDRC, "MBDRC"), (BLOB_KIND_TDFB, "TDFB"))
            if tag in up]
    return hits[0] if len(hits) == 1 else None


def is_plottable_bytes_kcontrol(kctl: object) -> bool:
    """True for a BYTES kcontrol whose name marks it as EQ IIR, EQ FIR, DRC, MBDRC or TDFB."""
    if getattr(kctl, "ctl_type", "") != "BYTES":
        return False
    return blob_kind_from_name(str(getattr(kctl, "name", ""))) is not None


def cset_tlv_blob_ref(cmd: str, arg: str) -> Optional[Tuple[str, str]]:
    """Return ``(control_name, blob_path)`` for a plottable UCM ``cset-tlv`` step.

    Only steps with a literal blob path qualify, and the control name or
    else the path must name the blob type, e.g. with an ``eq_iir/``
    directory. Paths with unexpanded ``${...}`` are skipped.
    """
    if cmd != "cset-tlv":
        return None
    ref = parse_cset_tlv_arg(arg)
    if ref is None:
        return None
    ctl, path = ref
    if "${" in path or "${" in ctl:
        return None
    if blob_kind_from_name(ctl) is None and blob_kind_from_name(path) is None:
        return None
    return ctl, path


def cset_tlv_name_hint(ctl: str, path: str) -> str:
    """Type hint for decoding a ``cset-tlv`` blob: the control name if it
    names the type, the control sets what the firmware expects, otherwise
    the blob path."""
    return ctl if blob_kind_from_name(ctl) else f"{ctl} {path}"


def decode_sof_blob(data: bytes, name_hint: str = "") -> SofBlob:
    """Decode an EQ IIR, EQ FIR, DRC, multiband DRC or TDFB blob (binary or sof-ctl CSV).

    The type comes from ``name_hint`` when it names exactly one of them,
    otherwise from the payload header.
    """
    payload = payload_words(words_from_data(data))
    kind = blob_kind_from_name(name_hint)
    if kind is None:
        if is_mbdrc_payload(payload):
            kind = BLOB_KIND_MBDRC
        elif is_drc_payload(payload):
            kind = BLOB_KIND_DRC
        elif is_tdfb_payload(payload):
            kind = BLOB_KIND_TDFB
        else:
            kind = detect_kind(payload)
    if kind == BLOB_KIND_TDFB:
        return decode_tdfb(payload)
    if kind == BLOB_KIND_DRC:
        return decode_drc(payload)
    if kind == BLOB_KIND_MBDRC:
        return decode_mbdrc(payload)
    if kind == EQ_KIND_IIR:
        return decode_iir(payload)
    if kind == EQ_KIND_FIR:
        return decode_fir(payload)
    raise EqBlobError("cannot tell whether the blob is EQ IIR, EQ FIR, DRC, multiband DRC or TDFB")
