#!/usr/bin/env python3
"""Compose: write and send mail over SMTP, with file attachments."""

import mimetypes
import os
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, parseaddr

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QDialog,
    QFileDialog,
    QFormLayout,
    QShortcut,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)

from .config import AddressBookDialog, active_account
from .net import with_retries
from .oauth import login_smtp
from .worker import run_async


# ---------------------------------------------------------------- helpers ---

def parse_recipient_list(raw, default_domain=""):
    """Split a user-typed recipient string into clean email addresses.

    Tokens without an '@' get '@default_domain' appended (handy when the
    sender is on Gmail). Returns (addresses, error_message).
    """
    tokens = [t.strip() for t in raw.replace(";", ",").split(",")]
    addresses = []
    for token in tokens:
        if not token:
            continue
        if "@" not in token and default_domain:
            token = token + "@" + default_domain
        _, addr = parseaddr(token)
        if "@" not in addr:
            return [], 'Could not understand the recipient "%s".' % token
        addresses.append(addr)
    return addresses, None


def _describe_file(path):
    """A list item for one attachment: readable label, path in UserRole."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    name = os.path.basename(path)
    if size is None:
        label = name
    elif size >= 1024 * 1024:
        label = "%s  (%.1f MB)" % (name, size / 1048576.0)
    elif size >= 1024:
        label = "%s  (%.1f KB)" % (name, size / 1024.0)
    else:
        label = "%s  (%d B)" % (name, size)
    item = QListWidgetItem(label)
    item.setData(Qt.UserRole, path)
    item.setToolTip(path)
    return item


# --------------------------------------------------------------- compose ---

class ComposeDialog(QDialog):
    """Write and send mail over SMTP (threaded, with validation).

    ``initial_to`` / ``initial_subject`` / ``initial_body`` pre-fill the
    fields (used by the inbox viewer's Reply and Forward buttons); ``title``
    sets the window caption ("New message", "Reply", "Forward", ...).
    """

    def __init__(self, app, parent=None, initial_to="",
                 initial_subject="", initial_body="", title=None, acct=None):
        super().__init__(parent)
        self.app = app
        # The account mail is sent as, pinned at open time.  Callers that
        # know better (e.g. the inbox viewer replying to a message) pass
        # ``acct``; anything else sends as the active account.
        self._acct = acct if acct is not None else active_account()
        self.setWindowTitle(title or "New message")
        self.resize(640, 520)
        self._thread = None

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        to_row = QHBoxLayout()
        self.to_entry = QLineEdit(initial_to)
        to_row.addWidget(self.to_entry, 1)
        contacts_btn = QPushButton("Contacts\u2026")
        contacts_btn.clicked.connect(self._pick_contact)
        to_row.addWidget(contacts_btn)
        form.addRow("To:", to_row)

        self.subject_entry = QLineEdit(initial_subject)
        form.addRow("Subject:", self.subject_entry)

        self.body_text = QTextEdit()
        self.body_text.setMinimumHeight(240)
        if initial_body:
            self.body_text.setPlainText(initial_body)
        form.addRow("Message:", self.body_text)

        # Attachments: a list of chosen files plus add/remove buttons. Files
        # can also be dragged onto the window (see dragEnterEvent/dropEvent).
        self.attach_list = QListWidget()
        self.attach_list.setMaximumHeight(88)
        self.attach_list.setToolTip("Double-click a file to remove it")
        self.attach_list.itemDoubleClicked.connect(self._remove_attachment)
        add_btn = QPushButton("Add files\u2026")
        add_btn.clicked.connect(self._add_attachments)
        remove_btn = QPushButton("Remove")
        remove_btn.clicked.connect(self._remove_attachment)
        attach_row = QHBoxLayout()
        attach_row.addWidget(self.attach_list, 1)
        attach_side = QVBoxLayout()
        attach_side.addWidget(add_btn)
        attach_side.addWidget(remove_btn)
        attach_row.addLayout(attach_side)
        form.addRow("Attach:", attach_row)

        layout.addLayout(form, 1)
        self.setAcceptDrops(True)

        buttons = QHBoxLayout()
        self.send_button = QPushButton("Send")
        self.send_button.clicked.connect(self._send)
        self.send_button.setDefault(True)
        discard_btn = QPushButton("Discard")
        discard_btn.clicked.connect(self.reject)
        buttons.addWidget(self.send_button)
        buttons.addStretch(1)
        buttons.addWidget(discard_btn)
        layout.addLayout(buttons)

        QShortcut(QKeySequence("Ctrl+Return"), self, activated=self._send)

        self.exec_()

    # -------------------------------------------------------- attachments ---

    def _add_attachments(self):
        """Let the user pick files to attach (duplicates are skipped)."""
        paths, _filter = QFileDialog.getOpenFileNames(
            self, "Attach files", os.path.expanduser("~"))
        self._add_attachment_paths(paths)

    def _add_attachment_paths(self, paths):
        have = {self.attach_list.item(i).data(Qt.UserRole)
                for i in range(self.attach_list.count())}
        for path in paths:
            if path and path not in have:
                have.add(path)
                self.attach_list.addItem(_describe_file(path))

    def _remove_attachment(self, item=None):
        if item is None:
            item = self.attach_list.currentItem()
        if item is not None:
            row = self.attach_list.row(item)
            if row >= 0:
                self.attach_list.takeItem(row)

    def _attachment_paths(self):
        return [self.attach_list.item(i).data(Qt.UserRole)
                for i in range(self.attach_list.count())]

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.toLocalFile() and os.path.isfile(u.toLocalFile())]
        if paths:
            self._add_attachment_paths(paths)
            event.acceptProposedAction()

    def _pick_contact(self):
        # AddressBookDialog runs its own modal loop when constructed.
        window = AddressBookDialog(self)
        if window.result() == QDialog.Accepted:
            addr = window.selected_address()
            if addr:
                self.to_entry.setText(addr)

    def _send(self):
        if self._acct is None or not self._acct.can_connect():
            QMessageBox.warning(self, "Send",
                                "Set up your account first (Settings).")
            return
        recipients, error = parse_recipient_list(self.to_entry.text())
        if error:
            QMessageBox.warning(self, "Send", error)
            return
        body = self.body_text.toPlainText().strip()
        if not body:
            answer = QMessageBox.question(
                self, "Send", "Your message is empty. Send anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        attachments = self._attachment_paths()
        missing = [p for p in attachments if not os.path.isfile(p)]
        if missing:
            QMessageBox.warning(
                self, "Send",
                "These attachments no longer exist:\n%s" % "\n".join(missing))
            return
        self.send_button.setEnabled(False)
        self.app.set_status("Sending\u2026")
        subject = self.subject_entry.text().strip()
        # with_retries absorbs transient connection problems (dead Wi-Fi,
        # Gmail blips) with exponential backoff; auth errors fail fast.
        self._thread = run_async(with_retries(self._send_mail), self._on_sent,
                                 self._on_send_failed,
                                 self._acct, recipients, subject, body,
                                 attachments)

    @staticmethod
    def _send_mail(acct, recipients, subject, body, attachment_paths=()):
        address, password = acct.credentials()
        message = EmailMessage()
        message["From"] = address
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject or "(no subject)"
        message["Date"] = formatdate(localtime=True)
        message.set_content(body)
        # Files are read on this (background) thread; add_attachment builds
        # the multipart/mixed structure and guesses the MIME type per file.
        for path in attachment_paths:
            with open(path, "rb") as fh:
                data = fh.read()
            ctype, _encoding = mimetypes.guess_type(path)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            message.add_attachment(data, maintype=maintype, subtype=subtype,
                                   filename=os.path.basename(path))
        host, port = acct.smtp_endpoint()
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls()  # port 587 requires STARTTLS, not implicit SSL
            smtp.ehlo()
            login_smtp(smtp, address, password, acct.auth)
            smtp.send_message(message)

    def _on_sent(self, _result=None):
        self.app.set_status("Message sent to %s" % self.to_entry.text())
        self.accept()

    def _on_send_failed(self, error):
        self.send_button.setEnabled(True)
        self.app.set_status("Send failed")
        QMessageBox.critical(self, "Send failed",
                             "Could not send:\n%s" % error)