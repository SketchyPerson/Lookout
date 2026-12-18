#!/usr/bin/env python3
"""Lookout - primary entry point.

A small desktop email client for Gmail, Outlook.com, Yahoo Mail, iCloud
Mail and custom IMAP providers, built on PyQt5 for the UI, with the Python
standard library (smtplib, imaplib) doing the mail plumbing.

First run asks which provider to use and how you want to sign in:

* **Google sign-in (OAuth)** \u2014 needs a free "Desktop app" OAuth client ID
  from the Google Cloud Console (see README.md for the setup steps).
* **App password** \u2014 provider-specific (Gmail, Yahoo Mail, iCloud Mail);
  README.md lists the setup page for each provider.
"""

import sys

from PyQt5.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lookout import (
    APP_NAME,
    AddressBookDialog,
    ComposeDialog,
    InboxWindow,
    SetupDialog,
    get_setting,
    load_credentials,
    set_setting,
    is_dark_mode,
    apply_dark_mode,
    load_saved_preference,
)


class LookoutApp(QMainWindow):
    """Top-level window: menu bar, action buttons and a status bar."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(560, 360)
        self.setMinimumSize(460, 300)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        title = QLabel(APP_NAME)
        f = title.font()
        f.setPointSize(18)
        f.setBold(True)
        title.setFont(f)
        layout.addWidget(title)

        subtitle = QLabel("version numbers go up, quality does not")
        layout.addWidget(subtitle)
        layout.addSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QPushButton("Check inbox", clicked=lambda: InboxWindow(self)))
        row.addWidget(QPushButton("New message", clicked=lambda: ComposeDialog(self)))
        row.addWidget(QPushButton("Address book", clicked=lambda: AddressBookDialog(self)))
        layout.addLayout(row)
        layout.addStretch(1)

        account_row = QHBoxLayout()
        self.account_label = QLabel("")
        account_row.addWidget(self.account_label)
        account_row.addStretch(1)
        settings_btn = QToolButton()
        settings_btn.setText("Settings")
        settings_btn.setPopupMode(QToolButton.InstantPopup)
        settings_menu = QMenu(settings_btn)
        settings_menu.addAction("Account settings\u2026",
                               lambda: SetupDialog(self, on_saved=self.show_account))
        numbering_action = settings_menu.addAction("Number pages from newest")
        numbering_action.setCheckable(True)
        numbering_action.setChecked(bool(get_setting("number_from_newest", True)))
        numbering_action.toggled.connect(self._toggle_numbering)
        dark_action = settings_menu.addAction("Dark mode")
        dark_action.setCheckable(True)
        dark_action.setChecked(is_dark_mode())
        dark_action.toggled.connect(self._toggle_dark_mode)
        settings_btn.setMenu(settings_menu)
        account_row.addWidget(settings_btn)
        layout.addLayout(account_row)
        self.setCentralWidget(body)

        self.statusBar().showMessage("Ready")
        self._build_menu()
        self.show_account(*load_credentials())

    def _toggle_numbering(self, checked):
        """Persist the page-numbering preference and update any open inbox."""
        set_setting("number_from_newest", checked)
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, InboxWindow):
                widget.apply_numbering_setting()

    def _toggle_dark_mode(self, checked):
        """Persist the dark-mode preference and re-theme every window."""
        apply_dark_mode(checked)

    def _build_menu(self):
        file_menu = self.menuBar().addMenu("&File")
        file_menu.addAction("Check inbox", lambda: InboxWindow(self))
        file_menu.addAction("New message", lambda: ComposeDialog(self))
        file_menu.addSeparator()
        file_menu.addAction("Exit", self.close)

    def show_account(self, address="", _password=""):
        self.account_label.setText(
            "Signed in as %s" % address if address else "No account configured yet")

    def set_status(self, text):
        self.statusBar().showMessage(text)


def main():
    app = QApplication(sys.argv)
    load_saved_preference()  # apply the stored dark-mode setting before show
    window = LookoutApp()
    window.show()
    address, _password = load_credentials()
    if not address:
        SetupDialog(window, on_saved=window.show_account)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()