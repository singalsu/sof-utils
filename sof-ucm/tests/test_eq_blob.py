# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for the SOF EQ IIR / FIR blob decoder and response plot."""

import math
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from sof_ucm.eq_blob import (  # noqa: E402
    EQ_KIND_FIR,
    EQ_KIND_IIR,
    SOF_ABI_MAGIC,
    SOF_IPC3_ABI_MAGIC,
    EqBlobError,
    channel_magnitudes_db,
    cset_tlv_eq_blob,
    decode_eq_blob,
    detect_kind,
    is_eq_bytes_kcontrol,
    log_freqs,
    magnitude_db,
    name_tags,
    response_at,
)
from sof_ucm.model import KcontrolInfo  # noqa: E402

FS = 48000.0


def _u32(v: int) -> int:
    return v & 0xFFFFFFFF


def wrap_blob(payload_words, tlv=True):
    """Add the SOF ABI header (and optionally TLV words) to payload words."""
    nbytes = 4 * len(payload_words)
    hdr = [SOF_ABI_MAGIC, 0, nbytes, 0x0301A000, 0, 0, 0, 0]
    words = hdr + [_u32(w) for w in payload_words]
    if tlv:
        words = [3, 4 * len(words)] + words
    return words


def to_bin(words):
    return struct.pack(f"<{len(words)}I", *[_u32(w) for w in words])


def to_csv(words):
    return (",".join(str(_u32(w)) for w in words) + "\n").encode()


def biquad_words(b, a, shift=0, gain=1.0):
    """Quantize a biquad like sof_eq_iir_blob_quant (Q2.30, gain Q2.14)."""
    q30 = 2 ** 30
    return [
        round(-a[2] * q30), round(-a[1] * q30),
        round(b[2] * q30), round(b[1] * q30), round(b[0] * q30),
        shift, round(gain * 2 ** 14),
    ]


def iir_payload(assign, responses):
    """responses: list of (in_series, [section words, ...])."""
    body = []
    for nser, secs in responses:
        body += [len(secs), nser, 0, 0, 0, 0]
        for sw in secs:
            body += sw
    words = [0, len(assign), len(responses), 0, 0, 0, 0] + list(assign) + body
    words[0] = 4 * len(words)
    return words


def fir_payload(assign, responses):
    """responses: list of (out_shift, [int16 taps])."""
    h = [0, 0, len(assign), len(responses)] + [0] * 8 + list(assign)
    for shift, taps in responses:
        h += [len(taps), shift] + [0] * 8 + list(taps)
    if len(h) % 2:
        h.append(0)
    size = 2 * len(h)
    h[0], h[1] = size & 0xFFFF, size >> 16
    return [(h[i] & 0xFFFF) | ((h[i + 1] & 0xFFFF) << 16) for i in range(0, len(h), 2)]


# One-pole-ish low shelf: H(z) = (1 + 0.5 z^-1) / (1 - 0.25 z^-1)
B1, A1 = [1.0, 0.5, 0.0], [1.0, -0.25, 0.0]


def ref_db(b, a, f, fs=FS):
    z = complex(math.cos(-2 * math.pi * f / fs), math.sin(-2 * math.pi * f / fs))
    num = b[0] + b[1] * z + b[2] * z * z
    den = a[0] + a[1] * z + a[2] * z * z
    return 20 * math.log10(abs(num / den))


