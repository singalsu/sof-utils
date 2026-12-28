# SPDX-License-Identifier: BSD-3-Clause
"""Unit and headless Cairo rendering tests for sof-ucm graph discovery, layout, and PNG export."""

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from sof_ucm.audio_io import (
    PcmAudioConfig,
    PcmAudioSession,
    analyze_pcm_chunk,
    generate_sine_chunk,
)
from sof_ucm.discovery import (
    LocalTransport,
    SshTransport,
    discover_cards,
    discover_machine_audio,
    kcontrol_elem_id,
    parse_amixer_contents,
    parse_live_audio_probe,
)
from sof_ucm.graph_builder import (
    apply_live_audio_state,
    apply_ucm_overlay_to_graph,
    build_end_to_end_graph,
    trace_reachable_from_node,
)
from sof_ucm.graph_canvas import UcmCanvasRenderer, UcmGraphCanvas
from sof_ucm.layout import layout_end_to_end_graph
from sof_ucm.model import (
    DapmEdgeInfo,
    DapmWidgetInfo,
    HdaCodecInfo,
    HdaCodecNodeInfo,
    KcontrolInfo,
    MachineAudioSnapshot,
    PcmDeviceInfo,
    SoundCardInfo,
)
from sof_ucm.tplg_loader import (
    SND_SOC_TPLG_DAPM_AIF_IN,
    SND_SOC_TPLG_DAPM_AIF_OUT,
    SND_SOC_TPLG_DAPM_DAI_IN,
    SND_SOC_TPLG_DAPM_DAI_OUT,
    SND_SOC_TPLG_DAPM_MIXER,
    SND_SOC_TPLG_MAGIC,
    SND_SOC_TPLG_TYPE_DAI_LINK,
    SND_SOC_TPLG_TYPE_PCM,
    TplgPcmDesc,
    TplgPipelineDesc,
    TplgRouteDesc,
    TplgTopology,
    TplgWidgetDesc,
    parse_tplg_bytes,
    parse_tplg_file,
)
from sof_ucm.ucm_serializer import generate_ucm_profile_from_graph, validate_ucm_profile


SAMPLE_AMIXER = """
numid=1,iface=MIXER,name='Master Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=87,step=0
  : values=64
  | dBscale-min=-65.25dB,step=0.75dB,mute=0
numid=2,iface=MIXER,name='Master Playback Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=on
numid=3,iface=MIXER,name='Headphone Playback Switch'
  ; type=BOOLEAN,access=rw------,values=2
  : values=on,on
numid=4,iface=MIXER,name='Speaker Playback Switch'
  ; type=BOOLEAN,access=rw------,values=2
  : values=off,off
numid=5,iface=MIXER,name='DAC Source Mux'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'DAC1'
  ; Item #1 'DAC2'
  : values=0
numid=6,iface=CARD,name='Front Headphone Jack'
  ; type=BOOLEAN,access=r-------,values=1
  : values=on
"""


def is_sof_card(card: SoundCardInfo) -> bool:
    """Return True for a SOF sound card, e.g. driver "sof-hda-dsp" or id "sofhdadsp"."""
    return card.driver.lower().startswith("sof") or card.id.lower().startswith("sof")


def order_cards_for_graph_test(cards: list) -> list:
    """Order the cards to try for the local graph test, SOF cards first.

    A SOF card has a topology, codecs and DAPM widgets, so its graph has both
    PCM and Endpoint nodes. Other cards, e.g. a USB webcam with only a capture
    PCM, can give a graph without endpoints. The order is otherwise kept.
    """
    return sorted(cards, key=lambda c: not is_sof_card(c))


def select_local_graph_test_card(transport, cards: list):
    """Discover the local cards and return (card, snapshot, graph) for the test.

    The cards are tried in order_cards_for_graph_test() order, and the first
    one with PCMs and a graph that has both PCM and Endpoint nodes is used.
    Returns None if no card qualifies.
    """
    for card in order_cards_for_graph_test(cards):
        snap = discover_machine_audio(transport, card.card_id)
        if not snap.pcms:
            continue
        vm = build_end_to_end_graph(snap)
        cats = {n.class_category for n in vm.nodes.values()}
        if "PCM" in cats and "Endpoint" in cats:
            return card, snap, vm
    return None


class TestKcontrolElemId(unittest.TestCase):
    """Kcontrols are addressed by name, amixer and sof-ctl numids may differ."""

    def test_name_id(self):
        from sof_ucm.model import KcontrolInfo
        k = KcontrolInfo(numid=49, name="Post Mixer Speaker Playback IIR Eq bytes", ctl_type="BYTES")
        self.assertEqual(kcontrol_elem_id(k), "iface=MIXER,name='Post Mixer Speaker Playback IIR Eq bytes'")

    def test_index_device_and_quote(self):
        from sof_ucm.model import KcontrolInfo
        k = KcontrolInfo(numid=3, name="Bob's Switch", iface="PCM", index=1, device=2, subdevice=3)
        self.assertEqual(kcontrol_elem_id(k),
                         "iface=PCM,name=\"Bob's Switch\",index=1,device=2,subdevice=3")


