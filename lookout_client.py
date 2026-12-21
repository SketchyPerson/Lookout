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
    QComboBox,
    QHBoxLayout,
    QMainWindow,
    QLabel,
    QMenu,
    QMessageBox,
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
    prefetch_inbox,
    PROVIDERS,
    active_account,
    list_accounts,
    remove_account,
    set_active_account,
    get_setting,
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
        # Account switcher: pick which mailbox "Check inbox" and "New
        # message" act on.  Open inbox windows keep showing the account
        # they were opened with; the switch applies to newly opened ones.
        self.account_combo = QComboBox()
        self.account_combo.currentIndexChanged.connect(self._account_selected)
        account_row.addWidget(self.account_combo)
        add_acct_btn = QPushButton("Add account\u2026")
        add_acct_btn.clicked.connect(self._add_account)
        account_row.addWidget(add_acct_btn)
        remove_acct_btn = QPushButton("Remove")
        remove_acct_btn.setToolTip("Remove the selected account from Lookout")
        remove_acct_btn.clicked.connect(self._remove_account)
        account_row.addWidget(remove_acct_btn)
        account_row.addStretch(1)
        settings_btn = QToolButton()
        settings_btn.setText("Settings")
        settings_btn.setPopupMode(QToolButton.InstantPopup)
        settings_menu = QMenu(settings_btn)
        settings_menu.addAction("Account settings\u2026", self._edit_account)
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
        self._refresh_accounts()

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

    # ------------------------------------------------------------ accounts ---

    def _refresh_accounts(self, select_id=None):
        """Rebuild the account switcher from the stored account list."""
        self.account_combo.blockSignals(True)
        self.account_combo.clear()
        for acct in list_accounts():
            provider = (PROVIDERS.get(acct.provider) or {}).get("label",
                                                              acct.provider)
            self.account_combo.addItem("%s  (%s)" % (acct.address, provider),
                                      acct.id)
        self.account_combo.blockSignals(False)
        active = active_account()
        if select_id is None and active is not None:
            select_id = active.id
        idx = -1
        if select_id:
            idx = self.account_combo.findData(select_id)
        if idx >= 0:
            self.account_combo.setCurrentIndex(idx)
        self.setWindowTitle(APP_NAME if active is None
                           else "%s \u2014 %s" % (APP_NAME, active.address))

    def _account_selected(self, _index):
        acct_id = self.account_combo.currentData()
        if acct_id:
            set_active_account(acct_id)
            self.setWindowTitle("%s \u2014 %s" % (APP_NAME,
                                                active_account().address))
            self.set_status("Active account: %s" % acct_id)

    def _add_account(self):
        SetupDialog(self, on_saved=self._account_saved)
        self._refresh_accounts()

    def _edit_account(self):
        active = active_account()
        if active is None:
            self._add_account()
            return
        SetupDialog(self, on_saved=self._account_saved, account=active)
        self._refresh_accounts()

    def _account_saved(self, _address=""):
        self._refresh_accounts()
        self.set_status("Ready")
        # Warm the new/updated account's inbox cache in the background so
        # "Check inbox" opens instantly even on first run.
        prefetch_inbox(self)

    def _remove_account(self):
        active = active_account()
        if active is None:
            return
        answer = QMessageBox.question(
            self, "Remove account",
            "Remove %s from Lookout?\n\nThe stored sign-in for this "
            "account is deleted; its mail on the server is not affected."
            % active.address, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        remove_account(active.id)
        self._refresh_accounts()
        self.set_status("Account removed" if list_accounts()
                        else "No account configured yet")

    def set_status(self, text):
        self.statusBar().showMessage(text)


def main():
    app = QApplication(sys.argv)
    load_saved_preference()  # apply the stored dark-mode setting before show
    window = LookoutApp()
    window.show()
    if not list_accounts():
        SetupDialog(window, on_saved=window._account_saved)
        window._refresh_accounts()
    else:
        # Load the active account's inbox in the background right away,
        # so it is cached (and instant to open) by the time the user
        # clicks "Check inbox".
        prefetch_inbox(window)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()