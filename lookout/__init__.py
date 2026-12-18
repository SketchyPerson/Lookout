#!/usr/bin/env python3
"""Lookout - a small desktop email client for Gmail.

A PyQt5 email client, split into focused sub-modules:

    lookout.config   settings, persistence, users (address book)
    lookout.inbox    reading messages over IMAP
    lookout.compose  sending messages over SMTP
    lookout.worker   tiny helper for running blocking work off the UI thread

The package re-exports the full public API so callers can simply
``import lookout`` (or use ``lookout_client.py`` as the entry point).
"""

from .config import (
    APP_NAME,
    APP_PASSWORD_URL,
    CONFIG_DIR,
    CONFIG_PATH,
    ADDRESSES_PATH,
    CREDENTIALS_PATH,
    SMTP_HOST,
    SMTP_PORT,
    IMAP_HOST,
    IMAP_PORT,
    load_json,
    save_json,
    load_credentials,
    save_credentials,
    get_setting,
    set_setting,
    decode_mime_words,
    display_name,
    SetupDialog,
    AddressBookDialog,
)
from .inbox import InboxWindow, MessageViewer
from .compose import ComposeDialog, parse_recipient_list
from .oauth import (
    OAUTH_TOKENS_PATH,
    OAuthError,
    auth_mode,
    have_account,
    sign_out,
)
from .theme import (
    apply_dark_mode,
    is_dark_mode,
    toggle_dark_mode,
    load_saved_preference,
)

__all__ = [
    # constants / settings
    "APP_NAME",
    "APP_PASSWORD_URL",
    "get_setting",
    "set_setting",
    "CONFIG_DIR",
    "CONFIG_PATH",
    "ADDRESSES_PATH",
    "CREDENTIALS_PATH",
    "OAUTH_TOKENS_PATH",
    "SMTP_HOST",
    "SMTP_PORT",
    "IMAP_HOST",
    "IMAP_PORT",
    # persistence
    "load_json",
    "save_json",
    "load_credentials",
    "save_credentials",
    # OAuth / sign-in
    "OAuthError",
    "auth_mode",
    "have_account",
    "sign_out",
    # text helpers
    "decode_mime_words",
    "display_name",
    "parse_recipient_list",
    # UI
    "SetupDialog",
    "AddressBookDialog",
    "InboxWindow",
    "MessageViewer",
    "ComposeDialog",
    # theming (dark mode)
    "apply_dark_mode",
    "is_dark_mode",
    "toggle_dark_mode",
    "load_saved_preference",
]