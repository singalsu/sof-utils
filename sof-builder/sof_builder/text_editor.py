# SPDX-License-Identifier: BSD-3-Clause
"""Colorized ALSA Topology2 (.conf) Text Editor with live syntax highlighting and Diagram sync."""

from __future__ import annotations
import re
from typing import Callable, List, Optional, Tuple

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo

from .gtk_util import scrollable_row


# Pre-compiled regex patterns for ALSA Topology2 (.conf) syntax colorization
RE_BRACE = re.compile(r"[\{\}\[\]]")
RE_NUMBER = re.compile(
    r"\b(?:0x[0-9A-Fa-f]+|[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){7,15}|-?\d+(?:\.\d+)?)\b"
)
RE_KEYWORD = re.compile(
    r"\b(?:Class|Object|DefineAttribute|Define|IncludeByKey|SubTreeCopy|CombineArrays|"
    r"attributes|constraints|tree|source|sink|index|direction|instance|type|uuid|value|"
    r"token_ref|name|rate|channels|formats|rates)\b"
)
RE_CATEGORY = re.compile(
    r"\b(?:Widget|Pipeline|Control|Dai|PCM|Base|VendorToken|route|mixer|bytes|enum|"
    r"input_audio_format|output_audio_format|hw_config|fe_dai|pcm_caps|tlv|scale|ops|"
    r"data|manifest|virtual)\b"
)
RE_DIRECTIVE = re.compile(
    r"(?:!(?:constructor|mandatory|immutable|deprecated|valid_values|tuple_values|route)\b|\bunique\b)"
)
RE_VARIABLE = re.compile(r"\$(?:\{[A-Za-z0-9_]+\}|[A-Za-z0-9_]+)")
RE_INCLUDE = re.compile(r"<[^>\n]+>")
RE_STRING = re.compile(r'"[^"\n]*"|\'[^\'\n]*\'')
RE_COMMENT = re.compile(r"/\*[\s\S]*?\*/|#[^\n]*")
RE_DOXY = re.compile(r"##[^\n]*")

SYNTAX_TAG_NAMES = (
    "syn_brace",
    "syn_number",
    "syn_keyword",
    "syn_category",
    "syn_directive",
    "syn_variable",
    "syn_include",
    "syn_string",
    "syn_comment",
    "syn_doxy",
)

MIN_FONT_SIZE_PT = 8
MAX_FONT_SIZE_PT = 36
DEFAULT_FONT_FAMILY = "Monospace"
DEFAULT_FONT_SIZE_PT = 11

_OPEN_TO_CLOSE = {"{": "}", "[": "]", '"': '"', "'": "'"}
_CLOSE_CHARS = {"}", "]", '"', "'"}
_BRACKET_OPEN_TO_CLOSE = {"{": "}", "[": "]"}
_BRACKET_CLOSE_TO_OPEN = {"}": "{", "]": "["}


def list_monospace_font_families() -> List[str]:
    """Return sorted usable monospace font families available on the system."""
    families = ["Monospace"]
    excluded = {"Noto Color Emoji", "Noto Sans SignWriting"}
    try:
        font_map = PangoCairo.font_map_get_default()
        found = sorted(
            {
                fam.get_name()
                for fam in font_map.list_families()
                if fam.is_monospace() and fam.get_name() not in excluded and fam.get_name() != "Monospace"
            }
        )
        families.extend(found)
    except Exception:
        pass
    return families


def check_alsaconf_syntax_balance(text: str) -> Tuple[bool, Optional[int], str]:
    """Quick structural syntax check for balanced braces/brackets and quotes.

    Returns:
        (is_valid, error_line_1based, message)
    """
    stack: list[Tuple[str, int]] = []
    pairs = {"{": "}", "[": "]"}
    closing = {"}": "{", "]": "["}

    in_squote = False
    in_dquote = False
    in_comment = False
    line_no = 1

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            in_comment = False
            in_squote = False
            in_dquote = False
            i += 1
            continue
        if in_comment:
            i += 1
            continue
        if not in_squote and not in_dquote:
            if ch == "#":
                in_comment = True
                i += 1
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                end_c = text.find("*/", i + 2)
                if end_c == -1:
                    return (False, line_no, "Unclosed block comment '/*'")
                line_no += text[i : end_c + 2].count("\n")
                i = end_c + 2
                continue

        if ch == "'" and not in_dquote:
            in_squote = not in_squote
            i += 1
            continue
        if ch == '"' and not in_squote:
            in_dquote = not in_dquote
            i += 1
            continue

        if not in_squote and not in_dquote:
            if ch in pairs:
                stack.append((ch, line_no))
            elif ch in closing:
                if not stack:
                    return (False, line_no, f"Unexpected closing '{ch}' on line {line_no}")
                top_ch, top_ln = stack.pop()
                if top_ch != closing[ch]:
                    return (
                        False,
                        line_no,
                        f"Mismatched '{ch}' on line {line_no} (opened '{top_ch}' on line {top_ln})",
                    )
        i += 1

    if stack:
        top_ch, top_ln = stack[-1]
        return (False, top_ln, f"Unclosed '{top_ch}' opened on line {top_ln}")
    return (True, None, "Valid Topology2 (.conf) syntax")


def _find_matching_bracket_offset(text: str, pos: int) -> Optional[Tuple[int, Optional[int]]]:
    """If cursor is adjacent to '{', '}', '[', or ']', return `(brace_pos, match_pos_or_None)`."""
    n = len(text)
    if n == 0:
        return None
    target_idx = -1
    if 0 <= pos < n and (text[pos] in _BRACKET_OPEN_TO_CLOSE or text[pos] in _BRACKET_CLOSE_TO_OPEN):
        target_idx = pos
    elif pos - 1 >= 0 and (
        text[pos - 1] in _BRACKET_OPEN_TO_CLOSE or text[pos - 1] in _BRACKET_CLOSE_TO_OPEN
    ):
        target_idx = pos - 1
    if target_idx < 0:
        return None

    ch = text[target_idx]
    if ch in _BRACKET_OPEN_TO_CLOSE:
        expected = _BRACKET_OPEN_TO_CLOSE[ch]
        depth = 0
        in_sq = False
        in_dq = False
        for i in range(target_idx, n):
            c = text[i]
            if c == "\n":
                in_sq = False
                in_dq = False
            elif c == "'" and not in_dq:
                in_sq = not in_sq
            elif c == '"' and not in_sq:
                in_dq = not in_dq
            elif not in_sq and not in_dq:
                if c == ch:
                    depth += 1
                elif c == expected:
                    depth -= 1
                    if depth == 0:
                        return (target_idx, i)
        return (target_idx, None)

    expected = _BRACKET_CLOSE_TO_OPEN[ch]
    depth = 0
    for i in range(target_idx, -1, -1):
        c = text[i]
        if c == ch:
            depth += 1
        elif c == expected:
            depth -= 1
            if depth == 0:
                return (target_idx, i)
    return (target_idx, None)


