#!/usr/bin/env python3
"""Settings, persistence and shared helpers for Lookout.

Everything that stores or interprets user data lives here: config files,
credentials, the address book, plus the small text helpers that the inbox
and compose modules share.
"""

import base64
import ctypes
import ctypes.wintypes
import json
import os
import sys
import webbrowser
from email.header import decode_header
from email.utils import parseaddr

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

APP_NAME = "Lookout"
CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".lookout")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
ADDRESSES_PATH = os.path.join(CONFIG_DIR, "addresses.json")
# Credentials live in their own file and are encrypted at rest:
# Windows DPAPI on Windows, Fernet (with a local key file) elsewhere.
CREDENTIALS_PATH = os.path.join(CONFIG_DIR, "credentials.enc")
FERNET_KEY_PATH = os.path.join(CONFIG_DIR, "secret.key")

# ---------------------------------------------------------------- providers ---
# One entry per supported mail provider.  "custom" reads its server hosts from
# user settings, so it has no fixed values of its own.
PROVIDERS = {
    "gmail": {
        "label": "Gmail",
        "imap_host": "imap.gmail.com", "imap_port": 993,
        "smtp_host": "smtp.gmail.com", "smtp_port": 587,
        "app_password_url": "https://myaccount.google.com/apppasswords",
        "password_hint": "Gmail needs an \u201capp password\u201d (not your normal "
                         "password). Create one at myaccount.google.com/apppasswords "
                         "(requires 2-Step Verification).",
        "oauth": True,
    },
    "outlook": {
        "label": "Outlook.com",
        "imap_host": "outlook.office365.com", "imap_port": 993,
        "smtp_host": "smtp.office365.com", "smtp_port": 587,
        "app_password_url": "",
        "password_hint": "Note: Microsoft has retired basic username/password IMAP "
                         "and SMTP access for personal Outlook.com accounts, so "
                         "app-password sign-in only works where the account or "
                         "tenant still allows it.",
        "oauth": False,
    },
    "yahoo": {
        "label": "Yahoo Mail",
        "imap_host": "imap.mail.yahoo.com", "imap_port": 993,
        "smtp_host": "smtp.mail.yahoo.com", "smtp_port": 587,
        "app_password_url": "https://login.yahoo.com/account/security",
        "password_hint": "Yahoo Mail requires an app password (Account security "
                         "\u2192 App passwords); your normal Yahoo password will "
                         "not work over IMAP/SMTP.",
        "oauth": False,
    },
    "icloud": {
        "label": "iCloud Mail",
        "imap_host": "imap.mail.me.com", "imap_port": 993,
        "smtp_host": "smtp.mail.me.com", "smtp_port": 587,
        "app_password_url": "https://appleid.apple.com",
        "password_hint": "iCloud Mail requires an app-specific password, generated "
                         "under Sign-In and Security at appleid.apple.com.",
        "oauth": False,
    },
    "custom": {
        "label": "Custom (IMAP/SMTP)\u2026",
        "imap_host": "", "imap_port": 993,
        "smtp_host": "", "smtp_port": 587,
        "app_password_url": "",
        "password_hint": "Enter your provider\u2019s IMAP and SMTP servers below "
                         "(your provider\u2019s help pages list the exact values, "
                         "plus whether it needs an app password).",
        "oauth": False,
    },
}
PROVIDER_ORDER = ("gmail", "outlook", "yahoo", "icloud", "custom")
PROVIDER_SETTING = "provider"
CUSTOM_IMAP_HOST_SETTING = "custom_imap_host"
CUSTOM_IMAP_PORT_SETTING = "custom_imap_port"
CUSTOM_SMTP_HOST_SETTING = "custom_smtp_host"
CUSTOM_SMTP_PORT_SETTING = "custom_smtp_port"


def current_provider():
    """The provider id of the configured account (default: ``gmail``)."""
    pid = get_setting(PROVIDER_SETTING, "gmail")
    return pid if pid in PROVIDERS else "gmail"


def set_current_provider(pid):
    set_setting(PROVIDER_SETTING, pid if pid in PROVIDERS else "gmail")


def _as_port(value, default):
    try:
        port = int(str(value).strip())
        return port if 0 < port < 65536 else default
    except (TypeError, ValueError):
        return default


