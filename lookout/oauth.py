#!/usr/bin/env python3
"""Google OAuth 2.0 sign-in for Lookout (XOAUTH2 over IMAP + SMTP).

Standard library only, matching the rest of the app:

* The user supplies an OAuth *client ID* of type "Desktop app" from the
  Google Cloud Console (free; no client secret is needed thanks to PKCE).
* ``authorize()`` runs the authorization-code + PKCE flow: it opens the
  browser at accounts.google.com, catches the loopback redirect on a
  throw-away local HTTP server, and exchanges the code for tokens.
* Tokens are encrypted at rest in their own file (``oauth.enc``) using the
  same DPAPI/Fernet machinery as the app-password credentials, and access
  tokens are refreshed transparently via the refresh token.
* ``login_imap()`` / ``login_smtp()`` dispatch to XOAUTH2 or plain login
  depending on the current ``auth_mode`` setting.

One-time setup (see README.md):
  1. Create a Google Cloud project and configure the OAuth consent screen
     (External, add yourself under "Test users").
  2. Create an OAuth client ID of type *Desktop app*.
  3. Paste the client ID into Account settings (Settings menu).
"""

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from .config import (
    CONFIG_DIR,
    OAUTH_CLIENT_ID_SETTING,
    OAUTH_CLIENT_SECRET_SETTING,
    _decrypt_text,
    _encrypt_text,
    active_account,
    add_account,
    get_setting,
    load_json,
    save_json,
    set_setting,
)

OAUTH_TOKENS_PATH = os.path.join(CONFIG_DIR, "oauth.enc")
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v3/userinfo"
# One scope covers both IMAP and SMTP; openid+email lets us learn the address.
SCOPES = "openid email https://mail.google.com/"
CLOUD_CONSOLE_URL = "https://console.cloud.google.com/apis/credentials"

CLIENT_ID_SETTING = OAUTH_CLIENT_ID_SETTING
CLIENT_SECRET_SETTING = OAUTH_CLIENT_SECRET_SETTING


class OAuthError(Exception):
    """User-facing OAuth problem (expired grant, missing client ID, ...)."""


# ------------------------------------------------------------ auth mode ---

def auth_mode():
    """``"oauth"`` when the active account uses Google sign-in."""
    acct = active_account()
    return acct.auth if acct is not None else "password"


def set_auth_mode(mode):
    """Switch the active account between OAuth and app-password auth."""
    acct = active_account()
    if acct is None:
        return
    acct.auth = "oauth" if mode == "oauth" else "password"
    add_account(acct, password=None, make_active=True)


def client_id():
    """The stored OAuth client ID ("" until the user enters one)."""
    return get_setting(CLIENT_ID_SETTING, "") or ""


def set_client_id(value):
    set_setting(CLIENT_ID_SETTING, (value or "").strip())


def client_secret():
    """The stored OAuth client secret ("" when none was provided)."""
    return _decrypt_text(get_setting(CLIENT_SECRET_SETTING, ""))


def set_client_secret(value):
    """Store the client secret encrypted at rest.

    Desktop-app clients get a client_secret in their Google Cloud JSON
    download, and Google's token endpoint requires it for that client type
    (HTTP 400 "client_secret is missing" otherwise). It is not a real
    secret for installed apps, but we encrypt it anyway for consistency.
    """
    set_setting(CLIENT_SECRET_SETTING, _encrypt_text((value or "").strip()))


def have_account():
    """True when the active account can log in (app password or OAuth)."""
    acct = active_account()
    return acct is not None and acct.can_connect()


def signed_in_address(address=None):
    """The address of the OAuth token for ``address`` (default: active
    account), or "" when there is no stored token."""
    tokens = load_tokens(address)
    return tokens.get("address", "") if tokens else ""


# ---------------------------------------------------------- token store ---

def save_tokens(address, access_token, refresh_token, expires_in, scope=""):
    """Persist one address's OAuth tokens, encrypted, in their own file.

    Tokens are keyed by (lowercased) address in the ``accounts`` mapping, so
    several Google accounts can stay signed in at once.
    """
    data = load_json(OAUTH_TOKENS_PATH, {})
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, dict):
        accounts = {}
    accounts[(address or "").strip().lower()] = {
        "address": _encrypt_text(address or ""),
        "access_token": _encrypt_text(access_token or ""),
        "refresh_token": _encrypt_text(refresh_token or ""),
        "expires_at": time.time() + max(int(expires_in or 3600) - 120, 60),
        "scope": scope or "",
    }
    data["accounts"] = accounts
    save_json(OAUTH_TOKENS_PATH, data)


