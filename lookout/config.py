#!/usr/bin/env python3
"""Settings, persistence and shared helpers for Lookout.

Everything that stores or interprets user data lives here: config files,
accounts and credentials, the address book, plus the small text helpers
that the inbox and compose modules share.

Accounts are first-class: the user may keep any number of mail accounts
(several per provider), listed in ``~/.lookout/accounts.json`` with the
active one marked.  Passwords stay encrypted in ``credentials.enc``,
keyed by account id.  First launch (or first run after upgrading from a
single-account version) migrates the old single-account state into the
new store automatically.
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
ACCOUNTS_PATH = os.path.join(CONFIG_DIR, "accounts.json")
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


def _as_port(value, default):
    try:
        port = int(str(value).strip())
        return port if 0 < port < 65536 else default
    except (TypeError, ValueError):
        return default


# Settings keys shared with lookout.oauth (kept here so config never imports it).
AUTH_MODE_SETTING = "auth_mode"
OAUTH_CLIENT_ID_SETTING = "oauth_client_id"
OAUTH_CLIENT_SECRET_SETTING = "oauth_client_secret"


# ---------------------------------------------------------------- accounts ---

class Account(object):
    """One configured mail account.

    ``id`` is a stable, readable key (``"provider:address"``) used to look
    up the encrypted password in credentials.enc.  ``auth`` is
    ``"password"`` or ``"oauth"`` (Google sign-in).  Custom-provider
    accounts carry their own IMAP/SMTP hosts and ports.
    """

    def __init__(self, acct_id, provider, address="", auth="password",
                 imap_host="", imap_port=993, smtp_host="", smtp_port=587):
        self.id = acct_id
        self.provider = provider if provider in PROVIDERS else "gmail"
        self.address = (address or "").strip()
        self.auth = "oauth" if auth == "oauth" else "password"
        self.imap_host = (imap_host or "").strip()
        self.imap_port = _as_port(imap_port, 993)
        self.smtp_host = (smtp_host or "").strip()
        self.smtp_port = _as_port(smtp_port, 587)

    def provider_info(self):
        """Provider settings for this account, hosts resolved.

        For ``custom`` the hosts/ports come from the account record;
        every other provider uses the fixed values in :data:`PROVIDERS`.
        """
        info = dict(PROVIDERS.get(self.provider) or PROVIDERS["gmail"])
        if self.provider == "custom":
            info["imap_host"] = self.imap_host
            info["imap_port"] = self.imap_port
            info["smtp_host"] = self.smtp_host
            info["smtp_port"] = self.smtp_port
        return info

    def imap_endpoint(self):
        """(host, port) of this account's IMAP-over-SSL server."""
        info = self.provider_info()
        return info["imap_host"], info["imap_port"]

    def smtp_endpoint(self):
        """(host, port) of this account's SMTP submission server."""
        info = self.provider_info()
        return info["smtp_host"], info["smtp_port"]

    def app_password_url(self):
        """Where to create an app password for this account ("" when N/A)."""
        return self.provider_info().get("app_password_url") or ""

    def trash_retention_note(self):
        """Provider-aware footnote for delete-confirmation dialogs."""
        if self.provider == "gmail":
            return "(Gmail keeps trashed mail for 30 days.)"
        return "(Trash folders usually keep deleted mail for a while.)"

    def can_connect(self):
        """True when the stored credentials look complete enough to try."""
        if not self.address:
            return False
        if self.auth == "oauth":
            return True
        return bool(self.password())

    def password(self):
        """The decrypted stored password ("" when none / not decryptable)."""
        if self.id in _PW_CACHE:
            return _PW_CACHE[self.id]
        entry = load_json(CREDENTIALS_PATH, {}).get("accounts", {})
        entry = entry.get(self.id) or {}
        password = _decrypt_text(entry.get("password", ""))
        _PW_CACHE[self.id] = password
        return password

    def credentials(self):
        """(address, password) for signing in; password is "" for OAuth."""
        if self.auth == "oauth":
            return self.address, ""
        return self.address, self.password()

    def __repr__(self):
        return "<Account %s>" % self.id


_ACCOUNTS = None   # cached list[Account]; None = not loaded yet
_ACTIVE_ID = None  # cached active account id
_PW_CACHE = {}     # account id -> decrypted password (avoids repeated DPAPI)


