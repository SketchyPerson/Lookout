#!/usr/bin/env python3
"""Inbox: list recent messages over IMAP and open them to read.

The listing can browse any server folder (INBOX, Trash, labels, ...).
"""

import base64
import html as html_module
import imaplib
import os
import re
import time
import urllib.parse
from email import message_from_bytes
from email.utils import parsedate_to_datetime, parseaddr

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QInputDialog,
    QLineEdit,
    QHBoxLayout,
    QGridLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QTreeWidget,
    QTreeWidgetItem,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from .cache import load_listing, save_listing
from .config import (active_account, decode_mime_words, get_setting,
                     trash_retention_note)
from . import net
from .net import is_network_error, with_retries
from .search import build_criteria
from .compose import ComposeDialog
from .oauth import login_imap
from .worker import run_async

# A cached listing written within this many seconds counts as fresh: opening
# the inbox window then skips its own fetch instead of double-loading.
FRESH_SECONDS = 15

# Addresses whose startup prefetch is in flight, so repeated calls never
# start duplicate IMAP fetches.
_PREFETCH_INFLIGHT = set()

# --- In-memory body cache (current page only) -----------------------------
#
# Double-clicking a row used to cost a full IMAP round trip (BODY.PEEK[]),
# which took a few seconds.  Bodies for the page currently listed in an
# inbox window are fetched in the background right after the listing
# populates, so opening a message is usually instant.  The cache is
# process-memory only (never written to disk), keyed by
# (address, folder, IMAP UID), and pruned to the current page on every
# listing refresh, so it stays small.  UID — not the sequence number — is
# the key because sequence numbers shift down whenever messages are
# expunged (e.g. after moving mail to Trash); keying by sequence number
# would pair cache entries with the wrong messages after such a shift.
_BODY_CACHE = {}
_BODY_CACHE_BYTES = 0
_MAX_BODY_CACHE_BYTES = 150 * 1024 * 1024  # 150 MB total budget
_BODY_INFLIGHT = set()   # (address, folder) keys with a prefetch running
_BODY_WANTED = {}        # (address, folder) -> UIDs the UI last displayed
_BODY_ROUNDS = {}        # (address, folder) -> consecutive empty rounds

PREFETCH_BATCH = 25       # message ids per FETCH while prefetching


def _noop(_result):
    """Silent run_async callback for best-effort background work."""


def _body_key(address, folder):
    """Stable cache key for an account+folder (case-insensitive)."""
    return ((address or "").strip().lower(), folder or "INBOX")


_UID_RE = re.compile(rb"UID\s+(\d+)")


def _parse_uid(prefix):
    """Extract a message's IMAP UID from a FETCH response prefix.

    When ``UID`` is part of a FETCH spec, each response part's prefix
    carries a ``UID <n>`` token (e.g. ``b'16034 (UID 21967 FLAGS ()
    BODY[...] {134}'``).  Returns "" when the server omits it, so
    callers can fall back to sequence numbers.
    """
    if not prefix:
        return ""
    if not isinstance(prefix, bytes):
        prefix = str(prefix).encode("ascii", "replace")
    match = _UID_RE.search(prefix)
    return match.group(1).decode("ascii") if match else ""


def _cache_body(key, uid, raw):
    """Store one raw message in the memory cache, evicting the oldest
    entries once the total size budget is exceeded (FIFO)."""
    global _BODY_CACHE_BYTES
    if not raw:
        return
    cache_key = key + (str(uid),)
    if cache_key not in _BODY_CACHE:
        _BODY_CACHE_BYTES += len(raw)
    _BODY_CACHE[cache_key] = raw
    while _BODY_CACHE_BYTES > _MAX_BODY_CACHE_BYTES and len(_BODY_CACHE) > 1:
        oldest = next(iter(_BODY_CACHE))
        _BODY_CACHE_BYTES -= len(_BODY_CACHE.pop(oldest))


def _get_body(key, uid):
    """Cached raw bytes for this account+folder+UID, or None."""
    return _BODY_CACHE.get(key + (str(uid),))


def _prune_body_cache(key, keep_uids):
    """Drop cached bodies for ``key`` that are not in ``keep_uids``."""
    global _BODY_CACHE_BYTES
    keep = set(key + (u,) for u in keep_uids)
    for cache_key in list(_BODY_CACHE):
        if cache_key[:2] == key and cache_key not in keep:
            _BODY_CACHE_BYTES -= len(_BODY_CACHE.pop(cache_key))


def _prefetch_bodies_worker(acct, uids, folder):
    """Fetch full bodies for ``uids`` over one connection (worker thread).

    Runs in the background via :func:`run_async`; the UI never waits for
    it.  Returns the number of bodies cached.  Messages are fetched by UID
    (their stable identity) in batches, and each response part's own UID
    token is parsed back out before caching, so correctness does not
    depend on the order the server answers in.
    """
    key = _body_key(acct.address, folder)
    pending = sorted((u for u in uids if u and key + (u,) not in _BODY_CACHE),
                     key=int)
    count = 0
    if not pending:
        return 0
    with _login(acct) as imap:
        imap.select(_imap_quote(folder))
        for start in range(0, len(pending), PREFETCH_BATCH):
            batch = pending[start:start + PREFETCH_BATCH]
            uid_set = ",".join(batch)
            try:
                _typ, msg_data = imap.uid('fetch', uid_set,
                                          "(UID BODY.PEEK[])")
            except Exception:
                break  # connection trouble: keep what is cached so far
            seen = 0
            for part in msg_data or []:
                if not isinstance(part, tuple) or len(part) < 2 or not part[1]:
                    continue
                # Trust each part's own UID token; fall back to the batch
                # position only for servers that omit it.
                uid = _parse_uid(part[0])
                if not uid:
                    uid = batch[seen] if seen < len(batch) else ""
                seen += 1
                if uid:
                    _cache_body(key, uid, part[1])
                    count += 1
    return count


def _maybe_prefetch_bodies(acct, uids, folder):
    """Record the displayed page's UIDs as wanted and start a background
    body prefetch for them, unless one is already in flight."""
    if acct is None or not uids:
        return
    key = _body_key(acct.address, folder)
    _BODY_WANTED[key] = set(uids)
    _BODY_ROUNDS.pop(key, None)
    if key in _BODY_INFLIGHT:
        return
    _start_body_prefetch(key, acct, folder)