def load_tokens(address=None):
    """Decrypted token dict for ``address``, or None when unavailable.

    ``address=None`` returns the first stored token (used when the caller
    only needs to know *whether* any Google sign-in exists).  The legacy
    single-account flat format is still readable; the next save rewrites the
    file in the keyed format.
    """
    data = load_json(OAUTH_TOKENS_PATH, None)
    if not data:
        return None
    entry = None
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if isinstance(accounts, dict) and accounts:
        if address:
            entry = accounts.get((address or "").strip().lower())
        else:
            entry = next(iter(accounts.values()))
    elif isinstance(data, dict):
        entry = data  # legacy flat format: one token for one address
    if not entry:
        return None
    access_token = _decrypt_text(entry.get("access_token", ""))
    if not access_token:
        return None
    return {
        "address": _decrypt_text(entry.get("address", "")),
        "access_token": access_token,
        "refresh_token": _decrypt_text(entry.get("refresh_token", "")),
        "expires_at": float(entry.get("expires_at", 0) or 0),
        "scope": entry.get("scope", ""),
    }


def sign_out():
    """Drop the active account's OAuth tokens, back to app-password mode."""
    acct = active_account()
    addr = (acct.address if acct is not None else "").strip().lower()
    data = load_json(OAUTH_TOKENS_PATH, {})
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if isinstance(accounts, dict):
        accounts.pop(addr, None)
        if accounts:
            save_json(OAUTH_TOKENS_PATH, data)
            set_auth_mode("password")
            return
    try:
        os.remove(OAUTH_TOKENS_PATH)
    except OSError:
        pass
    set_auth_mode("password")


# --------------------------------------------------------------- tokens ---

