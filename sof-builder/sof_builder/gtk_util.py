# SPDX-License-Identifier: BSD-3-Clause
"""Small GTK4 layout helpers shared by the SOF Builder panes."""

from __future__ import annotations

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


def scrollable_row(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    """Wrap a horizontal toolbar row so it scrolls instead of growing.

    The minimum width of a horizontal Gtk.Box is the sum of its children's
    minimum widths, which propagates up and forces the whole pane (and the
    Gtk.Paned holding it) to be at least that wide.  When the paned is
    narrower, GTK4 allocates the child its minimum anyway and clips it, so
    the pane content slides out of view.

    The returned scrolled window requests the natural width and height of
    ``child`` but has a small minimum width: when there is enough room the
    row looks exactly as before, when there is not, it can be scrolled
    horizontally.
    """
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
    scroll.set_propagate_natural_width(True)
    scroll.set_propagate_natural_height(True)
    scroll.set_hexpand(True)
    scroll.set_child(child)
    return scroll