def _start_body_prefetch(key, acct, folder):
    _BODY_INFLIGHT.add(key)

    def _done(_count):
        _BODY_INFLIGHT.discard(key)
        _BODY_ROUNDS[key] = _BODY_ROUNDS.get(key, 0) + 1
        # The UI may have moved to another page while this round was in
        # flight; cover any ids now wanted but still uncached.  Cap
        # consecutive rounds that cached nothing so a failing server can't
        # cause a retry storm.
        if _BODY_ROUNDS[key] <= 3:
            wanted = _BODY_WANTED.get(key)
            if wanted and any(key + (i,) not in _BODY_CACHE
                             for i in wanted):
                _start_body_prefetch(key, acct, folder)
        else:
            _BODY_ROUNDS.pop(key, None)

    def _fail(_error):
        # Silent by design: opening a message just falls back to the normal
        # on-demand fetch.
        _BODY_INFLIGHT.discard(key)
        _BODY_ROUNDS.pop(key, None)

    wanted = sorted(_BODY_WANTED.get(key, ()), key=int)
    run_async(_prefetch_bodies_worker, _done, _fail, acct, wanted, folder)


def prefetch_inbox(app):
    """Warm the active account's INBOX cache in the background.

    Called right after the main window is shown (and after an account is
    saved), so headers are cached by the time the user clicks "Check
    inbox".  Failures are silent by design: the status bar notes them and
    opening the inbox retries as usual."""
    acct = active_account()
    if acct is None:
        return
    key = (acct.address or "").strip().lower()
    if key in _PREFETCH_INFLIGHT:
        return
    _PREFETCH_INFLIGHT.add(key)

    def _done(result):
        _PREFETCH_INFLIGHT.discard(key)
        rows, total, _ids, _uids = result
        save_listing(acct.address, "INBOX", total, rows)
        app.set_status("Inbox ready: %d message(s)" % total)

    def _fail(error):
        _PREFETCH_INFLIGHT.discard(key)
        app.set_status("Inbox prefetch failed (%s); will retry when opened"
                       % error)

    run_async(with_retries(InboxWindow._fetch), _done, _fail,
              acct, 0, "INBOX")

def _imap_quote(name):
    """Quote an IMAP folder name for commands like SELECT."""
    return '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')


def _imap(acct):
    """A fresh IMAP4_SSL connection to ``acct``'s server."""
    host, port = acct.imap_endpoint()
    return imaplib.IMAP4_SSL(host, port)


def _login(acct):
    """Log into a fresh IMAP connection as ``acct`` (helper for workers).

    Returns the open connection; callers use it as a context manager.
    """
    imap = _imap(acct)
    address, password = acct.credentials()
    login_imap(imap, address, password, acct.auth)
    return imap


# ------------------------------------------------------- reply / forward ---

def plain_text_body(message):
    """Best-effort plain-text version of a message, for quoting.

    Prefers the text/plain part; falls back to stripping tags from
    text/html.  Returns "" when nothing textual is available.
    """
    plain = html_part = None
    for part in message.walk() if message.is_multipart() else [message]:
        if "attachment" in (part.get("Content-Disposition") or ""):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            plain = part
        elif ctype == "text/html" and html_part is None:
            html_part = part
    part = plain or html_part
    if part is None:
        return ""
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    text = payload.decode(charset, errors="replace")
    if part.get_content_type() == "text/html":
        # Drop scripts/styles entirely, turn block-level tags into newlines,
        # then strip the remaining tags and unescape entities.
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text,
                      flags=re.S | re.I)
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
        text = re.sub(r"</(?:p|div|tr|li|h[1-6]|blockquote|table)>", "\n",
                      text, flags=re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = html_module.unescape(text)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def _reply_subject(subject):
    """Prefix "Re:" once, keeping any existing Re: as-is."""
    subject = subject.strip()
    if not subject:
        return "Re: (no subject)"
    if re.match(r"^\s*re\s*:", subject, re.I):
        return subject
    return "Re: %s" % subject


def reply_fields(message):
    """(to, subject, body) for replying to ``message``.

    The recipient prefers Reply-To over From; the body is the original
    message quoted with '>' prefixes under an attribution line.
    """
    to = message.get("Reply-To") or message.get("From") or ""
    subject = _reply_subject(decode_mime_words(message.get("Subject", "")))
    sender = decode_mime_words(message.get("From", ""))
    date = message.get("Date", "")
    attribution = "On %s, %s wrote:" % (date or "(no date)", sender)
    quoted = "\n".join(
        "> %s" % line if line.strip() else ">"
        for line in plain_text_body(message).splitlines())
    body = "%s\n\n%s" % (attribution, quoted) if quoted else attribution
    return to, subject, body


def forward_fields(message):
    """(subject, body) for forwarding ``message`` as plain text."""
    subject = _reply_subject(decode_mime_words(message.get("Subject", "")))
    subject = re.sub(r"^\s*re\s*:", "", subject, count=1, flags=re.I).strip()
    subject = ("Fwd: %s" % subject) if subject else "Fwd: (no subject)"
    headers = [
        "From: %s" % decode_mime_words(message.get("From", "")),
        "Date: %s" % message.get("Date", ""),
        "Subject: %s" % decode_mime_words(message.get("Subject", "")),
        "To: %s" % decode_mime_words(message.get("To", "")),
    ]
    banner = "---------- Forwarded message ----------"
    body = "%s\n%s\n\n%s" % (
        banner, "\n".join(headers), plain_text_body(message))
    return subject, body


# Optional browser-grade rendering: if the PyQtWebEngine package is installed
# (pip install PyQtWebEngine), HTML mail is shown in a real browser engine.
try:
    # Note: in PyQt5, QWebEnginePage lives in QtWebEngineWidgets (not
    # QtWebEngineCore), so import both from the same module.
    # QtWebEngineWidgets must be imported before a QCoreApplication is
    # created (or AA_ShareOpenGLContexts must be set first), so enable
    # the shared-context attribute here to keep the import order-safe.
    # The Chromium renderer sandbox blocks network access in this
    # environment (remote images render blank), so disable it unless the
    # user already set QTWEBENGINE_CHROMIUM_FLAGS.
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")
    # Probing the real GPU driver during QApplication init costs 10-40s on
    # this machine; forcing software OpenGL skips that probe and makes GUI
    # startup fast (~2s). Must be set before the Qt platform/GUI initializes.
    os.environ.setdefault("QT_OPENGL", "software")
    from PyQt5.QtCore import Qt, QCoreApplication
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)
    from PyQt5.QtWebEngineWidgets import QWebEngineView, QWebEnginePage