def _token_request(params):
    """POST to Google's token endpoint; returns the parsed JSON response."""
    body = urllib.parse.urlencode(params).encode("ascii")
    request = urllib.request.Request(
        TOKEN_ENDPOINT, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")) \
                .get("error_description", "")
        except Exception:
            pass
        raise OAuthError("Google rejected the token request (HTTP %s)%s"
                         % (exc.code, ": " + detail if detail else ""))
    except urllib.error.URLError as exc:
        raise OAuthError("Cannot reach Google's token endpoint: %s" % exc.reason)


def get_access_token(address=None):
    """Return a valid access token for ``address``, refreshing it when near
    expiry (default: the active account's address)."""
    tokens = load_tokens(address)
    if not tokens:
        raise OAuthError(
            "Not signed in with Google OAuth yet.\n"
            "Use Settings \u2192 Account settings to sign in.")
    if tokens["expires_at"] > time.time():
        return tokens["access_token"]
    if not tokens["refresh_token"]:
        raise OAuthError(
            "Google sign-in expired; please sign in again "
            "(Settings \u2192 Account settings).")
    cid = client_id()
    if not cid:
        raise OAuthError(
            "Missing OAuth client ID; open Settings and enter it.")
    refresh_params = {
        "client_id": cid,
        "refresh_token": tokens["refresh_token"],
        "grant_type": "refresh_token",
    }
    secret = client_secret()
    if secret:
        refresh_params["client_secret"] = secret
    try:
        fresh = _token_request(refresh_params)
    except OAuthError:
        raise OAuthError(
            "Google sign-in expired or was revoked; please sign in again "
            "(Settings \u2192 Account settings).")
    access_token = fresh.get("access_token", "")
    if not access_token:
        raise OAuthError("Google did not return a new access token.")
    save_tokens(tokens["address"], access_token,
                fresh.get("refresh_token") or tokens["refresh_token"],
                fresh.get("expires_in", 3600), fresh.get("scope", ""))
    return access_token


# -------------------------------------------------------------- XOAUTH2 ---

def sasl_string(address, access_token):
    """XOAUTH2 SASL payload in raw (un-encoded) form.

    The wire format is "user=...\\x01auth=Bearer ...\\x01\\x01".  Both
    imaplib and smtplib base64-encode whatever the auth callable returns
    (imaplib._Authenticator.encode / smtplib.auth), so the payload must be
    handed to them raw -- pre-encoding it here would double-encode it and
    Gmail rejects the result with "BAD Invalid SASL argument".
    """
    return "user=%s\x01auth=Bearer %s\x01\x01" % (address, access_token)


def _auth_provider(address, access_token):
    # imaplib calls the auth object with no arguments; smtplib passes a
    # challenge (and calls it with no arguments for the initial response).
    # Accept both shapes and keep the payload raw: each library does the
    # base64 encoding itself.
    payload = sasl_string(address, access_token)
    return lambda *_args: payload


def login_imap(imap, address, password, auth=None):
    """Authenticate an IMAP connection for ``address``.

    ``auth`` selects the sign-in method (``"oauth"`` or ``"password"``);
    when None the active account's mode is used.
    """
    if (auth if auth is not None else auth_mode()) == "oauth":
        token = get_access_token(address)
        address = address or signed_in_address()
        imap.authenticate("XOAUTH2", _auth_provider(address, token))
    else:
        imap.login(address, password)


def login_smtp(smtp, address, password, auth=None):
    """Authenticate an SMTP connection for ``address``.

    ``auth`` selects the sign-in method (``"oauth"`` or ``"password"``);
    when None the active account's mode is used.
    """
    if (auth if auth is not None else auth_mode()) == "oauth":
        token = get_access_token(address)
        address = address or signed_in_address()
        smtp.authenticate("XOAUTH2", _auth_provider(address, token))
    else:
        smtp.login(address, password)


# ------------------------------------------------------- browser flow ---

def _make_code_catcher():
    """Build the one-shot loopback handler class for Google's redirect.

    ``http.server`` is imported here, lazily, instead of at module load:
    importing it costs roughly half a second of app startup, and it is only
    needed when the user actually runs the OAuth browser flow.
    """
    from http.server import BaseHTTPRequestHandler

    class _CodeCatcher(BaseHTTPRequestHandler):
        """One-shot loopback server that captures Google's redirect."""

        captured = {}
        arrived = None  # threading.Event, set by authorize()

        def do_GET(self):  # noqa: N802 - required by http.server
            _CodeCatcher.captured = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(
                b"<html><body style='font-family:sans-serif;text-align:center;"
                b"padding-top:4em'><h2>Signed in to Lookout</h2>"
                b"<p>You can close this window and return to the app.</p>"
                b"</body></html>")
            if _CodeCatcher.arrived is not None:
                _CodeCatcher.arrived.set()

        def log_message(self, *_args):
            pass  # keep the console quiet

    return _CodeCatcher


def _address_from_id_token(id_token):
    """Pull the email claim out of an ID token JWT (payload only)."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return claims.get("email", "") or ""
    except Exception:
        return ""


def _address_from_userinfo(access_token):
    """Fallback: ask Google's userinfo endpoint for the email."""
    request = urllib.request.Request(
        USERINFO_ENDPOINT,
        headers={"Authorization": "Bearer " + access_token})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8")).get("email", "")
    except Exception:
        return ""


def authorize(client_id_value, client_secret_value="", timeout=300):
    """Run the full Google sign-in and store the encrypted tokens.

    Opens the browser for consent, catches the loopback redirect, exchanges
    the authorization code (PKCE S256), saves tokens to ``oauth.enc`` and
    switches the app to OAuth mode.  Returns the signed-in email address.
    Raises :class:`OAuthError` with a user-facing message on failure.
    """
    cid = (client_id_value or "").strip()
    if not cid:
        raise OAuthError(
            "Enter your Google OAuth client ID first.\n"
            "Create a free 'Desktop app' client at console.cloud.google.com "
            "(see README.md for the setup steps).")
    if (client_secret_value or "").strip():
        set_client_secret(client_secret_value)

    # PKCE: verifier -> S256 challenge sent with the authorization request.
    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    state = secrets.token_hex(16)

    from http.server import HTTPServer  # lazy: only needed to sign in
    catcher = _make_code_catcher()
    catcher.captured = {}
    catcher.arrived = threading.Event()
    try:
        server = HTTPServer(("127.0.0.1", 0), catcher)
    except OSError as exc:
        raise OAuthError("Cannot start a local redirect server: %s" % exc)
    port = server.server_address[1]
    redirect_uri = "http://localhost:%d/" % port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    try:
        webbrowser.open(AUTH_ENDPOINT + "?" + urllib.parse.urlencode(params))
        if not catcher.arrived.wait(timeout):
            raise OAuthError(
                "Google sign-in timed out; please try again.")
        query = catcher.captured
    finally:
        server.shutdown()
        server.server_close()

    error = (query.get("error") or [""])[0]
    if error:
        description = (query.get("error_description") or [""])[0]
        raise OAuthError("Google returned an error: %s%s"
                         % (error, ": " + description if description else ""))
    code = (query.get("code") or [""])[0]
    if not code or (query.get("state") or [""])[0] != state:
        raise OAuthError("Unexpected response from Google; please try again.")

    exchange = {
        "client_id": cid,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    secret = client_secret()
    if secret:
        exchange["client_secret"] = secret
    tokens = _token_request(exchange)
    access_token = tokens.get("access_token", "")
    if not access_token:
        raise OAuthError("Google did not return an access token; try again.")

    address = (_address_from_id_token(tokens.get("id_token", ""))
               or _address_from_userinfo(access_token))
    if not address:
        raise OAuthError(
            "Could not determine the signed-in email address. Make sure the "
            "OAuth consent screen includes the email scope.")

    save_tokens(address, access_token, tokens.get("refresh_token", ""),
                tokens.get("expires_in", 3600), tokens.get("scope", ""))
    set_client_id(cid)
    return address