class TestFunctionTopologies(unittest.TestCase):
    """SOF function topology fragments from the kernel log."""

    LOG = "\n".join([
        "sof-audio-pci-intel-ptl 0000:00:1f.3: loading topology: intel/sof-ipc4-tplg/old.tplg",
        "sof-audio-pci-intel-ptl 0000:00:1f.3: Using function topologies instead intel/x/sof-ptl-dummy.tplg",
        "sof-audio-pci-intel-ptl 0000:00:1f.3: loading topology 0: intel/x/sof-sdca-jack-id0.tplg",
        "sof-audio-pci-intel-ptl 0000:00:1f.3: loading topology 1: intel/x/sof-sdca-2amp-id2.tplg",
        "sof-audio-pci-intel-ptl 0000:00:1f.3: loading topology 2: intel/x/sof-hdmi-pcm5-id5.tplg",
    ])

    def test_last_load_from_kernel_log(self):
        from sof_ucm import discovery
        self.assertEqual(discovery._kernel_log_tplgs(self.LOG),
                         ["intel/x/sof-sdca-jack-id0.tplg", "intel/x/sof-sdca-2amp-id2.tplg",
                          "intel/x/sof-hdmi-pcm5-id5.tplg"])
        # A driver reload starts a new set of fragments
        reload = self.LOG + "\nfoo: loading topology 0: intel/y/a.tplg\nfoo: loading topology 1: intel/y/b.tplg"
        self.assertEqual(discovery._kernel_log_tplgs(reload), ["intel/y/a.tplg", "intel/y/b.tplg"])
        # A monolithic topology
        self.assertEqual(discovery._kernel_log_tplgs(self.LOG.split("\n")[0]),
                         ["intel/sof-ipc4-tplg/old.tplg"])
        self.assertEqual(discovery._kernel_log_tplgs("nothing here"), [])

    def test_fragments_resolved_and_missing(self):
        from sof_ucm import discovery

        readable = {"/lib/firmware/intel/x/sof-sdca-jack-id0.tplg",
                    "/lib/firmware/intel/x/sof-hdmi-pcm5-id5.tplg"}

        class FakeTransport(discovery.LocalTransport):
            def run(self, command, timeout=10.0):
                path = command.split(" ", 2)[2].strip("'")
                return (0 if path in readable else 1), "", ""

        card = SoundCardInfo(card_id=0, id="sofsdw", driver="sof-soundwire",
                             name="sof-soundwire", longname="", components="")
        paths, how, missing = discovery._detect_tplg_paths(FakeTransport(), card, self.LOG)
        self.assertEqual(paths, ["/lib/firmware/intel/x/sof-sdca-jack-id0.tplg",
                                 "/lib/firmware/intel/x/sof-hdmi-pcm5-id5.tplg"])
        self.assertEqual(how, "kernel log, function topologies")
        self.assertEqual(missing, ["intel/x/sof-sdca-2amp-id2.tplg"])

    def test_merge_topologies(self):
        from sof_ucm.tplg_loader import (
            TplgKcontrolDesc,
            TplgPipelineDesc,
            TplgRouteDesc,
            TplgTopology,
            TplgWidgetDesc,
            merge_topologies,
        )

        def frag(path, pid, wname, ctl):
            k = TplgKcontrolDesc(name=ctl, ctl_type=0, ops_info=0, widget_name=wname, pipeline_id=pid)
            w = TplgWidgetDesc(comp_id=1, pipeline_id=pid, dapm_type=0, name=wname, kcontrols=[k])
            return TplgTopology(source_path=path, pipelines={pid: TplgPipelineDesc(pid, f"p{pid}")},
                                widgets=[w], widgets_by_name={wname: w},
                                routes=[TplgRouteDesc(wname, f"copier.{pid}")],
                                kcontrols=[k], widget_kcontrol_map={wname: [k]})

        m = merge_topologies([frag("a.tplg", 21, "multiband_drc.21.1", "MBDRC bytes"),
                              frag("b.tplg", 40, "drc.40.1", "DRC bytes")])
        self.assertEqual(m.source_path, "a.tplg + b.tplg")
        self.assertEqual(sorted(m.pipelines), [21, 40])
        self.assertEqual([w.name for w in m.widgets], ["multiband_drc.21.1", "drc.40.1"])
        self.assertEqual(len(m.routes), 2)
        self.assertEqual(m.widget_kcontrol_map["drc.40.1"][0].name, "DRC bytes")
        self.assertEqual([k.name for k in m.kcontrols], ["MBDRC bytes", "DRC bytes"])


class TestTplgDetectWithoutLog(unittest.TestCase):
    """Topology choice by kcontrol names when the kernel log is not readable."""

    def test_best_match_beyond_first_files_is_found(self):
        import base64
        from types import SimpleNamespace
        from unittest import mock

        from sof_ucm import discovery

        files = [f"/lib/firmware/intel/sof-ipc4-tplg/sof-x-{i:03d}.tplg" for i in range(100)]
        live = {"A", "B", "C"}
        ctls = {f: {"A"} for f in files}
        ctls[files[80]] = {"A", "B", "C"}   # loaded topology, past any short cut

        class FakeSsh(discovery.SshTransport):
            def __init__(self):
                super().__init__("dut")
                self.reads = 0

            def run(self, command, timeout=10.0):
                if command.startswith("ls -1"):
                    return 0, "\n".join(files) + "\n", ""
                self.reads += 1
                paths = [p.strip("'") for p in command.split("; do ")[0].split()[2:]]
                out = "".join(f"@@FILE@@{p}\n{base64.b64encode(p.encode()).decode()}\n"
                              for p in paths)
                return 0, out, ""

        def parse(data, source_path=""):
            return SimpleNamespace(kcontrols=[SimpleNamespace(name=n)
                                              for n in ctls[data.decode()]])

        t = FakeSsh()
        card = SoundCardInfo(card_id=0, id="sofsdw", driver="sof-soundwire",
                             name="sof-soundwire", longname="", components="")
        with mock.patch.object(discovery, "parse_tplg_bytes", side_effect=parse):
            path, how = discovery._detect_tplg_path(t, card, "", live)
        self.assertEqual(path, files[80])
        self.assertIn("kcontrol name match", how)
        self.assertEqual(t.reads, 3)    # 100 files in batches of 40


