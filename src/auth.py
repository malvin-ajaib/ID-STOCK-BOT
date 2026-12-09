"""Authentication: login -> PIN validate, with a cached session per account.

Sessions are persisted to config.SESSION_FILE keyed by account email, so multiple
terminals running the same account reuse ONE session instead of each logging in
fresh (which could invalidate the others). A 401 refreshes the token and updates
the cache; pass force=True (--force-login) to ignore the cache and log in again.

Concurrency: every read-check-login/refresh-save sequence runs under
``_session_lock()`` — an exclusive lock on ``<SESSION_FILE>.lock`` (flock, so it
works across processes, e.g. concurrent Jenkins builds sharing one session file
via AJAIB_SESSION_FILE) plus a re-entrant thread lock (the --random threads).
So only one process logs in / refreshes at a time; the others wait, then adopt
the session it saved instead of logging in again (which could kick it out).
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from typing import Any, Iterator, Optional

import config
from src.client import ApiClient, ApiError

try:
    import fcntl  # POSIX only; on Windows the lock is in-process only
except ImportError:  # pragma: no cover
    fcntl = None

_thread_lock = threading.RLock()
_lock_depth = 0
_lock_fh = None


@contextlib.contextmanager
def _session_lock() -> Iterator[None]:
    """Exclusive, re-entrant lock over the session store (threads + processes)."""
    global _lock_depth, _lock_fh
    with _thread_lock:
        if _lock_depth == 0 and fcntl is not None:
            try:
                config.SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
                _lock_fh = open(f"{config.SESSION_FILE}.lock", "a")
                fcntl.flock(_lock_fh, fcntl.LOCK_EX)  # blocks until free
            except OSError:
                _lock_fh = None  # locking must never break auth
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1
            if _lock_depth == 0 and _lock_fh is not None:
                try:
                    fcntl.flock(_lock_fh, fcntl.LOCK_UN)
                    _lock_fh.close()
                except OSError:
                    pass
                _lock_fh = None


def _load_store() -> dict:
    """Load the whole session store (a dict keyed by account email)."""
    try:
        return json.loads(config.SESSION_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_entry(email: str, entry: dict) -> None:
    """Persist one account's session, atomically, preserving other accounts.

    Under the session lock, the store is re-read right before writing, so a
    concurrent save of another account is never lost. Each save writes its own
    temp file (mkstemp, mode 0600) and renames it over the store, so readers
    never see a half-written file and concurrent writers can't collide.
    """
    with _session_lock():
        store = _load_store()
        store[email] = entry
        try:
            config.SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=config.SESSION_FILE.parent,
                prefix=f"{config.SESSION_FILE.name}.", suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(store, fh, indent=2)
                os.replace(tmp, config.SESSION_FILE)  # atomic
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except OSError:
            pass  # caching must never break auth


def _load_entry(email: str) -> Optional[dict]:
    entry = _load_store().get(email)
    return entry if isinstance(entry, dict) and entry.get("token") else None


def _extract_token(login_response: Any) -> Optional[str]:
    """Extract the access token from the login response.

    The Ajaib login endpoint returns a PIN-stage token in ``pin_token`` (the JWT
    header has ``"typ": "PIN"``). We treat that as the primary token. Common
    OAuth-style field names are also probed as a fallback in case the API shape
    changes.
    """
    if not isinstance(login_response, dict):
        return None

    # Flatten one level of nesting (e.g. {"data": {...}}) for convenience.
    candidates = [login_response]
    for key in ("data", "result", "tokens", "token"):
        nested = login_response.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)

    token_keys = (
        "pin_token",     # Ajaib login (PIN-stage) — primary
        "access_token",
        "accessToken",
        "access",
        "token",
        "id_token",
        "jwt",
    )
    for obj in candidates:
        for key in token_keys:
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _extract_refresh(response: Any) -> Optional[str]:
    """Extract the refresh token, including from a nested ``result``/``data``."""
    if not isinstance(response, dict):
        return None

    candidates = [response]
    for key in ("result", "data", "tokens"):
        nested = response.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)

    for obj in candidates:
        for key in ("refresh_token", "pin_refresh", "refreshToken", "refresh"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _extract_id(response: Any) -> Optional[Any]:
    """Extract the ``id`` field from /users/me (top-level or nested)."""
    if not isinstance(response, dict):
        return None
    for obj in (response, response.get("result"), response.get("data")):
        if isinstance(obj, dict) and obj.get("id") is not None:
            return obj["id"]
    return None


def fetch_ajaib_id(client: ApiClient) -> Optional[Any]:
    """GET /api/v3/users/me/ and store the ``id`` on the client (best-effort)."""
    url = f"{config.BASE_URL}{config.USERS_ME_PATH}"
    try:
        response = client.get(url)
    except ApiError:
        return None
    client.ajaib_id = _extract_id(response)
    return client.ajaib_id


def login(client: ApiClient, account: dict) -> str:
    """Step 1 — log in and return the PIN-stage token (``pin_token``)."""
    payload = {
        "email": account["email"],
        "platform": config.PLATFORM,
        "password": account["password"],
    }
    response = client.post(f"{config.BASE_URL}{config.LOGIN_PATH}", json=payload)

    pin_token = _extract_token(response)
    if not pin_token:
        raise RuntimeError(
            "Login succeeded but no pin_token was found. Inspect the response "
            "and adjust _extract_token() in src/auth.py.\n"
            f"  response: {response}"
        )
    return pin_token


def validate_pin(client: ApiClient, account: dict, pin_token: str) -> Any:
    """Step 2 — exchange the pin_token + PIN for the real session token.

    The validate endpoint authenticates with the PIN-stage token using the
    ``jwt`` scheme and also requires a ``User-Id`` header.
    """
    headers = {
        "Authorization": f"jwt {pin_token}",
        "User-Id": str(account["user_id"]),
    }
    payload = {"pin_code": account["pin_code"]}
    url = f"{config.BASE_URL}{config.PIN_VALIDATE_PATH}"
    return client.post(url, json=payload, headers=headers)


def refresh_token(client: ApiClient, account: dict) -> Optional[str]:
    """Refresh the access token, coordinating via the shared session store.

    If another process already refreshed (the cached token differs from ours),
    adopt that token instead of refreshing again. Otherwise exchange the refresh
    token for a new access token and update the cache. Returns the new token or
    None if refresh isn't possible.
    """
    with _session_lock():
        return _refresh_token_locked(client, account)


def _refresh_token_locked(client: ApiClient, account: dict) -> Optional[str]:
    email = account["email"]

    # Another terminal may have already refreshed — reuse its token if so.
    cached = _load_entry(email)
    if cached and cached.get("token") and cached["token"] != client._token:
        client.set_token(cached["token"])
        client.refresh_jwt = cached.get("refresh_token")
        return cached["token"]

    rt = client.refresh_jwt or (cached or {}).get("refresh_token")
    if not rt:
        return None

    headers = {
        "Authorization": f"jwt {rt}",
        "User-Id": str(account["user_id"]),
    }
    url = f"{config.BASE_URL}{config.REFRESH_PATH}"
    try:
        # _allow_refresh=False: never let a refresh trigger another refresh.
        response = client.request("POST", url, _allow_refresh=False, headers=headers)
    except ApiError:
        return None

    new_access = _extract_token(response)
    if not new_access:
        return None

    new_refresh = _extract_refresh(response) or rt
    client.refresh_jwt = new_refresh
    client.set_token(new_access)
    _save_entry(email, {
        "token": new_access,
        "refresh_token": new_refresh,
        "ajaib_id": client.ajaib_id,
        "refreshed_at": int(time.time()),
    })
    return new_access


def refresh_or_relogin(client: ApiClient, account: dict) -> Optional[str]:
    """401 recovery: try to refresh the token; if that fails, re-login fully.

    Returns the new access token, or None if both refresh and re-login fail (the
    caller then surfaces the original 401). This is the handler ApiClient calls
    on a 401 — the client guards it so the login/validate calls made here cannot
    recurse, bounding recovery to: 401 -> refresh (fail) -> re-login (fail) -> stop.
    """
    # One lock around refresh AND re-login: a concurrent process that hit the
    # same 401 waits here, then adopts the token this one saved.
    with _session_lock():
        token = refresh_token(client, account)
        if token:
            return token

        # Refresh failed (no refresh token, expired, or rejected) — log in again.
        try:
            session = authenticate(client, account)
        except (ApiError, RuntimeError):
            return None
        return session.get("token")


def authenticate(client: ApiClient, account: dict) -> dict:
    """Run the full login -> PIN validate flow and cache the session."""
    pin_token = login(client, account)
    validate_response = validate_pin(client, account, pin_token)

    # Prefer a fresh access token returned by the validate step; fall back to
    # the pin_token if validation does not return a new one.
    access_token = _extract_token(validate_response) or pin_token

    client.set_token(access_token)
    client.refresh_jwt = _extract_refresh(validate_response)
    ajaib_id = fetch_ajaib_id(client)

    session = {
        "token": access_token,
        "refresh_token": client.refresh_jwt,
        "ajaib_id": ajaib_id,
        "obtained_at": int(time.time()),
    }
    _save_entry(account["email"], session)
    return session


def ensure_authenticated(client: ApiClient, account: dict, force: bool = False) -> dict:
    """Reuse this account's cached session if present; otherwise log in fresh.

    ``force=True`` (--force-login) ignores the cache and re-authenticates.
    Runs under the session lock, so concurrent starts log in only once: the
    first logs in and saves; the rest wait, then reuse that cached session.
    """
    with _session_lock():
        if not force:
            cached = _load_entry(account["email"])
            if cached:
                client.set_token(cached["token"])
                client.refresh_jwt = cached.get("refresh_token")
                client.ajaib_id = cached.get("ajaib_id")
                return cached
        return authenticate(client, account)
