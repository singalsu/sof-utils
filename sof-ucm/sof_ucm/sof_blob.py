# SPDX-License-Identifier: BSD-3-Clause
"""Common entry points for the plottable SOF bytes blobs (EQ IIR, EQ FIR, DRC)."""

from __future__ import annotations

import re
from typing import Optional, Tuple, Union

from .drc_blob import DrcBlob, decode_drc, is_drc_payload
from .eq_blob import (
    EQ_KIND_FIR,
    EQ_KIND_IIR,
    EqBlob,
    EqBlobError,
    decode_fir,
    decode_iir,
    detect_kind,
    payload_words,
    words_from_data,
)

BLOB_KIND_DRC = "drc"

SofBlob = Union[EqBlob, DrcBlob]


def blob_kind_from_name(name: str) -> Optional[str]:
    """Return ``"iir"``, ``"fir"`` or ``"drc"`` if exactly one appears in a name."""
    up = name.upper()
    hits = [k for k, tag in ((EQ_KIND_IIR, "IIR"), (EQ_KIND_FIR, "FIR"), (BLOB_KIND_DRC, "DRC"))
            if tag in up]
    return hits[0] if len(hits) == 1 else None


def is_plottable_bytes_kcontrol(kctl: object) -> bool:
    """True for a BYTES kcontrol whose name marks it as EQ IIR, EQ FIR or DRC."""
    if getattr(kctl, "ctl_type", "") != "BYTES":
        return False
    return blob_kind_from_name(str(getattr(kctl, "name", ""))) is not None


def cset_tlv_blob_ref(cmd: str, arg: str) -> Optional[Tuple[str, str]]:
    """Return ``(control_name, blob_path)`` for a plottable UCM ``cset-tlv`` step.

    Only steps with a literal blob path and an EQ IIR / EQ FIR / DRC
    control name qualify; paths with unexpanded ``${...}`` are skipped.
    """
    if cmd != "cset-tlv":
        return None
    m = re.match(r"""\s*(?:name=)?(?:'([^']*)'|"([^"]*)"|(\S+))\s+(\S.*?)\s*$""", arg)
    if not m:
        return None
    ctl = m.group(1) or m.group(2) or m.group(3) or ""
    ctl = re.sub(r"^.*\bname=", "", ctl).strip("'\"")
    path = m.group(4).strip("'\"")
    if "${" in path or "${" in ctl:
        return None
    if blob_kind_from_name(ctl) is None:
        return None
    return ctl, path


def decode_sof_blob(data: bytes, name_hint: str = "") -> SofBlob:
    """Decode an EQ IIR, EQ FIR or DRC blob (binary or sof-ctl CSV).

    The type comes from ``name_hint`` when it names exactly one of them,
    otherwise from the payload header.
    """
    payload = payload_words(words_from_data(data))
    kind = blob_kind_from_name(name_hint)
    if kind is None:
        kind = BLOB_KIND_DRC if is_drc_payload(payload) else detect_kind(payload)
    if kind == BLOB_KIND_DRC:
        return decode_drc(payload)
    if kind == EQ_KIND_IIR:
        return decode_iir(payload)
    if kind == EQ_KIND_FIR:
        return decode_fir(payload)
    raise EqBlobError("cannot tell whether the blob is EQ IIR, EQ FIR or DRC")