class TopologyTextEditor(Gtk.Box):
    """Colorized ALSA Topology2 (.conf) source editor widget with live Diagram synchronization."""

    def __init__(
        self,
        on_text_committed: Optional[Callable[[str], Tuple[bool, str]]] = None,
        on_edit_state_changed: Optional[Callable[[], None]] = None,
        on_font_changed: Optional[Callable[[str, int], None]] = None,
        font_family: str = DEFAULT_FONT_FAMILY,
        font_size_pt: int = DEFAULT_FONT_SIZE_PT,
    ):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_vexpand(True)
        self.set_hexpand(True)

        self.on_text_committed = on_text_committed
        self.on_edit_state_changed = on_edit_state_changed
        self.on_font_changed = on_font_changed

        self._suppress_change_signal: bool = False
        self._suppress_font_signal: bool = False
        self._highlight_timer_id: Optional[int] = None
        self._sync_timer_id: Optional[int] = None
        self.is_modified_in_text: bool = False
        self._last_synced_text: str = ""
        self._error_line: Optional[int] = None
        self._font_families: List[str] = list_monospace_font_families()
        self.font_family: str = (
            font_family if font_family in self._font_families else DEFAULT_FONT_FAMILY
        )
        self.font_size_pt: int = max(MIN_FONT_SIZE_PT, min(MAX_FONT_SIZE_PT, int(font_size_pt)))
        self._search_matches: List[Tuple[int, int]] = []
        self._current_match_idx: int = -1
        self._search_dirty: bool = False
        self._css_class_name = f"sof-code-editor-{id(self)}"
        self._font_css_provider = Gtk.CssProvider()
        self._gutter_digits: int = 2

        self._build_toolbar()
        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self._build_find_bar()
        self._build_goto_bar()
        self._build_editor_area()

        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._font_css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_USER,
            )
        self.connect("destroy", self._on_destroy)
        self._apply_font_css()

    def _build_toolbar(self) -> None:
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        toolbar.set_margin_start(8)
        toolbar.set_margin_end(8)
        toolbar.set_margin_top(4)
        toolbar.set_margin_bottom(4)

        self.file_lbl = Gtk.Label(label="Topology2 (.conf) Source", xalign=0.0)
        self.file_lbl.add_css_class("heading")
        self.file_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.file_lbl.set_hexpand(True)
        toolbar.append(self.file_lbl)

        # Font family + size selectors
        self.font_dropdown = Gtk.DropDown.new_from_strings(self._font_families)
        self.font_dropdown.set_size_request(135, -1)
        self.font_dropdown.set_tooltip_text("Editor font family")
        if self.font_family in self._font_families:
            self.font_dropdown.set_selected(self._font_families.index(self.font_family))
        self.font_dropdown.connect("notify::selected", self._on_font_dropdown_changed)
        toolbar.append(self.font_dropdown)

        self.font_size_spin = Gtk.SpinButton.new_with_range(
            MIN_FONT_SIZE_PT, MAX_FONT_SIZE_PT, 1
        )
        self.font_size_spin.set_digits(0)
        self.font_size_spin.set_value(self.font_size_pt)
        self.font_size_spin.set_width_chars(3)
        self.font_size_spin.set_tooltip_text("Font size in pt (Ctrl++ / Ctrl+- / Ctrl+0)")
        self.font_size_spin.connect("value-changed", self._on_font_size_spin_changed)
        toolbar.append(self.font_size_spin)

        self.wrap_btn = Gtk.ToggleButton(label="Wrap")
        self.wrap_btn.add_css_class("flat")
        self.wrap_btn.set_tooltip_text("Toggle word wrap")
        self.wrap_btn.connect("toggled", self._on_wrap_toggled)
        toolbar.append(self.wrap_btn)

        self.find_btn = Gtk.ToggleButton(label="Find")
        self.find_btn.add_css_class("flat")
        self.find_btn.set_tooltip_text("Find & Replace (Ctrl+F / Ctrl+H)")
        self.find_btn.connect("toggled", self._on_find_btn_toggled)
        toolbar.append(self.find_btn)

        self.status_lbl = Gtk.Label(label="✔ Synced with Diagram", xalign=1.0)
        self.status_lbl.add_css_class("monospace")
        self.status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        toolbar.append(self.status_lbl)

        self.cursor_lbl = Gtk.Label(label="Ln 1, Col 1", xalign=1.0)
        self.cursor_lbl.add_css_class("dim-label")
        self.cursor_lbl.add_css_class("monospace")
        toolbar.append(self.cursor_lbl)

        self.apply_btn = Gtk.Button(label="⟳ Apply to Diagram")
        self.apply_btn.set_tooltip_text(
            "Parse edited .conf text and update the visual graph diagram immediately (Shortcut: Ctrl+Enter)"
        )
        self.apply_btn.connect("clicked", lambda _b: self.commit_to_diagram())
        toolbar.append(self.apply_btn)

        self.append(scrollable_row(toolbar))

    def _build_find_bar(self) -> None:
        self.find_revealer = Gtk.Revealer()
        self.find_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.find_revealer.set_transition_duration(120)
        self.find_revealer.set_reveal_child(False)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        outer.set_margin_start(8)
        outer.set_margin_end(8)
        outer.set_margin_top(4)
        outer.set_margin_bottom(4)

        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.find_entry = Gtk.SearchEntry()
        self.find_entry.set_placeholder_text("Find… (Enter: Next, Shift+Enter: Prev, Esc: Close)")
        self.find_entry.set_hexpand(True)
        self.find_entry.connect("search-changed", self._on_find_criteria_changed)
        self.find_entry.connect("activate", lambda _e: self.find_next())
        f_key = Gtk.EventControllerKey.new()
        f_key.connect("key-pressed", self._on_find_entry_key_pressed)
        self.find_entry.add_controller(f_key)
        row1.append(self.find_entry)

        self.match_count_lbl = Gtk.Label(label="0 / 0")
        self.match_count_lbl.add_css_class("monospace")
        self.match_count_lbl.add_css_class("dim-label")
        self.match_count_lbl.set_width_chars(9)
        row1.append(self.match_count_lbl)

        prev_btn = Gtk.Button(label="↑")
        prev_btn.set_tooltip_text("Previous match (Shift+F3)")
        prev_btn.connect("clicked", lambda _b: self.find_prev())
        row1.append(prev_btn)

        next_btn = Gtk.Button(label="↓")
        next_btn.set_tooltip_text("Next match (F3)")
        next_btn.connect("clicked", lambda _b: self.find_next())
        row1.append(next_btn)

        self.case_btn = Gtk.ToggleButton(label="Aa")
        self.case_btn.add_css_class("flat")
        self.case_btn.set_tooltip_text("Match Case")
        self.case_btn.connect("toggled", self._on_find_criteria_changed)
        row1.append(self.case_btn)

        self.regex_btn = Gtk.ToggleButton(label=".*")
        self.regex_btn.add_css_class("flat")
        self.regex_btn.set_tooltip_text("Regular Expression")
        self.regex_btn.connect("toggled", self._on_find_criteria_changed)
        row1.append(self.regex_btn)

        self.replace_toggle_btn = Gtk.ToggleButton(label="Replace")
        self.replace_toggle_btn.add_css_class("flat")
        self.replace_toggle_btn.set_tooltip_text("Show/hide Replace controls (Ctrl+H)")
        self.replace_toggle_btn.connect(
            "toggled", lambda b: self.replace_row.set_visible(b.get_active())
        )
        row1.append(self.replace_toggle_btn)

        close_btn = Gtk.Button(label="✕")
        close_btn.add_css_class("flat")
        close_btn.set_tooltip_text("Close Find bar (Esc)")
        close_btn.connect("clicked", lambda _b: self.close_bars())
        row1.append(close_btn)
        outer.append(row1)

        self.replace_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.replace_row.set_visible(False)
        self.replace_entry = Gtk.Entry()
        self.replace_entry.set_placeholder_text("Replace with…")
        self.replace_entry.set_hexpand(True)
        self.replace_entry.connect("activate", lambda _e: self.replace_current())
        r_key = Gtk.EventControllerKey.new()
        r_key.connect("key-pressed", self._on_find_entry_key_pressed)
        self.replace_entry.add_controller(r_key)
        self.replace_row.append(self.replace_entry)

        rep_btn = Gtk.Button(label="Replace")
        rep_btn.connect("clicked", lambda _b: self.replace_current())
        self.replace_row.append(rep_btn)

        rep_all_btn = Gtk.Button(label="Replace All")
        rep_all_btn.connect("clicked", lambda _b: self.replace_all())
        self.replace_row.append(rep_all_btn)

        outer.append(self.replace_row)
        outer.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self.find_revealer.set_child(outer)
        self.append(self.find_revealer)

    def _build_goto_bar(self) -> None:
        self.goto_revealer = Gtk.Revealer()
        self.goto_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.goto_revealer.set_transition_duration(120)
        self.goto_revealer.set_reveal_child(False)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_margin_start(8)
        row.set_margin_end(8)
        row.set_margin_top(4)
        row.set_margin_bottom(4)

        row.append(Gtk.Label(label="Go to Line[:Col]:"))
        self.goto_entry = Gtk.Entry()
        self.goto_entry.set_placeholder_text("e.g. 42 or 42:10")
        self.goto_entry.set_width_chars(18)
        self.goto_entry.connect("activate", lambda _e: self._submit_goto_line())
        g_key = Gtk.EventControllerKey.new()
        g_key.connect("key-pressed", self._on_goto_entry_key_pressed)
        self.goto_entry.add_controller(g_key)
        row.append(self.goto_entry)

        go_btn = Gtk.Button(label="Go")
        go_btn.connect("clicked", lambda _b: self._submit_goto_line())
        row.append(go_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        row.append(spacer)

        close_btn = Gtk.Button(label="✕")
        close_btn.add_css_class("flat")
        close_btn.connect("clicked", lambda _b: self.close_bars())
        row.append(close_btn)

        outer.append(row)
        outer.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self.goto_revealer.set_child(outer)
        self.append(self.goto_revealer)

    def _build_editor_area(self) -> None:
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_vexpand(True)
        self.scroll.set_hexpand(True)
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        self.text_view = Gtk.TextView()
        self.text_view.set_monospace(True)
        self.text_view.set_editable(True)
        self.text_view.set_wrap_mode(Gtk.WrapMode.NONE)
        self.text_view.set_left_margin(10)
        self.text_view.set_right_margin(12)
        self.text_view.set_top_margin(6)
        self.text_view.set_bottom_margin(12)
        self.text_view.add_css_class(self._css_class_name)

        self.buffer = self.text_view.get_buffer()
        self.buffer.set_enable_undo(True)
        self._init_syntax_tags()

        # Left line-number gutter attached cleanly inside TextView
        self.gutter_area = Gtk.DrawingArea()
        self.gutter_area.set_content_width(44)
        self.gutter_area.set_draw_func(self._draw_gutter)
        self.text_view.set_gutter(Gtk.TextWindowType.LEFT, self.gutter_area)

        vadj = self.scroll.get_vadjustment()
        if vadj is not None:
            vadj.connect("value-changed", lambda *_: self.gutter_area.queue_draw())

        self.buffer.connect("changed", self._on_buffer_changed)
        self.buffer.connect("notify::cursor-position", self._on_cursor_moved)
        self.buffer.connect("notify::can-undo", lambda *_: self._notify_edit_state())
        self.buffer.connect("notify::can-redo", lambda *_: self._notify_edit_state())
        self.buffer.connect("mark-set", self._on_mark_set)

        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.text_view.add_controller(key_ctrl)

        scroll_ctrl = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll_ctrl.connect("scroll", self._on_ctrl_scroll_zoom)
        self.text_view.add_controller(scroll_ctrl)

        self.scroll.set_child(self.text_view)
        self.append(self.scroll)

    def _on_destroy(self, *_args: object) -> None:
        self._cancel_timers()
        display = Gdk.Display.get_default()
        if display is not None:
            try:
                Gtk.StyleContext.remove_provider_for_display(display, self._font_css_provider)
            except Exception:
                pass

    def _init_syntax_tags(self) -> None:
        table = self.buffer.get_tag_table()
        if table.lookup("syn_keyword") is not None:
            return

        t_cur = self.buffer.create_tag("syn_cur_line", background="#1f1f1f")
        t_cur.set_priority(0)

        self.buffer.create_tag("syn_brace", foreground="#ffd166", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("syn_number", foreground="#b5cea8")
        self.buffer.create_tag("syn_keyword", foreground="#569cd6", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("syn_category", foreground="#c586c0", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("syn_directive", foreground="#ff79c6", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("syn_variable", foreground="#7ec8ff", weight=Pango.Weight.BOLD)
        self.buffer.create_tag("syn_include", foreground="#ffb86c")
        self.buffer.create_tag("syn_string", foreground="#e6db74")
        self.buffer.create_tag("syn_comment", foreground="#6a9955", style=Pango.Style.ITALIC)
        self.buffer.create_tag("syn_doxy", foreground="#4ec9b0", style=Pango.Style.ITALIC)

        self.buffer.create_tag("syn_search_match", background="#4a3d14")
        self.buffer.create_tag("syn_search_current", background="#85580f", foreground="#fef08a")
        self.buffer.create_tag(
            "syn_brace_match",
            background="#1e3a5f",
            foreground="#7dd3fc",
            weight=Pango.Weight.BOLD,
        )
        self.buffer.create_tag(
            "syn_brace_mismatch",
            background="#5c1d24",
            foreground="#fca5a5",
            weight=Pango.Weight.BOLD,
        )
        self.buffer.create_tag(
            "syn_error_line",
            background="#421c22",
            underline=Pango.Underline.ERROR,
        )

    # ------------------------------------------------------------------
    # Font & View Settings
    # ------------------------------------------------------------------
    def _apply_font_css(self) -> None:
        escaped_fam = self.font_family.replace("\\", "\\\\").replace('"', '\\"')
        css = (
            f"textview.{self._css_class_name}, textview.{self._css_class_name} text {{\n"
            f"    font-family: \"{escaped_fam}\", monospace;\n"
            f"    font-size: {self.font_size_pt}pt;\n"
            f"}}\n"
        )
        self._font_css_provider.load_from_string(css)
        self._update_gutter_width()
        self.gutter_area.queue_draw()

    def set_font(self, font_family: Optional[str] = None, font_size_pt: Optional[int] = None, notify: bool = True) -> None:
        """Update editor font family and/or point size, refreshing CSS and gutter."""
        changed = False
        self._suppress_font_signal = True
        try:
            if font_family is not None:
                cand = font_family if font_family in self._font_families else DEFAULT_FONT_FAMILY
                if cand != self.font_family:
                    self.font_family = cand
                    changed = True
                if cand in self._font_families:
                    idx = self._font_families.index(cand)
                    if self.font_dropdown.get_selected() != idx:
                        self.font_dropdown.set_selected(idx)
            if font_size_pt is not None:
                clamped = max(MIN_FONT_SIZE_PT, min(MAX_FONT_SIZE_PT, int(font_size_pt)))
                if clamped != self.font_size_pt:
                    self.font_size_pt = clamped
                    changed = True
                if int(round(self.font_size_spin.get_value())) != clamped:
                    self.font_size_spin.set_value(clamped)
        finally:
            self._suppress_font_signal = False

        if changed:
            self._apply_font_css()
            if notify and self.on_font_changed is not None:
                self.on_font_changed(self.font_family, self.font_size_pt)

    def zoom_in(self, step: int = 1) -> int:
        self.set_font(font_size_pt=self.font_size_pt + step, notify=True)
        return self.font_size_pt

    def zoom_out(self, step: int = 1) -> int:
        self.set_font(font_size_pt=self.font_size_pt - step, notify=True)
        return self.font_size_pt

    def reset_zoom(self) -> int:
        self.set_font(font_size_pt=DEFAULT_FONT_SIZE_PT, notify=True)
        return self.font_size_pt

    def _on_font_dropdown_changed(self, dropdown: Gtk.DropDown, _pspec: object) -> None:
        if self._suppress_font_signal:
            return
        idx = int(dropdown.get_selected())
        if 0 <= idx < len(self._font_families):
            self.set_font(font_family=self._font_families[idx], notify=True)

    def _on_font_size_spin_changed(self, spin: Gtk.SpinButton) -> None:
        if self._suppress_font_signal:
            return
        self.set_font(font_size_pt=int(round(spin.get_value())), notify=True)

    def _on_ctrl_scroll_zoom(
        self,
        ctrl: Gtk.EventControllerScroll,
        _dx: float,
        dy: float,
    ) -> bool:
        state = ctrl.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK:
            if dy < 0:
                self.zoom_in()
            elif dy > 0:
                self.zoom_out()
            return True
        return False

    def _on_wrap_toggled(self, btn: Gtk.ToggleButton) -> None:
        self.text_view.set_wrap_mode(
            Gtk.WrapMode.WORD_CHAR if btn.get_active() else Gtk.WrapMode.NONE
        )
        self.gutter_area.queue_draw()

    # ------------------------------------------------------------------
    # Gutter Drawing & Overlay Highlights
    # ------------------------------------------------------------------
    def _update_gutter_width(self) -> None:
        digits = max(2, len(str(max(1, self.buffer.get_line_count()))))
        char_w = max(7.0, self.font_size_pt * 0.72)
        target_w = int(digits * char_w + 20)
        if digits != self._gutter_digits or self.gutter_area.get_content_width() != target_w:
            self._gutter_digits = digits
            self.gutter_area.set_content_width(target_w)

    def _draw_gutter(
        self,
        _area: Gtk.DrawingArea,
        cr: object,
        width: int,
        height: int,
    ) -> None:
        cr.set_source_rgb(0.098, 0.098, 0.098)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        cr.set_source_rgb(0.22, 0.22, 0.22)
        cr.set_line_width(1.0)
        cr.move_to(width - 0.5, 0)
        cr.line_to(width - 0.5, height)
        cr.stroke()

        vrect = self.text_view.get_visible_rect()
        ok_s, top_it = self.text_view.get_iter_at_location(vrect.x, vrect.y)
        top_it.set_line_offset(0)
        ok_e, bot_it = self.text_view.get_iter_at_location(vrect.x, vrect.y + vrect.height)
        cur_line_0 = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_line()

        layout = PangoCairo.create_layout(cr)
        desc = Pango.FontDescription.from_string(
            f"{self.font_family}, monospace {max(8, self.font_size_pt - 1)}"
        )
        layout.set_font_description(desc)

        it = top_it.copy()
        end_line_0 = bot_it.get_line() if ok_e else self.buffer.get_line_count() - 1
        while True:
            ln0 = it.get_line()
            ln1 = ln0 + 1
            buf_y, line_h = self.text_view.get_line_yrange(it)
            win_x, win_y = self.text_view.buffer_to_window_coords(
                Gtk.TextWindowType.LEFT, 0, buf_y
            )
            if win_y + line_h >= 0 and win_y <= height:
                if self._error_line == ln1:
                    cr.set_source_rgba(0.75, 0.18, 0.22, 0.35)
                    cr.rectangle(0, win_y, width - 1, line_h)
                    cr.fill()
                elif ln0 == cur_line_0:
                    cr.set_source_rgba(0.24, 0.35, 0.52, 0.28)
                    cr.rectangle(0, win_y, width - 1, line_h)
                    cr.fill()

                layout.set_text(str(ln1), -1)
                _ink, logical = layout.get_pixel_extents()
                text_x = max(4, width - 8 - logical.width)
                text_y = win_y + max(0, (line_h - logical.height) / 2.0)
                if self._error_line == ln1:
                    cr.set_source_rgb(0.98, 0.55, 0.55)
                elif ln0 == cur_line_0:
                    cr.set_source_rgb(0.91, 0.91, 0.91)
                else:
                    cr.set_source_rgb(0.45, 0.53, 0.65)
                cr.move_to(text_x, text_y)
                PangoCairo.show_layout(cr, layout)

            if ln0 >= end_line_0 or not it.forward_line():
                break

    def _update_cursor_overlays(self) -> None:
        """Refresh active-line background and matching/mismatched brace highlight."""
        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        self.buffer.remove_tag_by_name("syn_cur_line", start_it, end_it)
        self.buffer.remove_tag_by_name("syn_brace_match", start_it, end_it)
        self.buffer.remove_tag_by_name("syn_brace_mismatch", start_it, end_it)

        cur_it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        line_start = cur_it.copy()
        line_start.set_line_offset(0)
        line_end = line_start.copy()
        line_end.forward_line()
        self.buffer.apply_tag_by_name("syn_cur_line", line_start, line_end)

        text = self.get_text()
        match = _find_matching_bracket_offset(text, cur_it.get_offset())
        if match is not None:
            b_idx, m_idx = match
            tag = "syn_brace_match" if m_idx is not None else "syn_brace_mismatch"
            for idx in ([b_idx, m_idx] if m_idx is not None else [b_idx]):
                s_i = self.buffer.get_iter_at_offset(idx)
                e_i = self.buffer.get_iter_at_offset(idx + 1)
                self.buffer.apply_tag_by_name(tag, s_i, e_i)

    # ------------------------------------------------------------------
    # Buffer State, Undo/Redo, Clipboard
    # ------------------------------------------------------------------
    @property
    def can_undo(self) -> bool:
        return bool(self.buffer.get_can_undo())

    @property
    def can_redo(self) -> bool:
        return bool(self.buffer.get_can_redo())

    def undo(self) -> bool:
        if not self.buffer.get_can_undo():
            return False
        self.buffer.undo()
        self._notify_edit_state()
        return True

    def redo(self) -> bool:
        if not self.buffer.get_can_redo():
            return False
        self.buffer.redo()
        self._notify_edit_state()
        return True

    def select_all(self) -> None:
        self.buffer.select_range(self.buffer.get_start_iter(), self.buffer.get_end_iter())

    def copy_clipboard(self) -> None:
        clip = self.text_view.get_clipboard()
        self.buffer.copy_clipboard(clip)

    def cut_clipboard(self) -> None:
        clip = self.text_view.get_clipboard()
        self.buffer.cut_clipboard(clip, True)

    def paste_clipboard(self) -> None:
        clip = self.text_view.get_clipboard()
        self.buffer.paste_clipboard(clip, None, True)

    def delete_selection(self) -> bool:
        if self.buffer.get_has_selection():
            self.buffer.delete_selection(True, True)
            return True
        return False

    def _notify_edit_state(self) -> None:
        if self.on_edit_state_changed is not None:
            self.on_edit_state_changed()

    def set_text(self, text: str, header_title: str = "") -> None:
        """Populate the text editor without recording an initial undo step or sync loop."""
        self._cancel_timers()
        self._suppress_change_signal = True
        self._error_line = None
        try:
            self.buffer.set_enable_undo(False)
            self.buffer.set_text(text)
            self.buffer.set_enable_undo(True)
            self.buffer.place_cursor(self.buffer.get_start_iter())
            self._last_synced_text = text
            self.is_modified_in_text = False
            if header_title:
                self.file_lbl.set_text(header_title)
            self._clear_error_highlight()
            self.apply_syntax_highlighting()
            self._update_cursor_overlays()
            if self.find_revealer.get_reveal_child():
                self._refresh_search_matches(scroll_to_current=False)
            self._update_gutter_width()
            self.gutter_area.queue_draw()
            self.status_lbl.set_text("✔ Synced with Diagram")
            self._on_cursor_moved()
        finally:
            self._suppress_change_signal = False
        self._notify_edit_state()

    def get_text(self) -> str:
        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        return self.buffer.get_text(start_it, end_it, True)

    def scroll_to_hint(self, hint: Optional[str]) -> bool:
        """Move the cursor to the first occurrence of hint in the buffer and scroll it into view."""
        if not hint:
            return False
        text = self.get_text()
        if not text:
            return False
        idx = text.find(hint)
        if idx < 0:
            unquoted = hint.replace('"', "").replace("'", "")
            if unquoted:
                idx = text.find(unquoted)
        if idx < 0:
            return False
        it = self.buffer.get_iter_at_offset(idx)
        self.buffer.place_cursor(it)
        self.text_view.scroll_to_iter(it, 0.15, True, 0.0, 0.25)
        return True

    def _cancel_timers(self) -> None:
        if self._highlight_timer_id is not None:
            GLib.source_remove(self._highlight_timer_id)
            self._highlight_timer_id = None
        if self._sync_timer_id is not None:
            GLib.source_remove(self._sync_timer_id)
            self._sync_timer_id = None

    # ------------------------------------------------------------------
    # Find / Replace / Go to Line
    # ------------------------------------------------------------------
    def open_find_bar(self, with_replace: bool = False) -> None:
        self.goto_revealer.set_reveal_child(False)
        self.find_revealer.set_reveal_child(True)
        self.find_btn.set_active(True)
        self.replace_toggle_btn.set_active(with_replace)
        self.replace_row.set_visible(with_replace)
        bounds = self.buffer.get_selection_bounds()
        if len(bounds) >= 2:
            s_it, e_it = bounds[-2], bounds[-1]
            sel = self.buffer.get_text(s_it, e_it, False)
            if sel and "\n" not in sel and len(sel) <= 120:
                self.find_entry.set_text(sel)
        self._refresh_search_matches(scroll_to_current=False)
        self.find_entry.grab_focus()
        self.find_entry.select_region(0, -1)

    def open_goto_line_bar(self) -> None:
        self.find_revealer.set_reveal_child(False)
        self.find_btn.set_active(False)
        self.goto_revealer.set_reveal_child(True)
        ln = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_line() + 1
        self.goto_entry.set_text(str(ln))
        self.goto_entry.grab_focus()
        self.goto_entry.select_region(0, -1)

    def close_bars(self) -> None:
        self.find_revealer.set_reveal_child(False)
        self.goto_revealer.set_reveal_child(False)
        self.find_btn.set_active(False)
        self._clear_search_highlights()
        self.text_view.grab_focus()

    def _on_find_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
        if btn.get_active():
            if not self.find_revealer.get_reveal_child():
                self.open_find_bar(with_replace=False)
        else:
            if self.find_revealer.get_reveal_child():
                self.close_bars()

    def _on_find_criteria_changed(self, *_args: object) -> None:
        self._refresh_search_matches(scroll_to_current=True)

    def _clear_search_highlights(self) -> None:
        self._search_matches.clear()
        self._current_match_idx = -1
        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        self.buffer.remove_tag_by_name("syn_search_match", start_it, end_it)
        self.buffer.remove_tag_by_name("syn_search_current", start_it, end_it)
        self.match_count_lbl.set_text("0 / 0")

    def _compile_search_pattern(self) -> Optional[re.Pattern]:
        query = self.find_entry.get_text()
        if not query:
            return None
        flags = 0 if self.case_btn.get_active() else re.IGNORECASE
        try:
            if self.regex_btn.get_active():
                return re.compile(query, flags)
            return re.compile(re.escape(query), flags)
        except re.error:
            return None

    def _refresh_search_matches(self, scroll_to_current: bool = False) -> None:
        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        self.buffer.remove_tag_by_name("syn_search_match", start_it, end_it)
        self.buffer.remove_tag_by_name("syn_search_current", start_it, end_it)
        self._search_matches.clear()
        self._search_dirty = False
        pat = self._compile_search_pattern()
        if pat is None:
            self._current_match_idx = -1
            self.match_count_lbl.set_text(
                "Invalid" if (self.find_entry.get_text() and self.regex_btn.get_active()) else "0 / 0"
            )
            return

        text = self.get_text()
        for m in pat.finditer(text):
            if m.end() > m.start():
                self._search_matches.append((m.start(), m.end()))
                s_i = self.buffer.get_iter_at_offset(m.start())
                e_i = self.buffer.get_iter_at_offset(m.end())
                self.buffer.apply_tag_by_name("syn_search_match", s_i, e_i)

        if not self._search_matches:
            self._current_match_idx = -1
            self.match_count_lbl.set_text("0 / 0")
            return

        cur_off = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset()
        idx = next((i for i, (s, _e) in enumerate(self._search_matches) if s >= cur_off), 0)
        self._set_active_search_match(idx, scroll_to_view=scroll_to_current, select_match=False)

    def _set_active_search_match(self, idx: int, scroll_to_view: bool = True, select_match: bool = True) -> None:
        if not self._search_matches:
            self._current_match_idx = -1
            self.match_count_lbl.set_text("0 / 0")
            return
        idx %= len(self._search_matches)
        self._current_match_idx = idx

        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        self.buffer.remove_tag_by_name("syn_search_current", start_it, end_it)

        s_off, e_off = self._search_matches[idx]
        s_i = self.buffer.get_iter_at_offset(s_off)
        e_i = self.buffer.get_iter_at_offset(e_off)
        self.buffer.apply_tag_by_name("syn_search_current", s_i, e_i)
        if select_match:
            self.buffer.select_range(s_i, e_i)
        if scroll_to_view:
            self.text_view.scroll_to_iter(s_i, 0.15, True, 0.0, 0.35)
        self.match_count_lbl.set_text(f"{idx + 1} / {len(self._search_matches)}")

    def find_next(self) -> bool:
        if not self.find_revealer.get_reveal_child():
            self.open_find_bar(with_replace=False)
            return False
        if self._search_dirty or not self._search_matches:
            self._refresh_search_matches(scroll_to_current=False)
        if not self._search_matches:
            return False
        cur_off = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset()
        next_idx = (
            (self._current_match_idx + 1) % len(self._search_matches)
            if self._current_match_idx >= 0
            else next((i for i, (s, _e) in enumerate(self._search_matches) if s >= cur_off), 0)
        )
        self._set_active_search_match(next_idx, scroll_to_view=True, select_match=True)
        return True

    def find_prev(self) -> bool:
        if not self.find_revealer.get_reveal_child():
            self.open_find_bar(with_replace=False)
            return False
        if self._search_dirty or not self._search_matches:
            self._refresh_search_matches(scroll_to_current=False)
        if not self._search_matches:
            return False
        prev_idx = (
            (self._current_match_idx - 1) % len(self._search_matches)
            if self._current_match_idx >= 0
            else len(self._search_matches) - 1
        )
        self._set_active_search_match(prev_idx, scroll_to_view=True, select_match=True)
        return True

    def replace_current(self) -> bool:
        if self._search_dirty or not self._search_matches:
            self._refresh_search_matches(scroll_to_current=False)
        if not self._search_matches or self._current_match_idx < 0:
            return False

        pat = self._compile_search_pattern()
        if pat is None:
            return False
        s_off, e_off = self._search_matches[self._current_match_idx]
        rep_raw = self.replace_entry.get_text()
        full_text = self.get_text()
        if self.regex_btn.get_active():
            try:
                match_obj = next(
                    (m for m in pat.finditer(full_text) if m.start() == s_off and m.end() == e_off),
                    None,
                )
                if match_obj is None:
                    return False
                replacement = match_obj.expand(rep_raw)
            except re.error:
                return False
        else:
            replacement = rep_raw

        self.buffer.begin_user_action()
        try:
            s_i = self.buffer.get_iter_at_offset(s_off)
            e_i = self.buffer.get_iter_at_offset(e_off)
            self.buffer.delete(s_i, e_i)
            ins_i = self.buffer.get_iter_at_offset(s_off)
            self.buffer.insert(ins_i, replacement)
        finally:
            self.buffer.end_user_action()
        self._refresh_search_matches(scroll_to_current=True)
        return True

    def replace_all(self) -> int:
        pat = self._compile_search_pattern()
        if pat is None:
            return 0
        text = self.get_text()
        rep_raw = self.replace_entry.get_text()
        try:
            if self.regex_btn.get_active():
                new_text, count = pat.subn(rep_raw, text)
            else:
                new_text, count = pat.subn(lambda _m: rep_raw, text)
        except re.error:
            return 0
        if count <= 0:
            return 0

        cur_off = min(
            len(new_text),
            self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset(),
        )
        self.buffer.begin_user_action()
        try:
            self.buffer.delete(self.buffer.get_start_iter(), self.buffer.get_end_iter())
            self.buffer.insert(self.buffer.get_start_iter(), new_text)
        finally:
            self.buffer.end_user_action()
        self.buffer.place_cursor(self.buffer.get_iter_at_offset(cur_off))
        self._refresh_search_matches(scroll_to_current=False)
        self.status_lbl.set_text(f"Replaced {count} match(es)")
        return count

    def goto_line(self, line_1based: int, col_1based: int = 1) -> bool:
        total = max(1, self.buffer.get_line_count())
        target_ln = max(1, min(total, int(line_1based))) - 1
        ok, it = self.buffer.get_iter_at_line(target_ln)
        if not ok:
            return False
        line_chars = it.get_chars_in_line()
        # Exclude trailing newline if present when clamping column
        max_col = max(0, line_chars - (1 if target_ln < total - 1 else 0))
        it.set_line_offset(max(0, min(max_col, int(col_1based) - 1)))
        self.buffer.place_cursor(it)
        self.text_view.scroll_to_iter(it, 0.15, True, 0.0, 0.35)
        return True

    def _submit_goto_line(self) -> None:
        raw = self.goto_entry.get_text().strip()
        m = re.match(r"^(\d+)(?:[:.,](\d+))?$", raw)
        if not m:
            return
        ln = int(m.group(1))
        col = int(m.group(2)) if m.group(2) else 1
        self.goto_line(ln, col)
        self.close_bars()

    def _on_find_entry_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        shift_held = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Escape:
            self.close_bars()
            return True
        if keyval in (Gdk.KEY_F3, Gdk.KEY_Return, Gdk.KEY_KP_Enter) and shift_held:
            self.find_prev()
            return True
        if keyval == Gdk.KEY_F3:
            self.find_next()
            return True
        return False

    def _on_goto_entry_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close_bars()
            return True
        return False

    # ------------------------------------------------------------------
    # Line-Oriented Editing Helpers (Indent, Comments, Duplicate, Home)
    # ------------------------------------------------------------------
    def _selected_line_range(self) -> Tuple[int, int]:
        bounds = self.buffer.get_selection_bounds()
        if len(bounds) >= 2:
            s_it, e_it = bounds[-2], bounds[-1]
            start_ln = s_it.get_line()
            end_ln = e_it.get_line()
            if end_ln > start_ln and e_it.get_line_offset() == 0:
                end_ln -= 1
            return (start_ln, end_ln)
        ln = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_line()
        return (ln, ln)

    def _select_line_span(self, start_ln: int, end_ln: int) -> None:
        _, s_it = self.buffer.get_iter_at_line(start_ln)
        _, e_it = self.buffer.get_iter_at_line(end_ln)
        if not e_it.ends_line():
            e_it.forward_to_line_end()
        self.buffer.select_range(s_it, e_it)

    def _indent_selected_lines(self, outdent: bool = False) -> None:
        start_ln, end_ln = self._selected_line_range()
        had_sel = self.buffer.get_has_selection()
        self.buffer.begin_user_action()
        try:
            for ln in range(start_ln, end_ln + 1):
                ok, ls = self.buffer.get_iter_at_line(ln)
                if not ok:
                    continue
                if outdent:
                    le = ls.copy()
                    if not le.ends_line():
                        le.forward_to_line_end()
                    line_txt = self.buffer.get_text(ls, le, False)
                    rm_len = 0
                    if line_txt.startswith("\t"):
                        rm_len = 1
                    else:
                        rm_len = min(4, len(line_txt) - len(line_txt.lstrip(" ")))
                    if rm_len > 0:
                        del_end = self.buffer.get_iter_at_line_offset(ln, rm_len)[1]
                        self.buffer.delete(ls, del_end)
                else:
                    self.buffer.insert(ls, "\t")
        finally:
            self.buffer.end_user_action()
        if had_sel:
            self._select_line_span(start_ln, end_ln)

    def toggle_comment_lines(self) -> None:
        """Toggle leading '#' comment marker across current line or selected lines."""
        start_ln, end_ln = self._selected_line_range()
        had_sel = self.buffer.get_has_selection()
        lines_text: List[str] = []
        for ln in range(start_ln, end_ln + 1):
            _, ls = self.buffer.get_iter_at_line(ln)
            le = ls.copy()
            if not le.ends_line():
                le.forward_to_line_end()
            lines_text.append(self.buffer.get_text(ls, le, False))

        non_empty = [t for t in lines_text if t.strip()]
        all_commented = bool(non_empty) and all(t.lstrip(" \t").startswith("#") for t in non_empty)

        self.buffer.begin_user_action()
        try:
            for offset_idx, txt in enumerate(lines_text):
                ln = start_ln + offset_idx
                if not txt.strip():
                    continue
                indent_len = len(txt) - len(txt.lstrip(" \t"))
                if all_commented:
                    rm_len = 2 if txt[indent_len:].startswith("# ") else 1
                    _, s_del = self.buffer.get_iter_at_line_offset(ln, indent_len)
                    _, e_del = self.buffer.get_iter_at_line_offset(ln, indent_len + rm_len)
                    self.buffer.delete(s_del, e_del)
                else:
                    _, ins_it = self.buffer.get_iter_at_line_offset(ln, indent_len)
                    self.buffer.insert(ins_it, "# ")
        finally:
            self.buffer.end_user_action()

        if had_sel:
            self._select_line_span(start_ln, end_ln)

    def duplicate_lines(self) -> None:
        """Duplicate current line or selected lines immediately below."""
        start_ln, end_ln = self._selected_line_range()
        _, s_it = self.buffer.get_iter_at_line(start_ln)
        _, e_it = self.buffer.get_iter_at_line(end_ln)
        if not e_it.ends_line():
            e_it.forward_to_line_end()
        block = self.buffer.get_text(s_it, e_it, False)
        self.buffer.begin_user_action()
        try:
            self.buffer.insert(e_it, "\n" + block)
        finally:
            self.buffer.end_user_action()

    def delete_lines(self) -> None:
        """Delete current line or selected lines atomically."""
        start_ln, end_ln = self._selected_line_range()
        _, s_it = self.buffer.get_iter_at_line(start_ln)
        if end_ln + 1 < self.buffer.get_line_count():
            _, e_it = self.buffer.get_iter_at_line(end_ln + 1)
        else:
            _, e_it = self.buffer.get_iter_at_line(end_ln)
            if not e_it.ends_line():
                e_it.forward_to_line_end()
            if s_it.get_offset() > 0:
                s_it.backward_char()
        self.buffer.begin_user_action()
        try:
            self.buffer.delete(s_it, e_it)
        finally:
            self.buffer.end_user_action()

    def _handle_auto_indent_return(self) -> bool:
        if self.buffer.get_has_selection():
            self.buffer.delete_selection(True, True)
        cur_it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        ln = cur_it.get_line()
        col = cur_it.get_line_offset()
        _, ls = self.buffer.get_iter_at_line(ln)
        le = ls.copy()
        if not le.ends_line():
            le.forward_to_line_end()
        line_txt = self.buffer.get_text(ls, le, False)
        indent = line_txt[: len(line_txt) - len(line_txt.lstrip(" \t"))]
        before_cursor = line_txt[:col].rstrip()
        after_cursor = line_txt[col:].lstrip()

        opens_block = bool(before_cursor) and before_cursor[-1] in ("{", "[")
        closes_immediately = opens_block and bool(after_cursor) and (
            (before_cursor[-1] == "{" and after_cursor[0] == "}")
            or (before_cursor[-1] == "[" and after_cursor[0] == "]")
        )

        self.buffer.begin_user_action()
        try:
            if closes_immediately:
                self.buffer.insert(cur_it, f"\n{indent}\t\n{indent}")
                _, inner_it = self.buffer.get_iter_at_line(ln + 1)
                if not inner_it.ends_line():
                    inner_it.forward_to_line_end()
                self.buffer.place_cursor(inner_it)
            elif opens_block:
                self.buffer.insert(cur_it, f"\n{indent}\t")
            else:
                self.buffer.insert(cur_it, f"\n{indent}")
        finally:
            self.buffer.end_user_action()
        self.text_view.scroll_mark_onscreen(self.buffer.get_insert())
        return True

    def _handle_smart_home(self, extend_selection: bool = False) -> bool:
        cur_it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        ln = cur_it.get_line()
        col = cur_it.get_line_offset()
        _, ls = self.buffer.get_iter_at_line(ln)
        le = ls.copy()
        if not le.ends_line():
            le.forward_to_line_end()
        line_txt = self.buffer.get_text(ls, le, False)
        first_non_ws = len(line_txt) - len(line_txt.lstrip(" \t"))
        target_col = 0 if (col == first_non_ws or first_non_ws == len(line_txt)) else first_non_ws
        _, dest_it = self.buffer.get_iter_at_line_offset(ln, target_col)
        if extend_selection:
            self.buffer.move_mark(self.buffer.get_insert(), dest_it)
        else:
            self.buffer.place_cursor(dest_it)
        return True

    def _handle_pair_or_close_char(self, ch: str) -> bool:
        if self.buffer.get_has_selection():
            return False
        cur_it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        nxt_it = cur_it.copy()
        next_ch = nxt_it.get_char() if nxt_it.forward_char() else ""
        # Above: check char AT cur_it cleanly
        cur_char = cur_it.get_char() if not cur_it.is_end() else ""

        if ch in _CLOSE_CHARS and cur_char == ch:
            adv_it = cur_it.copy()
            adv_it.forward_char()
            self.buffer.place_cursor(adv_it)
            return True

        if ch in _OPEN_TO_CLOSE and (cur_char == "" or cur_char in " \t\n\r}])"):
            closer = _OPEN_TO_CLOSE[ch]
            self.buffer.begin_user_action()
            try:
                self.buffer.insert(cur_it, ch + closer)
            finally:
                self.buffer.end_user_action()
            mid = self.buffer.get_iter_at_mark(self.buffer.get_insert())
            mid.backward_char()
            self.buffer.place_cursor(mid)
            return True
        return False

    def _handle_pair_backspace(self) -> bool:
        if self.buffer.get_has_selection():
            return False
        cur_it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        if cur_it.is_start() or cur_it.is_end():
            return False
        prev_it = cur_it.copy()
        prev_it.backward_char()
        prev_ch = prev_it.get_char()
        next_ch = cur_it.get_char()
        if prev_ch in _OPEN_TO_CLOSE and _OPEN_TO_CLOSE[prev_ch] == next_ch:
            nxt_it = cur_it.copy()
            nxt_it.forward_char()
            self.buffer.begin_user_action()
            try:
                self.buffer.delete(prev_it, nxt_it)
            finally:
                self.buffer.end_user_action()
            return True
        return False

    # ------------------------------------------------------------------
    # Keyboard & Signal Handlers
    # ------------------------------------------------------------------
    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        ctrl_held = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift_held = bool(state & Gdk.ModifierType.SHIFT_MASK)

        if keyval == Gdk.KEY_Escape and (
            self.find_revealer.get_reveal_child() or self.goto_revealer.get_reveal_child()
        ):
            self.close_bars()
            return True

        if ctrl_held:
            if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                self.commit_to_diagram()
                return True
            if keyval in (Gdk.KEY_f, Gdk.KEY_F) and not shift_held:
                self.open_find_bar(with_replace=False)
                return True
            if keyval in (Gdk.KEY_h, Gdk.KEY_H) and not shift_held:
                self.open_find_bar(with_replace=True)
                return True
            if keyval in (Gdk.KEY_g, Gdk.KEY_G) and not shift_held:
                self.open_goto_line_bar()
                return True
            if keyval in (Gdk.KEY_slash, Gdk.KEY_KP_Divide) and not shift_held:
                self.toggle_comment_lines()
                return True
            if keyval in (Gdk.KEY_d, Gdk.KEY_D) and not shift_held:
                self.duplicate_lines()
                return True
            if keyval in (Gdk.KEY_k, Gdk.KEY_K) and shift_held:
                self.delete_lines()
                return True
            if keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
                self.zoom_in()
                return True
            if keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
                self.zoom_out()
                return True
            if keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
                self.reset_zoom()
                return True
            if keyval in (Gdk.KEY_z, Gdk.KEY_Z):
                return self.redo() if shift_held else self.undo()
            if keyval in (Gdk.KEY_y, Gdk.KEY_Y):
                return self.redo()
            return False

        if keyval == Gdk.KEY_F3:
            return self.find_prev() if shift_held else self.find_next()

        if keyval in (Gdk.KEY_ISO_Left_Tab,) or (keyval == Gdk.KEY_Tab and shift_held):
            self._indent_selected_lines(outdent=True)
            return True

        if keyval == Gdk.KEY_Tab:
            start_ln, end_ln = self._selected_line_range()
            if self.buffer.get_has_selection() and end_ln > start_ln:
                self._indent_selected_lines(outdent=False)
                return True
            return False

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift_held:
            return self._handle_auto_indent_return()

        if keyval == Gdk.KEY_Home:
            return self._handle_smart_home(extend_selection=shift_held)

        if keyval == Gdk.KEY_BackSpace and not shift_held:
            if self._handle_pair_backspace():
                return True

        pair_map = {
            Gdk.KEY_braceleft: "{",
            Gdk.KEY_braceright: "}",
            Gdk.KEY_bracketleft: "[",
            Gdk.KEY_bracketright: "]",
            Gdk.KEY_quotedbl: '"',
            Gdk.KEY_apostrophe: "'",
        }
        if keyval in pair_map:
            return self._handle_pair_or_close_char(pair_map[keyval])

        return False

    def _on_mark_set(self, _buf: Gtk.TextBuffer, _it: Gtk.TextIter, mark: Gtk.TextMark) -> None:
        mname = mark.get_name()
        if mname in ("insert", "selection_bound"):
            self._on_cursor_moved()

    def _on_cursor_moved(self, *_args: object) -> None:
        mark = self.buffer.get_insert()
        it = self.buffer.get_iter_at_mark(mark)
        ln = it.get_line() + 1
        col = it.get_line_offset() + 1
        sel_suffix = ""
        bounds = self.buffer.get_selection_bounds()
        if len(bounds) >= 2:
            s_i, e_i = bounds[-2], bounds[-1]
            sel_len = abs(e_i.get_offset() - s_i.get_offset())
            if sel_len > 0:
                sel_suffix = f" ({sel_len} sel)"
        self.cursor_lbl.set_text(f"Ln {ln}, Col {col}{sel_suffix}")
        if not self._suppress_change_signal:
            self._update_cursor_overlays()
            self.gutter_area.queue_draw()

    def _on_buffer_changed(self, _buf: Gtk.TextBuffer) -> None:
        if self._suppress_change_signal:
            return
        self._search_matches.clear()
        self._current_match_idx = -1
        self._search_dirty = True
        self._error_line = None
        self._clear_error_highlight()
        self._update_gutter_width()
        self.gutter_area.queue_draw()

        cur_text = self.get_text()
        if cur_text == self._last_synced_text:
            self.is_modified_in_text = False
            self.status_lbl.set_text("✔ Synced with Diagram")
            if self._sync_timer_id is not None:
                GLib.source_remove(self._sync_timer_id)
                self._sync_timer_id = None
        else:
            self.is_modified_in_text = True
            self.status_lbl.set_text("✎ Editing text…")
            if self._sync_timer_id is not None:
                GLib.source_remove(self._sync_timer_id)
            self._sync_timer_id = GLib.timeout_add(550, self._on_debounced_sync)

        if self._highlight_timer_id is not None:
            GLib.source_remove(self._highlight_timer_id)
        self._highlight_timer_id = GLib.timeout_add(90, self._on_debounced_highlight)
        self._notify_edit_state()

    def _on_debounced_highlight(self) -> bool:
        self._highlight_timer_id = None
        self.apply_syntax_highlighting()
        self._update_cursor_overlays()
        if self.find_revealer.get_reveal_child():
            self._refresh_search_matches(scroll_to_current=False)
        return False

    def _on_debounced_sync(self) -> bool:
        self._sync_timer_id = None
        ok_syn, _err_line, _syn_msg = check_alsaconf_syntax_balance(self.get_text())
        if not ok_syn:
            # Wait for balanced braces during continuous typing; explicit Ctrl+Enter/Save still reports errors
            return False
        self.commit_to_diagram()
        return False

    def commit_to_diagram(self) -> bool:
        """Validate syntax and invoke on_text_committed to update the visual graph diagram."""
        if self._sync_timer_id is not None:
            GLib.source_remove(self._sync_timer_id)
            self._sync_timer_id = None

        text = self.get_text()
        self.apply_syntax_highlighting()
        self._update_cursor_overlays()

        ok_syn, err_line, syn_msg = check_alsaconf_syntax_balance(text)
        if not ok_syn:
            self._error_line = err_line
            if err_line is not None:
                self._highlight_error_line(err_line)
            self.gutter_area.queue_draw()
            self.status_lbl.set_text(f"⚠ {syn_msg}")
            return False

        self._error_line = None
        self._clear_error_highlight()
        self.gutter_area.queue_draw()

        if text == self._last_synced_text:
            self.is_modified_in_text = False
            self.status_lbl.set_text("✔ Synced with Diagram")
            self._notify_edit_state()
            return True

        if self.on_text_committed is not None:
            ok, msg = self.on_text_committed(text)
            if ok:
                self._last_synced_text = text
                self.is_modified_in_text = False
                self.status_lbl.set_text(f"✔ {msg}")
                self._notify_edit_state()
                return True
            self.status_lbl.set_text(f"⚠ {msg}")
            self._notify_edit_state()
            return False
        return True

    def _clear_error_highlight(self) -> None:
        self.buffer.remove_tag_by_name(
            "syn_error_line",
            self.buffer.get_start_iter(),
            self.buffer.get_end_iter(),
        )

    def _highlight_error_line(self, line_1based: int) -> None:
        self._clear_error_highlight()
        ok, s_it = self.buffer.get_iter_at_line(max(0, line_1based - 1))
        if not ok:
            return
        e_it = s_it.copy()
        if not e_it.ends_line():
            e_it.forward_to_line_end()
        self.buffer.apply_tag_by_name("syn_error_line", s_it, e_it)

    def apply_syntax_highlighting(self) -> None:
        """Apply ALSA Topology2 (.conf) syntax colorization tags across the buffer."""
        start_it = self.buffer.get_start_iter()
        end_it = self.buffer.get_end_iter()
        for tname in SYNTAX_TAG_NAMES:
            self.buffer.remove_tag_by_name(tname, start_it, end_it)
        text = self.buffer.get_text(start_it, end_it, True)
        if not text:
            return

        def _clear_syntax_range(s_it: Gtk.TextIter, e_it: Gtk.TextIter) -> None:
            for tname in SYNTAX_TAG_NAMES:
                self.buffer.remove_tag_by_name(tname, s_it, e_it)

        def _apply_pattern(regex: re.Pattern, tag_name: str, clear_under: bool = False) -> None:
            for m in regex.finditer(text):
                s_idx, e_idx = m.start(), m.end()
                s_it = self.buffer.get_iter_at_offset(s_idx)
                e_it = self.buffer.get_iter_at_offset(e_idx)
                if clear_under:
                    _clear_syntax_range(s_it, e_it)
                self.buffer.apply_tag_by_name(tag_name, s_it, e_it)

        _apply_pattern(RE_BRACE, "syn_brace")
        _apply_pattern(RE_NUMBER, "syn_number")
        _apply_pattern(RE_KEYWORD, "syn_keyword")
        _apply_pattern(RE_CATEGORY, "syn_category")
        _apply_pattern(RE_DIRECTIVE, "syn_directive")
        _apply_pattern(RE_VARIABLE, "syn_variable")
        _apply_pattern(RE_INCLUDE, "syn_include", clear_under=True)
        _apply_pattern(RE_STRING, "syn_string", clear_under=True)
        # Re-apply variable tags inside strings like '$index' or "$PLATFORM"
        _apply_pattern(RE_VARIABLE, "syn_variable", clear_under=False)
        _apply_pattern(RE_COMMENT, "syn_comment", clear_under=True)
        _apply_pattern(RE_DOXY, "syn_doxy", clear_under=True)