def provider_info(pid=None):
    """Provider settings for ``pid`` (default: current), hosts resolved.

    For ``custom`` the hosts/ports come from user settings; every other
    provider uses the fixed values in :data:`PROVIDERS`.
    """
    pid = pid or current_provider()
    info = dict(PROVIDERS.get(pid) or PROVIDERS["gmail"])
    if pid == "custom":
        info["imap_host"] = (get_setting(CUSTOM_IMAP_HOST_SETTING, "") or "").strip()
        info["imap_port"] = _as_port(get_setting(CUSTOM_IMAP_PORT_SETTING, 993), 993)
        info["smtp_host"] = (get_setting(CUSTOM_SMTP_HOST_SETTING, "") or "").strip()
        info["smtp_port"] = _as_port(get_setting(CUSTOM_SMTP_PORT_SETTING, 587), 587)
    return info


def imap_endpoint():
    """(host, port) of the current provider's IMAP-over-SSL server."""
    info = provider_info()
    return info["imap_host"], info["imap_port"]


def smtp_endpoint():
    """(host, port) of the current provider's SMTP submission server."""
    info = provider_info()
    return info["smtp_host"], info["smtp_port"]


def app_password_url(pid=None):
    """Where to create an app password for ``pid`` ("" when N/A)."""
    return provider_info(pid).get("app_password_url") or ""


def trash_retention_note():
    """Provider-aware footnote for the delete-confirmation dialogs."""
    if current_provider() == "gmail":
        return "(Gmail keeps trashed mail for 30 days.)"
    return "(Trash folders usually keep deleted mail for a while.)"


# Settings keys shared with lookout.oauth (kept here so config never imports it).
AUTH_MODE_SETTING = "auth_mode"
OAUTH_CLIENT_ID_SETTING = "oauth_client_id"
OAUTH_CLIENT_SECRET_SETTING = "oauth_client_secret"


# ---------------------------------------------------------------- storage ---

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------------ credentials ---

def _dpapi_protect(data):
    """Encrypt bytes with the Windows DPAPI (bound to this user account)."""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    blob_in = DATA_BLOB(len(data),
                        ctypes.create_string_buffer(data, max(len(data), 1)))
    blob_out = DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN: never show a decryption prompt.
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0x1,
        ctypes.byref(blob_out))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data):
    """Reverse of _dpapi_protect; only works for this user on this machine."""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    blob_in = DATA_BLOB(len(data),
                        ctypes.create_string_buffer(data, max(len(data), 1)))
    blob_out = DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0x1,
        ctypes.byref(blob_out))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _load_fernet():
    """Non-Windows fallback: Fernet keyed by a local 0600 key file."""
    from cryptography.fernet import Fernet
    if not os.path.exists(FERNET_KEY_PATH):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        key = Fernet.generate_key()
        tmp = FERNET_KEY_PATH + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(key)
        os.replace(tmp, FERNET_KEY_PATH)
        try:
            os.chmod(FERNET_KEY_PATH, 0o600)
        except OSError:
            pass
    with open(FERNET_KEY_PATH, "rb") as fh:
        return Fernet(fh.read())


def _encrypt_text(text):
    """Encode a string as base64 ciphertext the current platform can read."""
    raw = (text or "").encode("utf-8")
    if sys.platform == "win32":
        blob = _dpapi_protect(raw)
    else:
        blob = _load_fernet().encrypt(raw)
    return base64.b64encode(blob).decode("ascii")


def _decrypt_text(token):
    """Reverse of _encrypt_text; returns '' for missing/undecryptable input."""
    if not token:
        return ""
    try:
        blob = base64.b64decode(token.encode("ascii"))
        if sys.platform == "win32":
            raw = _dpapi_unprotect(blob)
        else:
            raw = _load_fernet().decrypt(blob)
        return raw.decode("utf-8")
    except Exception:
        # Ciphertext from another user/machine (or corrupt): treat as missing
        # so the setup dialog can re-collect credentials.
        return ""


def _remove_plaintext_credentials():
    """Migration helper: drop old plain-text entries from config.json."""
    data = load_json(CONFIG_PATH, {})
    if "address" in data or "password" in data:
        data.pop("address", None)
        data.pop("password", None)
        save_json(CONFIG_PATH, data)


