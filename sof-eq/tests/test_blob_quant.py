# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the EQ blob quantization and packing against the Octave tools."""

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import octave_ref as ref  # noqa: E402
from sof_eq import blob, quant  # noqa: E402
from sof_eq.parametric import define_parametric_eq  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


class TestQuant(unittest.TestCase):
    def test_fir_quant_matches_octave(self):
        self.assertEqual(quant.fir_blob_quant(ref.FIRQ_B, verbose=False), ref.FIRQ_OUT)

    def test_iir_quant_matches_octave(self):
        z, p, k = define_parametric_eq(ref.IIRQ_ROWS, 48000)
        self.assertEqual(quant.iir_blob_quant(z, p, k), ref.IIRQ_OUT)

    def test_octave_round(self):
        self.assertEqual(list(quant.oround([0.5, -0.5, 1.5, -2.5])), [1, -1, 2, -3])

    def test_coef_quant_saturates(self):
        q = quant.coef_quant([2.0, -3.0], 16, 14, warn=False)
        self.assertEqual(list(q), [32767, -32768])


class TestBlob(unittest.TestCase):
    def test_abi_header(self):
        h = blob.abi_header(172)
        self.assertEqual(len(h), 40)
        tag, size, magic, ptype, dsize, abi = struct.unpack_from("<6I", h)
        self.assertEqual((tag, size, magic, ptype, dsize), (3, 204, 0x34464F53, 0, 172))
        self.assertEqual(abi, 0x0301D001)

    def test_iir_roundtrip(self):
        z, p, k = define_parametric_eq(ref.IIRQ_ROWS, 48000)
        b = blob.pack_iir_blob(2, 1, [0, 0], quant.iir_blob_quant(z, p, k))
        d = blob.decode_iir_blob(b)
        self.assertEqual(d.assign_response, [0, 0])
        self.assertEqual(len(d.responses[0].sections), 4)
        sec = d.responses[0].sections[-1]
        self.assertEqual([-sec.a[1], -sec.a[0], sec.b[2], sec.b[1], sec.b[0]],
                         ref.IIRQ_OUT[6 + 3 * 7:6 + 3 * 7 + 5])

    def test_fir_roundtrip(self):
        q = quant.fir_blob_quant(ref.FIRQ_B, verbose=False)
        d = blob.decode_fir_blob(blob.pack_fir_blob(2, 1, [0, -1], q))
        self.assertEqual(d.assign_response, [0, -1])
        self.assertEqual(d.responses[0].taps, q[10:])
        self.assertEqual(d.responses[0].out_shift, q[1])
        self.assertIsNone(d.response_for_channel(1))

    def test_octave_blob_files_decode(self):
        iir = blob.decode_iir_blob(blob.read_blob_file(
            os.path.join(DATA, "octave_speaker_lenovo_21ajs29m0q_iir.txt")))
        fir = blob.decode_fir_blob(blob.read_blob_file(
            os.path.join(DATA, "octave_speaker_lenovo_21ajs29m0q_fir.txt")))
        self.assertEqual(len(iir.responses[0].sections), 4)
        self.assertEqual(len(fir.responses[0].taps), 52)

    def test_sofctl_text_roundtrip(self):
        b = blob.pack_fir_blob(2, 1, [-1, -1], quant.fir_blob_quant([1.0], verbose=False))
        with tempfile.TemporaryDirectory() as d:
            fn = os.path.join(d, "x", "pass.txt")
            blob.write_sofctl_txt(fn, b)
            self.assertEqual(blob.read_blob_file(fn), b)

    def test_fir_pass_matches_sof(self):
        # tools/ctl/ipc4/eq_fir/pass.txt of SOF without the ABI version word
        b = blob.pack_fir_blob(2, 1, [-1, -1], quant.fir_blob_quant([1.0], verbose=False))
        words = list(struct.unpack(f"<{len(b) // 4}I", b))
        sof = [3, 88, 877023059, 0, 56, 50450433, 0, 0, 0, 0, 56, 65538, 0, 0, 0, 0,
               4294967295, 4294901764, 0, 0, 0, 0, 16384, 0]
        self.assertEqual(words[:5] + words[6:], sof[:5] + sof[6:])


if __name__ == "__main__":
    unittest.main()
