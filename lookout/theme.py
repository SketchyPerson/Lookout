#!/usr/bin/env python3
"""Dark mode support for Lookout.

Two independent pieces, each best-effort and individually guarded so a
failure in either can never break the app:

* Qt theming: Fusion style + a dark palette applied app-wide.
* Native title bar: on Windows 10/11 the DWM immersive dark-mode
  attribute (DWMWA_USE_IMMERSIVE_DARK_MODE) is set on every top-level
  window, including ones created later (dialogs), via an application
  event filter.

The preference is persisted in the usual config file under "dark_mode"
and applied once at startup by the entry point.
"""

import sys

from PyQt5.QtCore import QEvent, QObject
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import QApplication, QWidget

from .config import get_setting, set_setting

_DARK_ENABLED = False
_DEFAULT_STYLE_NAME = None
_TITLE_BAR_FILTER = None


# ------------------------------------------------------------------ palette ---

def dark_palette():
    """A simple dark Qt palette (Windows-dark-ish grays + blue highlight)."""
    pal = QPalette()
    window = QColor(53, 53, 53)
    base = QColor(35, 35, 35)
    text = QColor(220, 220, 220)
    pal.setColor(QPalette.Window, window)
    pal.setColor(QPalette.WindowText, text)
    pal.setColor(QPalette.Base, base)
    pal.setColor(QPalette.AlternateBase, QColor(45, 45, 45))
    pal.setColor(QPalette.Text, text)
    pal.setColor(QPalette.Button, window)
    pal.setColor(QPalette.ButtonText, text)
    pal.setColor(QPalette.BrightText, QColor(255, 80, 80))
    pal.setColor(QPalette.Highlight, QColor(42, 130, 218))
    pal.setColor(QPalette.HighlightedText, QColor(240, 240, 240))
    pal.setColor(QPalette.PlaceholderText, QColor(150, 150, 150))
    pal.setColor(QPalette.Link, QColor(96, 176, 255))
    return pal


# ------------------------------------------------------------- native bar ---

def _set_native_titlebar_dark(window, dark):
    """Dark/light a window's native Windows title bar via DWM (best effort).

    Tries attribute 19 (Windows 10 1809+) and 20 (Windows 11); does
    nothing on other platforms or if the call fails.  Never raises.
    """
    if sys.platform != "win32" or window is None:
        return
    try:
        hwnd = int(window.winId())
    except Exception:
        return
    if not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        value = ctypes.c_int(1 if dark else 0)
        for attr in (19, 20):
            dwm.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), attr,
                ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


class _TitleBarFilter(QObject):
    """Applies the saved title-bar theme to each window as it is shown.

    Windows that did not exist when the theme was toggled (dialogs opened
    later) pick the theme up here, so every window stays consistent.

    Only top-level windows are touched: an app-wide event filter also
    receives Show events for child widgets, and calling ``winId()`` on a
    child widget forces a native handle for it, which breaks the
    composition of QWebEngineView/QQuickWidget children (black body area).
    """

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Show and isinstance(watched, QWidget)
                and watched.isWindow()):
            _set_native_titlebar_dark(watched, _DARK_ENABLED)
        return super().eventFilter(watched, event)


def _ensure_title_bar_filter():
    """Install the (single) app-wide title-bar filter, once."""
    global _TITLE_BAR_FILTER
    if _TITLE_BAR_FILTER is None:
        app = QApplication.instance()
        if app is not None:
            _TITLE_BAR_FILTER = _TitleBarFilter()
            app.installEventFilter(_TITLE_BAR_FILTER)


# ------------------------------------------------------------------ public ---

def is_dark_mode():
    """Whether dark mode is currently applied."""
    return _DARK_ENABLED


def apply_dark_mode(enabled):
    """Switch every widget in the app between light and dark themes.

    Persists the preference, applies Fusion + a dark palette when enabled
    (restoring the platform default style, palette and native title bar
    when disabled), and re-themes any windows already on screen.  Windows
    created later are handled by the app-wide event filter.
    """
    global _DARK_ENABLED, _DEFAULT_STYLE_NAME
    enabled = bool(enabled)
    _DARK_ENABLED = enabled
    set_setting("dark_mode", enabled)

    app = QApplication.instance()
    if app is None:
        return

    if _DEFAULT_STYLE_NAME is None:
        _DEFAULT_STYLE_NAME = app.style().objectName()
        _ensure_title_bar_filter()

    if enabled:
        app.setStyle("Fusion")
        app.setPalette(dark_palette())
    else:
        app.setPalette(QApplication.style().standardPalette())
        app.setStyle(_DEFAULT_STYLE_NAME)

    # Re-theme windows that are already alive right now.
    for window in app.topLevelWidgets():
        _set_native_titlebar_dark(window, enabled)


def toggle_dark_mode():
    """Flip the dark-mode preference and apply it. Returns new state."""
    apply_dark_mode(not _DARK_ENABLED)
    return _DARK_ENABLED


def load_saved_preference():
    """Apply whatever dark-mode setting is stored in the config file."""
    apply_dark_mode(bool(get_setting("dark_mode", False)))