#!/usr/bin/env python3
"""Lookout - a small desktop email client for Gmail, Outlook.com,
Yahoo Mail, iCloud Mail and custom IMAP providers.

A PyQt5 email client, split into focused sub-modules:

    lookout.config   settings, accounts, persistence, address book
    lookout.inbox    reading messages over IMAP
    lookout.compose  sending messages over SMTP
    lookout.worker   tiny helper for running blocking work off the UI thread

Multiple mail accounts are supported: they live in ~/.lookout/accounts.json
with one marked active; the active account is what "Check inbox" and "New
message" act on.  The package re-exports the full public API so callers
can simply ``import lookout`` (or use ``lookout_client.py`` as the entry
point).
"""

from .config import (
    APP_NAME,
    CONFIG_DIR,
    CONFIG_PATH,
    ACCOUNTS_PATH,
    ADDRESSES_PATH,
    CREDENTIALS_PATH,
    PROVIDERS,
    PROVIDER_ORDER,
    Account,
    current_provider,
    list_accounts,
    active_account,
    set_active_account,
    add_account,
    remove_account,
    provider_info,
    imap_endpoint,
    smtp_endpoint,
    app_password_url,
    trash_retention_note,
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
from .inbox import InboxWindow, MessageViewer, prefetch_inbox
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
    "get_setting",
    "set_setting",
    "CONFIG_DIR",
    "CONFIG_PATH",
    "ACCOUNTS_PATH",
    "ADDRESSES_PATH",
    "CREDENTIALS_PATH",
    "OAUTH_TOKENS_PATH",
    # providers
    "PROVIDERS",
    "PROVIDER_ORDER",
    "current_provider",
    "provider_info",
    "imap_endpoint",
    "smtp_endpoint",
    "app_password_url",
    "trash_retention_note",
    # accounts
    "Account",
    "list_accounts",
    "active_account",
    "set_active_account",
    "add_account",
    "remove_account",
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
    "prefetch_inbox",
    # theming (dark mode)
    "apply_dark_mode",
    "is_dark_mode",
    "toggle_dark_mode",
    "load_saved_preference",
]