class TestGraphAndRender(unittest.TestCase):
    def test_parse_amixer_contents(self) -> None:
        kctls = parse_amixer_contents(SAMPLE_AMIXER)
        self.assertEqual(len(kctls), 6)
        self.assertEqual(kctls[0].name, "Master Playback Volume")
        self.assertEqual(kctls[0].max_val, 87)
        self.assertEqual(kctls[0].values, [64])
        self.assertAlmostEqual(kctls[0].db_min or 0.0, -65.25)
        self.assertEqual(kctls[4].ctl_type, "ENUMERATED")
        self.assertEqual(kctls[4].enum_items, ["DAC1", "DAC2"])
        self.assertEqual(kctls[4].formatted_value(), "DAC1")

    def test_end_to_end_tplg_plus_dapm_and_render_png(self) -> None:
        tplg_path = "/lib/firmware/intel/sof-ipc4-tplg/sof-hda-generic.tplg"
        tplg = parse_tplg_file(tplg_path) if os.path.isfile(tplg_path) else None

        card = SoundCardInfo(
            card_id=0,
            id="sofhdadsp",
            driver="sof-hda-dsp",
            name="sof-hda-dsp",
            longname="LENOVO-ThinkPad-sof-hda-dsp",
            components="HDA:10ec0287 cfg-dmics:4",
            tplg_path=tplg_path if tplg else "",
        )
        kctls = parse_amixer_contents(SAMPLE_AMIXER)
        snap = MachineAudioSnapshot(
            target_label="test",
            card=card,
            pcms=[
                PcmDeviceInfo(card_id=0, device_id=0, direction="playback", id="HDA Analog", name="HDA Analog", active_rate=48000, active_format="S32_LE", active_channels=2),
                PcmDeviceInfo(card_id=0, device_id=6, direction="capture", id="DMIC", name="DMIC", active_rate=48000, active_format="S32_LE", active_channels=4),
            ],
            kcontrols=kctls,
            kcontrols_by_name={k.name: k for k in kctls},
            tplg=tplg,
            tplg_available=tplg is not None,
            dapm_widgets=[
                DapmWidgetInfo(name="dai-copier.HDA.Analog.playback", component="0000:00:1f.3", widget_type="dai_in", power=1),
                DapmWidgetInfo(name="DAC1", component="ehdaudio0D0", widget_type="dac", power=1),
                DapmWidgetInfo(name="Speaker", component="card", widget_type="spk", power=1),
                DapmWidgetInfo(name="Headphones", component="card", widget_type="hp", power=0),
            ],
            dapm_edges=[
                DapmEdgeInfo(src_name="dai-copier.HDA.Analog.playback", src_comp="0000:00:1f.3", dst_name="DAC1", dst_comp="ehdaudio0D0", active=True),
                DapmEdgeInfo(src_name="DAC1", src_comp="ehdaudio0D0", dst_name="Speaker", dst_comp="card", control_name="Speaker Playback Switch", active=True),
                DapmEdgeInfo(src_name="DAC1", src_comp="ehdaudio0D0", dst_name="Headphones", dst_comp="card", control_name="Headphone Playback Switch", active=False),
            ],
            dapm_available=True,
        )

        vm = build_end_to_end_graph(snap)
        layout_end_to_end_graph(vm)
        self.assertGreater(len(vm.nodes), 4)
        self.assertGreater(len(vm.edges), 2)

        # Generate UCM profile and overlay onto graph
        profile = generate_ucm_profile_from_graph(snap, vm)
        self.assertIn("HiFi", profile.verbs)
        diags = validate_ucm_profile(profile, snap, vm)
        self.assertIsInstance(diags, list)

        first_dev = next(iter(profile.verbs["HiFi"].devices.keys()))
        apply_ucm_overlay_to_graph(vm, profile, "HiFi", {first_dev})
        self.assertTrue(vm.has_active_trace)

        # Trace from PCM0
        vis_n, vis_e = trace_reachable_from_node(vm, "pcm:playback:0")
        self.assertIn("pcm:playback:0", vis_n)

        # Headless Cairo PNG render smoke test
        with tempfile.TemporaryDirectory() as tmpd:
            out_png = os.path.join(tmpd, "test_graph.png")
            r = UcmCanvasRenderer()
            r.vm = vm
            r.zoom = 0.75
            r.render_to_png(out_png, width=1600, height=900)
            self.assertTrue(os.path.isfile(out_png))
            self.assertGreater(os.path.getsize(out_png), 4000)

    def test_local_machine_card_discovery_and_render(self) -> None:
        transport = LocalTransport()
        cards = discover_cards(transport)
        if not cards:
            self.skipTest("No local ALSA sound cards found")
        sel = select_local_graph_test_card(transport, cards)
        if sel is None:
            self.skipTest("No local ALSA card with PCM and endpoint graph nodes found")
        # A SOF card is tried first, another card is used if the SOF card
        # graph has no PCM or Endpoint nodes, the order is tested in
        # test_graph_test_card_order_prefers_sof()
        _card, snap, vm = sel
        layout_end_to_end_graph(vm)
        self.assertGreater(len(vm.nodes), 0)
        pcm_nodes = [n for n in vm.nodes.values() if n.class_category == "PCM"]
        ep_nodes = [n for n in vm.nodes.values() if n.class_category == "Endpoint"]
        mid_nodes = [n for n in vm.nodes.values() if n.class_category not in ("PCM", "Endpoint", "Control")]
        self.assertGreater(len(pcm_nodes), 0)
        self.assertGreater(len(ep_nodes), 0)
        # All PCMs share one left vertical column; all Endpoints share one right vertical column
        self.assertEqual(len({round(n.x, 2) for n in pcm_nodes}), 1)
        self.assertEqual(len({round(n.x, 2) for n in ep_nodes}), 1)
        max_pcm_right = max(n.x + n.width for n in pcm_nodes)
        min_ep_left = min(n.x for n in ep_nodes)
        self.assertGreater(min_ep_left, max_pcm_right)
        if mid_nodes:
            max_mid_right = max(n.x + n.width for n in mid_nodes)
            min_mid_left = min(n.x for n in mid_nodes)
            self.assertGreater(min_mid_left, max_pcm_right)
            self.assertGreater(min_ep_left, max_mid_right)
        with tempfile.TemporaryDirectory() as tmpd:
            out_png = os.path.join(tmpd, "local_card.png")
            r = UcmCanvasRenderer()
            r.vm = vm
            r.render_to_png(out_png, width=1400, height=800)
            self.assertTrue(os.path.isfile(out_png))

    def test_graph_test_card_order_prefers_sof(self) -> None:
        cards = [
            SoundCardInfo(card_id=0, id="C920", driver="USB-Audio", name="HD Pro Webcam C920"),
            SoundCardInfo(card_id=1, id="USB", driver="USB-Audio", name="Scarlett 8i6 USB"),
            SoundCardInfo(card_id=2, id="sofhdadsp", driver="sof-hda-dsp", name="sof-hda-dsp"),
        ]
        self.assertEqual([c.card_id for c in order_cards_for_graph_test(cards)], [2, 0, 1])
        self.assertFalse(is_sof_card(cards[0]))
        self.assertTrue(is_sof_card(cards[2]))
        self.assertTrue(is_sof_card(SoundCardInfo(card_id=3, id="sofsoundwire", driver="")))

    def test_columnar_layout_pcm_left_endpoints_right(self) -> None:
        snap = MachineAudioSnapshot(
            target_label="test-col",
            card=SoundCardInfo(card_id=0, id="testcard", driver="snd_hda_intel", name="testcard", longname="testcard", components=""),
            pcms=[
                PcmDeviceInfo(card_id=0, device_id=0, direction="playback", id="Audio", name="Audio"),
                PcmDeviceInfo(card_id=0, device_id=0, direction="capture", id="Audio", name="Audio"),
                PcmDeviceInfo(card_id=0, device_id=1, direction="capture", id="DMIC", name="DMIC"),
            ],
            dapm_widgets=[
                DapmWidgetInfo(name="DAC1", component="ehdaudio0D0", widget_type="dac", power=1),
                DapmWidgetInfo(name="ADC1", component="ehdaudio0D0", widget_type="adc", power=1),
                DapmWidgetInfo(name="Speaker", component="card", widget_type="spk", power=1),
                DapmWidgetInfo(name="Headphone Jack", component="card", widget_type="hp", power=0),
                DapmWidgetInfo(name="Mic Jack", component="card", widget_type="mic", power=0),
                DapmWidgetInfo(name="Line In", component="card", widget_type="line", power=0),
                DapmWidgetInfo(name="Line Out", component="card", widget_type="line", power=0),
            ],
            dapm_edges=[
                DapmEdgeInfo(src_name="DAC1", src_comp="ehdaudio0D0", dst_name="Speaker", dst_comp="card", active=True),
                DapmEdgeInfo(src_name="DAC1", src_comp="ehdaudio0D0", dst_name="Headphone Jack", dst_comp="card"),
                DapmEdgeInfo(src_name="DAC1", src_comp="ehdaudio0D0", dst_name="Line Out", dst_comp="card"),
                DapmEdgeInfo(src_name="Mic Jack", src_comp="card", dst_name="ADC1", dst_comp="ehdaudio0D0"),
                DapmEdgeInfo(src_name="Line In", src_comp="card", dst_name="ADC1", dst_comp="ehdaudio0D0"),
            ],
            dapm_available=True,
        )
        vm = build_end_to_end_graph(snap)
        layout_end_to_end_graph(vm)
        pcms = [n for n in vm.nodes.values() if n.class_category == "PCM"]
        eps = [n for n in vm.nodes.values() if n.class_category == "Endpoint"]
        self.assertEqual(len(pcms), 3)
        self.assertEqual(len(eps), 5)
        self.assertEqual(len({round(n.x, 2) for n in pcms}), 1)
        self.assertEqual(len({round(n.x, 2) for n in eps}), 1)
        self.assertGreater(min(n.x for n in eps), max(n.x + n.width for n in pcms))
        for p in pcms:
            for port in p.in_ports + p.out_ports:
                self.assertEqual(round(port.rel_x, 2), round(p.width, 2))
        for ep in eps:
            for port in ep.in_ports + ep.out_ports:
                self.assertEqual(round(port.rel_x, 2), 0.0)

    def test_pcm_and_endpoint_columns_align_without_crossings(self) -> None:
        tplg = TplgTopology(
            pipelines={pid: TplgPipelineDesc(pipeline_id=pid, name=f"pipeline.{pid}") for pid in (0, 1, 10, 15, 20, 50)},
            pcms=[
                TplgPcmDesc(pcm_id=0, name="Jack Out", playback_stream_name="Jack Out", playback_host_name="host-copier.0.playback"),
                TplgPcmDesc(pcm_id=2, name="Speaker", playback_stream_name="Speaker", playback_host_name="host-copier.2.playback"),
                TplgPcmDesc(pcm_id=5, name="HDMI1", playback_stream_name="HDMI1", playback_host_name="host-copier.5.playback"),
                TplgPcmDesc(pcm_id=31, name="Deepbuffer", playback_stream_name="Deepbuffer", playback_host_name="host-copier.31.playback"),
                TplgPcmDesc(pcm_id=1, name="Jack In", capture_stream_name="Jack In", capture_host_name="host-copier.1.capture"),
            ],
            widgets=[
                TplgWidgetDesc(comp_id=1, pipeline_id=0, dapm_type=SND_SOC_TPLG_DAPM_AIF_IN, name="host-copier.0.playback", stream_name="Jack Out"),
                TplgWidgetDesc(comp_id=2, pipeline_id=15, dapm_type=SND_SOC_TPLG_DAPM_AIF_IN, name="host-copier.31.playback", stream_name="Deepbuffer"),
                TplgWidgetDesc(comp_id=3, pipeline_id=1, dapm_type=SND_SOC_TPLG_DAPM_MIXER, name="mixer.1.1"),
                TplgWidgetDesc(comp_id=4, pipeline_id=1, dapm_type=SND_SOC_TPLG_DAPM_DAI_IN, name="dai-copier.0"),
                TplgWidgetDesc(comp_id=5, pipeline_id=20, dapm_type=SND_SOC_TPLG_DAPM_AIF_IN, name="host-copier.2.playback", stream_name="Speaker"),
                TplgWidgetDesc(comp_id=6, pipeline_id=20, dapm_type=SND_SOC_TPLG_DAPM_DAI_IN, name="dai-copier.2"),
                TplgWidgetDesc(comp_id=7, pipeline_id=50, dapm_type=SND_SOC_TPLG_DAPM_AIF_IN, name="host-copier.5.playback", stream_name="HDMI1"),
                TplgWidgetDesc(comp_id=8, pipeline_id=50, dapm_type=SND_SOC_TPLG_DAPM_DAI_IN, name="dai-copier.5"),
                TplgWidgetDesc(comp_id=9, pipeline_id=10, dapm_type=SND_SOC_TPLG_DAPM_AIF_OUT, name="host-copier.1.capture", stream_name="Jack In"),
                TplgWidgetDesc(comp_id=10, pipeline_id=10, dapm_type=SND_SOC_TPLG_DAPM_DAI_OUT, name="dai-copier.1"),
            ],
            routes=[
                TplgRouteDesc(source_name="host-copier.0.playback", sink_name="mixer.1.1"),
                TplgRouteDesc(source_name="host-copier.31.playback", sink_name="mixer.1.1"),
                TplgRouteDesc(source_name="mixer.1.1", sink_name="dai-copier.0"),
                TplgRouteDesc(source_name="host-copier.2.playback", sink_name="dai-copier.2"),
                TplgRouteDesc(source_name="host-copier.5.playback", sink_name="dai-copier.5"),
                TplgRouteDesc(source_name="dai-copier.1", sink_name="host-copier.1.capture"),
            ],
        )
        snap = MachineAudioSnapshot(
            target_label="test-align",
            card=SoundCardInfo(card_id=0, id="sofsdw", driver="sof-soundwire", name="sof-soundwire", longname="wcl", components=""),
            pcms=[
                PcmDeviceInfo(card_id=0, device_id=0, direction="playback", id="Jack Out", name="Jack Out"),
                PcmDeviceInfo(card_id=0, device_id=2, direction="playback", id="Speaker", name="Speaker"),
                PcmDeviceInfo(card_id=0, device_id=5, direction="playback", id="HDMI1", name="HDMI1"),
                PcmDeviceInfo(card_id=0, device_id=31, direction="playback", id="Deepbuffer", name="Deepbuffer"),
                PcmDeviceInfo(card_id=0, device_id=1, direction="capture", id="Jack In", name="Jack In"),
            ],
            tplg=tplg,
            tplg_available=True,
            dapm_widgets=[
                DapmWidgetInfo(name="rt722 HP", component="sdw0", widget_type="hp"),
                DapmWidgetInfo(name="rt722 SPK", component="sdw0", widget_type="spk"),
                DapmWidgetInfo(name="rt722 MIC2", component="sdw0", widget_type="mic"),
                DapmWidgetInfo(name="Headphone", component="card", widget_type="hp"),
                DapmWidgetInfo(name="Speaker", component="card", widget_type="spk"),
                DapmWidgetInfo(name="HDMI Out", component="ehdaudio0D2", widget_type="output"),
                DapmWidgetInfo(name="Headset Mic", component="card", widget_type="mic"),
            ],
            dapm_edges=[
                DapmEdgeInfo(src_name="dai-copier.0", src_comp="0000:00:1f.3", dst_name="rt722 HP", dst_comp="sdw0"),
                DapmEdgeInfo(src_name="rt722 HP", src_comp="sdw0", dst_name="Headphone", dst_comp="card"),
                DapmEdgeInfo(src_name="dai-copier.2", src_comp="0000:00:1f.3", dst_name="rt722 SPK", dst_comp="sdw0"),
                DapmEdgeInfo(src_name="rt722 SPK", src_comp="sdw0", dst_name="Speaker", dst_comp="card"),
                DapmEdgeInfo(src_name="dai-copier.5", src_comp="0000:00:1f.3", dst_name="HDMI Out", dst_comp="ehdaudio0D2"),
                DapmEdgeInfo(src_name="Headset Mic", src_comp="card", dst_name="rt722 MIC2", dst_comp="sdw0"),
                DapmEdgeInfo(src_name="rt722 MIC2", src_comp="sdw0", dst_name="dai-copier.1", dst_comp="0000:00:1f.3"),
            ],
            dapm_available=True,
        )
        vm = build_end_to_end_graph(snap)
        layout_end_to_end_graph(vm)
        # Codec pins feeding card transducers must be demoted to Codec, not Endpoint
        self.assertEqual(vm.nodes["dapm:sdw0:rt722 HP"].class_category, "Codec")
        self.assertEqual(vm.nodes["dapm:sdw0:rt722 SPK"].class_category, "Codec")
        self.assertEqual(vm.nodes["dapm:sdw0:rt722 MIC2"].class_category, "Codec")
        self.assertEqual(vm.nodes["dapm:card:Headphone"].class_category, "Endpoint")
        self.assertEqual(vm.nodes["dapm:card:Speaker"].class_category, "Endpoint")
        self.assertEqual(vm.nodes["dapm:card:Headset Mic"].class_category, "Endpoint")
        # Playback Deepbuffer (PCM31) shares mixer.1.1 with PCM0, so it must stay adjacent above Speaker (PCM2)
        self.assertLess(vm.nodes["pcm:playback:31"].y, vm.nodes["pcm:playback:2"].y)
        self.assertLess(vm.nodes["pcm:playback:2"].y, vm.nodes["pcm:playback:5"].y)
        # All playback endpoints precede capture Headset Mic vertically
        self.assertLess(vm.nodes["dapm:card:Headphone"].y, vm.nodes["dapm:card:Speaker"].y)
        self.assertLess(vm.nodes["dapm:card:Speaker"].y, vm.nodes["dapm:card:Headset Mic"].y)

    def test_live_probe_and_incremental_graph_propagation(self) -> None:
        snap = MachineAudioSnapshot(
            target_label="test-live",
            card=SoundCardInfo(card_id=0, id="sofsdw", driver="sof-soundwire", name="sof-soundwire", longname="wcl", components=""),
            pcms=[
                PcmDeviceInfo(card_id=0, device_id=0, direction="playback", id="Jack Out", name="Jack Out"),
                PcmDeviceInfo(card_id=0, device_id=2, direction="playback", id="Speaker", name="Speaker"),
            ],
            dapm_widgets=[
                DapmWidgetInfo(name="pipeline.0", component="0000:00:1f.3", widget_type="scheduler", power=0),
                DapmWidgetInfo(name="Jack Out", component="0000:00:1f.3", widget_type="aif_in", power=0),
                DapmWidgetInfo(name="Speaker", component="0000:00:1f.3", widget_type="aif_in", power=0),
                DapmWidgetInfo(name="rt722 HP", component="sdw0", widget_type="hp", power=0),
                DapmWidgetInfo(name="rt722 SPK", component="sdw0", widget_type="spk", power=0),
                DapmWidgetInfo(name="Headphone", component="card", widget_type="hp", power=0),
                DapmWidgetInfo(name="Speaker", component="card", widget_type="spk", power=0),
            ],
            dapm_edges=[
                DapmEdgeInfo(src_name="Jack Out", src_comp="0000:00:1f.3", dst_name="rt722 HP", dst_comp="sdw0"),
                DapmEdgeInfo(src_name="rt722 HP", src_comp="sdw0", dst_name="Headphone", dst_comp="card"),
                DapmEdgeInfo(src_name="Speaker", src_comp="0000:00:1f.3", dst_name="rt722 SPK", dst_comp="sdw0"),
                DapmEdgeInfo(src_name="rt722 SPK", src_comp="sdw0", dst_name="Speaker", dst_comp="card"),
            ],
            hda_codecs=[
                HdaCodecInfo(
                    address=2,
                    name="Intel HDMI",
                    nodes=[
                        HdaCodecNodeInfo(nid=0x03, wtype="Audio Output", power="D3", converter_stream=0),
                        HdaCodecNodeInfo(
                            nid=0x05,
                            wtype="Pin Complex",
                            pin_default="[Jack] Digital Out at Int HDMI",
                            pin_ctls="0x00:",
                            power="D3",
                            connections=[0x03],
                            active_conn=0x03,
                        ),
                    ],
                )
            ],
            dapm_available=True,
        )
        vm = build_end_to_end_graph(snap)
        self.assertFalse(vm.nodes["pcm:playback:2"].stream_active)
        self.assertFalse(vm.nodes["dapm:card:Speaker"].stream_active)

        probe_active = """
===PCMS===
@@PCM:pcm2p:sub0:status@@
state: RUNNING
hw_ptr      : 1024
appl_ptr    : 2048
delay       : 1024
@@PCM:pcm2p:sub0:hw_params@@
access: RW_INTERLEAVED
format: S32_LE
channels: 2
rate: 48000 (48000/1)
period_size: 480
buffer_size: 1920
===DAPM_PWR===
@@W:sdw0::rt722 SPK|rt722 SPK: On  in 1 out 0| stream Speaker Playback active
@@W:card::Speaker|Speaker: On  in 1 out 0|
===CODECS_PWR===
@@CODEC:codec#2@@
Codec: Intel HDMI
Address: 2
Node 0x03 [Audio Output] wcaps 0x6611: 8-Channels Digital
  Converter: stream=1, channel=0
  Power: setting=D0 actual=D0
Node 0x05 [Pin Complex] wcaps 0x40778d: Pin Digital
  Pin-ctls: 0x40: OUT
  Power: setting=D0 actual=D0
  Connection: 1
     0x03*
===AMIXER===
numid=1,iface=MIXER,name='Master Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=87,step=0
  : values=64
"""
        live = parse_live_audio_probe(probe_active, card_id=0)
        self.assertIn((2, "playback"), live.pcm_statuses)
        self.assertTrue(live.pcm_statuses[(2, "playback")].is_running)
        self.assertEqual(live.pcm_statuses[(2, "playback")].active_rate, 48000)
        self.assertEqual(live.dapm_states[("rt722 SPK", "sdw0")], (1, True))
        self.assertEqual(live.hda_states[("ehdaudio0D2", 0x03)], ("D0", 1, "", None))
        self.assertEqual(live.hda_states[("ehdaudio0D2", 0x05)], ("D0", 0, "0x40: OUT", 0x03))

        changed = apply_live_audio_state(snap, vm, live)
        self.assertTrue(changed)
        self.assertTrue(vm.nodes["pcm:playback:2"].stream_active)
        self.assertTrue(vm.nodes["dapm:sdw0:rt722 SPK"].stream_active)
        self.assertTrue(vm.nodes["dapm:card:Speaker"].stream_active)
        self.assertTrue(vm.nodes["hda:ehdaudio0D2:0x03"].stream_active)
        self.assertTrue(vm.nodes["hda:ehdaudio0D2:0x05"].powered)
        self.assertFalse(vm.nodes["pcm:playback:0"].stream_active)
        self.assertFalse(vm.nodes["dapm:card:Headphone"].stream_active)
        self.assertIn("48kHz 2ch S32_LE", vm.nodes["pcm:playback:2"].out_fmt_badge)

        # Applying identical idle probe twice: first clears active, second reports no change
        live_idle = parse_live_audio_probe(
            "===PCMS===\n===DAPM_PWR===\n@@W:sdw0::rt722 SPK|rt722 SPK: Off  in 0 out 0|\n@@W:card::Speaker|Speaker: Off  in 0 out 0|\n"
            "===CODECS_PWR===\n@@CODEC:codec#2@@\nCodec: Intel HDMI\nAddress: 2\nNode 0x03 [Audio Output]\n  Converter: stream=0, channel=0\n  Power: setting=D3 actual=D3\nNode 0x05 [Pin Complex]\n  Pin-ctls: 0x00:\n  Power: setting=D3 actual=D3\n"
            "===AMIXER===\n",
            card_id=0,
        )
        self.assertTrue(apply_live_audio_state(snap, vm, live_idle))
        self.assertFalse(vm.nodes["pcm:playback:2"].stream_active)
        self.assertFalse(vm.nodes["dapm:card:Speaker"].stream_active)
        self.assertFalse(vm.nodes["hda:ehdaudio0D2:0x03"].stream_active)
        self.assertFalse(vm.nodes["hda:ehdaudio0D2:0x05"].powered)
        self.assertFalse(apply_live_audio_state(snap, vm, live_idle))

    def test_tplg_multi_link_and_bounds_safety(self) -> None:
        def make_hdr(hdr_type: int, payload: bytes, count: int = 1) -> bytes:
            return struct.pack("<9I", SND_SOC_TPLG_MAGIC, 5, 0, hdr_type, 36, 0, len(payload), 0, count) + payload

        # Build 2 DAI_LINK structs in one block (200 bytes each with 0 priv_size at offset 196)
        link_elems = []
        for idx, name in enumerate((b"LinkA", b"LinkB")):
            buf = bytearray(200)
            struct.pack_into("<II", buf, 0, 200, idx)
            buf[8:8 + len(name)] = name
            buf[52:59] = b"Stream" + bytes([ord("0") + idx])
            struct.pack_into("<I", buf, 196, 0)
            link_elems.append(bytes(buf))
        # Also include a PCM element whose pcm_priv_size deliberately overflows block_end
        bad_pcm = bytearray(912)
        bad_pcm[4:9] = b"BadPM"
        struct.pack_into("<I", bad_pcm, 908, 999999)
        tplg = parse_tplg_bytes(
            make_hdr(SND_SOC_TPLG_TYPE_DAI_LINK, b"".join(link_elems), count=2)
            + make_hdr(SND_SOC_TPLG_TYPE_PCM, bytes(bad_pcm), count=1)
        )
        self.assertEqual([lk.name for lk in tplg.links], ["LinkA", "LinkB"])
        self.assertEqual(tplg.pcms, [])

    def test_ssh_transport_cmd_hardening(self) -> None:
        cmd = SshTransport("-oProxyCommand=bad")._base_ssh_cmd()
        self.assertIn("--", cmd)
        self.assertEqual(cmd[-2:], ["--", "-oProxyCommand=bad"])
        ctl_opt = next(c for c in cmd if c.startswith("ControlPath="))
        self.assertFalse(ctl_opt.startswith("ControlPath=/tmp/"))
        self.assertTrue(ctl_opt.endswith("/ssh-%C"))

    def test_edge_texture_key_distinguishes_equal_length_traces(self) -> None:
        from gi.repository import Gdk, Gtk

        Gtk.init_check()
        if Gdk.Display.get_default() is None:
            self.skipTest("No GDK display available for GTK4 widget instantiation")

        snap = MachineAudioSnapshot(
            target_label="trace-key",
            card=SoundCardInfo(card_id=0, id="c0", driver="sof", name="c0", longname="c0", components=""),
            pcms=[
                PcmDeviceInfo(card_id=0, device_id=0, direction="playback", id="P0", name="P0"),
                PcmDeviceInfo(card_id=0, device_id=1, direction="playback", id="P1", name="P1"),
            ],
            dapm_widgets=[
                DapmWidgetInfo(name="DAC1", component="card", widget_type="dac", power=1),
                DapmWidgetInfo(name="DAC2", component="card", widget_type="dac", power=0),
                DapmWidgetInfo(name="Speaker", component="card", widget_type="spk", power=1),
                DapmWidgetInfo(name="Headphones", component="card", widget_type="hp", power=0),
            ],
            dapm_edges=[
                DapmEdgeInfo(src_name="DAC1", src_comp="card", dst_name="Speaker", dst_comp="card", active=True),
                DapmEdgeInfo(src_name="DAC2", src_comp="card", dst_name="Headphones", dst_comp="card", active=False),
            ],
            dapm_available=True,
        )
        vm = build_end_to_end_graph(snap)
        layout_end_to_end_graph(vm)
        canvas = UcmGraphCanvas()
        canvas.set_view_model(vm, auto_fit=False)
        edge_ids = [e.id for e in vm.edges]
        self.assertEqual(len(edge_ids), 2)
        vm.has_active_trace = True
        vm.highlighted_edge_ids = {edge_ids[0]}
        vm.highlighted_node_ids = {"dapm:card:DAC1", "dapm:card:Speaker"}
        canvas._ensure_edge_texture(vm)
        key1 = canvas._edge_tex_key
        vm.highlighted_edge_ids = {edge_ids[1]}
        vm.highlighted_node_ids = {"dapm:card:DAC2", "dapm:card:Headphones"}
        canvas._ensure_edge_texture(vm)
        key2 = canvas._edge_tex_key
        self.assertNotEqual(key1, key2)

    def test_audio_io_sine_vu_and_mock_streaming(self) -> None:
        import subprocess
        import threading
        import wave

        # 1. Verify S16_LE & S32_LE sine wave generation, phase continuity, and VU levels
        for fmt in ("S16_LE", "S32_LE"):
            chunk1, phase1 = generate_sine_chunk(0.0, 2400, 48000, 2, fmt, 1000.0, -12.0)
            chunk2, _phase2 = generate_sine_chunk(phase1, 2400, 48000, 2, fmt, 1000.0, -12.0)
            lv1 = analyze_pcm_chunk(chunk1 + chunk2, fmt, 2)
            self.assertEqual(len(lv1), 2)
            for rms_db, peak_db, clipped in lv1:
                self.assertAlmostEqual(peak_db, -12.0, delta=0.3)
                self.assertAlmostEqual(rms_db, -15.01, delta=0.3)
                self.assertFalse(clipped)

        # Verify full-scale clipping detection and silent floor
        clip_chunk, _ = generate_sine_chunk(0.0, 1024, 48000, 2, "S16_LE", 1000.0, 0.0)
        clip_lv = analyze_pcm_chunk(clip_chunk, "S16_LE", 2)
        self.assertTrue(all(c for _, _, c in clip_lv))

        sil_chunk, _ = generate_sine_chunk(0.0, 512, 48000, 2, "S16_LE", 1000.0, -96.0)
        sil_lv = analyze_pcm_chunk(sil_chunk, "S16_LE", 2)
        for rms_db, peak_db, clipped in sil_lv:
            self.assertLessEqual(rms_db, -90.0)
            self.assertLessEqual(peak_db, -90.0)
            self.assertFalse(clipped)

        # 2. Mock Transport exercising PcmAudioSession playback and capture threads + WAV output
        class _MockStreamTransport(LocalTransport):
            def popen(self, command, stdin=None, stdout=None, stderr=None):
                if "aplay" in command:
                    py = "import sys; sys.stdin.buffer.read()"
                else:
                    py = (
                        "import math, struct, sys; "
                        "buf = b''.join(struct.pack('<hh', int(10000*math.sin(2*math.pi*440*i/48000)), "
                        "int(10000*math.sin(2*math.pi*440*i/48000))) for i in range(4800)); "
                        "sys.stdout.buffer.write(buf); sys.stdout.buffer.flush()"
                    )
                return subprocess.Popen([sys.executable, "-c", py], stdin=stdin, stdout=stdout, stderr=stderr)

        tr = _MockStreamTransport()
        pb_done = threading.Event()
        pb_res = {}
        pb_cfg = PcmAudioConfig(
            direction="playback", card_id=0, device_id=2, rate=48000, channels=2,
            fmt="S16_LE", freq_hz=440.0, gain_db=-12.0, duration_s=0.12,
        )
        pb = PcmAudioSession(
            tr, pb_cfg, on_finished=lambda ok, msg: (pb_res.update(ok=ok, msg=msg), pb_done.set())
        )
        pb.set_playback_params(freq_hz=880.0, gain_db=-6.0)
        self.assertTrue(pb_done.wait(timeout=5.0))
        pb.wait(timeout=2.0)
        self.assertTrue(pb_res.get("ok"), pb_res)
        vu_pb = pb.snapshot()
        self.assertFalse(vu_pb.active)
        self.assertGreater(vu_pb.frames_processed, 0)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_path = tf.name
        try:
            cap_done = threading.Event()
            cap_res = {}
            cap_cfg = PcmAudioConfig(
                direction="capture", card_id=0, device_id=1, rate=48000, channels=2,
                fmt="S16_LE", capture_path=wav_path, duration_s=0.10,
            )
            cap = PcmAudioSession(
                tr, cap_cfg, on_finished=lambda ok, msg: (cap_res.update(ok=ok, msg=msg), cap_done.set())
            )
            self.assertTrue(cap_done.wait(timeout=5.0))
            cap.wait(timeout=2.0)
            self.assertTrue(cap_res.get("ok"), cap_res)
            with wave.open(wav_path, "rb") as wf:
                self.assertEqual(wf.getnchannels(), 2)
                self.assertEqual(wf.getframerate(), 48000)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertGreater(wf.getnframes(), 0)
        finally:
            if os.path.exists(wav_path):
                os.unlink(wav_path)


if __name__ == "__main__":
    unittest.main()
