"""Per-user authentication for a local prototype: stdlib only.

- Passwords: hashlib.scrypt with a per-user random salt.
- Sessions: a random token in an HttpOnly, SameSite=Strict cookie; only its
  SHA-256 hash is stored, with an absolute expiry checked on every request.
- CSRF: a per-session synchronizer token, returned by /auth/login and
  /auth/me, which every state-changing request must echo in X-CSRF-Token.

Accounts are created from the command line, never over HTTP:

    python auth.py create-user alice
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import re
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, Response

import db
from config import get_settings

SESSION_COOKIE = "atlas_session"
CSRF_HEADER = "X-CSRF-Token"

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_DKLEN = 2**14, 8, 1, 64
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LENGTH = 10


@dataclass(frozen=True)
class AuthenticatedUser:
    id: int
    username: str
    csrf_token: str
    token_hash: str


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DKLEN
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(digest_hex) // 2,
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


# Verified against when the username doesn't exist, so a login attempt takes
# about the same time whether or not the account is real.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_user(username: str, password: str) -> int:
    if not _USERNAME_RE.match(username):
        raise ValueError("Username must be 3-32 characters: letters, digits, '_', '.', '-'.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    try:
        return db.insert_user(username, hash_password(password))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"User {username!r} already exists.") from exc


def authenticate(username: str, password: str) -> int | None:
    """User id for valid credentials, else None."""
    user = db.get_user_by_username(username)
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    return user["id"] if verify_password(password, user["password_hash"]) else None


def create_session(user_id: int) -> tuple[str, str]:
    """A new (session_token, csrf_token). Only the token's hash is stored."""
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + get_settings().session_ttl_seconds
    db.insert_session(_hash_token(token), user_id, csrf_token, expires_at)
    return token, csrf_token


def revoke_session(token_hash: str) -> None:
    db.delete_session(token_hash)


def _cookie_secure(request: Request) -> bool:
    return get_settings().cookie_secure or request.url.scheme == "https"


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=get_settings().session_ttl_seconds,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
        path="/",
    )


# --- FastAPI dependencies -------------------------------------------------
# Plain `def` so FastAPI runs their SQLite lookups in its threadpool rather
# than on the event loop.


def current_user(request: Request) -> AuthenticatedUser:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Not signed in.")
    token_hash = _hash_token(token)
    session = db.get_active_session(token_hash, int(time.time()))
    if session is None:
        raise HTTPException(status_code=401, detail="Session expired or invalid. Sign in again.")
    return AuthenticatedUser(
        id=session["user_id"],
        username=session["username"],
        csrf_token=session["csrf_token"],
        token_hash=token_hash,
    )


def csrf_protected_user(
    request: Request, user: AuthenticatedUser = Depends(current_user)
) -> AuthenticatedUser:
    """current_user, plus a valid CSRF token, for any state-changing request."""
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent, user.csrf_token):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token.")
    return user


# --- CLI ------------------------------------------------------------------


def _main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] != "create-user":
        print("usage: python auth.py create-user <username>", file=sys.stderr)
        return 2
    username = argv[2]
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Repeat password: "):
        print("Passwords do not match.", file=sys.stderr)
        return 1
    db.init_db()
    try:
        user_id = create_user(username, password)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Created user {username!r} (id {user_id}) in {db.DB_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