def _account_from_record(record):
    return Account(
        record.get("id") or "",
        record.get("provider") or "gmail",
        record.get("address", ""),
        record.get("auth", "password"),
        record.get("imap_host", ""),
        record.get("imap_port", 993),
        record.get("smtp_host", ""),
        record.get("smtp_port", 587),
    )


def _record_from_account(acct):
    record = {
        "id": acct.id,
        "provider": acct.provider,
        "address": acct.address,
        "auth": acct.auth,
    }
    if acct.provider == "custom":
        record["imap_host"] = acct.imap_host
        record["imap_port"] = acct.imap_port
        record["smtp_host"] = acct.smtp_host
        record["smtp_port"] = acct.smtp_port
    return record


def _migrate_single_account():
    """Build the account store from pre-multi-account Lookout state.

    Reads whatever older versions left behind (``config.json`` provider /
    auth-mode / custom-host settings, the provider-keyed or flat
    ``credentials.enc``) and writes ``accounts.json``.  Returns the list
    of migrated accounts (possibly empty on a true first run).
    """
    cfg = load_json(CONFIG_PATH, {})
    creds = load_json(CREDENTIALS_PATH, None)
    accounts = []
    if isinstance(creds, dict):
        legacy = creds.get("accounts")
        if isinstance(legacy, dict):
            for pid, entry in legacy.items():
                if pid not in PROVIDERS or not isinstance(entry, dict):
                    continue
                address = _decrypt_text(entry.get("address", ""))
                password = _decrypt_text(entry.get("password", ""))
                if not address and not password:
                    continue
                accounts.append((pid, address, password))
        elif (creds.get("address") or creds.get("password")):
            # Legacy flat format from older Lookout versions: it was Gmail.
            accounts.append(("gmail",
                            _decrypt_text(creds.get("address", "")),
                            _decrypt_text(creds.get("password", ""))))
    if not accounts and (cfg.get("address") or cfg.get("password")):
        # Even older: plain text in config.json.
        accounts.append(("gmail", cfg.get("address", ""),
                        cfg.get("password", "")))

    migrated = []
    oauth_mode = cfg.get(AUTH_MODE_SETTING, "password") == "oauth"
    for pid, address, password in accounts:
        acct = Account("%s:%s" % (pid, (address or "").lower()), pid,
                      address=address,
                      auth="oauth" if (pid == "gmail" and oauth_mode)
                      else "password")
        if pid == "custom":
            acct.imap_host = (cfg.get(CUSTOM_IMAP_HOST_SETTING, "") or "").strip()
            acct.imap_port = _as_port(cfg.get(CUSTOM_IMAP_PORT_SETTING), 993)
            acct.smtp_host = (cfg.get(CUSTOM_SMTP_HOST_SETTING, "") or "").strip()
            acct.smtp_port = _as_port(cfg.get(CUSTOM_SMTP_PORT_SETTING), 587)
        migrated.append((acct, password))

    # Pick the active account: the one the old settings pointed at.
    legacy_pid = cfg.get(PROVIDER_SETTING)
    active = None
    for acct, _password in migrated:
        if acct.provider == legacy_pid:
            active = acct
            break
    if active is None and migrated:
        active = migrated[0][0]

    # Persist: accounts.json plus credentials.enc re-keyed by account id.
    data = {"active_id": active.id if active else "",
            "accounts": [_record_from_account(a) for a, _p in migrated]}
    save_json(ACCOUNTS_PATH, data)
    enc = {}
    for acct, password in migrated:
        enc[acct.id] = {
            "address": _encrypt_text(acct.address),
            "password": _encrypt_text(password) if acct.auth == "password" else "",
        }
    save_json(CREDENTIALS_PATH, {"accounts": enc})
    _remove_plaintext_credentials()
    for acct, password in migrated:
        if acct.auth == "password":
            _PW_CACHE[acct.id] = password
    return [acct for acct, _p in migrated]


def _load_accounts():
    """Read (or migrate) the account store; caches the result."""
    global _ACCOUNTS, _ACTIVE_ID
    if _ACCOUNTS is not None:
        return _ACCOUNTS
    data = load_json(ACCOUNTS_PATH, None)
    records = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(records, list):
        records = None
    if records is None:
        _ACCOUNTS = _migrate_single_account()
        # Re-read: the migration wrote accounts.json (with the active id).
        data = load_json(ACCOUNTS_PATH, {})
    else:
        _ACCOUNTS = [_account_from_record(r)
                     for r in records if isinstance(r, dict) and r.get("id")]
    _ACTIVE_ID = data.get("active_id", "") if isinstance(data, dict) else ""
    # Validate the cached active id against the loaded list.
    if not any(a.id == _ACTIVE_ID for a in _ACCOUNTS):
        _ACTIVE_ID = _ACCOUNTS[0].id if _ACCOUNTS else ""
    return _ACCOUNTS


