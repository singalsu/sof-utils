# SPDX-License-Identifier: BSD-3-Clause
"""Right-hand inspector for UCM Devices/Sequences, Audio Graph Nodes, Live Kcontrols, and PCM I/O."""

from __future__ import annotations
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from .audio_io import (
    SUPPORTED_CHANNELS,
    SUPPORTED_FORMATS,
    SUPPORTED_RATES,
    VU_FLOOR_DB,
    PcmAudioConfig,
    VuMeterSnapshot,
)
from .sof_blob import cset_tlv_blob_ref, is_plottable_bytes_kcontrol
from .model import (
    GraphNode,
    KcontrolInfo,
    UcmProfile,
    UcmSectionDevice,
    UcmSequenceCmd,
    UcmVerb,
)


class VuMeterWidget(Gtk.DrawingArea):
    """Multi-channel Cairo VU meter displaying RMS, Peak, Peak-Hold, and CLIP indicators."""

    def __init__(self) -> None:
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(False)
        self._channels: int = 2
        self._rms: List[float] = [-96.0, -96.0]
        self._peak: List[float] = [-96.0, -96.0]
        self._hold: List[float] = [-96.0, -96.0]
        self._clip_ts: List[float] = [0.0, 0.0]
        self._last_draw_ts: float = time.monotonic()
        self._active: bool = False
        self._update_height()
        self.set_draw_func(self._on_draw)

    def _update_height(self) -> None:
        ch = max(1, min(8, self._channels))
        self.set_content_height(24 + ch * 19)

    def _ensure_len(self, n: int) -> None:
        n = max(1, min(8, n))
        if n != self._channels:
            self._channels = n
            self._rms = [-96.0] * n
            self._peak = [-96.0] * n
            self._hold = [-96.0] * n
            self._clip_ts = [0.0] * n
            self._update_height()

    def set_vu_snapshot(self, snap: Optional[VuMeterSnapshot], idle_channels: int = 2) -> bool:
        """Update meter from snapshot or smoothly decay when idle. Returns True while still decaying."""
        now = time.monotonic()
        dt = max(0.005, min(0.25, now - self._last_draw_ts))
        self._last_draw_ts = now

        if snap is not None and snap.channels:
            self._ensure_len(len(snap.channels))
            self._active = snap.active
            for idx in range(self._channels):
                cm = snap.channels[idx]
                if snap.active:
                    # Smooth fall for RMS while keeping instant attack
                    if cm.rms_dbfs >= self._rms[idx]:
                        self._rms[idx] = cm.rms_dbfs
                    else:
                        self._rms[idx] = max(cm.rms_dbfs, self._rms[idx] - dt * 42.0)
                    if cm.peak_dbfs >= self._peak[idx]:
                        self._peak[idx] = cm.peak_dbfs
                    else:
                        self._peak[idx] = max(cm.peak_dbfs, self._peak[idx] - dt * 48.0)
                    self._hold[idx] = max(cm.peak_hold_dbfs, self._peak[idx])
                    if cm.clipped:
                        self._clip_ts[idx] = now
                else:
                    self._rms[idx] = max(-96.0, self._rms[idx] - dt * 48.0)
                    self._peak[idx] = max(-96.0, self._peak[idx] - dt * 52.0)
                    self._hold[idx] = max(-96.0, self._hold[idx] - dt * 28.0)
        else:
            self._active = False
            self._ensure_len(idle_channels)
            for idx in range(self._channels):
                self._rms[idx] = max(-96.0, self._rms[idx] - dt * 48.0)
                self._peak[idx] = max(-96.0, self._peak[idx] - dt * 52.0)
                self._hold[idx] = max(-96.0, self._hold[idx] - dt * 28.0)

        self.queue_draw()
        still_visible = any(
            max(self._rms[i], self._peak[i], self._hold[i]) > VU_FLOOR_DB
            for i in range(self._channels)
        )
        return self._active or still_visible

    def reset_idle(self, channels: int = 2) -> None:
        self._active = False
        self._ensure_len(channels)
        for i in range(self._channels):
            self._rms[i] = -96.0
            self._peak[i] = -96.0
            self._hold[i] = -96.0
            self._clip_ts[i] = 0.0
        self.queue_draw()

    @staticmethod
    def _db_to_frac(db: float) -> float:
        if db <= VU_FLOOR_DB:
            return 0.0
        if db >= 0.0:
            return 1.0
        return (db - VU_FLOOR_DB) / (-VU_FLOOR_DB)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        w = float(max(120, width))
        h = float(max(36, height))

        # Background frame
        cr.set_source_rgb(0.094, 0.094, 0.094)
        cr.rectangle(0.0, 0.0, w, h)
        cr.fill()
        cr.set_source_rgb(0.25, 0.25, 0.25)
        cr.set_line_width(1.0)
        cr.rectangle(0.5, 0.5, w - 1.0, h - 1.0)
        cr.stroke()

        left_pad = 30.0
        right_pad = 54.0
        bar_w = max(40.0, w - left_pad - right_pad)
        header_h = 16.0

        # Scale ticks across -60..0 dBFS
        cr.select_font_face("Monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(8.5)
        for tick_db in (-60, -48, -36, -24, -12, -6, -3, 0):
            tx = left_pad + self._db_to_frac(float(tick_db)) * bar_w
            cr.set_source_rgba(0.67, 0.67, 0.67, 0.35)
            cr.move_to(tx, header_h - 3.0)
            cr.line_to(tx, h - 4.0)
            cr.stroke()
            lbl = f"{tick_db}"
            ext = cr.text_extents(lbl)
            lx = min(left_pad + bar_w - ext.width * 0.5, max(left_pad, tx - ext.width * 0.5))
            cr.set_source_rgb(0.69, 0.69, 0.69)
            cr.move_to(lx, 10.5)
            cr.show_text(lbl)

        n_segs = 30
        seg_gap = 1.5
        seg_w = max(1.5, (bar_w - (n_segs - 1) * seg_gap) / float(n_segs))
        now = time.monotonic()

        for ch in range(self._channels):
            ry = header_h + 4.0 + ch * 19.0
            rh = 13.0
            if self._channels == 1:
                ch_lbl = "M"
            elif self._channels == 2:
                ch_lbl = "L" if ch == 0 else "R"
            else:
                ch_lbl = f"C{ch}"

            cr.set_font_size(9.5)
            cr.set_source_rgb(0.83, 0.83, 0.83)
            cr.move_to(6.0, ry + rh - 2.5)
            cr.show_text(ch_lbl)

            rms_frac = self._db_to_frac(self._rms[ch])
            peak_frac = self._db_to_frac(self._peak[ch])
            hold_frac = self._db_to_frac(self._hold[ch])

            for s in range(n_segs):
                s_frac = (s + 0.5) / float(n_segs)
                sx = left_pad + s * (seg_w + seg_gap)
                seg_db = VU_FLOOR_DB + s_frac * (-VU_FLOOR_DB)
                if seg_db >= -3.0:
                    r, g, b = 0.95, 0.28, 0.28
                elif seg_db >= -12.0:
                    r, g, b = 0.96, 0.74, 0.18
                else:
                    r, g, b = 0.18, 0.86, 0.48

                lit_rms = s_frac <= rms_frac and rms_frac > 0.001
                lit_peak = (not lit_rms) and abs(s_frac - peak_frac) <= (0.6 / float(n_segs)) and peak_frac > 0.001
                if lit_rms:
                    cr.set_source_rgb(r, g, b)
                elif lit_peak:
                    cr.set_source_rgba(r, g, b, 0.85)
                else:
                    cr.set_source_rgba(r, g, b, 0.14)
                cr.rectangle(sx, ry, seg_w, rh)
                cr.fill()

            # Peak hold marker
            if hold_frac > 0.01:
                hx = left_pad + hold_frac * bar_w
                cr.set_source_rgb(0.98, 0.96, 0.70)
                cr.rectangle(max(left_pad, hx - 1.0), ry - 1.0, 2.0, rh + 2.0)
                cr.fill()

            # dBFS numeric or CLIP badge on right
            clipped = (now - self._clip_ts[ch]) < 1.5
            cr.set_font_size(8.8)
            if clipped:
                cr.set_source_rgb(0.92, 0.22, 0.22)
                cr.rectangle(w - right_pad + 6.0, ry, 42.0, rh)
                cr.fill()
                cr.set_source_rgb(1.0, 1.0, 1.0)
                cr.move_to(w - right_pad + 13.0, ry + rh - 2.5)
                cr.show_text("CLIP")
            else:
                show_db = max(self._rms[ch], self._peak[ch])
                txt = "-inf" if show_db <= VU_FLOOR_DB + 0.2 else f"{show_db:+.1f}"
                cr.set_source_rgb(0.81, 0.81, 0.81)
                cr.move_to(w - right_pad + 6.0, ry + rh - 2.5)
                cr.show_text(txt)


class RightUcmInspector(Gtk.Box):
    """Context-sensitive inspector for UCM2 Sections, Graph Nodes, Live Kcontrols, and PCM I/O."""

    def __init__(
        self,
        on_ucm_edited: Optional[Callable[[], None]] = None,
        on_kcontrol_set: Optional[Callable[[KcontrolInfo, str], None]] = None,
        on_start_pcm_audio: Optional[Callable[[PcmAudioConfig], None]] = None,
        on_stop_pcm_audio: Optional[Callable[[], None]] = None,
        on_update_playback_params: Optional[Callable[[float, float], None]] = None,
        on_focus_node: Optional[Callable[[str], None]] = None,
        on_plot_blob_kcontrol: Optional[Callable[[KcontrolInfo], None]] = None,
        on_plot_blob_file: Optional[Callable[[str, str], None]] = None,
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_size_request(280, -1)
        self.set_margin_start(4)
        self.set_margin_end(6)
        self.set_margin_top(6)
        self.set_margin_bottom(6)

        self.on_ucm_edited = on_ucm_edited
        self.on_kcontrol_set = on_kcontrol_set
        self.on_start_pcm_audio = on_start_pcm_audio
        self.on_stop_pcm_audio = on_stop_pcm_audio
        self.on_update_playback_params = on_update_playback_params
        self.on_focus_node = on_focus_node
        self.on_plot_blob_kcontrol = on_plot_blob_kcontrol
        self.on_plot_blob_file = on_plot_blob_file

        self.profile: Optional[UcmProfile] = None
        self.active_verb_name: str = ""
        self.active_ucm_kind: str = ""      # "boot" | "verb" | "device" | "modifier"
        self.active_ucm_key: str = ""
        self.selected_node: Optional[GraphNode] = None

        self._active_stream_node_id: Optional[str] = None
        self._active_stream_desc: str = ""
        self._pcm_ui_prefs: Dict[str, Dict[str, Any]] = {}
        self._pcm_panel_node_id: Optional[str] = None
        self._pcm_action_btn: Optional[Gtk.Button] = None
        self._pcm_status_lbl: Optional[Gtk.Label] = None
        self._pcm_direction: str = "playback"
        self._pcm_default_ch: int = 2

        # Header Card
        hdr_frame = Gtk.Frame()
        hdr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        hdr_box.set_margin_start(8)
        hdr_box.set_margin_end(8)
        hdr_box.set_margin_top(6)
        hdr_box.set_margin_bottom(6)

        self.title_lbl = Gtk.Label(label="Inspector", xalign=0.0)
        self.title_lbl.add_css_class("heading")
        self.title_lbl.set_wrap(True)
        hdr_box.append(self.title_lbl)

        self.sub_lbl = Gtk.Label(label="Select a UCM Device or Graph Node", xalign=0.0)
        self.sub_lbl.set_wrap(True)
        hdr_box.append(self.sub_lbl)
        hdr_frame.set_child(hdr_box)
        self.append(hdr_frame)

        # Compact banner shown if an audio stream is active on another PCM node
        self.active_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.active_banner.set_margin_start(4)
        self.active_banner.set_margin_end(4)
        self.active_banner.set_visible(False)
        self.active_banner_lbl = Gtk.Label(label="", xalign=0.0)
        self.active_banner_lbl.set_hexpand(True)
        self.active_banner_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.active_banner.append(self.active_banner_lbl)
        focus_btn = Gtk.Button(label="Show")
        focus_btn.add_css_class("flat")
        focus_btn.connect("clicked", self._on_banner_focus_clicked)
        self.active_banner.append(focus_btn)
        stop_btn = Gtk.Button(label="Stop")
        stop_btn.add_css_class("destructive-action")
        stop_btn.connect("clicked", lambda _b: self.on_stop_pcm_audio() if self.on_stop_pcm_audio else None)
        self.active_banner.append(stop_btn)
        self.append(self.active_banner)

        # Notebook: Tab 0 = UCM Section Editor, Tab 1 = Graph Node / Kcontrol Details
        self.notebook = Gtk.Notebook()
        self.notebook.set_scrollable(True)
        self.notebook.set_vexpand(True)
        self.notebook.set_hexpand(True)

        # -----------------------------------------------------------------
        # Tab 0: UCM Section Editor (Values + Enable/Disable Sequences)
        # -----------------------------------------------------------------
        ucm_scroll = Gtk.ScrolledWindow()
        ucm_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        ucm_scroll.set_propagate_natural_width(False)
        ucm_scroll.set_vexpand(True)
        self.ucm_editor_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.ucm_editor_box.set_margin_start(6)
        self.ucm_editor_box.set_margin_end(6)
        self.ucm_editor_box.set_margin_top(6)
        self.ucm_editor_box.set_margin_bottom(6)
        ucm_scroll.set_child(self.ucm_editor_box)
        self.notebook.append_page(ucm_scroll, Gtk.Label(label="UCM Editor"))

        # -----------------------------------------------------------------
        # Tab 1: Graph Node, Live Kcontrol & PCM Audio Test / VU Meter
        # -----------------------------------------------------------------
        self.node_store = Gtk.TreeStore.new([str, str])
        self.node_tree = Gtk.TreeView.new_with_model(self.node_store)
        c0 = Gtk.TreeViewColumn("Property", Gtk.CellRendererText(), text=0)
        c0.set_resizable(True)
        c1 = Gtk.TreeViewColumn("Value", Gtk.CellRendererText(), text=1)
        c1.set_resizable(True)
        self.node_tree.append_column(c0)
        self.node_tree.append_column(c1)

        node_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        node_scroll = Gtk.ScrolledWindow()
        node_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        node_scroll.set_propagate_natural_width(False)
        node_scroll.set_min_content_height(130)
        node_scroll.set_vexpand(True)
        node_scroll.set_child(self.node_tree)
        node_box.append(node_scroll)

        self.live_kctl_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.live_kctl_box.set_margin_start(6)
        self.live_kctl_box.set_margin_end(6)
        self.live_kctl_box.set_margin_bottom(6)
        node_box.append(self.live_kctl_box)

        # Dedicated persistent PCM audio box (preserved across live-monitor row refreshes)
        self.pcm_audio_frame = Gtk.Frame()
        self.pcm_audio_frame.set_margin_start(6)
        self.pcm_audio_frame.set_margin_end(6)
        self.pcm_audio_frame.set_margin_bottom(6)
        self.pcm_audio_frame.set_visible(False)
        self.pcm_audio_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.pcm_audio_box.set_margin_start(8)
        self.pcm_audio_box.set_margin_end(8)
        self.pcm_audio_box.set_margin_top(6)
        self.pcm_audio_box.set_margin_bottom(8)
        self.pcm_audio_frame.set_child(self.pcm_audio_box)
        node_box.append(self.pcm_audio_frame)

        self.vu_meter = VuMeterWidget()

        self.notebook.append_page(node_box, Gtk.Label(label="Node / Kctl"))
        self.append(self.notebook)

    def _on_banner_focus_clicked(self, _btn: Gtk.Button) -> None:
        if self._active_stream_node_id and self.on_focus_node:
            self.on_focus_node(self._active_stream_node_id)

    def show_ucm_target(
        self,
        profile: Optional[UcmProfile],
        kind: str,
        verb_name: str,
        key: str,
    ) -> None:
        self.profile = profile
        self.active_ucm_kind = kind
        self.active_verb_name = verb_name
        self.active_ucm_key = key
        self._rebuild_ucm_editor()
        self.notebook.set_current_page(0)

    def show_graph_node(self, node: Optional[GraphNode]) -> None:
        self.selected_node = node
        self._rebuild_node_inspector(rebuild_pcm=True)
        if node is not None:
            self.notebook.set_current_page(1)

    def refresh_live_selection(self) -> None:
        if self.selected_node is not None and self.notebook.get_current_page() == 1:
            self._rebuild_node_inspector(rebuild_pcm=False)

    def set_audio_session_state(
        self,
        active_node_id: Optional[str],
        desc: str,
        status_text: str,
        vu: Optional[VuMeterSnapshot],
    ) -> bool:
        """Update PCM audio button, banner, status text, and live VU meter. Returns True if decaying."""
        self._active_stream_node_id = active_node_id
        self._active_stream_desc = desc

        sel_id = self.selected_node.id if self.selected_node else None
        banner_on = bool(active_node_id) and sel_id != active_node_id
        self.active_banner.set_visible(banner_on)
        if banner_on:
            self.active_banner_lbl.set_text(desc or f"Active: {active_node_id}")

        self._sync_pcm_action_button()
        if self._pcm_status_lbl is not None and (active_node_id == sel_id or active_node_id is None):
            self._pcm_status_lbl.set_text(status_text)

        if vu is not None and vu.node_id == sel_id:
            return self.vu_meter.set_vu_snapshot(vu, idle_channels=self._pcm_default_ch)
        return self.vu_meter.set_vu_snapshot(None, idle_channels=self._pcm_default_ch)

    def _sync_pcm_action_button(self) -> None:
        btn = self._pcm_action_btn
        if btn is None:
            return
        sel_id = self.selected_node.id if self.selected_node else None
        is_this_active = bool(self._active_stream_node_id and self._active_stream_node_id == sel_id)
        if is_this_active:
            btn.set_label("■ Stop Capture" if self._pcm_direction == "capture" else "■ Stop Playback")
            btn.remove_css_class("suggested-action")
            btn.add_css_class("destructive-action")
        else:
            btn.set_label("● Capture to WAV" if self._pcm_direction == "capture" else "▶ Play Sine Wave")
            btn.remove_css_class("destructive-action")
            btn.add_css_class("suggested-action")

    def build_config_for_pcm_node(self, node: GraphNode) -> Optional[PcmAudioConfig]:
        """Build a PcmAudioConfig from saved/current UI settings for the given PCM node."""
        if not node.pcm_info:
            return None
        p = node.pcm_info
        prefs = self._pcm_prefs_for_node(node)
        return PcmAudioConfig(
            direction=p.direction,
            card_id=p.card_id,
            device_id=p.device_id,
            use_plughw=bool(prefs["use_plughw"]),
            rate=int(prefs["rate"]),
            channels=int(prefs["channels"]),
            fmt=str(prefs["fmt"]),
            freq_hz=float(prefs["freq_hz"]),
            gain_db=float(prefs["gain_db"]),
            capture_path=str(prefs["capture_path"]),
            duration_s=float(prefs["duration_s"]),
        )

    def _pcm_prefs_for_node(self, node: GraphNode) -> Dict[str, Any]:
        p = node.pcm_info
        assert p is not None
        if node.id not in self._pcm_ui_prefs:
            def_rate = p.rates[0] if p.rates and p.rates[0] in SUPPORTED_RATES else 48000
            def_ch = p.channels_min if p.channels_min in SUPPORTED_CHANNELS else 2
            def_fmt = p.formats[0] if p.formats and p.formats[0] in SUPPORTED_FORMATS else "S16_LE"
            self._pcm_ui_prefs[node.id] = {
                "use_plughw": True,
                "rate": def_rate,
                "channels": def_ch,
                "fmt": def_fmt,
                "freq_hz": 440.0,
                "gain_db": -12.0,
                "capture_path": os.path.expanduser(f"~/sof-ucm-card{p.card_id}-pcm{p.device_id}.wav"),
                "duration_s": 0.0,
            }
        return self._pcm_ui_prefs[node.id]

    def _clear_box(self, box: Gtk.Box) -> None:
        ch = box.get_first_child()
        while ch is not None:
            nxt = ch.get_next_sibling()
            box.remove(ch)
            ch = nxt

    def _rebuild_ucm_editor(self) -> None:
        self._clear_box(self.ucm_editor_box)
        if not self.profile:
            return

        if self.active_ucm_kind == "boot":
            self.title_lbl.set_text("Card BootSequence")
            self.sub_lbl.set_text(self.profile.master_rel_path or "Master config")
            self._build_seq_section("BootSequence", self.profile.boot_seq)
            return

        verb = self.profile.verbs.get(self.active_verb_name)
        if not verb:
            return

        if self.active_ucm_kind == "verb":
            self.title_lbl.set_text(f"SectionVerb: {verb.name}")
            self.sub_lbl.set_text(verb.file_path or "")
            self._build_kv_section("Verb Values", verb.values, ["TQ", "PlaybackPriority", "CapturePriority"])
            self._build_seq_section("Verb EnableSequence", verb.enable_seq)
            self._build_seq_section("Verb DisableSequence", verb.disable_seq)
            return

        if self.active_ucm_kind == "device":
            dev = verb.devices.get(self.active_ucm_key)
            if not dev:
                return
            self.title_lbl.set_text(f"SectionDevice: {dev.name}")
            self.sub_lbl.set_text(dev.comment or dev.source_file or "")
            self._build_comment_and_conflicts(verb, dev)
            self._build_kv_section(
                "Device Values",
                dev.values,
                [
                    "PlaybackPCM", "CapturePCM",
                    "PlaybackPriority", "CapturePriority",
                    "PlaybackChannels", "CaptureChannels",
                    "PlaybackVolume", "PlaybackSwitch", "PlaybackMixerElem",
                    "CaptureVolume", "CaptureSwitch", "CaptureMixerElem",
                    "JackControl", "JackHWMixer",
                ],
            )
            self._build_seq_section("EnableSequence", dev.enable_seq)
            self._build_seq_section("DisableSequence", dev.disable_seq)

    def _build_comment_and_conflicts(self, verb: UcmVerb, dev: UcmSectionDevice) -> None:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.append(Gtk.Label(label="Comment:"))
        centry = Gtk.Entry()
        centry.set_hexpand(True)
        centry.set_text(dev.comment)

        def _commit_comment(_e: Gtk.Entry) -> None:
            dev.comment = centry.get_text().strip()
            if self.on_ucm_edited:
                self.on_ucm_edited()

        centry.connect("activate", _commit_comment)
        row.append(centry)
        set_b = Gtk.Button(label="Set")
        set_b.connect("clicked", lambda _b: _commit_comment(centry))
        row.append(set_b)
        self.ucm_editor_box.append(row)

        # ConflictingDevice editor
        conf_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        conf_row.append(Gtk.Label(label="Conflicts:"))
        conf_entry = Gtk.Entry()
        conf_entry.set_hexpand(True)
        conf_entry.set_placeholder_text("Comma-separated device names")
        conf_entry.set_text(", ".join(dev.conflicting_devices))

        def _commit_conf(_w: object) -> None:
            dev.conflicting_devices = [x.strip() for x in conf_entry.get_text().split(",") if x.strip()]
            if self.on_ucm_edited:
                self.on_ucm_edited()

        conf_entry.connect("activate", _commit_conf)
        conf_row.append(conf_entry)
        cb_btn = Gtk.Button(label="Set")
        cb_btn.connect("clicked", _commit_conf)
        conf_row.append(cb_btn)
        self.ucm_editor_box.append(conf_row)

    def _build_kv_section(self, title: str, values: dict, common_keys: list[str]) -> None:
        hdr = Gtk.Label(label=title, xalign=0.0)
        hdr.add_css_class("heading")
        self.ucm_editor_box.append(hdr)

        for k in list(values.keys()):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            klbl = Gtk.Label(label=k, xalign=0.0)
            klbl.set_size_request(125, -1)
            row.append(klbl)

            vent = Gtk.Entry()
            vent.set_hexpand(True)
            vent.set_text(str(values[k]))

            def _apply(_w: object, key: str = k, entry: Gtk.Entry = vent) -> None:
                values[key] = entry.get_text().strip()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

            vent.connect("activate", _apply)
            row.append(vent)

            del_b = Gtk.Button(label="✕")
            del_b.add_css_class("flat")

            def _del(_b: Gtk.Button, key: str = k) -> None:
                values.pop(key, None)
                self._rebuild_ucm_editor()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

            del_b.connect("clicked", _del)
            row.append(del_b)
            self.ucm_editor_box.append(row)

        # Quick add key=value row
        add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        k_combo = Gtk.ComboBoxText.new_with_entry()
        for ck in common_keys:
            k_combo.append_text(ck)
        k_combo.set_size_request(110, -1)
        if k_combo.get_child():
            k_combo.get_child().set_width_chars(8)
        add_row.append(k_combo)

        v_ent = Gtk.Entry()
        v_ent.set_placeholder_text("Value…")
        v_ent.set_width_chars(8)
        v_ent.set_hexpand(True)
        add_row.append(v_ent)

        add_b = Gtk.Button(label="+")

        def _add(_b: Gtk.Button) -> None:
            nk = (k_combo.get_active_text() or "").strip()
            nv = v_ent.get_text().strip()
            if nk:
                values[nk] = nv
                self._rebuild_ucm_editor()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

        add_b.connect("clicked", _add)
        add_row.append(add_b)
        self.ucm_editor_box.append(add_row)

    def _build_seq_section(self, title: str, seq: list[UcmSequenceCmd]) -> None:
        hdr = Gtk.Label(label=f"{title} ({len(seq)})", xalign=0.0)
        hdr.add_css_class("heading")
        self.ucm_editor_box.append(hdr)

        for idx, cmd in enumerate(seq):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            c_ent = Gtk.Entry()
            c_ent.set_text(cmd.cmd)
            c_ent.set_width_chars(8)
            row.append(c_ent)

            a_ent = Gtk.Entry()
            a_ent.set_text(cmd.arg)
            a_ent.set_hexpand(True)
            row.append(a_ent)

            def _save(_w: object, i: int = idx, ce: Gtk.Entry = c_ent, ae: Gtk.Entry = a_ent) -> None:
                seq[i].cmd = ce.get_text().strip() or "cset"
                seq[i].arg = ae.get_text().strip()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

            a_ent.connect("activate", _save)
            c_ent.connect("activate", _save)

            blob_ref = cset_tlv_blob_ref(cmd.cmd, cmd.arg)
            if blob_ref and self.on_plot_blob_file:
                plot_b = Gtk.Button(label="Plot")
                plot_b.add_css_class("flat")
                plot_b.set_tooltip_text(f"Decode and plot the blob {blob_ref[1]}")

                def _plot(_b: Gtk.Button, ce: Gtk.Entry = c_ent, ae: Gtk.Entry = a_ent) -> None:
                    # The entries as shown, also if an edit is not saved yet
                    ref = cset_tlv_blob_ref(ce.get_text().strip(), ae.get_text().strip())
                    if ref is None:
                        ae.add_css_class("error")
                        return
                    ae.remove_css_class("error")
                    if self.on_plot_blob_file:
                        self.on_plot_blob_file(ref[1], ref[0])

                plot_b.connect("clicked", _plot)
                row.append(plot_b)

            del_b = Gtk.Button(label="✕")
            del_b.add_css_class("flat")

            def _del(_b: Gtk.Button, i: int = idx) -> None:
                seq.pop(i)
                self._rebuild_ucm_editor()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

            del_b.connect("clicked", _del)
            row.append(del_b)
            self.ucm_editor_box.append(row)

        add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        new_cmd = Gtk.ComboBoxText.new_with_entry()
        for opt in ("cset", "cset-tlv", "disdevall", "exec", "msleep"):
            new_cmd.append_text(opt)
        new_cmd.set_active(0)
        if new_cmd.get_child():
            new_cmd.get_child().set_width_chars(6)
        add_row.append(new_cmd)

        new_arg = Gtk.Entry()
        new_arg.set_placeholder_text("name='Control Name' on")
        new_arg.set_width_chars(10)
        new_arg.set_hexpand(True)
        add_row.append(new_arg)

        add_btn = Gtk.Button(label="+ Step")

        def _add_step(_b: Gtk.Button) -> None:
            c = (new_cmd.get_active_text() or "cset").strip()
            a = new_arg.get_text().strip()
            if c:
                seq.append(UcmSequenceCmd(cmd=c, arg=a))
                self._rebuild_ucm_editor()
                if self.on_ucm_edited:
                    self.on_ucm_edited()

        add_btn.connect("clicked", _add_step)
        add_row.append(add_btn)
        self.ucm_editor_box.append(add_row)

    def _rebuild_node_inspector(self, rebuild_pcm: bool = True) -> None:
        self.node_store.clear()
        self._clear_box(self.live_kctl_box)
        node = self.selected_node
        if not node:
            self.pcm_audio_frame.set_visible(False)
            self._pcm_panel_node_id = None
            return

        self.title_lbl.set_text(node.title)
        self.sub_lbl.set_text(node.subtitle)

        self.node_store.append(None, ["Node ID", node.id])
        self.node_store.append(None, ["Category", f"{node.class_category} ({node.category})"])
        self.node_store.append(None, ["Direction", node.direction])
        live_lbl = "LIVE (Active Stream)" if node.stream_active else ("Powered" if node.powered else "Idle")
        self.node_store.append(None, ["Live State", live_lbl])
        if node.component:
            self.node_store.append(None, ["Component", node.component])
        if node.pipeline_id is not None:
            self.node_store.append(None, ["Pipeline ID", str(node.pipeline_id)])
        if node.in_fmt_badge:
            self.node_store.append(None, ["Input Format", node.in_fmt_badge])
        if node.out_fmt_badge:
            self.node_store.append(None, ["Output Format", node.out_fmt_badge])
        if node.ucm_badges:
            self.node_store.append(None, ["UCM Claims", ", ".join(node.ucm_badges)])
        if node.diag_message:
            self.node_store.append(None, ["Diagnostic", node.diag_message])

        if node.pcm_info:
            p = node.pcm_info
            self.node_store.append(None, ["ALSA Device", p.alsa_dev])
            self.node_store.append(None, ["UCM Ref", p.ucm_pcm_ref])
            self.node_store.append(None, ["State", p.state_str])
            if p.formats:
                self.node_store.append(None, ["Formats", " ".join(p.formats)])
            if p.rates:
                self.node_store.append(None, ["Rates", " ".join(str(r) for r in p.rates)])

        if node.dapm_widget:
            dw = node.dapm_widget
            self.node_store.append(None, ["DAPM Power", "On" if dw.power > 0 else "Off"])
            self.node_store.append(None, ["DAPM Type", dw.widget_type])
            if dw.stream_name:
                self.node_store.append(None, ["Stream", f"{dw.stream_name} ({'active' if dw.stream_active else 'inactive'})"])

        if node.tplg_widget:
            tw = node.tplg_widget
            self.node_store.append(None, ["Domain / Core", f"{tw.proc_domain} / Core {tw.core_id}"])
            if tw.uuid_hex:
                self.node_store.append(None, ["UUID", tw.uuid_hex])

        if node.kcontrol:
            k = node.kcontrol
            self.node_store.append(None, ["Kcontrol numid", str(k.numid)])
            self.node_store.append(None, ["Interface", k.iface])
            self.node_store.append(None, ["Type", f"{k.ctl_type} (count={k.count})"])
            self.node_store.append(None, ["Range", f"[{k.min_val} .. {k.max_val}] step={k.step}"])
            if k.tlv_str:
                self.node_store.append(None, ["TLV Scale", k.tlv_str])
            self.node_store.append(None, ["Current Value", k.formatted_value()])

            if is_plottable_bytes_kcontrol(k) and self.on_plot_blob_kcontrol:
                plot_btn = Gtk.Button(label="Decode & Plot Blob")
                plot_btn.set_tooltip_text("Read the blob with sof-ctl and plot the EQ responses, DRC curve, multiband DRC bands or TDFB beam patterns")
                plot_btn.connect("clicked", lambda _b: self.on_plot_blob_kcontrol(k))
                self.live_kctl_box.append(plot_btn)

            if k.writable and self.on_kcontrol_set:
                lbl = Gtk.Label(label="Live Kcontrol Adjust:", xalign=0.0)
                lbl.add_css_class("heading")
                self.live_kctl_box.append(lbl)
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                ent = Gtk.Entry()
                ent.set_hexpand(True)
                ent.set_text(k.formatted_value())
                row.append(ent)
                btn = Gtk.Button(label="Apply Live")
                btn.connect("clicked", lambda _b: self.on_kcontrol_set(k, ent.get_text().strip()))
                row.append(btn)
                self.live_kctl_box.append(row)

        if node.class_category == "PCM" and node.pcm_info is not None:
            if rebuild_pcm or self._pcm_panel_node_id != node.id:
                self._rebuild_pcm_audio_panel(node)
        else:
            self.pcm_audio_frame.set_visible(False)
            self._pcm_panel_node_id = None

        banner_on = bool(self._active_stream_node_id) and node.id != self._active_stream_node_id
        self.active_banner.set_visible(banner_on)

    def _rebuild_pcm_audio_panel(self, node: GraphNode) -> None:
        self._clear_box(self.pcm_audio_box)
        self._pcm_panel_node_id = node.id
        p = node.pcm_info
        if p is None:
            self.pcm_audio_frame.set_visible(False)
            return

        self.pcm_audio_frame.set_visible(True)
        self._pcm_direction = p.direction
        prefs = self._pcm_prefs_for_node(node)
        self._pcm_default_ch = int(prefs["channels"])

        hdr = Gtk.Label(
            label="PCM Sine Wave Playback & VU" if p.direction == "playback" else "PCM WAV Capture & VU",
            xalign=0.0,
        )
        hdr.add_css_class("heading")
        self.pcm_audio_box.append(hdr)

        if p.is_compress:
            warn = Gtk.Label(
                label="Compressed offload stream — standard ALSA aplay/arecord PCM I/O unavailable.",
                xalign=0.0,
            )
            warn.set_wrap(True)
            self.pcm_audio_box.append(warn)
            self._pcm_action_btn = None
            self._pcm_status_lbl = None
            return

        # Row 1: Device mode (plughw vs hw) + Format
        r1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        r1.append(Gtk.Label(label="Dev:"))
        dev_combo = Gtk.ComboBoxText()
        dev_combo.append_text(f"plughw:{p.card_id},{p.device_id} (Auto)")
        dev_combo.append_text(f"hw:{p.card_id},{p.device_id} (Raw)")
        dev_combo.set_active(0 if prefs["use_plughw"] else 1)
        dev_combo.set_hexpand(True)
        dev_combo.connect("changed", lambda c: prefs.__setitem__("use_plughw", c.get_active() == 0))
        r1.append(dev_combo)

        r1.append(Gtk.Label(label="Fmt:"))
        fmt_combo = Gtk.ComboBoxText()
        for f_idx, f_name in enumerate(SUPPORTED_FORMATS):
            fmt_combo.append_text(f_name)
            if f_name == prefs["fmt"]:
                fmt_combo.set_active(f_idx)
        if fmt_combo.get_active() < 0:
            fmt_combo.set_active(0)
        fmt_combo.connect(
            "changed",
            lambda c: prefs.__setitem__("fmt", c.get_active_text() or "S16_LE"),
        )
        r1.append(fmt_combo)
        self.pcm_audio_box.append(r1)

        # Row 2: Sample Rate + Channels
        r2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        r2.append(Gtk.Label(label="Rate:"))
        rate_combo = Gtk.ComboBoxText()
        for r_idx, rate_val in enumerate(SUPPORTED_RATES):
            rate_combo.append_text(str(rate_val))
            if rate_val == int(prefs["rate"]):
                rate_combo.set_active(r_idx)
        if rate_combo.get_active() < 0:
            rate_combo.set_active(0)
        rate_combo.set_hexpand(True)
        rate_combo.connect(
            "changed",
            lambda c: prefs.__setitem__("rate", int(c.get_active_text() or 48000)),
        )
        r2.append(rate_combo)

        r2.append(Gtk.Label(label="Ch:"))
        ch_combo = Gtk.ComboBoxText()
        for c_idx, ch_val in enumerate(SUPPORTED_CHANNELS):
            ch_combo.append_text(f"{ch_val} ch")
            if ch_val == int(prefs["channels"]):
                ch_combo.set_active(c_idx)
        if ch_combo.get_active() < 0:
            ch_combo.set_active(1)

        def _on_ch_changed(c: Gtk.ComboBoxText) -> None:
            txt = (c.get_active_text() or "2 ch").split()[0]
            ch_num = int(txt)
            prefs["channels"] = ch_num
            self._pcm_default_ch = ch_num
            if self._active_stream_node_id != node.id:
                self.vu_meter.reset_idle(ch_num)

        ch_combo.connect("changed", _on_ch_changed)
        r2.append(ch_combo)
        self.pcm_audio_box.append(r2)

        if p.direction == "playback":
            # Frequency Slider
            freq_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            freq_row.append(Gtk.Label(label="Sine:"))
            freq_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 80.0, 2000.0, 10.0)
            freq_scale.set_draw_value(False)
            freq_scale.set_hexpand(True)
            freq_scale.set_value(float(prefs["freq_hz"]))
            freq_val_lbl = Gtk.Label(label=f"{int(prefs['freq_hz'])} Hz", xalign=1.0)
            freq_val_lbl.set_width_chars(7)

            def _on_freq_changed(sc: Gtk.Scale) -> None:
                fv = float(sc.get_value())
                prefs["freq_hz"] = fv
                freq_val_lbl.set_text(f"{int(round(fv))} Hz")
                if self._active_stream_node_id == node.id and self.on_update_playback_params:
                    self.on_update_playback_params(fv, float(prefs["gain_db"]))

            freq_scale.connect("value-changed", _on_freq_changed)
            freq_row.append(freq_scale)
            freq_row.append(freq_val_lbl)
            self.pcm_audio_box.append(freq_row)

            # Gain Slider
            gain_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            gain_row.append(Gtk.Label(label="Level:"))
            gain_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, -60.0, 0.0, 1.0)
            gain_scale.set_draw_value(False)
            gain_scale.set_hexpand(True)
            gain_scale.set_value(float(prefs["gain_db"]))
            gain_val_lbl = Gtk.Label(label=f"{int(prefs['gain_db'])} dB", xalign=1.0)
            gain_val_lbl.set_width_chars(7)

            def _on_gain_changed(sc: Gtk.Scale) -> None:
                gv = float(sc.get_value())
                prefs["gain_db"] = gv
                gain_val_lbl.set_text(f"{int(round(gv))} dB")
                if self._active_stream_node_id == node.id and self.on_update_playback_params:
                    self.on_update_playback_params(float(prefs["freq_hz"]), gv)

            gain_scale.connect("value-changed", _on_gain_changed)
            gain_row.append(gain_scale)
            gain_row.append(gain_val_lbl)
            self.pcm_audio_box.append(gain_row)
        else:
            # Capture Output File + Browse
            f_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            f_row.append(Gtk.Label(label="WAV:"))
            path_ent = Gtk.Entry()
            path_ent.set_hexpand(True)
            path_ent.set_text(str(prefs["capture_path"]))
            path_ent.connect("changed", lambda e: prefs.__setitem__("capture_path", e.get_text()))
            f_row.append(path_ent)

            browse_btn = Gtk.Button(label="Browse…")

            def _on_browse(_b: Gtk.Button) -> None:
                dlg = Gtk.FileDialog()
                dlg.set_title("Save Captured Audio (.wav)")
                cur = (path_ent.get_text() or "").strip()
                if cur:
                    dlg.set_initial_name(os.path.basename(cur) or "capture.wav")
                root = self.get_root()
                parent_win = root if isinstance(root, Gtk.Window) else None

                def _done(d: Gtk.FileDialog, res: object) -> None:
                    try:
                        chosen = d.save_finish(res)
                    except Exception:
                        return
                    if chosen and chosen.get_path():
                        p_str = chosen.get_path()
                        if p_str and not p_str.lower().endswith(".wav"):
                            p_str = f"{p_str}.wav"
                        if p_str:
                            path_ent.set_text(p_str)
                            prefs["capture_path"] = p_str

                dlg.save(parent_win, None, _done)

            browse_btn.connect("clicked", _on_browse)
            f_row.append(browse_btn)
            self.pcm_audio_box.append(f_row)

            # Duration row
            dur_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            dur_row.append(Gtk.Label(label="Length:"))
            dur_combo = Gtk.ComboBoxText()
            dur_opts = [(0.0, "Continuous"), (5.0, "5 s"), (10.0, "10 s"), (30.0, "30 s")]
            for d_idx, (d_sec, d_lbl) in enumerate(dur_opts):
                dur_combo.append_text(d_lbl)
                if abs(float(prefs["duration_s"]) - d_sec) < 0.1:
                    dur_combo.set_active(d_idx)
            if dur_combo.get_active() < 0:
                dur_combo.set_active(0)
            dur_combo.set_hexpand(True)

            def _on_dur_changed(c: Gtk.ComboBoxText) -> None:
                idx = c.get_active()
                if 0 <= idx < len(dur_opts):
                    prefs["duration_s"] = dur_opts[idx][0]

            dur_combo.connect("changed", _on_dur_changed)
            dur_row.append(dur_combo)
            self.pcm_audio_box.append(dur_row)

        # Primary Start/Stop Action Button
        act_btn = Gtk.Button(label="▶ Play Sine Wave")
        self._pcm_action_btn = act_btn

        def _on_action_clicked(_b: Gtk.Button) -> None:
            if self._active_stream_node_id == node.id:
                if self.on_stop_pcm_audio:
                    self.on_stop_pcm_audio()
            else:
                cfg = self.build_config_for_pcm_node(node)
                if cfg and self.on_start_pcm_audio:
                    self.on_start_pcm_audio(cfg)

        act_btn.connect("clicked", _on_action_clicked)
        self.pcm_audio_box.append(act_btn)

        status_lbl = Gtk.Label(label="Idle", xalign=0.0)
        status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._pcm_status_lbl = status_lbl
        self.pcm_audio_box.append(status_lbl)

        # Live VU Meter (re-attach cleanly across node switches)
        old_parent = self.vu_meter.get_parent()
        if old_parent is not None and isinstance(old_parent, Gtk.Box):
            old_parent.remove(self.vu_meter)
        self.pcm_audio_box.append(self.vu_meter)
        if self._active_stream_node_id != node.id:
            self.vu_meter.reset_idle(self._pcm_default_ch)

        self._sync_pcm_action_button()