except ImportError:
    QWebEngineView = None
    QWebEnginePage = None


# ---------------------------------------------------------------- viewer ---

class MessageViewer(QDialog):
    """Read-only view of a fetched email.

    HTML messages are rendered natively by the body view (QTextBrowser's
    rich-text engine, or QWebEngineView when available) instead of being
    stripped down to plain text.
    """

    def __init__(self, parent=None, message=None, on_delete=None):
        super().__init__(parent)
        self.setWindowTitle("Message")
        self.resize(720, 520)
        # The main-window object (for status messages); InboxWindow is the
        # usual parent and carries it.
        self._app = getattr(parent, "app", None)
        # Replies/forwards go out as the account this viewer was opened
        # from (InboxWindow pins it); None falls back to the active one.
        self._acct = getattr(parent, "_acct", None)
        # Optional callback (provided by InboxWindow) that deletes the
        # message being viewed on the server.  When None, no Delete button
        # is shown (e.g. messages opened without a known server id).
        self._on_delete = on_delete

        layout = QVBoxLayout(self)
        headers = QGridLayout()
        headers.setColumnStretch(1, 1)
        for row, (label, value) in enumerate((
            ("From:", decode_mime_words(message.get("From", ""))),
            ("To:", decode_mime_words(message.get("To", ""))),
            ("Date:", decode_mime_words(message.get("Date", ""))),
            ("Subject:", decode_mime_words(message.get("Subject", ""))),
        )):
            name = QLabel(label)
            name.setStyleSheet("font-weight: bold;")
            headers.addWidget(name, row, 0, Qt.AlignTop)
            headers.addWidget(QLabel(value, wordWrap=True), row, 1)
        layout.addLayout(headers)

        actions = QHBoxLayout()
        reply_btn = QPushButton("Reply")
        reply_btn.clicked.connect(self._reply)
        forward_btn = QPushButton("Forward")
        forward_btn.clicked.connect(self._forward)
        actions.addWidget(reply_btn)
        actions.addWidget(forward_btn)
        actions.addStretch(1)
        if on_delete is not None:
            delete_btn = QPushButton("Delete")
            delete_btn.setToolTip(
                "Move this message to Trash (or delete it permanently when "
                "viewing Trash)")
            delete_btn.clicked.connect(self._delete)
            actions.addWidget(delete_btn)
        layout.addLayout(actions)

        self.body_view = self._create_body_view()
        layout.addWidget(self.body_view, 1)

        self._load_message(message)
        self.show()

    # ---------------------------------------------------- reply/forward ---

    def _compose(self, title, to="", subject="", body=""):
        """Open a pre-filled compose window on the GUI thread."""
        ComposeDialog(self._app, self, initial_to=to,
                      initial_subject=subject, initial_body=body, title=title,
                      acct=self._acct)

    def _reply(self):
        to, subject, body = reply_fields(self._message)
        self._compose("Reply", to=to, subject=subject, body=body)

    def _forward(self):
        subject, body = forward_fields(self._message)
        self._compose("Forward", subject=subject, body=body)

    def _delete(self):
        """Delete the viewed message and close this window.

        The actual server-side delete (with confirmation) lives on the
        parent InboxWindow, which knows the message's folder and server
        id; it refreshes the listing afterwards.
        """
        if self._on_delete is None:
            return
        self.close()
        self._on_delete()

    # ------------------------------------------------------------ body ---

    @staticmethod
    def _create_body_view():
        """A widget that renders HTML mail.

        Uses QtWebEngine (a real browser engine) when the optional
        ``PyQtWebEngine`` package is installed, and falls back to
        QTextBrowser -- whose rich-text engine renders tables, fonts, colors,
        images and links -- otherwise.
        """
        if QWebEngineView is not None:
            view = QWebEngineView()

            class _MailPage(QWebEnginePage):
                """Overrides the ``acceptNavigationRequest`` virtual method so
                that http(s)/mailto links open in the default browser/app
                instead of navigating inside the message viewer.  (Link
                delegation signals are missing from some PyQt5 builds.)"""

                def acceptNavigationRequest(self, url, *_args):
                    if url.scheme() in ("http", "https", "mailto"):
                        QDesktopServices.openUrl(url)
                    return False  # never navigate inside the viewer

            view.setPage(_MailPage())
            return view
        view = QTextBrowser()
        view.setReadOnly(True)
        view.setOpenExternalLinks(True)
        return view

    def _load_message(self, message):
        self._message = message
        self.body_view.setHtml(self._body_html(message))

    @staticmethod
    def _body_html(message):
        """HTML to show for a message.  The text/html part is passed through
        (with inline image references resolved) so the view renders it
        natively; plain-text mail is escaped and wrapped so it still displays
        with its line breaks."""
        part = MessageViewer._select_body_part(message)
        if part is None:
            return "<p><i>(This message has no readable text part.)</i></p>"
        payload = part.get_payload(decode=True)
        if payload is None:
            return html_module.escape(str(part.get_payload()))
        charset = part.get_content_charset() or "utf-8"
        text = payload.decode(charset, errors="replace")
        if part.get_content_type() == "text/html":
            return MessageViewer._inline_images(text, message)
        return html_module.escape(text.rstrip("\r\n")).replace("\n", "<br>")

    @staticmethod
    def _inline_images(html_text, message):
        """Make HTML mail self-contained by rewriting image references that
        point at the message's own attachment parts into data: URLs.

        Handles both forms used in the wild:
        - cid: references, e.g. <img src="cid:abc123@..."> (matched against
          the Content-ID header of inline image parts)
        - bare filename references, e.g. <img src="Screenshot.png"> (matched
          against attachment part filenames)
        """
        by_cid = {}
        by_name = {}
        for part in message.walk():
            ctype = part.get_content_type()
            if not ctype.startswith("image/"):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            data_url = "data:%s;base64,%s" % (
                ctype, base64.b64encode(payload).decode("ascii"))
            cid = part.get("Content-ID", "").strip().strip("<>").strip()
            if cid:
                by_cid[cid.lower()] = data_url
            filename = part.get_filename()
            if filename:
                by_name[filename.lower()] = data_url
        if not by_cid and not by_name:
            return html_text

        # src="cid:..." (and any other cid: reference); HTML mail may
        # percent-encode the reference, so try the decoded form too.
        def _cid_repl(m):
            ref = m.group(1)
            for key in (ref, urllib.parse.unquote(ref)):
                if key.lower() in by_cid:
                    return by_cid[key.lower()]
            return m.group(0)

        html_text = re.sub(
            r'cid:([^"\'<>\s]+)',
            _cid_repl,
            html_text, flags=re.IGNORECASE)

        # src="Screenshot.png" or src="https://host/.../Screenshot.png"
        def _name_repl(m):
            prefix, quote, ref = m.group(1), m.group(2), m.group(3)
            base = ref.rsplit("/", 1)[-1].lower()
            if base in by_name:
                return "%s%s%s" % (prefix, by_name[base], quote)
            return m.group(0)

        html_text = re.sub(
            r'(src\s*=\s*)(["\'])([^"\']+)\2',
            _name_repl,
            html_text, flags=re.IGNORECASE)
        return html_text

    @staticmethod
    def _select_body_part(message):
        """Prefer the text/html part (rendered natively); fall back to
        text/plain for plain-text-only mail.  Attachments are skipped."""
        if message.is_multipart():
            plain = html_part = None
            for part in message.walk():
                if "attachment" in (part.get("Content-Disposition") or ""):
                    continue
                ctype = part.get_content_type()
                if ctype == "text/html" and html_part is None:
                    html_part = part
                elif ctype == "text/plain" and plain is None:
                    plain = part
            return html_part or plain
        return message


