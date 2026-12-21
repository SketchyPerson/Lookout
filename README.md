# Lookout

A small desktop email client for **Gmail, Outlook.com, Yahoo Mail, iCloud
Mail, and any custom IMAP provider**, rebuilt with PyQt5. Mail logic (IMAP/SMTP) uses the Python standard library.

Lookout adds Google OAuth 2.0 sign-in as an alternative to app
passwords: pick "Google sign-in (OAuth)" in Account settings, and the app
signs you in through your browser (authorization code + PKCE, no client
secret). Tokens are encrypted at rest in their own file,
`~/.lookout/oauth.enc` (Windows DPAPI, Fernet elsewhere), and access
tokens are refreshed transparently via the refresh token. IMAP and SMTP
both authenticate with XOAUTH2.

Lookout includes an optional dark mode (Settings menu → "Dark mode"),
including the native dark title bar on Windows 10/11.

This version adds:

- **Multi-account** — keep any number of mail accounts in one window,
  including several per provider. The main window's account switcher picks
  which mailbox "Check inbox" and "New message" act on; "Add account…"
  signs in a new one and "Remove" drops the selected one. Each inbox window
  keeps showing the account it was opened with, and OAuth tokens for
  different Google accounts are stored side by side. Upgrading from a
  single-account version migrates your existing sign-in automatically.
- **Search** — a search box in the inbox toolbar queries the current
  folder over IMAP: `from:x`, `to:x`, `subject:x`, `before:2026-01-01`
  / `after:...` (dates in several common formats), and bare words (OR-ed,
  like Gmail). Quoted values may contain spaces: `from:"john smith"`.
  Press Enter to search; clear the box and press Enter to go back.
- **Reply / Forward / Delete** — the message viewer has Reply and Forward
  buttons. Reply prefers the message's Reply-To, avoids doubling "Re:",
  and quotes the original with `>` prefixes (HTML mail is stripped to text
  for the quote). Forward includes an original-headers banner. Delete moves
  the viewed message to Trash (or deletes it permanently when viewing
  Trash), with confirmation, then refreshes the listing.
- **Attachments** — the compose window has an "Add files…" list; files can
  also be dragged onto the window. Files are sent as proper MIME parts
  (type guessed per file) and read on the background thread.
- **Unread / read state** — unread rows are bold. Opening a message marks
  it read on the server; right-click a row for "Mark as read" /
  "Mark as unread".
- **Connection resilience** — IMAP/SMTP calls retry transient network
  failures with exponential backoff (auth errors still fail fast), and the
  inbox keeps cached mail on screen during an outage instead of nagging
  you with a modal for every failure.
- **Bulk selection** — the inbox list now supports selecting multiple
  messages: Ctrl+click toggles rows, Shift+click selects a range, Ctrl+A
  selects all. "Mark as read/unread" and Move to Trash/Delete act on every
  selected message. (Bug fix: the message list was left in Qt's default
  single-selection mode, which silently swallowed Ctrl/Shift clicks.)
- **Message context menu** — right-click selected rows for "Mark as read",
  "Mark as unread", a "Move to" submenu with every other folder, and Move
  to Trash ("Delete Forever" when viewing Trash).
- **Folder management** — right-click the folder dropdown to create a new
  folder ("Create folder…") or delete the current one ("Delete folder",
  disabled on INBOX). Deletion is refused server-side unless the folder is
  empty, so no mail is ever lost by a stray click.
- **Instant-open body cache** — message bodies for the page currently
  listed in an inbox window are fetched in the background right after the
  listing appears, so double-clicking a row usually opens it instantly
  instead of waiting for a per-message IMAP round trip. The cache lives
  only in memory (never on disk), is keyed per account+folder+IMAP UID —
  the message's stable identity, unlike the volatile sequence number that
  shifts whenever mail is expunged — and is pruned to the current page on
  every refresh (hard cap: 150 MB, FIFO eviction), so storage use stays
  minimal. Opening a message still marks it read on the server (in the
  background on a cache hit).
- **Startup prefetch** — the active account's inbox begins loading in the
  background the moment the main window appears (and again whenever an
  account is saved), so "Check inbox" opens with current headers almost
  instantly. The local listing cache is now keyed per account *and* folder,
  so several accounts keep their cached listings side by side; the old
  single-slot cache file is migrated automatically on first save. Opening
  the inbox within 15 seconds of a cache write skips the redundant fetch.

--- Requirements

- Python 3.8+
- PyQt5 (`pip install PyQt5`)
- Optional: PyQtWebEngine (`pip install PyQtWebEngine`) for full
  browser-grade HTML rendering. Without it, HTML mail is shown with
  Qt's rich-text engine (QTextBrowser), which still renders tables,
  fonts, colors, images and links.

--- Providers

Account settings (Settings menu → "Account settings…") starts with a
**Mail provider** choice. Accounts are stored separately (keyed by account),
encrypted at rest; add as many as you like with the main window's
"Add account…" button:

| Provider | Sign-in | Notes |
|---|---|---|
| Gmail | Google OAuth or app password | App passwords require 2-Step Verification |
| Outlook.com | App password | Microsoft has retired basic IMAP/SMTP auth for personal accounts; app-password sign-in only works where the account or tenant still allows it |
| Yahoo Mail | App password | Generate one under Account security → App passwords |
| iCloud Mail | App-specific password | Generate at appleid.apple.com (Sign-In and Security) |
| Custom (IMAP/SMTP)… | Password | Enter any provider's IMAP/SMTP hosts and ports |

--- Run

python lookout_client.py

First run asks which provider to use and how you want to sign in:

**Google sign-in (OAuth)** — one-time setup (~5 minutes):

1. Open [Google Cloud Console → Credentials](https://console.cloud.google.com/apis/credentials)
   and create a project (or pick an existing one).
2. Configure the **OAuth consent screen** (Google Auth Platform →
   Branding/consent): choose **External**, fill in the app name, and add
   yourself under **Test users**. (While the app stays in "Testing",
   Google shows an "unverified app" warning at sign-in — click
   *Advanced → Go to … (unsafe)* to proceed; it's your own client.)
3. **Create credentials → OAuth client ID → Desktop app**, then copy the
   client ID (ends in `.apps.googleusercontent.com`). The JSON download for
   that client also contains a `client_secret` — Google's token endpoint
   requires it for desktop clients, so keep it handy too.
4. Paste the client ID (and secret, if Google asks for it) into Account
   settings (Settings menu → "Account settings…"), choose **Google
   sign-in (OAuth)**, and click **Sign in with Google…**.
   Your browser opens for consent; tokens are stored encrypted afterwards.
   (The secret is stored encrypted as well; for a desktop client it is not
   a true secret — PKCE plus the loopback redirect is what protects you.)

**App password** — your address plus a provider-specific app password
(Gmail: https://myaccount.google.com/apppasswords, requires 2-Step
Verification; Yahoo Mail and iCloud Mail also require app passwords; custom
IMAP providers vary).

You can switch providers and sign-in modes at any time in Account settings.
(OAuth sign-in is Google-only in this version.)

--- Structure

- `lookout_client.py` — entry point, main window
- `lookout/config.py` — settings, the provider registry (Gmail, Outlook.com,
  Yahoo Mail, iCloud Mail, custom IMAP/SMTP), the account store, credentials,
  address book; user preferences persist in `~/.lookout/config.json` and the
  account list (with the active account marked) in `~/.lookout/accounts.json`
- Credentials (address + app password, keyed per account) are encrypted at
  rest in their own file, `~/.lookout/credentials.enc` — Windows DPAPI on Windows
  (bound to your user account), Fernet with a local key file elsewhere.
  Older plain-text copies in `config.json` are migrated and removed
  automatically on first read.
- `lookout/cache.py` — local cache of the newest page per account+folder
  (`~/.lookout/inbox_cache.json`, keyed `address|FOLDER`; the older
  single-slot format is migrated on first save). The listing appears
  instantly on launch from cache, then refreshes in the background.
  `prefetch_inbox()` (in `lookout/inbox.py`, re-exported by the package)
  warms the active account's INBOX cache on a background thread right
  after the main window shows, so opening the inbox is instant.
- Folder browsing: a dropdown next to Refresh lists the account's IMAP
  folders (INBOX, [Gmail]/Trash, labels, …); pick one to browse it
- Deleting: select rows in any folder (Ctrl/Shift for several) and use the
  folder-aware button — "Move to Trash" in INBOX, "Delete Forever" in Trash,
  "Move to Trash" in other folders. Messages are COPY'd to [Gmail]/Trash
  before being expunged from the source, because Gmail's server-side IMAP
  setting "when expunged from the last visible folder: archive" would
  otherwise archive deleted mail instead of trashing it.
- `lookout/inbox.py` — IMAP inbox listing (paginated, 50 per page with
  Newer/Older buttons) + message viewer (Reply/Forward buttons, bold
  unread rows, right-click flag menu). The main window's Settings menu
  has a "Number pages from newest" toggle: when checked, page labels read
  "Messages 1–50" (page-relative, newest first); when unchecked
  they show absolute mailbox positions.
- `lookout/oauth.py` — Google OAuth 2.0: PKCE loopback browser flow,
  encrypted token store (`~/.lookout/oauth.enc`, keyed per signed-in
  address so several Google accounts can stay signed in), transparent
  refresh, and XOAUTH2 authentication for both IMAP and SMTP
- `lookout/search.py` — translates the inbox search-box query into IMAP
  SEARCH criteria (`from:`/`to:`/`subject:`/`before:`/`after:` fields,
  quoted phrases, OR-ed bare words)
- `lookout/net.py` — network resilience: `is_network_error()` classification
  (transient vs. auth failures) and `with_retries()` exponential backoff
  wrapping for every IMAP/SMTP call
- `lookout/compose.py` — SMTP compose/send
- `lookout/worker.py` — runs blocking network work off the UI thread
- `lookout/theme.py` — dark mode: Fusion style + dark palette app-wide, and
  the native dark Windows title bar via DWM. The preference persists in
  `~/.lookout/config.json` ("dark_mode") and is applied at startup.
  Toggle it from the main window's Settings menu → "Dark mode".
