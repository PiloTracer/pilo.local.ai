"""Login for the local page. The API token is a different secret and is not stored here."""

import hashlib
import hmac
import json
import os
import secrets
import threading
from pathlib import Path

from brief import config


COOKIE = "brief_session"
_LOCK = threading.Lock()
_SESSION_SECONDS = 30 * 24 * 3600


def path(root=None):
    base = Path(root) if root is not None else config.CONFIG_DIR
    return Path(base) / "login.json"


def _load(root=None):
    file = path(root)
    if not file.exists():
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("username") or not data.get("hash") or not data.get("salt"):
        return None
    return data


def _store(data, root=None):
    file = path(root)
    file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(file.parent, 0o700)
    blob = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    temporary = file.with_suffix(".json.tmp")
    temporary.write_bytes(blob)
    os.chmod(temporary, 0o600)
    os.replace(temporary, file)
    os.chmod(file, 0o600)


def _scrypt(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def _same(left, right):
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def valid_username(username):
    if not isinstance(username, str):
        return False
    name = username.strip()
    if not name or len(name) > 64:
        return False
    return not any(ord(char) < 32 for char in name)


def valid_password(password):
    return isinstance(password, str) and 8 <= len(password) <= 200


def prepare_new_password(password, again):
    """Return the password to store, or an error. Both empty keeps the current password."""
    password = password or ""
    again = again or ""
    if not password and not again:
        return "", ""
    if password != again:
        return None, "Passwords do not match"
    if not valid_password(password):
        return None, "Password must be 8 to 200 characters"
    return password, ""


def has_login(root=None):
    return _load(root) is not None


def username_of(root=None):
    data = _load(root)
    return data["username"] if data else ""


def _session_for(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def check(username, password, root=None):
    data = _load(root)
    if not data or not valid_username(username) or not isinstance(password, str) or not password:
        return False
    try:
        got = _scrypt(password, bytes.fromhex(data["salt"]))
        stored = bytes.fromhex(data["hash"])
    except ValueError:
        return False
    return _same(data["username"].encode("utf-8"), username.strip().encode("utf-8")) and _same(got, stored)


def session_ok(token, root=None):
    if not isinstance(token, str) or not token or len(token) > 200:
        return False
    data = _load(root)
    stored = (data or {}).get("session") or ""
    if not stored:
        return False
    return _same(_session_for(token), stored)


def open_session(username, password, root=None):
    with _LOCK:
        if not check(username, password, root):
            return None
        data = _load(root)
        token = secrets.token_urlsafe(32)
        data["session"] = _session_for(token)
        _store(data, root)
    return token


def clear_session(root=None):
    with _LOCK:
        data = _load(root)
        if not data or "session" not in data:
            return
        data.pop("session", None)
        _store(data, root)


def create(username, password, root=None):
    if not valid_username(username):
        return None, "Username must be 1 to 64 characters"
    if not valid_password(password):
        return None, "Password must be 8 to 200 characters"
    with _LOCK:
        if _load(root):
            return None, "A login already exists"
        salt = secrets.token_bytes(16)
        token = secrets.token_urlsafe(32)
        _store(
            {
                "username": username.strip(),
                "salt": salt.hex(),
                "hash": _scrypt(password, salt).hex(),
                "session": _session_for(token),
            },
            root,
        )
    return token, ""


def update(current_password, new_username, new_password, root=None):
    if not valid_username(new_username):
        return None, "Username must be 1 to 64 characters"
    if new_password and not valid_password(new_password):
        return None, "Password must be 8 to 200 characters"
    with _LOCK:
        data = _load(root)
        if not data:
            return None, "Create a login first"
        if not check(data["username"], current_password, root):
            return None, "Current password is wrong"
        if new_password:
            salt = secrets.token_bytes(16)
            data["salt"] = salt.hex()
            data["hash"] = _scrypt(new_password, salt).hex()
        data["username"] = new_username.strip()
        token = secrets.token_urlsafe(32)
        data["session"] = _session_for(token)
        _store(data, root)
    return token, ""


def cookie_header(token=None, clear=False):
    if clear:
        return f"{COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
    return f"{COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={_SESSION_SECONDS}"