def load_credentials(provider=None):
    """Return (address, password) for ``provider``'s stored sign-in.

    ``provider`` defaults to the currently selected one.  Credentials are kept
    per provider in the encrypted file, keyed so more accounts can be added
    later without another migration.  App-password mode reads
    ``~/.lookout/credentials.enc`` (migrating legacy plain-text entries out
    of config.json, and the legacy flat credentials format, on first read).
    OAuth mode reports the signed-in address from the encrypted token file;
    the password slot stays empty there.
    """
    pid = provider or current_provider()
    address = password = ""
    creds = load_json(CREDENTIALS_PATH, None)
    if creds is not None:
        accounts = creds.get("accounts")
        if isinstance(accounts, dict):
            entry = accounts.get(pid) or {}
            address = _decrypt_text(entry.get("address", ""))
            password = _decrypt_text(entry.get("password", ""))
        else:
            # Legacy flat format from older Lookout versions: it was Gmail.
            address = _decrypt_text(creds.get("address", ""))
            password = _decrypt_text(creds.get("password", ""))
            if address or password:
                save_credentials(address, password, "gmail")
                if pid != "gmail":
                    address = password = ""
        # Undecryptable file (e.g. copied from another Windows account):
        # treat both slots as missing and fall through to the OAuth overlay.
    else:
        # Legacy path: older versions stored plain text in config.json.
        data = load_json(CONFIG_PATH, {})
        address = data.get("address", "")
        password = data.get("password", "")
        if address or password:
            save_credentials(address, password, "gmail")
    if (not address and pid == "gmail"
            and get_setting("auth_mode", "password") == "oauth"):
        try:
            from .oauth import signed_in_address
            address = signed_in_address() or ""
        except Exception:
            pass
    return address, password


def save_credentials(address, password, provider=None):
    """Encrypt one provider's credentials and purge plain-text copies.

    Stored per provider (keyed by provider id) so future multi-account support
    needs no further migration.
    """
    pid = provider or current_provider()
    data = load_json(CREDENTIALS_PATH, {})
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    accounts[pid] = {
        "address": _encrypt_text(address.strip()),
        "password": _encrypt_text(password),
    }
    data["accounts"] = accounts
    save_json(CREDENTIALS_PATH, data)
    _remove_plaintext_credentials()


def get_setting(key, default=None):
    """Read a user preference from the config file."""
    return load_json(CONFIG_PATH, {}).get(key, default)


def set_setting(key, value):
    """Write a user preference, keeping all other settings intact."""
    data = load_json(CONFIG_PATH, {})
    data[key] = value
    save_json(CONFIG_PATH, data)


# ---------------------------------------------------------------- helpers ---

def decode_mime_words(value):
    """Turn RFC 2047 encoded header words back into readable text."""
    if not value:
        return ""
    try:
        return "".join(
            part.decode(charset or "utf-8", errors="replace")
            if isinstance(part, bytes) else part
            for part, charset in decode_header(value)
        )
    except Exception:
        return str(value)


def display_name(address):
    """'John Doe <j@x.com>' -> 'John Doe', else the local part."""
    name, addr = parseaddr(address or "")
    name = decode_mime_words(name).strip()
    return name or (addr or "?").split("@")[0]


# ------------------------------------------------------------------- setup ---