def list_accounts():
    """All configured accounts, in stored order."""
    return list(_load_accounts())


def active_account():
    """The Account the app currently acts on (None when none configured)."""
    accounts = _load_accounts()
    for acct in accounts:
        if acct.id == _ACTIVE_ID:
            return acct
    return accounts[0] if accounts else None


def set_active_account(acct_id):
    """Make ``acct_id`` the active account (no-op when unknown)."""
    global _ACTIVE_ID
    accounts = _load_accounts()
    if not any(a.id == acct_id for a in accounts):
        return
    _ACTIVE_ID = acct_id
    data = load_json(ACCOUNTS_PATH, {})
    if isinstance(data, dict):
        data["active_id"] = acct_id
        save_json(ACCOUNTS_PATH, data)


def add_account(acct, password=None, make_active=True):
    """Append a new account (replacing one with the same id) and persist.

    ``password`` is the app-password to encrypt into credentials.enc; pass
    ``""`` to clear the stored slot, or ``None`` to keep whatever is
    already stored for this account id.
    """
    accounts = _load_accounts()
    accounts[:] = [a for a in accounts if a.id != acct.id]
    accounts.append(acct)
    _save_account_store()
    if password is not None:
        _store_encrypted_credentials(acct.id,
                                     _encrypt_text(acct.address),
                                     _encrypt_text(password))
        _PW_CACHE[acct.id] = password
    if make_active:
        set_active_account(acct.id)


def remove_account(acct_id):
    """Delete an account and its stored password; returns True on removal."""
    global _ACTIVE_ID
    accounts = _load_accounts()
    remaining = [a for a in accounts if a.id != acct_id]
    if len(remaining) == len(accounts):
        return False
    accounts[:] = remaining
    _save_account_store()
    _PW_CACHE.pop(acct_id, None)
    creds = load_json(CREDENTIALS_PATH, {})
    stored = creds.get("accounts") if isinstance(creds, dict) else None
    if isinstance(stored, dict) and stored.pop(acct_id, None) is not None:
        save_json(CREDENTIALS_PATH, creds)
    if _ACTIVE_ID == acct_id:
        _ACTIVE_ID = remaining[0].id if remaining else ""
        set_active_account(_ACTIVE_ID)
    return True


def _save_account_store():
    """Write the cached account list back to accounts.json."""
    save_json(ACCOUNTS_PATH, {
        "active_id": _ACTIVE_ID or (_ACCOUNTS[0].id if _ACCOUNTS else ""),
        "accounts": [_record_from_account(a) for a in (_ACCOUNTS or [])],
    })


def _store_encrypted_credentials(acct_id, address_enc, password_enc):
    data = load_json(CREDENTIALS_PATH, {})
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
    accounts[acct_id] = {"address": address_enc, "password": password_enc}
    data["accounts"] = accounts
    save_json(CREDENTIALS_PATH, data)
    _remove_plaintext_credentials()


def current_provider():
    """The provider id of the active account (default: ``gmail``)."""
    acct = active_account()
    return acct.provider if acct else "gmail"


def provider_info(acct=None):
    """Provider settings for ``acct`` (default: active), hosts resolved."""
    acct = acct or active_account()
    if acct is None:
        return dict(PROVIDERS["gmail"])
    return acct.provider_info()


def imap_endpoint(acct=None):
    """(host, port) of ``acct``'s IMAP-over-SSL server (default: active)."""
    acct = acct or active_account()
    if acct is None:
        return "", 993
    return acct.imap_endpoint()


def smtp_endpoint(acct=None):
    """(host, port) of ``acct``'s SMTP submission server (default: active)."""
    acct = acct or active_account()
    if acct is None:
        return "", 587
    return acct.smtp_endpoint()


def app_password_url(pid=None):
    """Where to create an app password for provider ``pid`` ("" when N/A).

    ``pid`` names a provider from :data:`PROVIDERS`; without it, the active
    account's provider is used.
    """
    if pid:
        return (PROVIDERS.get(pid) or {}).get("app_password_url") or ""
    return provider_info().get("app_password_url") or ""