class TestEqBlobDecode(unittest.TestCase):
    def test_iir_binary_and_csv_match_reference(self):
        payload = iir_payload([0, 0], [(1, [biquad_words([0.5, 0.25, 0], A1, shift=-1)])])
        for data in (to_bin(wrap_blob(payload)), to_csv(wrap_blob(payload))):
            blob = decode_eq_blob(data, "Post Mixer Analog Playback IIR Eq bytes")
            self.assertEqual(blob.kind, EQ_KIND_IIR)
            self.assertEqual(blob.channels_in_config, 2)
            self.assertEqual(blob.assign_response, [0, 0])
            resp = blob.responses[0]
            self.assertEqual(len(resp.biquads), 1)
            for f in (20.0, 1000.0, 15000.0):
                got = magnitude_db(response_at(resp, [f], FS))[0]
                self.assertAlmostEqual(got, ref_db(B1, A1, f), places=4)

    def test_iir_without_tlv_and_without_abi_header(self):
        payload = iir_payload([0], [(1, [biquad_words(B1, A1)])])
        a = decode_eq_blob(to_bin(wrap_blob(payload, tlv=False)), "IIR")
        b = decode_eq_blob(to_bin(payload), "IIR")
        self.assertEqual(a.responses[0].biquads, b.responses[0].biquads)

    def test_iir_parallel_branches_are_summed(self):
        unity = biquad_words([1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
        payload = iir_payload([0], [(1, [unity, unity])])
        blob = decode_eq_blob(to_bin(wrap_blob(payload)), "IIR")
        self.assertIn("parallel", blob.responses[0].describe(blob.kind))
        got = magnitude_db(response_at(blob.responses[0], [1000.0], FS))[0]
        self.assertAlmostEqual(got, 20 * math.log10(2.0), places=4)

    def test_silent_response_is_labelled(self):
        try:
            from sof_ucm.eq_plot import group_channel_curves
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        blob = decode_eq_blob(to_bin(wrap_blob(fir_payload([-1, 0], [(0, [0, 0, 0])]))), "FIR")
        labels = [c.label for c in group_channel_curves(blob, [100.0, 1000.0], FS)]
        self.assertEqual(labels[0], "ch 0: bypass")
        self.assertTrue(labels[1].endswith("silent (all-zero response)"), labels[1])

    def test_undefined_response_is_rejected(self):
        unity = biquad_words([1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(wrap_blob(iir_payload([0, 1], [(1, [unity])]))), "IIR")
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(wrap_blob(fir_payload([1], [(0, [16384])]))), "FIR")
        # A negative assignment is a bypass
        decode_eq_blob(to_bin(wrap_blob(iir_payload([-1, 0], [(1, [unity])]))), "IIR")

    def test_iir_invalid_series_count_is_rejected(self):
        # The firmware rejects sections that do not split evenly into branches
        unity = biquad_words([1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
        for nser in (0, 2, 4):
            payload = iir_payload([0], [(nser, [unity, unity, unity])])
            with self.assertRaises(EqBlobError):
                decode_eq_blob(to_bin(wrap_blob(payload)), "IIR")

    def test_iir_bypass_and_empty_response(self):
        payload = iir_payload([-1, 0], [(0, [])])
        blob = decode_eq_blob(to_bin(wrap_blob(payload)), "IIR")
        self.assertIsNone(blob.response_for_channel(0))
        mags = channel_magnitudes_db(blob, [100.0, 5000.0], FS)
        for ch in mags:
            for v in ch:
                self.assertAlmostEqual(v, 0.0, places=9)

    def test_fir_decode_and_shift(self):
        taps = [16384, 16384]           # 0.5 + 0.5 z^-1, shifted by 1 -> x0.5
        payload = fir_payload([0, 0, -1], [(1, taps)])
        blob = decode_eq_blob(to_csv(wrap_blob(payload)), "FIR")
        self.assertEqual(blob.kind, EQ_KIND_FIR)
        self.assertEqual(blob.assign_response, [0, 0, -1])
        self.assertEqual(len(blob.responses[0].b), 2)
        dc = magnitude_db(response_at(blob.responses[0], [1.0], FS))[0]
        self.assertAlmostEqual(dc, 20 * math.log10(0.5), places=3)
        self.assertIsNone(blob.response_for_channel(2))

    def test_kind_detection_from_header(self):
        iir = iir_payload([0, 0], [(1, [biquad_words(B1, A1)])])
        fir = fir_payload([0, 0], [(0, [32767])])
        self.assertEqual(detect_kind(iir), EQ_KIND_IIR)
        self.assertEqual(detect_kind(fir), EQ_KIND_FIR)
        self.assertEqual(decode_eq_blob(to_bin(wrap_blob(fir))).kind, EQ_KIND_FIR)

    def test_truncated_blob_raises(self):
        payload = iir_payload([0], [(1, [biquad_words(B1, A1)])])
        words = wrap_blob(payload)
        words[4] += 64                  # ABI size larger than data
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(words), "IIR")
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(payload[:-3]), "IIR")

    def test_sof_ctl_output_with_log_lines(self):
        payload = iir_payload([0, 0], [(1, [biquad_words(B1, A1)])])
        text = b"hdr: magic 0x34464f53\nhdr: abi 3:26:0\n" + to_csv(wrap_blob(payload))
        self.assertEqual(decode_eq_blob(text, "IIR").channels_in_config, 2)

    def test_ipc3_abi_header(self):
        payload = iir_payload([0, 0], [(1, [biquad_words(B1, A1)])])
        words = wrap_blob(payload)
        words[2] = SOF_IPC3_ABI_MAGIC
        self.assertEqual(decode_eq_blob(to_bin(words), "IIR").channels_in_config, 2)

    def test_saved_sof_ctl_stdout(self):
        payload = iir_payload([0, 0], [(1, [biquad_words(B1, A1)])])
        text = (b"Retrieving configuration for device hw:0 control "
                b"name='EQIIR1.0 eqiir_coef_1'.\n"
                + to_csv(wrap_blob(payload)) + b"Success.\n")
        self.assertEqual(decode_eq_blob(text, "IIR").channels_in_config, 2)

    def test_firmware_path_is_not_fir(self):
        iir = iir_payload([0], [(1, [biquad_words(B1, A1)])])
        self.assertEqual(detect_kind(iir, "/lib/firmware/intel/sof-ipc4/speaker.bin"),
                         EQ_KIND_IIR)
        self.assertEqual(detect_kind(iir, "/lib/firmware/intel/eq_iir/speaker.bin"), EQ_KIND_IIR)
        self.assertEqual(detect_kind(iir, "/tmp/first.bin"), EQ_KIND_IIR)
        self.assertEqual(detect_kind(iir, "/home/confirmed/speaker.bin"), EQ_KIND_IIR)
        self.assertEqual(name_tags("EQIIR1.0 eqiir_coef_1"), {"IIR"})
        self.assertEqual(name_tags("EQFIR2.0 eqfir_coef"), {"FIR"})
        self.assertEqual(name_tags("eq_fir/flat.txt"), {"FIR"})

    def test_bypass_only_fir_is_not_iir(self):
        fir = fir_payload([-1, -1], [])
        self.assertEqual(detect_kind(fir), EQ_KIND_FIR)
        blob = decode_eq_blob(to_bin(fir))
        self.assertEqual(blob.kind, EQ_KIND_FIR)
        self.assertEqual(blob.assign_response, [-1, -1])

    def test_invalid_shift_raises(self):
        iir = iir_payload([0], [(1, [biquad_words(B1, A1, shift=-2000)])])
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(iir), "IIR")
        fir = fir_payload([0], [(-32768, [32767])])
        with self.assertRaises(EqBlobError):
            decode_eq_blob(to_bin(fir), "FIR")

    def test_cset_tlv_element_selector(self):
        self.assertEqual(
            cset_tlv_eq_blob("cset-tlv", "iface=MIXER,name='EQIIR1.0 eqiir_coef_1' "
                                         "/blobs/eq_iir/flat.bin"),
            ("EQIIR1.0 eqiir_coef_1", "/blobs/eq_iir/flat.bin"))
        self.assertEqual(
            cset_tlv_eq_blob("cset-tlv", "\"name='Post Mixer Speaker IIR bytes'\" '/b/eq_iir/x.bin'"),
            ("Post Mixer Speaker IIR bytes", "/b/eq_iir/x.bin"))
        self.assertIsNone(cset_tlv_eq_blob("cset-tlv", "name='EQIIR1.0 IIR bytes"))

    def test_helpers(self):
        f = log_freqs(48000, n=10)
        self.assertEqual(len(f), 10)
        self.assertLess(f[-1], 24000)
        self.assertTrue(is_eq_bytes_kcontrol(KcontrolInfo(numid=1, name="DMIC0 Capture IIR Eq",
                                                          ctl_type="BYTES")))
        self.assertFalse(is_eq_bytes_kcontrol(KcontrolInfo(numid=2, name="Dmic0 Capture DRC bytes",
                                                           ctl_type="BYTES")))
        self.assertEqual(
            cset_tlv_eq_blob("cset-tlv", "name='EQIIR1.0 IIR bytes' /blobs/eq_iir/flat.bin"),
            ("EQIIR1.0 IIR bytes", "/blobs/eq_iir/flat.bin"))
        self.assertIsNone(cset_tlv_eq_blob("cset-tlv", "name='${var:Iir}' ${var:EndpointIirBlob}"))
        self.assertIsNone(cset_tlv_eq_blob("cset", "name='EQ IIR' 1"))


class TestEqPlotWidget(unittest.TestCase):
    def test_window_builds_curves(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("no display")
        from sof_ucm.eq_plot import EqBlobWindow

        payload = iir_payload([0, 0, -1], [(1, [biquad_words(B1, A1)])])
        blob = decode_eq_blob(to_bin(wrap_blob(payload)), "IIR")
        win = EqBlobWindow(None, "test", blob, fs=16000)
        labels = [c.label for c in win.plot.curves]
        self.assertEqual(len(labels), 2)
        self.assertTrue(labels[0].startswith("ch 0,1: resp 0"))
        self.assertEqual(labels[1], "ch 2: bypass")
        win.destroy()

    def test_follow_source_redraws_on_change(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk, GLib, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("no display")
        import time
        from sof_ucm.eq_plot import EqBlobWindow

        first = to_csv(wrap_blob(iir_payload([0, 0], [(1, [biquad_words(B1, A1)])])))
        second = to_csv(wrap_blob(iir_payload([0, -1], [(1, [biquad_words(B1, A1, gain=0.5)])])))
        state = {"data": first}
        win = EqBlobWindow(None, "IIR", decode_eq_blob(first, "IIR"))
        win.present()
        win.follow_source(lambda: (True, state["data"].decode()), first, "IIR", interval_ms=200)
        db_before = win.plot.curves[0].db[0]
        state["data"] = second
        ctx = GLib.MainContext.default()
        end = time.monotonic() + 3.0
        while time.monotonic() < end and len(win.plot.curves) < 2:
            ctx.iteration(False)
            time.sleep(0.01)
        self.assertEqual(len(win.plot.curves), 2)
        self.assertAlmostEqual(win.plot.curves[0].db[0], db_before - 20 * math.log10(2.0), places=3)
        self.assertTrue(win.live_status.get_text().startswith("updated"))
        # A read failure is shown until the next good read, also unchanged
        win._busy = True
        win._on_poll_result(False, "ssh timeout")
        self.assertTrue(win.live_status.get_text().startswith("read failed"))
        win._on_poll_result(True, second.decode())
        self.assertTrue(win.live_status.get_text().startswith("following"))
        # An undecodable blob is not taken as the shown one, also after a
        # read failure
        bad = to_csv(wrap_blob(iir_payload([0], [(2, [biquad_words(B1, A1)] * 3)])))
        win._on_poll_result(True, bad.decode())
        self.assertTrue(win.live_status.get_text().startswith("new blob not decodable"))
        win._on_poll_result(False, "ssh timeout")
        win._on_poll_result(True, bad.decode())
        self.assertTrue(win.live_status.get_text().startswith("new blob not decodable"))
        win._on_poll_result(True, second.decode())
        self.assertIn("shown blob again", win.live_status.get_text())
        win.close()
        self.assertEqual(win._timer_id, 0)
        win.destroy()



class TestInspectorPlot(unittest.TestCase):
    def test_plot_uses_the_edited_path(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("no display")
        from sof_ucm.model import UcmProfile, UcmSequenceCmd
        from sof_ucm.right_inspector import RightUcmInspector

        plotted = []
        insp = RightUcmInspector(on_plot_eq_blob_file=lambda path, ctl: plotted.append(path))
        prof = UcmProfile(boot_seq=[UcmSequenceCmd(
            "cset-tlv", "name='EQIIR1.0 eq_iir_bytes' /blobs/eq_iir/a.bin")])
        insp.show_ucm_target(prof, "boot", "", "")

        def widgets(w):
            c = w.get_first_child()
            while c is not None:
                yield c
                yield from widgets(c)
                c = c.get_next_sibling()

        entries = [w for w in widgets(insp.ucm_editor_box) if isinstance(w, Gtk.Entry)
                   and "a.bin" in w.get_text()]
        button = [w for w in widgets(insp.ucm_editor_box) if isinstance(w, Gtk.Button)
                  and w.get_label() == "EQ"][0]
        # Edited but not saved with Enter: the shown path is plotted
        entries[0].set_text("name='EQIIR1.0 eq_iir_bytes' /blobs/eq_iir/b.bin")
        button.emit("clicked")
        self.assertEqual(plotted, ["/blobs/eq_iir/b.bin"])
        entries[0].set_text("name='EQIIR1.0 eq_iir_bytes' ${var}/b.bin")
        button.emit("clicked")
        self.assertEqual(len(plotted), 1)
        self.assertTrue(entries[0].has_css_class("error"))

if __name__ == "__main__":
    unittest.main()
