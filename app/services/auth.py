"""Simple authentication, scrypt password hashing, HMAC bearer tokens, and RBAC dependencies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, Header, HTTPException, Request

from ..config import Settings
from ..database import get_connection, utc_now_iso

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1

# Simple in-memory rate limit & logout revocation stores (auto-pruned by timestamp)
_FAILED_ATTEMPTS: dict[str, list[float]] = {}
_REVOKED_JTIS: dict[str, int] = {}
_FALLBACK_EPHEMERAL_SECRET: str = secrets.token_urlsafe(32)
logger = logging.getLogger("biogas.auth")


def get_signing_secret(settings: Settings) -> str:
    """Return configured BIOGAS_AUTH_SECRET or persist a generated secret beside the SQLite DB."""
    if settings.auth_secret:
        return settings.auth_secret
    secret_path = settings.db_path.parent / ".auth_secret"
    try:
        if secret_path.is_file():
            val = secret_path.read_text(encoding="utf-8").strip()
            if len(val) >= 32:
                return val
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        val = secrets.token_urlsafe(32)
        secret_path.write_text(val, encoding="utf-8")
        return val
    except OSError:
        return _FALLBACK_EPHEMERAL_SECRET


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_email_address(email: str) -> str:
    clean = normalize_email(email)
    if not EMAIL_RE.match(clean):
        raise ValueError("Please enter a valid email address.")
    return clean


def validate_password_strength(password: str) -> None:
    if len(password) < 8 or len(password) > 128:
        raise ValueError("Password must be between 8 and 128 characters.")
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        raise ValueError("Password must contain at least one letter and one number.")


def hash_password(password: str) -> str:
    salt = os_urandom_16()
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(digest).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${hash_b64}"


def os_urandom_16() -> bytes:
    return secrets.token_bytes(16)


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, n_s, r_s, p_s, salt_b64, expected_b64 = stored_hash.split("$", 5)
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(expected_b64.encode("ascii"))
        computed = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(computed, expected)
    except Exception:
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def create_access_token(user: dict[str, Any], secret: str, ttl_hours: int = 24) -> tuple[str, int]:
    exp = int(time.time()) + max(1, ttl_hours) * 3600
    payload = {
        "sub": int(user["id"]),
        "email": user["email"],
        "role": user["role"],
        "exp": exp,
        "jti": secrets.token_hex(16),
    }
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}", exp


def decode_access_token(token: str, secret: str) -> dict[str, Any]:
    try:
        payload_b64, sig_b64 = token.split(".", 1)
    except ValueError as exc:
        raise ValueError("Invalid token format") from exc

    expected_sig = hmac.new(
        secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ValueError("Invalid token signature encoding") from exc

    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid token signature")

    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    now = int(time.time())
    if int(payload.get("exp", 0)) <= now:
        raise ValueError("Session expired")

    jti = str(payload.get("jti", ""))
    _prune_revoked(now)
    if jti in _REVOKED_JTIS:
        raise ValueError("Session logged out")
    return payload


def _prune_revoked(now_ts: int) -> None:
    expired = [k for k, exp in _REVOKED_JTIS.items() if exp <= now_ts]
    for k in expired:
        _REVOKED_JTIS.pop(k, None)


def revoke_token(payload: dict[str, Any]) -> None:
    jti = payload.get("jti")
    exp = payload.get("exp")
    if isinstance(jti, str) and jti and isinstance(exp, int):
        _prune_revoked(int(time.time()))
        _REVOKED_JTIS[jti] = exp


def check_auth_rate_limit(key: str, max_attempts: int = 10, window_s: int = 300) -> None:
    now = time.time()
    recent = [t for t in _FAILED_ATTEMPTS.get(key, []) if now - t < window_s]
    _FAILED_ATTEMPTS[key] = recent
    if len(recent) >= max_attempts:
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts. Please wait a few minutes and try again.",
        )


def record_auth_failure(key: str, window_s: int = 300) -> None:
    now = time.time()
    recent = [t for t in _FAILED_ATTEMPTS.get(key, []) if now - t < window_s]
    recent.append(now)
    _FAILED_ATTEMPTS[key] = recent


def clear_auth_failures(key: str) -> None:
    _FAILED_ATTEMPTS.pop(key, None)


def _public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "full_name": row["full_name"],
        "email": row["email"],
        "role": row["role"],
        "created_at": row["created_at"],
    }


def register_viewer_user(
    conn: sqlite3.Connection, full_name: str, email: str, password: str
) -> dict[str, Any]:
    clean_name = full_name.strip()
    if len(clean_name) < 2:
        raise ValueError("Full name must be at least 2 characters.")
    clean_email = validate_email_address(email)
    validate_password_strength(password)

    existing = conn.execute(
        "SELECT id FROM users WHERE email = ?", (clean_email,)
    ).fetchone()
    if existing is not None:
        raise LookupError("An account with this email is already registered.")

    pw_hash = hash_password(password)
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO users (full_name, email, password_hash, role, created_at)
        VALUES (?, ?, ?, 'viewer', ?)
        """,
        (clean_name, clean_email, pw_hash, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, full_name, email, role, created_at FROM users WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return _public_user(row)


def create_initial_admin(
    conn: sqlite3.Connection, full_name: str, email: str, password: str
) -> dict[str, Any]:
    existing_admin = conn.execute(
        "SELECT id, email FROM users WHERE role = 'admin' LIMIT 1"
    ).fetchone()
    if existing_admin is not None:
        raise RuntimeError(f"Initial admin account already exists ({existing_admin['email']}).")

    clean_name = full_name.strip()
    if len(clean_name) < 2:
        raise ValueError("Full name must be at least 2 characters.")
    clean_email = validate_email_address(email)
    validate_password_strength(password)

    dup = conn.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone()
    if dup is not None:
        raise ValueError("An account with this email already exists.")

    pw_hash = hash_password(password)
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO users (full_name, email, password_hash, role, created_at)
        VALUES (?, ?, ?, 'admin', ?)
        """,
        (clean_name, clean_email, pw_hash, now),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, full_name, email, role, created_at FROM users WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return _public_user(row)


def authenticate_user(
    conn: sqlite3.Connection, email: str, password: str
) -> dict[str, Any] | None:
    clean_email = normalize_email(email)
    row = conn.execute(
        "SELECT id, full_name, email, password_hash, role, created_at FROM users WHERE email = ?",
        (clean_email,),
    ).fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        return None
    return _public_user(row)


def _extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required.")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return token


def get_current_auth(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, Any]:
    token = _extract_bearer(authorization)
    settings: Settings = request.app.state.settings
    secret = get_signing_secret(settings)
    try:
        payload = decode_access_token(token, secret)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    conn = get_connection(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id, full_name, email, role, created_at FROM users WHERE id = ?",
            (int(payload["sub"]),),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=401, detail="User account no longer exists.")
        return {"user": _public_user(row), "token_payload": payload}
    finally:
        conn.close()


def get_current_user(auth: dict[str, Any] = Depends(get_current_auth)) -> dict[str, Any]:
    return auth["user"]


def require_admin(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required.")
    return user


def bootstrap_initial_admin(settings: Settings) -> str:
    """Create one-time initial Admin from env vars on startup when no Admin exists."""
    email = settings.initial_admin_email.strip()
    password = settings.initial_admin_password
    has_email = bool(email)
    has_password = bool(password)

    conn = get_connection(settings.db_path)
    try:
        existing_admin = conn.execute(
            "SELECT id FROM users WHERE role = 'admin' LIMIT 1"
        ).fetchone()
        if existing_admin is not None:
            return "already_exists"

        if not has_email and not has_password:
            return "skipped_unconfigured"

        if not has_email or not has_password:
            logger.error(
                "Initial admin bootstrap skipped: both BIOGAS_INITIAL_ADMIN_EMAIL "
                "and BIOGAS_INITIAL_ADMIN_PASSWORD must be provided."
            )
            return "error_incomplete_config"

        try:
            create_initial_admin(conn, "System Admin", email, password)
        except ValueError as exc:
            logger.error("Initial admin bootstrap rejected invalid configuration: %s", exc)
            return "error_invalid_config"
        except RuntimeError:
            return "already_exists"

        logger.info(
            "Initial admin account bootstrapped from environment variables; "
            "remove BIOGAS_INITIAL_ADMIN_EMAIL and BIOGAS_INITIAL_ADMIN_PASSWORD after verification."
        )
        return "created"
    finally:
        conn.close()