class SetupDialog(QDialog):
    """Asks which provider to use and how to sign in to it.

    Providers other than Gmail use an app password (or whatever the custom
    provider requires); only Gmail offers the OAuth mode in this version.
    """

    def __init__(self, parent=None, on_saved=None):
        super().__init__(parent)
        self.on_saved = on_saved
        self._thread = None
        self.setWindowTitle("Account Setup")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._form = form

        self.provider_combo = QComboBox()
        for pid in PROVIDER_ORDER:
            self.provider_combo.addItem(PROVIDERS[pid]["label"], pid)
        self.provider_combo.setCurrentIndex(
            max(self.provider_combo.findData(current_provider()), 0))
        form.addRow("Mail provider:", self.provider_combo)

        self.mode_combo = QComboBox()
        form.addRow("Sign in with:", self.mode_combo)

        self.address_entry = QLineEdit()
        self.password_entry = QLineEdit()
        self.password_entry.setEchoMode(QLineEdit.Password)
        form.addRow("Email address:", self.address_entry)
        form.addRow("App password:", self.password_entry)

        self.client_id_entry = QLineEdit(get_setting(OAUTH_CLIENT_ID_SETTING, ""))
        form.addRow("OAuth client ID:", self.client_id_entry)

        from .oauth import client_secret
        self.secret_entry = QLineEdit(client_secret())
        self.secret_entry.setEchoMode(QLineEdit.Password)
        self.secret_entry.setPlaceholderText("optional \u2014 from the client JSON download")
        form.addRow("OAuth client secret:", self.secret_entry)

        # Custom-provider server fields (visible only for that provider).
        self.imap_host_entry = QLineEdit(get_setting(CUSTOM_IMAP_HOST_SETTING, ""))
        self.imap_port_entry = QLineEdit(str(get_setting(CUSTOM_IMAP_PORT_SETTING, 993)))
        self.smtp_host_entry = QLineEdit(get_setting(CUSTOM_SMTP_HOST_SETTING, ""))
        self.smtp_port_entry = QLineEdit(str(get_setting(CUSTOM_SMTP_PORT_SETTING, 587)))
        self.imap_host_entry.setPlaceholderText("e.g. imap.example.com")
        self.imap_port_entry.setPlaceholderText("993")
        self.smtp_host_entry.setPlaceholderText("e.g. smtp.example.com")
        self.smtp_port_entry.setPlaceholderText("587")
        form.addRow("IMAP host:", self.imap_host_entry)
        form.addRow("IMAP port:", self.imap_port_entry)
        form.addRow("SMTP host:", self.smtp_host_entry)
        form.addRow("SMTP port:", self.smtp_port_entry)
        layout.addLayout(form)

        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        self.mode_combo.currentIndexChanged.connect(self._mode_changed)

        self.hint = QLabel("")
        # Lazy import avoids a circular import (theme -> config -> theme).
        from .theme import is_dark_mode
        self.hint.setStyleSheet(
            "color: %s;" % ("#9e9e9e" if is_dark_mode() else "#666"))
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        buttons = QHBoxLayout()
        self.open_btn = QPushButton("Open app-password page")
        self.open_btn.clicked.connect(self._open_help)
        buttons.addWidget(self.open_btn)
        buttons.addStretch(1)
        self.save_btn = QPushButton("Save")
        self.save_btn.clicked.connect(self._save)
        self.save_btn.setDefault(True)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.cancel_btn)
        layout.addLayout(buttons)

        self._provider_changed()
        self.exec_()

    # ------------------------------------------------------------- modes ---

    def _selected_provider(self):
        return self.provider_combo.currentData() or "gmail"

    def _oauth_mode_active(self):
        """True when the dialog is showing Google OAuth sign-in."""
        return (bool(PROVIDERS.get(self._selected_provider(), {}).get("oauth"))
                and self.mode_combo.count() > 1
                and self.mode_combo.currentIndex() == 0)

    def _provider_changed(self, _index=None):
        """Rebuild the sign-in modes and fields for the chosen provider."""
        pid = self._selected_provider()
        info = PROVIDERS.get(pid) or PROVIDERS["gmail"]

        # The mode list depends on the provider: only Gmail offers OAuth.
        self.mode_combo.blockSignals(True)
        self.mode_combo.clear()
        if info.get("oauth"):
            self.mode_combo.addItems(["Google sign-in (OAuth)", "App password"])
            self.mode_combo.setCurrentIndex(
                0 if get_setting("auth_mode", "password") == "oauth" else 1)
        else:
            self.mode_combo.addItem("App password")
        self.mode_combo.blockSignals(False)

        # Pre-fill whatever is stored for this provider.
        address, password = load_credentials(pid)
        self.address_entry.setText(address)
        self.password_entry.setText(password)

        self._mode_changed()

    def _mode_changed(self, _index=None):
        """Show only the fields the current provider/mode needs."""
        pid = self._selected_provider()
        info = PROVIDERS.get(pid) or PROVIDERS["gmail"]
        oauth = self._oauth_mode_active()
        custom = pid == "custom"
        for widget, visible in ((self.address_entry, not oauth),
                                (self.password_entry, not oauth),
                                (self.client_id_entry, oauth),
                                (self.secret_entry, oauth),
                                (self.imap_host_entry, custom),
                                (self.imap_port_entry, custom),
                                (self.smtp_host_entry, custom),
                                (self.smtp_port_entry, custom)):
            widget.setVisible(visible)
            label = self._form.labelForField(widget)
            if label is not None:
                label.setVisible(visible)
        self.open_btn.setVisible(bool(info.get("app_password_url")) or oauth)
        if oauth:
            self.hint.setText(
                "OAuth needs a free \u201cDesktop app\u201d client ID from the "
                "Google Cloud Console (consent screen: External, with yourself "
                "as a test user). Google\u2019s token endpoint may also require "
                "the client secret from the same JSON download \u2014 paste it "
                "above if sign-in fails with \u201cclient_secret is missing\u201d.")
            self.open_btn.setText("Open Google Cloud credentials page")
            self.save_btn.setText("Sign in with Google\u2026")
        else:
            self.hint.setText(info.get("password_hint") or "")
            self.open_btn.setText("Open app-password page")
            self.save_btn.setText("Save")

    def _open_help(self):
        if self._oauth_mode_active():
            from .oauth import CLOUD_CONSOLE_URL
            webbrowser.open(CLOUD_CONSOLE_URL)
            return
        url = app_password_url(self._selected_provider())
        if url:
            webbrowser.open(url)

    def _save(self):
        pid = self._selected_provider()
        if pid == "custom":
            imap_host = self.imap_host_entry.text().strip()
            smtp_host = self.smtp_host_entry.text().strip()
            if not imap_host or not smtp_host:
                QMessageBox.warning(
                    self, "Account Setup",
                    "Enter both an IMAP host and an SMTP host for your "
                    "custom provider.")
                return
            set_setting(CUSTOM_IMAP_HOST_SETTING, imap_host)
            set_setting(CUSTOM_IMAP_PORT_SETTING, self.imap_port_entry.text().strip())
            set_setting(CUSTOM_SMTP_HOST_SETTING, smtp_host)
            set_setting(CUSTOM_SMTP_PORT_SETTING, self.smtp_port_entry.text().strip())
        if self._oauth_mode_active():
            set_current_provider(pid)
            self._start_oauth()
            return
        address = self.address_entry.text().strip()
        password = self.password_entry.text().strip()
        if "@" not in address:
            QMessageBox.warning(self, "Account Setup",
                                "Please enter a full email address.")
            return
        if not password:
            QMessageBox.warning(self, "Account Setup",
                                "Please enter an app password.")
            return
        set_current_provider(pid)
        save_credentials(address, password, pid)
        from .oauth import set_auth_mode
        set_auth_mode("password")
        if self.on_saved:
            self.on_saved(address)
        self.accept()

    def _start_oauth(self):
        cid = self.client_id_entry.text().strip()
        if not cid:
            QMessageBox.warning(
                self, "Account Setup",
                "Enter your Google OAuth client ID first.\n\n"
                "Create a free \u201cDesktop app\u201d client at "
                "console.cloud.google.com \u2014 see README.md for the steps.")
            return
        from .oauth import authorize
        from .worker import run_async
        self._set_busy(True)
        self._thread = run_async(authorize, self._oauth_done,
                                 self._oauth_failed, cid,
                                 self.secret_entry.text().strip())

    def _set_busy(self, busy):
        for widget in (self.save_btn, self.cancel_btn, self.mode_combo,
                       self.client_id_entry, self.secret_entry):
            widget.setEnabled(not busy)

    def _oauth_done(self, address):
        self._set_busy(False)
        if self.on_saved:
            self.on_saved(address)
        self.accept()

    def _oauth_failed(self, error):
        self._set_busy(False)
        QMessageBox.critical(self, "Google sign-in failed", str(error))


