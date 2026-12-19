from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import User

SESSION_COOKIE_NAME = "omnix_session"


def hash_secret(plain: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(plain.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def verify_secret(plain: str, encoded: str) -> bool:
    try:
        alg, n_s, r_s, p_s, salt_hex, dk_hex = encoded.split("$", 5)
        if alg != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.scrypt(
            plain.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _sign(payload_b64: str) -> str:
    sig = hmac.new(
        settings.session_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")


def create_session_token(user_id: int, session_id: str) -> str:
    payload = {
        "uid": user_id,
        "sid": session_id,
        "exp": int(time.time()) + settings.session_ttl_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{payload_b64}.{_sign(payload_b64)}"


def decode_session_token(token: str) -> dict | None:
    try:
        payload_b64, sig = token.split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def csrf_token_for_session(user_id: int, session_id: str) -> str:
    return hmac.new(
        settings.session_secret.encode("utf-8"),
        f"csrf:{user_id}:{session_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def set_session_cookie(response: Response, user_id: int, session_id: str) -> str:
    token = create_session_token(user_id, session_id)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_seconds,
        path="/",
    )
    return csrf_token_for_session(user_id, session_id)


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def new_session_id() -> str:
    return secrets.token_hex(24)


def verify_same_origin(request: Request) -> None:
    """Defense-in-depth origin check for unauthenticated JSON endpoints."""
    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlparse(origin)
        raw_host = request.headers.get("x-forwarded-host") or request.headers.get(
            "host", ""
        )
        host = raw_host.split(",")[0].strip()
        if parsed_origin.netloc and host and parsed_origin.netloc != host:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request blocked.",
            )


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    payload = decode_session_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid.",
        )
    user = db.get(User, int(payload["uid"]))
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account not found or disabled.",
        )
    if user.active_session_id != payload.get("sid"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session superseded by a newer login.",
        )
    return user


def require_csrf(
    request: Request,
    user: User = Depends(get_current_user),
) -> User:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        verify_same_origin(request)
        header_token = request.headers.get("x-csrf-token", "")
        expected = csrf_token_for_session(user.id, user.active_session_id or "")
        if not header_token or not hmac.compare_digest(header_token, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing or invalid CSRF token.",
            )
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required.",
        )
    return user


def require_admin_csrf(user: User = Depends(require_csrf)) -> User:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required.",
        )
    return user


# ponytail: in-memory per-process rate limiter; replace with Redis sliding window when horizontally scaling across replicas.
class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, bucket: str, key: str) -> None:
        now = time.monotonic()
        window = settings.rate_limit_window_seconds
        limit = settings.rate_limit_max_attempts
        composite = f"{bucket}:{key}"
        q = self._hits[composite]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many attempts. Please wait and try again.",
            )
        q.append(now)
        if len(self._hits) > 4096:
            stale = [
                k for k, v in self._hits.items() if not v or (now - v[-1]) > window
            ]
            for k in stale:
                del self._hits[k]

    def reset(self) -> None:
        self._hits.clear()


rate_limiter = RateLimiter()


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