def trash_retention_note(acct=None):
    """Provider-aware footnote for the delete-confirmation dialogs."""
    acct = acct or active_account()
    if acct is not None and acct.provider == "gmail":
        return "(Gmail keeps trashed mail for 30 days.)"
    return "(Trash folders usually keep deleted mail for a while.)"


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


def load_credentials(acct=None):
    """Return (address, password) for ``acct`` (default: the active one).

    App-password accounts read their slot from the encrypted credentials
    file; OAuth accounts report their address with an empty password.  The
    first call after an upgrade migrates the old single-account state.
    """
    acct = acct or active_account()
    if acct is None:
        return "", ""
    return acct.address, acct.password() if acct.auth == "password" else ""


def save_credentials(address, password, acct=None):
    """Store one account's credentials encrypted, purging plain-text copies.

    ``acct`` defaults to the active account; passing an Account updates its
    slots in place.
    """
    acct = acct or active_account()
    if acct is None:
        return
    acct.address = (address or "").strip()
    _store_encrypted_credentials(acct.id,
                                 _encrypt_text(acct.address),
                                 _encrypt_text(password or ""))
    _PW_CACHE[acct.id] = password or ""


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
    """Adds or edits one mail account.

    With ``account=None`` the dialog adds a new account (and makes it the
    active one); passing an existing Account edits it in place.  Providers
    other than Gmail use an app password (or whatever the custom provider
    requires); only Gmail offers the OAuth mode in this version.
    """

    def __init__(self, parent=None, on_saved=None, account=None):
        super().__init__(parent)
        self.on_saved = on_saved
        self._account = account
        self._thread = None
        self.setWindowTitle("Edit account" if account else "Add account")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._form = form

        self.provider_combo = QComboBox()
        for pid in PROVIDER_ORDER:
            self.provider_combo.addItem(PROVIDERS[pid]["label"], pid)
        initial_pid = account.provider if account else current_provider()
        self.provider_combo.setCurrentIndex(
            max(self.provider_combo.findData(initial_pid), 0))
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
        self.client_id_entry.setToolTip(
            "Shared by all Google accounts on this machine.")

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
                0 if (self._account and self._account.auth == "oauth") else 1)
        else:
            self.mode_combo.addItem("App password")
        self.mode_combo.blockSignals(False)

        # Pre-fill the account being edited; a new account starts blank,
        # except for the custom-provider server fields (shared defaults).
        if self._account is not None:
            self.address_entry.setText(self._account.address)
            self.password_entry.setText(self._account.password())
        elif pid == "custom":
            self.imap_host_entry.setText(get_setting(CUSTOM_IMAP_HOST_SETTING, ""))
            self.imap_port_entry.setText(
                str(get_setting(CUSTOM_IMAP_PORT_SETTING, 993)))
            self.smtp_host_entry.setText(get_setting(CUSTOM_SMTP_HOST_SETTING, ""))
            self.smtp_port_entry.setText(
                str(get_setting(CUSTOM_SMTP_PORT_SETTING, 587)))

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

    def _new_account_id(self, pid, address):
        """A unique ``provider:address`` id for a new account."""
        base = "%s:%s" % (pid, (address or "").lower())
        existing = {a.id for a in list_accounts()}
        if base not in existing:
            return base
        n = 2
        while "%s#%d" % (base, n) in existing:
            n += 1
        return "%s#%d" % (base, n)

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
        if self._account is not None:
            # Editing in place: keep the id (and thus the stored password
            # slot); the provider may have changed.
            self._account.provider = pid
            self._account.auth = "password"
            self._account.address = address
            acct = self._account
        else:
            acct = Account(self._new_account_id(pid, address), pid,
                          address=address, auth="password")
        if pid == "custom":
            acct.imap_host = self.imap_host_entry.text().strip()
            acct.imap_port = self.imap_port_entry.text().strip() or 993
            acct.smtp_host = self.smtp_host_entry.text().strip()
            acct.smtp_port = self.smtp_port_entry.text().strip() or 587
        add_account(acct, password=password, make_active=True)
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
        pid = "gmail"
        if self._account is not None:
            self._account.provider = pid
            self._account.auth = "oauth"
            self._account.address = address
            acct = self._account
        else:
            acct = Account(self._new_account_id(pid, address), pid,
                          address=address, auth="oauth")
        add_account(acct, password="", make_active=True)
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