# ----------------------------------------------------------- address book ---

class AddressBookDialog(QDialog):
    """Simple persisted list of contacts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Address Book")
        self.resize(420, 380)
        self.addresses = sorted(set(load_json(ADDRESSES_PATH, [])))

        layout = QVBoxLayout(self)
        self.list_widget = QListWidget()
        layout.addWidget(self.list_widget, 1)

        buttons = QHBoxLayout()
        add_btn = QPushButton("Add\u2026")
        add_btn.clicked.connect(self._add)
        remove_btn = QPushButton("Remove")
        remove_btn.clicked.connect(self._remove)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(add_btn)
        buttons.addWidget(remove_btn)
        buttons.addStretch(1)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

        self._refresh()
        self.list_widget.itemDoubleClicked.connect(lambda _item: self.accept())
        self.exec_()

    def selected_address(self):
        item = self.list_widget.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _refresh(self):
        self.list_widget.clear()
        for addr in self.addresses:
            item = QListWidgetItem("%s  <%s>" % (display_name(addr), addr))
            item.setData(Qt.UserRole, addr)
            self.list_widget.addItem(item)

    def _add(self):
        addr, ok = QInputDialog.getText(self, "Add contact", "Email address:")
        if not ok or not addr:
            return
        _, parsed = parseaddr(addr)
        if "@" not in parsed:
            QMessageBox.warning(self, "Add contact",
                                'Could not understand "%s".' % addr)
            return
        if parsed not in self.addresses:
            self.addresses.append(parsed)
            self.addresses.sort(key=str.lower)
            save_json(ADDRESSES_PATH, self.addresses)
            self._refresh()

    def _remove(self):
        item = self.list_widget.currentItem()
        if item is None:
            return
        self.addresses.remove(item.data(Qt.UserRole))
        save_json(ADDRESSES_PATH, self.addresses)
        self._refresh()