# ----------------------------------------------------------------- inbox ---

class InboxWindow(QDialog):
    """Lists INBOX messages via IMAP, a page at a time, and opens them."""

    PAGE_SIZE = 50

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        # The account this window shows, pinned at open time: switching the
        # active account elsewhere in the app never repoints an open window.
        self._acct = active_account()
        self.setWindowTitle("Inbox — %s" % self._acct.address
                          if self._acct else "Inbox")
        self.resize(760, 460)
        self._thread = None
        self._page = 0      # 0 = newest page
        self._total = 0
        self._folder = "INBOX"
        self._criteria = None  # IMAP SEARCH criteria while searching

        layout = QVBoxLayout(self)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Date", "From", "Subject"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        # Allow bulk selection: Ctrl+click to toggle rows, Shift+click for a
        # range.  QTreeWidget defaults to SingleSelection, which silently
        # swallowed Ctrl/Shift clicks — that's why multi-select never worked.
        self.tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tree.itemDoubleClicked.connect(self._open_selected)
        self.tree.selectionModel().selectionChanged.connect(
            self._update_trash_btn)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        # Server id of the message being opened; after the fetch completes we
        # find its row again in the (possibly repopulated) tree. Holding the
        # QTreeWidgetItem itself would dangle whenever a refresh clears the
        # tree mid-download, which crashed with "C/C++ object deleted".
        self._opened_id = None
        # Server id of the message currently shown in the Message viewer;
        # the viewer's Delete button uses it (None when not viewing).
        self._viewing_id = None
        self._net_failures = 0    # consecutive network failures (offline UX)
        self._cache_saved = 0.0   # when the cached listing was written
        layout.addWidget(self.tree, 1)

        buttons = QHBoxLayout()
        self._folder_combo = QComboBox()
        self._folder_combo.addItem("INBOX")
        self._folder_combo.currentTextChanged.connect(self._folder_changed)
        self._folder_combo.setContextMenuPolicy(Qt.CustomContextMenu)
        self._folder_combo.customContextMenuRequested.connect(
            self._show_folder_menu)
        buttons.addWidget(self._folder_combo)
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(
            "Search: from:x  subject:x  to:x  before:2026-01-01  "
            "or plain words (Enter to search)")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.setMinimumWidth(220)
        self._search_edit.returnPressed.connect(self._search_entered)
        buttons.addWidget(self._search_edit, 1)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self.refresh)
        self._prev_btn = QPushButton("\u25c0 Newer")
        self._next_btn = QPushButton("Older \u25b6")
        self._prev_btn.clicked.connect(lambda: self._change_page(-1))
        self._next_btn.clicked.connect(lambda: self._change_page(1))
        self._page_label = QLabel("")
        buttons.addWidget(refresh_btn)
        buttons.addStretch(1)
        buttons.addWidget(self._page_label)
        buttons.addWidget(self._prev_btn)
        buttons.addWidget(self._next_btn)
        self._trash_btn = QPushButton("Move to Trash")
        self._trash_btn.setEnabled(False)
        self._trash_btn.clicked.connect(self._move_to_trash)
        buttons.addWidget(self._trash_btn)
        buttons.addWidget(QPushButton("Close", clicked=self.accept))
        layout.addLayout(buttons)

        self.show()
        self._show_cached()
        if self._cache_fresh():
            # The startup prefetch (or a recent refresh) just wrote the
            # cache, so what is on screen is already current — skip the
            # fetch instead of loading the same page twice.
            self.app.set_status("Inbox is up to date")
            self._set_page_buttons_enabled(True)
            self._update_page_label()
        else:
            self.refresh()
        self._load_folders()

    def _cache_fresh(self):
        """True when the cached listing was written within FRESH_SECONDS,
        i.e. a background fetch already has current data on disk."""
        return bool(self._cache_saved) and \
            time.time() - self._cache_saved <= FRESH_SECONDS

    def refresh(self):
        if not self._account_ready():
            return
        self._set_page_buttons_enabled(False)
        searching = self._criteria is not None
        self.app.set_status("Searching %s\u2026" % self._folder
                           if searching else
                           "Connecting to %s\u2026" % self._folder)
        self._thread = run_async(with_retries(self._fetch), self._populate,
                                 self._fetch_failed,
                                 self._acct, self._page, self._folder,
                                 self._criteria)

    def _account_ready(self):
        """True when this window's account can connect; prompts otherwise."""
        if self._acct is not None and self._acct.can_connect():
            return True
        QMessageBox.information(self, "Inbox",
                                "Set up your account first (Settings).")
        return False

    # ---------------------------------------------------------- folders ---

    def _folder_changed(self, name):
        if not name or name == self._folder:
            return
        self._folder = name
        self._page = 0
        self._net_failures = 0
        # A search applies to one folder; drop it when switching folders.
        self._criteria = None
        self._search_edit.setText("")
        self._update_trash_btn()
        self.refresh()

    # ---------------------------------------------------------- search ---

    def _search_entered(self):
        """Apply (or clear, when empty) the search box query."""
        text = self._search_edit.text().strip()
        try:
            criteria = build_criteria(text)
        except ValueError as exc:
            QMessageBox.warning(self, "Search", str(exc))
            return
        self._criteria = criteria
        self._page = 0
        self.refresh()

    def _load_folders(self):
        if self._acct is None or not self._acct.can_connect():
            return
        run_async(with_retries(self._list_folders), self._folders_loaded,
                  self._folders_failed, self._acct)

    @staticmethod
    def _list_folders(acct):
        """Return the account's folders, INBOX first, then alphabetical."""
        folders = []
        with _login(acct) as imap:
            _, data = imap.list()
            for line in data or []:
                if not line:
                    continue
                if isinstance(line, tuple):
                    line = line[1]
                if not line:
                    continue
                text = (line.decode("utf-8", "replace")
                        if isinstance(line, bytes) else str(line))
                quoted = re.findall(r'"([^"]*)"', text)
                if quoted:
                    name = quoted[-1]
                else:
                    name = text.rsplit(" / ", 1)[-1].strip().strip('"')
                if name:
                    folders.append(name)
        seen = set()
        unique = []
        for name in folders:
            if name.upper() not in seen:
                seen.add(name.upper())
                unique.append(name)
        unique.sort(key=lambda n: (n.upper() != "INBOX", n.upper()))
        return unique

    def _folders_loaded(self, folders):
        if not folders:
            return
        self._folder_combo.blockSignals(True)
        current = self._folder_combo.currentText()
        self._folder_combo.clear()
        self._folder_combo.addItems(folders)
        idx = self._folder_combo.findText(current)
        if idx >= 0:
            self._folder_combo.setCurrentIndex(idx)
        self._folder_combo.blockSignals(False)
        # Widen the widget (and thus the popup) to fit the longest name.
        fm = self._folder_combo.fontMetrics()
        longest = max(fm.width(name) for name in folders)
        self._folder_combo.setMinimumWidth(longest + 40)

    def _folders_failed(self, error):
        self._report_failure(error, "list folders")

    # ------------------------------------------------- create/delete folder ---

    def _show_folder_menu(self, pos):
        """Right-click menu on the folder dropdown: create/delete folders."""
        menu = QMenu(self)
        menu.addAction("Create folder\u2026", self._create_folder_prompt)
        delete_action = menu.addAction("Delete folder")
        delete_action.setEnabled((self._folder or "").upper() != "INBOX")
        menu.exec_(self._folder_combo.mapToGlobal(pos))

    def _create_folder_prompt(self):
        if not self._account_ready():
            return
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        name = name.strip()
        if not ok or not name:
            return
        self._folder_op_context = "create folder %r" % name
        self.app.set_status("Creating folder\u2026")
        self._thread = run_async(self._create_folder, self._folder_op_done,
                                 self._folder_op_failed, self._acct, name)

    def _delete_folder_prompt(self):
        name = self._folder or "INBOX"
        if name.upper() == "INBOX":
            return
        if not self._account_ready():
            return
        answer = QMessageBox.question(
            self, "Confirm",
            "Delete folder %r?\nOnly empty folders can be deleted."
            % name, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self._folder_op_context = "delete folder %r" % name
        self._deleted_folder = name
        self.app.set_status("Deleting folder\u2026")
        self._thread = run_async(self._delete_folder, self._folder_deleted,
                                 self._folder_op_failed, self._acct, name)

    @staticmethod
    def _create_folder(acct, name):
        """Create a new folder/label on the server."""
        with _login(acct) as imap:
            imap.create(_imap_quote(name))

    @staticmethod
    def _delete_folder(acct, name):
        """Delete a folder, refusing to delete one that still holds mail.

        The emptiness check happens server-side (SELECT + SEARCH ALL) so
        the result reflects the mailbox at delete time, not when the menu
        was opened.
        """
        with _login(acct) as imap:
            typ, _data = imap.select(_imap_quote(name), readonly=True)
            if typ != "OK":
                raise RuntimeError("Folder %r could not be opened" % name)
            _typ, ids = imap.search(None, "ALL")
            count = len(ids[0].split()) if ids and ids[0] else 0
            if count:
                raise RuntimeError("Folder %r is not empty (%d message(s)); "
                                  "empty it first" % (name, count))
            imap.delete(_imap_quote(name))

    def _folder_op_done(self, _result):
        self.app.set_status("Ready")
        self._load_folders()

    def _folder_deleted(self, _result):
        """After deleting the folder we were viewing, switch back to INBOX."""
        # The deleted folder's name is stashed by _delete_folder_prompt.
        name = getattr(self, "_deleted_folder", None)
        self._deleted_folder = None
        if name and name.upper() == (self._folder or "").upper():
            self._folder_combo.setCurrentText("INBOX")  # triggers refresh
        self.app.set_status("Ready")
        self._load_folders()

    def _folder_op_failed(self, error):
        self._report_failure(error, self._folder_op_context)

    def _change_page(self, delta):
        page_count = max(1, -(-self._total // self.PAGE_SIZE))
        new_page = self._page + delta
        if 0 <= new_page < page_count:
            self._page = new_page
            self.refresh()

    def _set_page_buttons_enabled(self, enabled):
        page_count = max(1, -(-self._total // self.PAGE_SIZE))
        self._prev_btn.setEnabled(enabled and self._page > 0)
        self._next_btn.setEnabled(enabled and self._page < page_count - 1)

    @classmethod
    def _fetch(cls, acct, page=0, folder="INBOX", criteria=None):
        """Fetch headers for one page of a folder (newest first).

        With ``criteria`` (an IMAP SEARCH criteria string from
        :func:`lookout.search.build_criteria`), the page is taken from the
        matching messages instead of the whole folder.  Returns
        ``(rows, total, ids, uids)`` -- all three lists parallel,
        newest first -- where ``ids`` are the server sequence numbers
        and ``uids`` the messages' IMAP unique ids (stable identities
        that never shift).
        """
        rows = []
        ids = []
        uids = []
        total = 0
        with _login(acct) as imap:
            imap.select(_imap_quote(folder))
            _, data = imap.search(None, criteria or "ALL")
            matched = data[0].split()
            total = len(matched)
            # This page covers matched sequence numbers [start:end];
            # sequence numbers arrive ascending, so slice then reverse.
            end = max(0, total - page * cls.PAGE_SIZE)
            start = max(0, end - cls.PAGE_SIZE)
            if end > start:
                page_ids = matched[start:end][::-1]
                ids = [i.decode() if isinstance(i, bytes) else str(i)
                       for i in page_ids]
                id_set = ",".join(ids)
                # UID and FLAGS must be requested explicitly: without UID
                # the body cache would have to key on volatile sequence
                # numbers, and without FLAGS the server omits flag info
                # from each FETCH part (every row would look unread).
                _, msg_data = imap.fetch(
                    id_set,
                    "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM DATE SUBJECT)])")
                for part in msg_data:
                    # A multi-id fetch yields ragged response tuples; keep
                    # only the (flags, header-bytes) pairs.
                    if not isinstance(part, tuple) or len(part) < 2 or not part[1]:
                        continue
                    flags = part[0]
                    flags_text = (flags.decode("ascii", "replace")
                                  if isinstance(flags, bytes) else str(flags or ""))
                    unread = "\\Seen" not in flags_text
                    msg = message_from_bytes(part[1])
                    subject = decode_mime_words(msg.get("Subject", "")) or "(no subject)"
                    sender = decode_mime_words(msg.get("From", ""))
                    date = cls._format_date(msg.get("Date", ""))
                    rows.append((date, sender, subject, unread,
                                 _parse_uid(flags)))
        rows.reverse()  # newest first within the page
        uids = [row[4] for row in rows]
        return rows, total, ids, uids

    @staticmethod
    def _format_date(raw):
        try:
            parsed = parsedate_to_datetime(raw)
            return parsed.strftime("%b %d %H:%M") if parsed else raw[:22]
        except Exception:
            return str(raw)[:22]

    def _populate(self, result):
        rows, total, ids, uids = result
        self._net_failures = 0  # a successful listing ends any offline stretch
        self._total = total
        self.tree.clear()
        for server_id, uid, row in zip(ids, uids, rows):
            item = QTreeWidgetItem(list(row[:3]))
            item.setData(0, Qt.UserRole, str(server_id))
            # The message's stable IMAP UID: what the body cache is keyed by.
            item.setData(0, Qt.UserRole + 2, uid or "")
            # row[3] is the unread flag; older cache files may lack it.
            unread = bool(row[3]) if len(row) > 3 else False
            item.setData(0, Qt.UserRole + 1, unread)
            if unread:
                font = item.font(0)
                font.setBold(True)
                for col in range(self.tree.columnCount()):
                    item.setFont(col, font)
            self.tree.addTopLevelItem(item)
        self._update_page_label()
        self._set_page_buttons_enabled(True)
        # Keep the in-memory body cache pinned to this page: drop bodies
        # that are no longer listed, then fetch the new page's bodies in
        # the background so double-clicks open instantly.
        if self._acct is not None:
            key = _body_key(self._acct.address, self._folder)
            page_uids = [u for u in uids if u]
            _prune_body_cache(key, page_uids)
            _maybe_prefetch_bodies(self._acct, page_uids, self._folder)
        if self._criteria is not None:
            self.app.set_status("Search in %s: %d match(es)" % (self._folder, total))
        else:
            self.app.set_status("%s: %d message(s)" % (self._folder, total))
        if self._page == 0 and self._criteria is None:
            # Persist the newest page so the next launch shows it instantly.
            # Search results are deliberately not cached.
            address = self._acct.address if self._acct else ""
            save_listing(address, self._folder, total, rows)

    def _show_cached(self):
        """Populate the listing from the local cache, if available, so the
        newest messages appear without waiting for IMAP."""
        address = self._acct.address if self._acct else ""
        cached = load_listing(address, self._folder) if address else None
        if not cached:
            return
        total, rows, saved = cached
        if not rows:
            return
        self._cache_saved = saved
        self.app.set_status("Showing cached inbox\u2026 updating in background")
        # The cache holds the newest page of the whole folder; synthesize
        # the same descending sequence-number ids _populate expects.  UIDs
        # come from the cached rows themselves (5-tuple caches), so opening
        # a message from the cached listing still hits the body cache.
        end = max(0, total - self._page * self.PAGE_SIZE)
        ids = [str(i) for i in range(end, max(0, end - self.PAGE_SIZE), -1)]
        uids = [str(row[4]) if len(row) > 4 and row[4] else ""
                for row in rows]
        self._populate((rows, total, ids, uids))

    def _update_page_label(self):
        """Show the current page position; numbering style is a setting."""
        total = self._total
        if not total:
            self._page_label.setText("No matches" if self._criteria
                                     else "No messages")
            return
        if get_setting("number_from_newest", True):
            # Page-relative: 1 = newest message, counting backwards.
            shown_start = self._page * self.PAGE_SIZE + 1
            shown_end = min(total, (self._page + 1) * self.PAGE_SIZE)
        else:
            # Absolute: the messages' real position in the mailbox.
            shown_end = max(0, total - self._page * self.PAGE_SIZE)
            shown_start = max(0, shown_end - self.PAGE_SIZE) + 1
        word = "Matches" if self._criteria is not None else "Messages"
        self._page_label.setText("%s %d\u2013%d of %d" %
                                 (word, shown_start, shown_end, total))

    def apply_numbering_setting(self):
        """Re-label the current page after the numbering setting changed."""
        self._update_page_label()

    def _fetch_failed(self, error):
        self._set_page_buttons_enabled(True)
        self._report_failure(error, "fetch mail")

    def _open_selected(self, item, _column=0):
        if item is None:
            return
        server_id = item.data(0, Qt.UserRole)
        uid = item.data(0, Qt.UserRole + 2) or ""
        self._opened_id = server_id
        raw = (_get_body(_body_key(self._acct.address, self._folder), uid)
               if self._acct is not None and uid else None)
        if raw:
            # Cache hit (the background prefetch usually covers the visible
            # page): open immediately, and set \Seen on the server in the
            # background — same end state as the network path, minus the
            # wait. A failed STORE leaves the row locally un-bolded, exactly
            # like _open_fetch's swallowed store errors.
            self._open_done(message_from_bytes(raw))
            if self._acct is not None:
                run_async(self._store_seen, _noop, _noop,
                          self._acct, [server_id], self._folder, True)
            return
        self.app.set_status("Opening message\u2026")
        self._thread = run_async(self._open_fetch, self._open_done,
                                 self._open_failed, self._acct,
                                 server_id, self._folder, uid)

    @staticmethod
    def _open_fetch(acct, server_id, folder="INBOX", uid=""):
        key = _body_key(acct.address, folder)
        with _login(acct) as imap:
            imap.select(_imap_quote(folder))
            if uid:
                _, msg_data = imap.uid('fetch', str(uid), "(BODY.PEEK[])")
            else:
                _, msg_data = imap.fetch(server_id, "(BODY.PEEK[])")
            raw = next((part[1] for part in msg_data if part[0] is not None), b"")
            # Opening a message marks it read on the server (BODY.PEEK would
            # not); the row is un-bolded when this succeeds. A failure here
            # (read-only folder, offline flag sync) must not block reading.
            try:
                if uid:
                    imap.uid('store', str(uid), "+FLAGS", "\\Seen")
                else:
                    imap.store(server_id, "+FLAGS", "\\Seen")
            except Exception:
                pass
        # Seed the memory cache so reopening this message is instant too
        # (covers messages the background prefetch hasn't reached yet).
        if uid:
            _cache_body(key, uid, raw)
        return message_from_bytes(raw)

    def _open_done(self, message):
        server_id = self._opened_id
        self._opened_id = None
        self._viewing_id = server_id
        if server_id is not None:
            self._unbold_row(server_id)
        MessageViewer(self, message,
                      on_delete=self._delete_viewed if server_id else None)
        self.app.set_status("Ready")

    def _unbold_row(self, server_id):
        """Find the row with this server id in the *current* tree and
        un-bold it. The row may be gone (a refresh cleared the tree while
        the message was downloading) — that's fine, just skip."""
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            try:
                if item.data(0, Qt.UserRole) == server_id:
                    self._set_row_unread(item, False)
                    return
            except RuntimeError:
                # Wrapped C++ object deleted mid-iteration (tree cleared);
                # stop looking — the next refresh will show correct flags.
                return

    def _open_failed(self, error):
        self._opened_id = None
        self._report_failure(error, "open a message")

    # -------------------------------------------------------------- flags ---

    @staticmethod
    def _set_row_unread(item, unread):
        """Bold/un-bold one listing row to mirror its server flag.

        Tolerates a deleted wrapped C++ object (the row's tree may have
        been cleared by a refresh between here and the caller).
        """
        try:
            item.setData(0, Qt.UserRole + 1, unread)
            font = item.font(0)
            font.setBold(unread)
            for col in range(item.treeWidget().columnCount()
                             if item.treeWidget() else 3):
                item.setFont(col, font)
        except RuntimeError:
            pass

    def _show_context_menu(self, pos):
        if not self.tree.selectedItems():
            return
        menu = QMenu(self)
        menu.addAction("Mark as read", lambda: self._set_seen(True))
        menu.addAction("Mark as unread", lambda: self._set_seen(False))
        menu.addMenu(self._build_move_menu(menu))
        menu.addSeparator()
        # Mirrors the toolbar button's label (Delete Forever inside Trash).
        if "TRASH" in (self._folder or "").upper():
            menu.addAction("Delete Forever", self._move_to_trash)
        else:
            menu.addAction("Move to Trash", self._move_to_trash)
        menu.exec_(self.tree.viewport().mapToGlobal(pos))

    def _build_move_menu(self, menu):
        """Populate a "Move to" submenu with every folder but the current.

        Returns the submenu so the caller can add it to its context menu.
        """
        move_menu = QMenu("Move to", menu)
        current = self._folder
        targets = [self._folder_combo.itemText(i)
                   for i in range(self._folder_combo.count())]
        for name in targets:
            if name == current:
                continue
            move_menu.addAction(name, lambda _=False, n=name: self._move_to(n))
        return move_menu

    def _move_to(self, target):
        """Move the selected messages to folder ``target`` (copy + delete)."""
        items = self.tree.selectedItems()
        if not items:
            return
        if not self._account_ready():
            return
        ids = [item.data(0, Qt.UserRole) for item in items
               if item.data(0, Qt.UserRole)]
        if not ids:
            return
        answer = QMessageBox.question(
            self, "Confirm", "Move %d message(s) to %s?" % (len(ids), target),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.app.set_status("Moving\u2026")
        self._thread = run_async(self._move_messages, self._moved,
                                 self._move_failed, self._acct,
                                 ids, self._folder or "INBOX", target)

    @staticmethod
    def _move_messages(acct, ids, folder, target):
        """Copy messages from ``folder`` to ``target``, then delete them.

        Copy-then-delete is used instead of a bare MOVE so Gmail's
        auto-expunge setting cannot silently archive the messages when the
        target is Trash.
        """
        id_set = ",".join(ids)
        with _login(acct) as imap:
            imap.select(_imap_quote(folder))
            imap.copy(id_set, _imap_quote(target))
            imap.store(id_set, "+FLAGS", "\\Deleted")
            imap.expunge()

    def _moved(self, _result):
        self._update_trash_btn()
        self.app.set_status("Ready")
        self.refresh()

    def _move_failed(self, error):
        self._update_trash_btn()
        self._report_failure(error, "move messages")

    def _set_seen(self, seen):
        """Set/clear \\Seen on the selected messages, then re-list."""
        ids = [item.data(0, Qt.UserRole) for item in self.tree.selectedItems()
               if item.data(0, Qt.UserRole)]
        if not ids:
            return
        if not self._account_ready():
            return
        self.app.set_status("Updating flags\u2026")
        self._thread = run_async(self._store_seen, self._seen_done,
                                 self._seen_failed, self._acct,
                                 ids, self._folder, seen)

    @staticmethod
    def _store_seen(acct, ids, folder, seen):
        id_set = ",".join(ids)
        with _login(acct) as imap:
            imap.select(_imap_quote(folder))
            imap.store(id_set, "+FLAGS" if seen else "-FLAGS", "\\Seen")

    def _seen_done(self, _result):
        self.app.set_status("Ready")
        self.refresh()

    def _seen_failed(self, error):
        self._report_failure(error, "update flags")

    # ------------------------------------------------------------ trash ---

    def _update_trash_btn(self, *_args):
        self._trash_btn.setEnabled(bool(self.tree.selectedItems()))
        folder = (self._folder or "INBOX").upper()
        if folder == "INBOX":
            self._trash_btn.setText("Move to Trash")
        elif "TRASH" in folder:
            self._trash_btn.setText("Delete Forever")
        else:
            self._trash_btn.setText("Delete")

    def _move_to_trash(self):
        items = self.tree.selectedItems()
        if not items:
            return
        if not self._account_ready():
            return
        ids = [item.data(0, Qt.UserRole) for item in items]
        folder = self._folder or "INBOX"
        upper = folder.upper()
        if upper == "INBOX":
            question = ("Move %d message(s) to Trash?\n%s"
                        % (len(ids), trash_retention_note(self._acct)))
        elif "TRASH" in upper:
            question = "Permanently delete %d message(s)?" % len(ids)
        else:
            question = ("Move %d message(s) from %s to Trash?"
                        % (len(ids), folder))
        answer = QMessageBox.question(
            self, "Confirm", question,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.app.set_status("Deleting\u2026")
        self._trash_btn.setEnabled(False)
        self._thread = run_async(self._trash, self._trashed, self._trash_failed,
                                 self._acct, ids, folder)

    def _delete_viewed(self):
        """Delete the message currently shown in the Message viewer.

        Same semantics as _move_to_trash for a single message: viewing a
        Trash folder deletes forever, anything else moves to Trash (via the
        copy-then-delete _trash worker, so Gmail's auto-expunge setting
        cannot archive it instead).  The listing refreshes afterwards.
        """
        server_id = self._viewing_id
        self._viewing_id = None
        if not server_id:
            return
        if not self._account_ready():
            return
        folder = self._folder or "INBOX"
        if "TRASH" in folder.upper():
            question = "Permanently delete this message?"
        else:
            question = "Move this message to Trash?\n"
            question += trash_retention_note(self._acct)
        answer = QMessageBox.question(
            self, "Confirm", question,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.app.set_status("Deleting\u2026")
        self._thread = run_async(self._trash, self._trashed, self._trash_failed,
                                 self._acct, [server_id], folder)

    @staticmethod
    def _find_trash_folder(imap):
        """Return the server's Trash folder name, preferring Gmail's own."""
        _typ, boxes = imap.list()
        names = []
        for box in boxes or []:
            line = box.decode("utf-8", "replace") if isinstance(box, bytes) else str(box)
            quoted = re.findall(r'"([^"]*)"', line)
            names.append(quoted[-1] if quoted else line)
        for name in names:
            if name.upper() == "[GMAIL]/TRASH":
                return name
        for name in names:
            if name.upper().endswith("TRASH"):
                return name
        return None

    @staticmethod
    def _trash(acct, ids, folder="INBOX"):
        """Move messages to Trash (or delete forever from Trash).

        Gmail's server-side setting "When I mark a message in IMAP as
        deleted: auto-expunge ... archive the message (default)" means a
        plain \\Deleted + EXPUNGE archives instead of trashing. Copying to
        the real Trash folder first guarantees the messages land in Trash
        (kept 30 days) no matter how that setting is configured.
        """
        id_set = ",".join(ids)
        with _login(acct) as imap:
            imap.select(_imap_quote(folder))
            if "TRASH" not in folder.upper():
                trash = InboxWindow._find_trash_folder(imap)
                if trash:
                    imap.copy(id_set, _imap_quote(trash))
            imap.store(id_set, "+FLAGS", "\\Deleted")
            imap.expunge()

    def _trashed(self, _result):
        self._update_trash_btn()
        self.app.set_status("Ready")
        self.refresh()

    def _trash_failed(self, error):
        self._update_trash_btn()
        self._report_failure(error, "move to Trash")

    # ------------------------------------------------------ failure UX ---

    def _report_failure(self, error, context):
        """Surface a failed operation without crying wolf.

        Network problems during an outage show one modal the first time
        (later ones are quiet status-bar notes, while cached mail stays on
        screen); any other error always gets a modal, since it needs the
        user's attention.
        """
        if is_network_error(error):
            self._net_failures += 1
            self.app.set_status("Connection problem while %s (%d in a row)"
                               % (context, self._net_failures))
            if self._net_failures == 1:
                QMessageBox.warning(
                    self, "Inbox",
                    "Connection problem while %s:\n\n%s\n\n"
                    "Retrying in the background; cached mail stays visible."
                    % (context, error))
            return
        self.app.set_status("Inbox error")
        QMessageBox.critical(self, "Inbox",
                             "Could not %s:\n%s" % (context, error))