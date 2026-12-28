# SPDX-License-Identifier: BSD-3-Clause
"""Force a consistent dark look for stock GTK4 widgets.

The SOF UCM UI is designed dark: the pipeline graph canvas, blob plots and
the application CSS all use hardcoded dark colours.  Stock widgets
(menubar, notebook tabs, buttons, entries, column headers) are drawn by
the desktop theme though, so on a light theme they get light backgrounds
while inheriting the application's light foreground colour, leaving
light-on-light, unreadable text.

The desktop theme cannot be asked for a dark variant reliably:

* Since GTK 4.20 the dark interface colour scheme only selects the
  ``prefers-color-scheme: dark`` media queries of the theme, which
  third-party themes generally do not have, so they stay light.

* The desktop pushes its theme name and colour scheme to the
  application at runtime, overriding what the application set in
  GtkSettings: toggling the GNOME dark style switches the stock widgets
  to the desktop theme again.  On Ubuntu, changing GtkSettings at
  startup even left the stock widgets without any theme CSS at all.

* On KDE Plasma, the Breeze GTK theme draws through the KDE colour
  scheme, which kde-gtk-config imports from ``~/.config/gtk-4.0/gtk.css``
  at USER priority, above both the theme and the application CSS.

Instead, the theme is pinned to the Empty theme built into GTK with the
``GTK_THEME`` environment variable, which GtkSettings changes do not
override, and the dark stylesheet of the built-in Default theme is loaded
from the GTK resources at theme priority.  It does not use media queries
nor the Breeze named colours, so neither the desktop colour scheme nor
the KDE colour scheme affects it.

A ``GTK_THEME`` set by the user is respected.  Child processes inherit
the variable, the tools only start command line programs though.
"""

from __future__ import annotations

import os
from typing import Optional

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk


# Dark stylesheet of the built-in theme, newest GTK layout first
_DARK_CSS = (
    "/org/gtk/libgtk/theme/Default/Default-dark.css",
    "/org/gtk/libgtk/theme/Default/gtk-dark.css",
    "/org/gtk/libgtk/theme/Adwaita/gtk-contained-dark.css",
)

# Theme with no CSS, built into GTK
_EMPTY_THEME = "Empty"

# Above the (empty) theme provider of GtkSettings
THEME_PRIORITY = Gtk.STYLE_PROVIDER_PRIORITY_THEME + 1


def dark_css_resource() -> Optional[str]:
    """Return the resource path of the built-in dark stylesheet, if any."""
    for path in _DARK_CSS:
        try:
            Gio.resources_get_info(path, Gio.ResourceLookupFlags.NONE)
        except GLib.Error:
            continue
        return path
    return None


def apply_dark_theme(display: Gdk.Display) -> None:
    """Make stock widgets of ``display`` dark, regardless of the desktop theme."""
    if os.environ.get("GTK_THEME"):
        return
    path = dark_css_resource()
    if path is None:
        return

    # GTK reads GTK_THEME on every theme reload, trigger one
    os.environ["GTK_THEME"] = _EMPTY_THEME
    settings = Gtk.Settings.get_for_display(display)
    if settings is not None:
        settings.set_property("gtk-theme-name", _EMPTY_THEME)

    provider = Gtk.CssProvider()
    provider.load_from_resource(path)
    Gtk.StyleContext.add_provider_for_display(display, provider, THEME_PRIORITY)
